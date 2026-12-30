"""Fix (sd:3456): a task starts a builder session and a report a debug session, through herdr.sh launch.

Every test runs the suite's fake `local-herdr/herdr.sh` against the fake of that tool's `herdr` double
(`local-herdr/tests/doubles`, sd:6044), first on PATH, and reads the argv lines it journals. No test reaches the installed herdr or starts claude:
`test_the_double_is_the_herdr_the_launch_finds` asserts which `herdr` the server's PATH resolves.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from sd_dashboard import fix_session, now_screen, server, v2
from sd_dashboard.v2 import plugins
from sd_db import build, workflow
from support import built_ins_off, with_built_ins  # type: ignore[import-not-found]
from test_now_screen import JobsBackend, fleet_document, repo, tree
from test_workflow_actions import BrowserSession

DOUBLES = fix_session.CHECKOUT / "local-herdr" / "tests" / "doubles"
SERVER_ERROR = "Error: herdr server could not bind its socket"
#: herdr.sh launch's words when the down session's headless server did not start (system sd:7847).
DOWN = f"session sd is not running and did not start: herdr --session sd server exited 1: {SERVER_ERROR}"
RUNNING = {"sessions": [{"name": "sd", "running": True, "socket_path": "/tmp/sd/herdr.sock", "default": False}]}


class FixCase(BrowserSession):
    def setUp(self):
        super().setUp()
        root = Path(self.tmp.name)
        self.fixture, self.journal, self.work = root / "fixture", root / "journal.tsv", root / "checkout"
        self.fixture.mkdir()
        self.work.mkdir()
        environment = patch.dict(os.environ, {"PATH": f"{DOUBLES}{os.pathsep}{os.environ.get('PATH', '')}",
                                              "HERDR_DOUBLE_FIXTURE": str(self.fixture), "HERDR_DOUBLE_JOURNAL": str(self.journal),
                                              "HERDR_STATE_DIR": str(root / "state"), "PYTHON": sys.executable,
                                              "XDG_STATE_HOME": str(root / "xdg-state")})
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop("HERDR_SESSION", None)
        os.environ.pop("HERDR_SOCKET_PATH", None)
        with_built_ins(self)  # Fix is the Sessions plugin's (sd:16358)

    def off(self):
        """Every built-in plugin turned off, and the dashboard started again."""
        built_ins_off()
        plugins.install()

    def running(self):
        (self.fixture / "session-list.json").write_text(json.dumps(RUNNING))

    def down(self):
        """The session is down and its headless server does not start (system sd:7847): launch's one refusal for it."""
        (self.fixture / "server-fail").write_text(f"{SERVER_ERROR}\n")

    def calls(self):
        return [line.split("\t")[2:] for line in self.journal.read_text().splitlines()] if self.journal.exists() else []

    def revision(self, item):
        return workflow.item_state(self.connection, item)["revision"]

    def fix(self, item, **body):
        return self.post(f"/api/sessions/items/{item}/fix", {"revision": self.revision(item), **body})

    def fix_notes(self, item):
        """The Fix notes on the item: a started session's, or a failed launch's (pack sd:7756)."""
        return [note["body"] for note in workflow.item_state(self.connection, item)["notes"]
                if note["kind"] == "comment" and note["body"].startswith("Fix: ")]

    def task(self, title="Make the thing", **columns):
        columns.setdefault("repo", self.repo(str(self.work)))
        return self.item(title, kind="task", **columns)


class TheSwitch(FixCase):
    """sd:16358: Sessions is a built-in plugin. Off, no address, Run action or read of it starts or asks herdr."""

    def test_off_each_fix_post_answers_404_launches_nothing_and_writes_no_note(self):
        self.running()
        item = self.task()
        self.off()
        for path, body in ((f"/api/sessions/items/{item}/fix", {"revision": self.revision(item)}),
                           ("/api/sessions/rows/fix", {"row": "dark:repos"}),
                           (f"/api/items/{item}/fix", {"revision": self.revision(item)}),
                           ("/api/now/fix", {"row": "dark:repos"})):
            with self.subTest(path=path):
                self.assertEqual(self.post(path, body)[0], 404)
        self.assertEqual((self.calls(), self.fix_notes(item)), ([], []))

    def test_on_the_addresses_fix_had_before_answer_404(self):
        self.running()
        item = self.task()
        self.assertEqual(self.post(f"/api/items/{item}/fix", {"revision": self.revision(item)})[0], 404)
        self.assertEqual(self.post("/api/now/fix", {"row": "dark:repos"})[0], 404)
        self.assertEqual(self.calls(), [])

    def test_the_page_learns_from_the_shell_that_sessions_is_off(self):
        """`null` draws no control; a string says why a drawn one cannot run (sd:11306)."""
        with patch.object(fix_session, "HERDR", Path(self.tmp.name) / "gone"):
            self.assertIn("herdr not installed", v2.herdr())
            self.off()
            self.assertIsNone(v2.herdr())

    def test_off_today_asks_herdr_for_no_agent(self):
        self.running()
        self.assertEqual(self.fix(self.task())[0], 200)
        asked = []
        with patch("sd_dashboard.active_sessions.herdr_agents", lambda: asked.append(1) or []):
            def source():
                document = now_screen.document(self.connection, now=server._now(), jobs=JobsBackend(self.tmp.name))
                return len(asked), document["active"]["sources"]["herdr"]

            self.assertEqual(source(), (1, ""))
            self.off()
            self.assertEqual(source(), (1, ""), "herdr is not asked again")


class TheLaunch(FixCase):
    def test_the_double_is_the_herdr_the_launch_finds(self):
        self.assertEqual(Path(shutil.which("herdr")).parent, DOUBLES)

    def test_a_task_starts_a_builder_session_in_its_checkout_and_records_a_note(self):
        self.running()
        item = self.task()
        status, _, state = self.fix(item)
        self.assertEqual(status, 200, state)
        self.assertEqual(self.calls()[1:], [
            ["workspace", "create", "--cwd", str(self.work), "--label", f"sd-{item}", "--no-focus"],
            ["agent", "start", "sd-w9-p1", "--kind", "claude", "--pane", "w9:p1"],
            ["agent", "prompt", "sd-w9-p1", fix_session.prompt("task", item)],
        ])
        self.assertIn(f"Build sd:{item}.", fix_session.prompt("task", item))
        self.assertIn(f"`sd task show {item}`", fix_session.prompt("task", item))
        self.assertEqual(state["fix"], {"session": "builder", "pane": "w9:p1", "checkout": str(self.work)})
        note = state["notes"][-1]
        self.assertEqual((note["kind"], note["session"]), ("comment", "dashboard"))
        self.assertEqual(note["body"], f"Fix: started a builder session (claude) in herdr workspace sd-{item}, pane w9:p1, at {self.work}.")
        self.assertEqual(state["revision"], self.revision(item))

    def test_a_down_session_starts_headless_then_the_launch_goes_on(self):
        """system sd:7847: herdr.sh launch starts a down session as herdr's headless server, so Fix needs no
        `herdr.sh start` first; only a server that did not start is a 503 (TheRefusals)."""
        item = self.task()
        status, _, state = self.fix(item)
        self.assertEqual(status, 200, state)
        self.assertEqual([call[:3] for call in self.calls()[:4]], [
            ["session", "list", "--json"], ["--session", "sd", "server"], ["session", "list", "--json"],
            ["workspace", "create", "--cwd"]])
        self.assertEqual(self.fix_notes(item), [fix_session.NOTE.format(session="builder", item=item, pane="w9:p1",
                                                                        where=self.work)])

    def test_a_report_without_a_repo_starts_a_debug_session_in_this_checkout(self):
        self.running()
        item = self.item("nightly: needs attention", kind="report")
        status, _, state = self.fix(item)
        self.assertEqual(status, 200, state)
        self.assertEqual(self.calls()[1][:4], ["workspace", "create", "--cwd", str(fix_session.CHECKOUT)])
        sent = self.calls()[3]
        self.assertEqual(sent[:3], ["agent", "prompt", "sd-w9-p1"])
        self.assertIn(f"Debug report sd:{item}:", sent[3])
        self.assertNotIn("sd-debug", sent[3])  # sd:13598: the skill is gone
        self.assertIn(f"`sd reports acknowledge {item}`) only after a clean run", sent[3])
        self.assertEqual(state["fix"]["session"], "debug")

    def test_a_report_with_a_repo_starts_in_that_repo(self):
        self.running()
        item = self.item("nightly: needs attention", kind="report", repo=self.repo(str(self.work)))
        self.assertEqual(self.fix(item)[0], 200)
        self.assertEqual(self.calls()[1][3], str(self.work))

    def test_the_prompt_carries_the_id_and_never_the_title(self):
        self.running()
        item = self.task(title="$(touch pwned) `id`; rm -rf ~")
        self.assertEqual(self.fix(item)[0], 200)
        self.assertEqual(self.calls()[3][3], fix_session.prompt("task", item))
        self.assertNotIn("pwned", "".join(sum(self.calls(), [])))


class TheFailedLaunch(FixCase):
    """pack sd:7756: Fix on a Dependabot row filed example-site sd:7661, then its launch answered 503 (herdr's session sd
    was not running). The cause went to a toast and the journal's holder item only, so the item said nothing. A launch
    that fails leaves one comment note on the item naming the cause; the item's revision moves, the answer keeps its
    status and its error."""

    def notes(self, item):
        return [(note["kind"], note["session"], note["body"]) for note in workflow.item_state(self.connection, item)["notes"]]

    def test_a_dependabot_item_filed_then_a_launch_with_no_session_notes_the_cause(self):
        self.down()
        status, _, filed = self.post("/api/items", {"title": "Dependabot: 3 open alerts in example/anvil",
                                                    "repo": self.repo(str(self.work)), "ref": "dependabot:example/anvil"})
        self.assertEqual(status, 201, filed)
        item = filed["item"]["id"]
        before = self.notes(item)
        status, _, answer = self.post(f"/api/sessions/items/{item}/fix", {"revision": filed["revision"]})
        self.assertEqual(status, 503)
        self.assertEqual(answer["error"], f"Fix failed: herdr.sh launch: {DOWN}. A note on sd:{item} keeps the cause.")
        self.assertEqual(self.notes(item), [*before, ("comment", "dashboard", f"Fix: launch failed: herdr.sh launch: {DOWN}")])

    def test_a_launch_with_no_answer_notes_that_the_outcome_is_not_known(self):
        self.running()
        hook = self.fixture / "on-agent-start"
        hook.write_text("#!/bin/sh\nexec sleep 5\n")
        hook.chmod(0o755)
        item = self.task()
        with patch.object(fix_session, "TIMEOUT", 1):
            status, _, answer = self.fix(item)
        self.assertEqual(status, 504)
        kind, who, body = self.notes(item)[-1]
        self.assertEqual((kind, who), ("comment", "dashboard"))
        self.assertEqual(f"{body} A note on sd:{item} keeps the cause.", f"Fix: {answer['error']}")
        self.assertIn("whether a session started is not known", body)

    def test_a_failure_note_that_cannot_be_written_is_said_in_the_answer(self):
        self.down()
        item = self.task()
        before = self.unjournalled()
        with patch.object(workflow, "add_item_note", side_effect=sqlite3.OperationalError("database is locked")):
            status, _, answer = self.fix(item)
        self.assertEqual(status, 503)
        self.assertEqual(answer["error"], f"Fix failed: herdr.sh launch: {DOWN}. The item has no note of it: database is locked")
        self.assertEqual(self.unjournalled(), before)

    def test_the_failure_note_is_no_started_session_to_working_now(self):
        # Today's Working now reads the pane back from NOTE; a failure note must not read as a started session.
        self.down()
        item = self.task()
        self.fix(item)
        body = self.notes(item)[-1][2]
        self.assertTrue(body.startswith("Fix: "), body)
        self.assertFalse(body.startswith(fix_session.NOTE.split("{", 1)[0]), body)


class TheRefusals(FixCase):
    def test_a_session_that_did_not_start_is_a_503_in_herdr_sh_words_and_notes_the_cause(self):
        self.down()
        item = self.task()
        status, _, answer = self.fix(item)
        self.assertEqual(status, 503)
        self.assertEqual(answer["error"], f"Fix failed: herdr.sh launch: {DOWN}. A note on sd:{item} keeps the cause.")
        self.assertEqual([call[:3] for call in self.calls()],
                         [["session", "list", "--json"], ["--session", "sd", "server"], ["session", "list", "--json"]])
        self.assertEqual(self.fix_notes(item), [f"Fix: launch failed: herdr.sh launch: {DOWN}"])
        self.assertEqual(self.journalled(), [(f"Fix session · sd:{item}", 1)])  # sd:5541

    def test_herdr_not_installed_is_a_503_naming_herdr_sh_start_and_notes_the_cause(self):
        bare = Path(self.tmp.name) / "bin"
        bare.mkdir()
        for tool in ("sh", "dirname"):
            (bare / tool).symlink_to(shutil.which(tool))
        os.environ["PATH"] = str(bare)
        item = self.task()
        status, _, answer = self.fix(item)
        self.assertEqual(status, 503)
        self.assertEqual(answer["error"], "Fix failed: herdr.sh launch: herdr is not installed; install it, then run herdr.sh start."
                                          f" A note on sd:{item} keeps the cause.")
        self.assertEqual(self.fix_notes(item), ["Fix: launch failed: herdr.sh launch: herdr is not installed; install it, then run herdr.sh start"])
        self.assertEqual(self.journalled(), [(f"Fix session · sd:{item}", 1)])  # sd:5541

    def test_a_refused_start_is_a_503_that_says_the_workspace_is_left(self):
        self.running()
        (self.fixture / "agent-start-fail").write_text("")
        item = self.task()
        status, _, answer = self.fix(item)
        self.assertEqual(status, 503)
        self.assertIn("w9:p1: claude did not start", answer["error"])
        self.assertIn("left at its shell prompt", answer["error"])
        [noted] = self.fix_notes(item)
        self.assertIn("w9:p1: claude did not start", noted)
        self.assertEqual(self.journalled(), [(f"Fix session · sd:{item}", 1)])  # sd:5541

    def test_no_answer_in_time_is_a_504_that_says_the_outcome_is_not_known(self):
        self.running()
        hook = self.fixture / "on-agent-start"
        hook.write_text("#!/bin/sh\nexec sleep 5\n")
        hook.chmod(0o755)
        item = self.task()
        with patch.object(fix_session, "TIMEOUT", 1):
            status, _, answer = self.fix(item)
        self.assertEqual(status, 504)
        self.assertIn("whether a session started is not known", answer["error"])
        self.assertIn(f"workspace sd-{item}", answer["error"])
        self.assertEqual(len(self.fix_notes(item)), 1)
        self.assertEqual(self.journalled(), [(f"Fix session · sd:{item}", -1)])  # sd:5541

    def test_a_note_that_cannot_be_written_after_the_launch_names_the_pane(self):
        self.running()
        item = self.task()
        with patch.object(workflow, "add_item_note", side_effect=sqlite3.OperationalError("database is locked")):
            status, _, answer = self.fix(item)
        self.assertEqual(status, 503)
        self.assertIn("claude started in herdr pane w9:p1, but the note was not recorded: database is locked", answer["error"])
        self.assertIn(f"Record it with: sd task note {item} '", answer["error"])
        self.assertNotIn("--body", answer["error"])

    def test_a_second_click_from_the_same_page_is_stale_and_launches_nothing(self):
        self.running()
        item = self.task()
        revision = self.revision(item)
        self.assertEqual(self.post(f"/api/sessions/items/{item}/fix", {"revision": revision})[0], 200)
        launched = len(self.calls())
        status, _, answer = self.post(f"/api/sessions/items/{item}/fix", {"revision": revision})
        self.assertEqual(status, 409)
        self.assertTrue(answer["reload"])
        self.assertEqual(len(self.calls()), launched)

    def test_a_done_item_a_task_with_no_repo_and_a_missing_checkout_launch_nothing(self):
        self.running()
        done = self.task(status="done")
        bare = self.item("No repo", kind="task")
        gone = self.item("Moved", kind="task", repo=self.repo(str(self.work / "gone")))
        for item, says in ((done, "is done"), (bare, "names no repository"), (gone, "is not a directory on this machine")):
            with self.subTest(item=item):
                status, _, answer = self.fix(item)
                self.assertEqual(status, 400)
                self.assertIn(says, answer["error"])
        self.assertEqual(self.calls(), [])

    def test_a_task_that_waits_on_an_open_item_launches_nothing(self):
        """pack sd:9570 class pass: Fix starts a builder; like the Build it refuses while a dependency is open."""
        self.running()
        first, item = self.task("First"), self.task()
        workflow.edit_item(self.connection, item, {"blocked_by": [first]}, who="test")
        status, _, answer = self.fix(item)
        self.assertEqual(status, 400)
        self.assertIn(f"waits on sd:{first}", answer["error"])
        self.assertEqual(self.calls(), [])

    def test_a_task_parked_by_hand_launches_nothing(self):
        """Review round 3 of sd:11231: Fix starts a builder; like the Build it refuses a park by hand."""
        self.running()
        item = self.task()
        workflow.edit_item(self.connection, item, {"parked": True}, who="test",
                           park_reason="hold")
        status, _, answer = self.fix(item)
        self.assertEqual(status, 400)
        self.assertIn(f"item {item} is parked: Parked by test: hold", answer["error"])
        self.assertEqual(self.calls(), [])

    def test_the_stop_launches_no_builder(self):
        """sd:16451: while every build is stopped, Fix on a task starts none either."""
        self.running()
        item = self.task()
        build.set_paused(self.connection, build.EVERY, True, by="operator", reason="fixture stop")
        status, _, answer = self.fix(item)
        self.assertEqual(status, 400)
        self.assertIn("every build is stopped since", answer["error"])
        self.assertEqual(self.calls(), [])

    def test_a_bad_body_a_missing_item_and_a_bad_origin_launch_nothing(self):
        self.running()
        item = self.task()
        good = {"revision": self.revision(item)}
        for payload in ({}, {"revision": "x"}, {**good, "who": "me"}, {**good, "prompt": "anything"}):
            with self.subTest(payload=payload):
                self.assertEqual(self.post(f"/api/sessions/items/{item}/fix", payload)[0], 400)
        self.assertEqual(self.post("/api/sessions/items/999999/fix", good)[0], 404)
        self.assertEqual(self.post("/api/sessions/items/0/fix", good)[0], 404)
        self.assertEqual(self.post(f"/api/sessions/items/{item}/fix", good, **{"X-SD-CSRF": "0" * 64})[0], 403)
        self.assertEqual(self.post(f"/api/sessions/items/{item}/fix", good, Origin="http://example.test")[0], 403)
        self.assertEqual(self.calls(), [])


class TheNowRow(FixCase):
    """sd:5652: Fix on a Today Now row no command addresses starts claude in herdr on that row, through the same launch.

    The row is the page's id; the server reads the fleet again (the `fleet_backend` seam) and launches only for a row
    that read still raises, in the checkout that read names. Nothing is noted: a Now row has no item.
    """

    def setUp(self):
        self.repos, self.trees, self.dark = [], [], set()
        self.fleet_backend = self.read_fleet
        # A dark row is confirmed by Today's own read, which lists the jobs: a double, never launchd.
        jobs = tempfile.TemporaryDirectory()
        self.addCleanup(jobs.cleanup)
        self.backend = JobsBackend(jobs.name)
        super().setUp()

    def read_fleet(self, area):
        if area in self.dark:
            raise ValueError("fleet collector exited 1 without a reason")
        return fleet_document(area, repos=self.repos, trees=self.trees)

    def checkout(self, name="pushy", **counts):
        self.repos.append({**repo(name, **{k: v for k, v in counts.items() if k in ("ahead", "dirty")}),
                           "path": str(self.work), **{k: v for k, v in counts.items() if k not in ("ahead", "dirty")}})

    def fix_row(self, row):
        return self.post("/api/sessions/rows/fix", {"row": row})

    def test_a_repo_row_starts_a_session_in_its_checkout_on_the_kinds_prompt(self):
        self.running()
        self.checkout(dirty=2)
        before = self.unjournalled()
        status, _, answer = self.fix_row("dirty:pushy:2")
        self.assertEqual(status, 200, answer)
        self.assertEqual(self.calls()[1:], [
            ["workspace", "create", "--cwd", str(self.work), "--label", "fix-dirty-pushy", "--no-focus"],
            ["agent", "start", "sd-w9-p1", "--kind", "claude", "--pane", "w9:p1"],
            ["agent", "prompt", "sd-w9-p1", fix_session.row_prompt("dirty")],
        ])
        self.assertEqual(answer, {"fix": {"pane": "w9:p1", "checkout": str(self.work), "workspace": "fix-dirty-pushy"}})
        self.assertEqual(self.unjournalled(), before, "a Now row has no item, so nothing is noted")
        self.assertEqual(self.journalled(), [("Fix session · dirty:pushy:2", 0)])

    def test_each_repo_kind_has_its_own_fixed_prompt(self):
        self.running()
        self.checkout(ahead=1, pinned_behind=3, default="main")
        for row, kind, says in (("ahead:pushy:1", "ahead", "commits its remote does not have"),
                                ("pinned:pushy:3", "pinned", f"{fix_session.CHECKOUT}/local-repo-sync/repo-sync.sh refresh")):
            with self.subTest(row=row):
                status, _, answer = self.fix_row(row)
                self.assertEqual(status, 200, answer)
                self.assertEqual(self.calls()[-1][3], fix_session.row_prompt(kind))
                self.assertIn(says, fix_session.row_prompt(kind))
                self.assertEqual(answer["fix"]["workspace"], f"fix-{kind}-pushy")

    def test_the_prompt_never_carries_the_checkout_name(self):
        self.running()
        self.checkout(name="$(touch pwned)", dirty=1)
        self.assertEqual(self.fix_row("dirty:$(touch pwned):1")[0], 200)
        self.assertNotIn("pwned", self.calls()[-1][3])

    def test_abandoned_worktrees_and_a_dark_collector_start_in_this_checkout(self):
        self.running()
        self.trees.append(tree("gone", live=False))
        self.dark.add("repos")
        for row, kind in (("worktrees:1", "worktree"), ("dark:repos", "dark")):
            with self.subTest(row=row):
                status, _, answer = self.fix_row(row)
                self.assertEqual(status, 200, answer)
                self.assertEqual(self.calls()[-3][3], str(fix_session.CHECKOUT))
                self.assertEqual(self.calls()[-1][3], fix_session.row_prompt(kind, source="repos"))
        self.assertIn("its repos collector could not be read", fix_session.row_prompt("dark", source="repos"))

    def test_a_row_the_read_no_longer_raises_is_stale_and_launches_nothing(self):
        self.running()
        self.checkout(dirty=3)
        for row in ("dirty:pushy:2", "ahead:pushy:3", "worktrees:1", "dark:repos", "dark:sessions"):
            with self.subTest(row=row):
                status, _, answer = self.fix_row(row)
                self.assertEqual(status, 409, answer)
                self.assertTrue(answer["reload"])
        self.assertEqual(self.calls(), [])

    def test_a_fleet_read_that_failed_is_not_known_and_launches_nothing(self):
        """A read that failed is no answer: the row is neither confirmed nor gone."""
        self.running()
        self.checkout(dirty=2)
        self.dark.add("repos")
        status, _, answer = self.fix_row("dirty:pushy:2")
        self.assertEqual(status, 503)
        self.assertIn("the repos were not read, so whether dirty:pushy:2 is still a Now row is not known", answer["error"])
        self.assertEqual(self.calls(), [])

    def test_two_checkouts_with_the_row_launch_nothing(self):
        self.running()
        self.checkout(dirty=2)
        self.checkout(dirty=2)
        status, _, answer = self.fix_row("dirty:pushy:2")
        self.assertEqual(status, 400)
        self.assertIn("2 checkouts are named pushy", answer["error"])
        self.assertEqual(self.calls(), [])

    def test_a_bad_body_and_a_row_another_route_fixes_launch_nothing(self):
        self.running()
        self.checkout(dirty=2)
        for payload in ({}, {"row": 7}, {"row": "dirty:pushy:2", "prompt": "anything"}, {"row": "job:nightly:7"},
                        {"row": "pr:example/project#4:4"}, {"row": "dark:prs"}, {"row": "item:7"}):
            with self.subTest(payload=payload):
                self.assertEqual(self.post("/api/sessions/rows/fix", payload)[0], 400)
        self.assertEqual(self.post("/api/sessions/rows/fix", {"row": "dirty:pushy:2"}, Origin="http://example.test")[0], 403)
        self.assertEqual(self.calls(), [])

    def test_every_dark_row_today_raises_starts_a_session_while_the_read_still_raises_it(self):
        """sd:5954: Today raised dark lane, gate, reports, mail and live rows and a partial repos row, and Fix on each was a
        400 or a 409. Each is confirmed by Today's own read now and starts claude in this checkout on the dark prompt."""
        from sd_dashboard import active_sessions, now_screen, today_reports
        from sd_db import lane_rows

        def lane_down(connection, now):
            raise OSError("sd-ship gave no answer")

        def gate_down(connection, now):
            return {"lanes": [], "gates": {"error": "sd gate status gave no answer"}, "problems": []}

        def reports(connection, **_):
            return {"problems": [], "problems_more": 0, "problems_capped": False, "problems_error": "database is locked",
                    "briefs": [], "briefs_more": 0, "briefs_error": "", "briefs_skipped": 0}

        def mail(connection, now):
            return {"mail": [], "mail_more": 0, "mail_unread": [{"repo": "hoa", "reason": "no alias"}], "mail_error": ""}

        def live(connection, **_):
            return {"rows": [], "sources": {"herdr": "herdr did not answer"}, "error": ""}

        self.running()
        cases = (("dark:lane", mock_lanes(lane_down)), ("dark:gate", mock_lanes(gate_down)),
                 ("dark:reports", patch.object(today_reports, "document", reports)),
                 ("dark:mail", patch.object(now_screen, "_mail", mail)),
                 ("dark:live", patch.object(active_sessions, "document", live)),
                 # pack sd:7706: the flaky heads' lane read raises its own partial row, and ROW_ID refused it.
                 ("dark:flaky", patch.object(lane_rows, "lane_rows", side_effect=sqlite3.OperationalError("locked"))))
        for row, raised in cases:
            with self.subTest(row=row):
                with raised:
                    status, _, answer = self.fix_row(row)
                self.assertEqual(status, 200, answer)
                source = row.split(":")[1]
                self.assertEqual(answer["fix"]["workspace"], f"fix-dark-{source}")
                self.assertEqual(self.calls()[-3][3], str(fix_session.CHECKOUT))
                self.assertEqual(self.calls()[-1][3], fix_session.row_prompt("dark", source=source))
                # Without the failure the read raises no such row: the click is stale.
                self.assertEqual(self.fix_row(row)[0], 409)
        self.repos.append({**repo("gone", error="git did not answer"), "path": str(self.work)})
        status, _, answer = self.fix_row("dark:repos")
        self.assertEqual(status, 200, answer)
        self.assertNotIn("gone", self.calls()[-1][3], "no fleet value enters the prompt")
        self.assertIn("in whole or in part", fix_session.row_prompt("dark", source="repos"))
        self.assertTrue(all(fix_session.ROW_ID.fullmatch(f"dark:{source}") for source in now_screen.LAMP if source != "prs"),
                        "a source Today lamps can go dark, so Fix takes its dark row")

    def test_a_today_read_that_raised_is_not_known_and_launches_nothing(self):
        from sd_dashboard import now_screen

        self.running()
        self.dark.add("repos")
        with patch.object(now_screen, "document", side_effect=sqlite3.OperationalError("database is locked")):
            status, _, answer = self.fix_row("dark:repos")
        self.assertEqual(status, 503)
        self.assertIn("Today was not read, so whether dark:repos is still a Now row is not known", answer["error"])
        self.assertEqual(self.calls(), [])

    def test_a_session_that_did_not_start_is_a_503_in_herdr_sh_words(self):
        self.down()
        self.checkout(dirty=2)
        status, _, answer = self.fix_row("dirty:pushy:2")
        self.assertEqual(status, 503)
        self.assertEqual(answer["error"], f"Fix failed: herdr.sh launch: {DOWN}")


def mock_lanes(read):
    """Today's lane read, as support.ScreenCase stands it in, failing as `read` does."""
    from sd_dashboard import now_screen

    return patch.object(now_screen, "_lanes", read)


class TheApplyReview(FixCase):
    """pack sd:6699: Apply review on a piece starts claude on the fixed apply prompt, in the piece's repository."""

    def piece(self, report="current"):
        """A piece whose adversarial.md is `current` (stamped with its draft's digest), `unstamped`, or None: absent."""
        from sd_db import upsert_repo, writing

        folder = self.work / "content" / "2026" / "fixture"
        folder.mkdir(parents=True)
        (folder / "index.md").write_text("---\ntitle: Fixture piece\nstatus: review\n---\n\n## Draft\n\nAn argument.\n")
        upsert_repo(self.connection, str(self.work))
        state = writing.import_piece(self.connection, str(self.work), "2026/fixture", who="operator")
        upsert_repo(self.connection, str(self.work))
        stamp = f"<!-- reconciled-with-draft: {state['writing']['gates']['digest']} on 2026-09-20 gen=0 -->\n\n"
        if report == "layout":
            # sd:10719: the stamp names this draft, but index.md bytes other than the ones on disk.
            stamp = stamp.replace(" -->", f" index={'0' * 64} -->")
        if report == "lost":
            # sd:10719: a run's report, by its run record, whose stamp names no index.md bytes.
            stamp += writing.reviewed_record("An argument.") + "\n\n"
        if report:
            (folder / "adversarial.md").write_text((stamp if report in ("current", "layout", "lost") else "")
                                                   + "Adversarial fixture report\n")
        return state["item"]["id"]

    def test_apply_review_starts_the_apply_prompt_in_the_pieces_repository(self):
        self.running()
        item = self.piece()
        status, _, state = self.fix(item, apply="adversarial")
        self.assertEqual(status, 200, state)
        self.assertEqual(self.calls()[1][:4], ["workspace", "create", "--cwd", str(self.work)])
        sent = self.calls()[3][3]
        self.assertEqual(sent, fix_session.prompt("idea", item, apply=True))
        for said in (f"adversarial review of piece sd:{item}", "sd writing reconcile", "--artifact adversarial",
                     "Commit nothing", "publish nothing"):
            self.assertIn(said, sent)
        self.assertEqual(state["fix"]["session"], "apply-review")

    def test_apply_review_needs_a_piece_with_its_report(self):
        self.running()
        for item in (self.task(), self.piece(report=False)):
            status, _, said = self.fix(item, apply="adversarial")
            self.assertEqual(status, 400, said)
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.fix(self.task(), apply="other")[0], 400)

    def test_apply_review_refuses_a_report_on_other_index_bytes(self):
        """sd:10719: a report whose draft stamp is current but whose index.md bytes changed since is stale."""
        self.running()
        item = self.piece(report="layout")
        status, _, said = self.fix(item, apply="adversarial")
        self.assertEqual(status, 400, said)
        self.assertIn("adversarial.md is stale", said["error"])
        self.assertEqual(self.calls(), [])

    def test_apply_review_refuses_a_run_report_that_lost_its_index_bytes(self):
        """sd:10719: a report the pack's run wrote always names index.md bytes; one without them is stale."""
        self.running()
        item = self.piece(report="lost")
        status, _, said = self.fix(item, apply="adversarial")
        self.assertEqual(status, 400, said)
        self.assertIn("adversarial.md is stale", said["error"])
        self.assertEqual(self.calls(), [])

    def test_apply_review_refuses_a_report_that_answers_no_current_draft(self):
        """pack sd:6977: an adversarial.md that exists but carries no stamp of this draft is not a current review."""
        self.running()
        item = self.piece(report="unstamped")
        status, _, said = self.fix(item, apply="adversarial")
        self.assertEqual(status, 400, said)
        self.assertIn("adversarial.md is unstamped", said["error"])
        self.assertIn("run Refresh review first", said["error"])
        self.assertEqual(self.calls(), [])


class TheGrill(FixCase):
    """pack sd:6700: Grill on a piece starts claude on the fixed grill prompt; Apply answers on the answers prompt."""

    def piece(self):
        from sd_db import upsert_repo, writing

        folder = self.work / "content" / "2026" / "fixture"
        folder.mkdir(parents=True)
        (folder / "index.md").write_text("---\ntitle: Fixture piece\nstatus: review\n---\n\n## Draft\n\nAn argument.\n")
        upsert_repo(self.connection, str(self.work))
        item = writing.import_piece(self.connection, str(self.work), "2026/fixture", who="operator")["item"]["id"]
        upsert_repo(self.connection, str(self.work))
        return item

    def ask(self, item, body="Who is this for?\nOption: Engineers\nOption: Managers\nRecommendation: Engineers"):
        return workflow.add_item_note(self.connection, item, kind="question", who="claude", body=body)["note"]

    def test_grill_starts_the_grill_prompt_in_the_pieces_repository(self):
        self.running()
        item = self.piece()
        status, _, state = self.fix(item, grill="ask")
        self.assertEqual(status, 200, state)
        self.assertEqual(self.calls()[1][3], str(self.work))
        self.assertEqual(self.calls()[3][3], fix_session.prompt("idea", item, grill="ask"))
        self.assertIn(f"`sd task note {item} ", self.calls()[3][3])
        self.assertIn("--kind question", self.calls()[3][3])
        self.assertEqual(state["fix"]["session"], "grill")

    def test_apply_answers_waits_for_every_question_and_one_ruling(self):
        self.running()
        item = self.piece()
        for says in ("answer one grill question first", "1 grill question is open"):
            with self.subTest(says=says):
                if says.startswith("1"):
                    self.ask(item)
                status, _, answer = self.fix(item, grill="apply")
                self.assertEqual(status, 400, answer)
                self.assertIn(says, answer["error"])
        self.assertEqual(self.calls(), [])

    def test_apply_answers_starts_the_answers_prompt_once_answered(self):
        from sd_dashboard import decisions

        self.running()
        item = self.piece()
        note = self.ask(item)
        decisions.answer(self.connection, item, note["id"], "Engineers", expected_revision=self.revision(item), who="dashboard")
        status, _, state = self.fix(item, grill="apply")
        self.assertEqual(status, 200, state)
        self.assertEqual(self.calls()[3][3], fix_session.prompt("idea", item, grill="apply"))
        self.assertIn("Ruling on note #", self.calls()[3][3])
        self.assertIn("Commit nothing", self.calls()[3][3])
        self.assertEqual(state["fix"]["session"], "apply-answers")

    def test_grill_on_a_task_and_a_bad_grill_value_launch_nothing(self):
        self.running()
        task = self.task()
        status, _, answer = self.fix(task, grill="ask")
        self.assertEqual(status, 400)
        self.assertIn("is not a writing piece", answer["error"])
        self.assertEqual(self.fix(task, grill="other")[0], 400)
        self.assertEqual(self.calls(), [])


class TheGateRefresh(FixCase):
    """sd:11632: Research and Fact-check on a piece start claude on the gate's skill line in the piece's repository, one
    run per piece and gate at a time: a second press while one's session runs is refused."""

    piece = TheGrill.piece

    def setUp(self):
        super().setUp()
        import research_engine
        self.enterContext(research_engine.loaded())  # the research plugin's engine, so Research may start (sd:13594)

    def test_research_without_the_research_plugin_starts_no_session(self):
        """Lane review of sd:13594: the sd-research skill ships with the research plugin, so without it a Research
        refresh started a session told to run a skill it does not have; it is refused before any launch."""
        self.running()
        item = self.piece()
        config = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {"XDG_CONFIG_HOME": config}))
        self.enterContext(patch.dict(sys.modules))
        sys.modules.pop("sd_research_publish", None)
        launched = len(self.calls())
        status, _, said = self.fix(item, refresh="research")
        self.assertEqual(status, 400, said)
        self.assertIn("research plugin", said["error"])
        self.assertEqual(len(self.calls()), launched)

    def test_each_gate_starts_its_skill_line_in_the_pieces_repository(self):
        self.running()
        item = self.piece()
        # Review of build/sd-2906: each session must leave what the lamp reads, not only run the skill. Research
        # stamps research.md; Fact-check saves its ledger as fact-check.md and records the gate's verdict.
        wants = {"research": ("refresh-research", ["sd-research", "`piece=2026/fixture`",
                                                   "sd writing reconcile --piece 2026/fixture --artifact research",
                                                   "leave its stage as it is",
                                                   # Lane review of sd:11506: a refused stamp keeps the last report.
                                                   "leave content/2026/fixture/research.md and"]),
                 "factcheck": ("refresh-factcheck", ["sd-fact-check", "`input=content/2026/fixture/index.md`",
                                                     "content/2026/fixture/fact-check.md",
                                                     "sd writing gate --piece 2026/fixture --artifact fact-check",
                                                     "--reviewed-digest",
                                                     # Lane review of sd:11506: a refused gate keeps the last ledger.
                                                     "leave content/2026/fixture/fact-check.md and"])}
        for gate, (session, said) in wants.items():
            with self.subTest(gate=gate):
                (self.work / "content" / "2026" / "fixture" / "research.md").write_text("Research fixture report\n")
                (self.work / "content" / "2026" / "fixture" / "fact-check.md").write_text("Fact-check fixture\n")
                status, _, state = self.fix(item, refresh=gate)
                self.assertEqual(status, 200, state)
                sent = self.calls()[-1][3]
                digest = __import__("sd_db").writing.piece_state(self.connection, item)["writing"]["gates"]["digest"]
                self.assertEqual(sent, fix_session.prompt("idea", item, refresh=gate, piece="2026/fixture", digest=digest,
                                                          backup=state["fix"].get("backup", ""),
                                                          stamp=self.stamp(digest, item), index=self.index_sha(),
                                                          held=self.held(gate), headline="Fixture piece"))
                for line in said + ["Commit nothing", "publish nothing"]:
                    self.assertIn(line, sent)
                self.assertEqual(state["fix"]["session"], session)

    def commands(self, gate, item, values, digest):
        """Each `sd writing ...` line the gate's brief names, placeholders filled, parsed by the real verb's parser."""
        import argparse
        import re
        import shlex

        from sd_dashboard import pack_bin
        if str(pack_bin()) not in sys.path:
            sys.path.insert(0, str(pack_bin()))
            sys.path.insert(1, str(pack_bin().parent / "lib" / "sd_pack"))
        sd_writing = __import__("importlib").import_module("sd_writing")  # bin/ is not on mypy's path

        parser = argparse.ArgumentParser(exit_on_error=False)
        sd_writing.register(parser.add_subparsers(dest="group"))
        found = []
        for line in re.findall(r"(?:`|&& )(sd writing (?:reconcile|gate) [^`]+)`", fix_session.prompt(
                "idea", item, refresh=gate, piece="2026/fixture", digest=digest, index=self.index_sha(),
                held=self.held(gate))):
            for name, value in values.items():
                line = line.replace(name, value)
            self.assertNotRegex(line, r"<[a-z ]+>", "a placeholder the test does not fill")
            found.append(parser.parse_args(shlex.split(line)[1:]))
        return found

    def test_every_command_a_brief_names_is_one_the_real_verb_accepts(self):
        """Review of build/sd-2906, class pass: a brief that names a flag the verb reads otherwise (a file given to
        `--findings-json`, which takes JSON) leaves the gate unrecorded. Each line runs here as `sd writing` runs it."""
        from sd_db import writing

        self.running()
        item = self.piece()
        folder = self.work / "content" / "2026" / "fixture"
        (folder / "research.md").write_text("Research fixture report\n")
        note = self.work / "note.md"
        note.write_text("Added one claim, sourced at https://example.test/source.\n")
        digest = writing.piece_state(self.connection, item)["writing"]["gates"]["digest"]
        [reconcile] = self.commands("research", item, {"<file>": str(note)}, digest)
        self.assertEqual((reconcile.verb, reconcile.artifact, reconcile.reviewed_digest), ("reconcile", "research", f"{digest}:{self.index_sha()}:{self.held('research')}"))
        (folder / ".research.md.refresh").write_text(f"{self.stamp(digest, item)}\n\nResearch fixture report\n")
        writing.reconcile_companion(self.connection, item, reconcile.artifact, note=Path(reconcile.note_file).read_text(),
                                    reviewed_digest=reconcile.reviewed_digest)
        self.assertNotIn("research.md is missing, unstamped or stale against this draft",
                         writing.piece_state(self.connection, item)["writing"]["gates"]["problems"])
        (folder / ".fact-check.md.refresh").write_text(f"{self.stamp(digest, item)}\n\n| C1 | An argument. | supported |\n")
        findings = self.work / "findings.json"
        findings.write_text(json.dumps([{"id": "C1", "disposition": "open"}]))
        [gate] = self.commands("factcheck", item, {
            '"$(cat <file>)"': __import__("shlex").quote(findings.read_text()), "pass|fail": "fail",
            "'<one line>'": "'one claim open'"}, digest)
        self.assertEqual((gate.verb, gate.reviewed_digest), ("gate", f"{digest}:{self.index_sha()}:{self.held('factcheck')}"))
        # As `sd_writing.run` calls it: the flag's value is JSON, and the digest is the one the brief names.
        writing.record_gate(self.connection, item, gate.artifact, verdict=gate.verdict, findings=json.loads(gate.findings_json),
                            reason=gate.reason, who="operator", reviewed_digest=gate.reviewed_digest)
        problems = writing.piece_state(self.connection, item)["writing"]["gates"]["problems"]
        self.assertIn("fact-check finding C1 is unresolved", problems)
        self.assertNotIn("fact-check has no explicit current gate record; record its verdict and findings", problems)
        sent = fix_session.prompt("idea", item, refresh="factcheck", piece="2026/fixture", digest=digest)
        self.assertIn('"id": "C1", "disposition": "open"', sent)

    def test_a_brief_certifies_only_the_draft_read_at_launch(self):
        """Review of build/sd-2906: a brief that reads the digest when it records certifies a draft edited during the
        run, one the session never read. Each brief names the launch digest; a changed draft records nothing."""
        from sd_db import writing

        self.running()
        item = self.piece()
        folder = self.work / "content" / "2026" / "fixture"
        (folder / "research.md").write_text("Research fixture report\n")
        digest = writing.piece_state(self.connection, item)["writing"]["gates"]["digest"]
        for gate in ("research", "factcheck"):
            with self.subTest(gate=gate):
                self.assertEqual(self.fix(item, refresh=gate)[0], 200)
                sent = self.calls()[-1][3]
                self.assertIn(digest, sent)
                # Bound in the recording command itself, not in a check run before it.
                self.assertIn(f"--reviewed-digest {digest}:{self.index_sha()}", sent)
        # The draft moves during the run: the gate line the brief names is refused, so nothing is certified.
        (folder / "index.md").write_text("---\ntitle: Fixture piece\nstatus: review\n---\n\n## Draft\n\nAnother.\n")
        (folder / "fact-check.md").write_text("| C1 | An argument. | supported |\n")
        with self.assertRaisesRegex(Exception, "must match the current draft"):
            writing.record_gate(self.connection, item, "fact-check", verdict="pass", findings=[], reason="ok",
                                who="operator", reviewed_digest=digest)
        with self.assertRaisesRegex(Exception, "nothing was stamped"):
            writing.reconcile_companion(self.connection, item, "research", note="Sourced.", reviewed_digest=digest)
        self.assertEqual((folder / "research.md").read_text(), "Research fixture report\n")

    def test_research_runs_before_a_draft_and_stamps_nothing_then(self):
        """Review of build/sd-2906: research needs no draft, but `sd writing reconcile` does. With no draft the
        research brief skips the stamp; Fact-check, which checks a draft, is refused."""
        self.running()
        item = self.piece()
        folder = self.work / "content" / "2026" / "fixture"
        (folder / "index.md").write_text("---\ntitle: Fixture piece\nstatus: review\n---\n\nNotes only.\n")
        (folder / "research.md").write_text("Research fixture report\n")
        status, _, said = self.fix(item, refresh="research")
        self.assertEqual(status, 200, said)
        sent = self.calls()[-1][3]
        self.assertIn("sd-research", sent)
        # Nothing is stamped: the one command installs the report as it is (build/sd-2906 review, round 3).
        self.assertIn(f"--note 'no draft yet' --reviewed-digest :{self.index_sha()}:{self.held('research')}`", sent)
        self.assertIn("nothing is stamped", sent)
        self.assertIn("no draft yet", sent)
        launched = len(self.calls())
        status, _, said = self.fix(item, refresh="factcheck")
        self.assertEqual(status, 400, said)
        self.assertIn("has no draft to check", said["error"])
        self.assertEqual(len(self.calls()), launched)

    def test_a_piece_mid_publication_refreshes_nothing(self):
        # Lead review of sd:11506: a refresh rewrites the reports a publication claim stands on.
        self.running()
        item = self.piece()
        (self.work / "content" / "2026" / "fixture" / "research.md").write_text("Research fixture report\n")
        self.connection.execute("INSERT INTO publication_claim VALUES (?,?,?,?,?,?,?)",
                                ("claim-1", item, item, "{}", '{"phase": "publishing"}',
                                 "2026-12-04T00:00:00Z", "2026-12-04T00:00:00Z"))
        self.connection.commit()
        launched = len(self.calls())
        for gate in ("research", "factcheck"):
            with self.subTest(gate=gate):
                status, _, said = self.fix(item, refresh=gate)
                self.assertEqual(status, 400, said)
                self.assertIn("publication claim claim-1 owns this piece", said["error"])
        self.assertEqual(len(self.calls()), launched)

    def test_fact_check_waits_for_research_which_its_gate_record_needs(self):
        """`sd writing gate` refuses without research.md, so a fact-check session started before it could record nothing."""
        self.running()
        item = self.piece()
        status, _, said = self.fix(item, refresh="factcheck")
        self.assertEqual(status, 400, said)
        self.assertIn("research.md is missing; run Refresh research first", said["error"])
        self.assertEqual(self.calls(), [])

    def test_a_second_press_while_one_runs_is_refused_until_its_session_ends(self):
        self.running()
        item = self.piece()
        self.herdr_lists(("w9:p1", "working"))
        report = self.work / "content" / "2026" / "fixture" / "research.md"
        report.write_text("An older research report\n")  # Fact-check needs one; older than the start, it ends no run
        os.utime(report, (1, 1))
        self.assertEqual(self.fix(item, refresh="research")[0], 200)
        launches = lambda: sum(call[:2] == ["workspace", "create"] for call in self.calls())  # noqa: E731
        launched = launches()
        status, _, said = self.fix(item, refresh="research")
        self.assertEqual(status, 400, said)
        self.assertIn("research refresh is running", said["error"])
        self.assertEqual(launches(), launched)
        # The other gate is its own run.
        self.assertEqual(self.fix(item, refresh="factcheck")[0], 200)
        # A report written after the start ends no run, even when herdr cannot say the session lives (sd:12512: an
        # operator's save is no landed report); only the bound ends it then.
        report.write_text("Research fixture report\n")
        future = __import__("time").time() + 60
        os.utime(report, (future, future))
        self.assertEqual(self.fix(item, refresh="research")[0], 400)
        (self.fixture / "agent-list.json").write_text("not json\n")
        self.assertEqual(self.fix(item, refresh="research")[0], 400)
        with patch.object(fix_session, "RUNNING", 0):
            self.assertEqual(self.fix(item, refresh="research")[0], 200)
        # The bound ends a run only when herdr cannot say (lead review at b11215d7e); a live pane holds past it.
        self.herdr_lists(("w9:p1", "working"))
        with patch.object(fix_session, "RUNNING", 0):
            self.assertEqual(self.fix(item, refresh="factcheck")[0], 400)
            (self.fixture / "agent-list.json").write_text("not json\n")
            self.assertEqual(self.fix(item, refresh="factcheck")[0], 200)

    def herdr_lists(self, *agents):
        """herdr's `agent list` in the double: each `(pane, status)` a claude agent; none when its session exited."""
        (self.fixture / "agent-list.json").write_text(json.dumps({"result": {"type": "agent_list", "agents": [
            {"pane_id": pane, "agent": "claude", "agent_status": status, "cwd": str(self.work)}
            for pane, status in agents]}}))

    def test_a_refused_refresh_frees_its_gate_once_its_session_ends(self):
        """Lane review of build/sd-3113: the verb refuses a draft edited during the run and leaves the report as it
        was, so no report lands; the session ending, as herdr lists it, ends the run, whatever it recorded."""
        self.running()
        item = self.piece()
        self.herdr_lists(("w9:p1", "working"))
        self.assertEqual(self.fix(item, refresh="research")[0], 200)
        status, _, said = self.fix(item, refresh="research")
        self.assertEqual(status, 400, said)
        self.assertIn("research refresh is running", said["error"])
        # The session's reconcile was refused; it finished its turn and waits at claude's prompt.
        self.herdr_lists(("w9:p1", "done"))
        with patch.object(fix_session, "SETTLE", 0, create=True):
            self.assertEqual(self.fix(item, refresh="research")[0], 200, "a finished session holds no gate")
        # The retry runs; then its session exits: herdr lists no agent in its pane.
        self.herdr_lists(("w9:p1", "working"))
        self.assertEqual(self.fix(item, refresh="research")[0], 400)
        self.herdr_lists()
        self.assertEqual(self.fix(item, refresh="research")[0], 200, "an exited session holds no gate")

    def test_a_report_saved_while_the_session_lives_holds_its_gate(self):
        """Lead review of build/sd-3113 at a6b9fccc6: the operator saves the report while the first session still
        researches, before it writes a candidate. That mtime ended the run, so a second session wrote the same
        candidate path. While herdr lists the pane alive, the gate is running whatever the report's mtime."""
        self.running()
        item = self.piece()
        folder = self.work / "content" / "2026" / "fixture"
        (folder / "research.md").write_text("Research fixture report\n")
        os.utime(folder / "research.md", (1, 1))
        self.herdr_lists(("w9:p1", "working"))
        future = __import__("time").time() + 60
        for gate, name in (("research", "research.md"), ("factcheck", "fact-check.md")):
            with self.subTest(gate=gate):
                self.assertEqual(self.fix(item, refresh=gate)[0], 200)
                (folder / name).write_text(f"Operator correction to {name}\n")
                os.utime(folder / name, (future, future))
                launches = lambda: sum(call[:2] == ["workspace", "create"] for call in self.calls())  # noqa: E731
                launched = launches()
                status, _, said = self.fix(item, refresh=gate)
                self.assertEqual(status, 400, said)
                self.assertIn(f"{gate} refresh is running", said["error"])
                self.assertEqual(launches(), launched)

    def test_a_session_working_past_the_bound_holds_its_gate(self):
        """Lead review of build/sd-3113 at b11215d7e: at `RUNNING` the run ended without asking herdr, so a session
        still working after an hour let a second launch write the same candidate path."""
        self.running()
        item = self.piece()
        (self.work / "content" / "2026" / "fixture" / "research.md").write_text("Research fixture report\n")
        self.herdr_lists(("w9:p1", "working"))
        launches = lambda: sum(call[:2] == ["workspace", "create"] for call in self.calls())  # noqa: E731
        for gate in ("research", "factcheck"):
            with self.subTest(gate=gate):
                self.assertEqual(self.fix(item, refresh=gate)[0], 200)
                launched = launches()
                with patch.object(fix_session, "RUNNING", 0):
                    status, _, said = self.fix(item, refresh=gate)
                self.assertEqual(status, 400, said)
                self.assertIn(f"{gate} refresh is running", said["error"])
                self.assertEqual(launches(), launched)

    def test_every_way_a_run_reads_ended(self):
        """Class pass, lead review at b11215d7e: every path that makes `refreshing` say "not running". While herdr
        lists the pane alive, nothing ends the run; the bound applies only when herdr cannot say. The report's mtime
        ends no run (sd:12512): an operator's save looks like a landed report, and a second session would then
        write the candidate path the first one has not written yet. One row per path, as the PR body's failure
        table lists them."""
        start = "2026-12-05T10:00:00+00:00"
        since = datetime.fromisoformat(start)
        note = lambda pane: {"kind": "comment", "timestamp": start, "body": fix_session.NOTE.format(  # noqa: E731
            session="refresh-research", item=1, pane=pane, where="/example.test/checkout")}
        listed = lambda *agents: lambda: [{"pane_id": "w9:p1", "agent_status": status} for status in agents]  # noqa: E731
        unread = lambda: None  # noqa: E731
        minute, hour = timedelta(seconds=fix_session.SETTLE - 1), timedelta(seconds=fix_session.RUNNING + 1)
        rows: tuple[tuple[str, list, object, timedelta, bool], ...] = (
            # (path, notes, agents, age, running)
            ("no start note", [], listed("working"), minute, False),
            ("live, report saved since", [note("w9:p1")], listed("working"), minute, True),
            ("live, past the bound", [note("w9:p1")], listed("working"), hour, True),
            ("live, past the bound, report saved", [note("w9:p1")], listed("working"), hour, True),
            ("live, any other status", [note("w9:p1")], listed("blocked"), hour, True),
            ("idle, still taking its prompt", [note("w9:p1")], listed("idle"), minute, True),
            ("idle after its turn", [note("w9:p1")], listed("idle"), hour, False),
            ("done after its turn", [note("w9:p1")], listed("done"), hour, False),
            ("pane gone", [note("w9:p1")], listed(), minute, False),
            ("herdr unread", [note("w9:p1")], unread, minute, True),
            ("herdr unread, report saved since", [note("w9:p1")], unread, minute, True),
            ("herdr unread, past the bound", [note("w9:p1")], unread, hour, False),
            ("pane not recorded", [note("unknown")], listed(), minute, True),
            ("pane not recorded, report saved since", [note("unknown")], listed(), minute, True),
            ("pane not recorded, past the bound", [note("unknown")], listed(), hour, False),
        )
        for path, notes, agents, age, running in rows:
            with self.subTest(path=path):
                said = fix_session.refreshing(notes, "research", now=since + age, agents=agents)
                self.assertEqual(said, start if running else None)

    def test_a_kept_candidate_refuses_a_new_refresh_of_its_gate(self):
        """Lane review of build/sd-3113: a refused install keeps the run's `.<report>.refresh` for the operator to
        merge, and a Retry's session writes that same path. The press is refused, the file named, and its bytes
        kept, until the operator merges or deletes it."""
        self.running()
        item = self.piece()
        folder = self.work / "content" / "2026" / "fixture"
        (folder / "research.md").write_text("Research fixture report\n")
        for gate, name in (("research", "research.md"), ("factcheck", "fact-check.md")):
            with self.subTest(gate=gate):
                candidate = folder / f".{name}.refresh"
                candidate.write_bytes(b"<!-- stamp -->\n\nThe first run's ledger\n")
                launched = len(self.calls())
                status, _, said = self.fix(item, refresh=gate)
                self.assertEqual(status, 400, said)
                self.assertIn(f"content/2026/fixture/.{name}.refresh holds an earlier run's {name}", said["error"])
                self.assertIn("merge it into the report or delete it", said["error"])
                self.assertEqual(candidate.read_bytes(), b"<!-- stamp -->\n\nThe first run's ledger\n")
                self.assertEqual(len(self.calls()), launched)
                candidate.unlink()  # the operator merged it: the gate is free again
                with patch.object(fix_session, "refreshing", lambda *_, **__: None):
                    self.assertEqual(self.fix(item, refresh=gate)[0], 200)

    def test_a_refresh_herdr_cannot_confirm_ended_still_holds_its_gate(self):
        """A failed read is unknown, not an ended session: the gate holds, under `RUNNING`, as before."""
        self.running()
        item = self.piece()
        self.herdr_lists(("w9:p1", "working"))
        self.assertEqual(self.fix(item, refresh="research")[0], 200)
        (self.fixture / "agent-list.json").write_text("not json\n")
        status, _, said = self.fix(item, refresh="research")
        self.assertEqual(status, 400, said)
        # Idle in the first moments is the prompt not yet taken, not a finished run.
        self.herdr_lists(("w9:p1", "idle"))
        self.assertEqual(self.fix(item, refresh="research")[0], 400)

    # Lane review of sd:11506, round 11, class: every refresh path that writes the report saves it first and
    # replaces it only by a rename after acceptance. One test per row of the PR body's failure table.

    def launched_with(self, item, gate):
        """Fix's answer, with the report's backup as it stood when herdr was asked to launch: before any write."""
        seen = {}
        real = fix_session._launch

        def launch(directory, label, text):
            found = __import__("re").search(r"saved at (\S+),", text)
            seen["backup"] = Path(found[1]).read_text() if found else None
            seen["text"] = text
            return real(directory, label, text)

        with patch.object(fix_session, "_launch", launch):
            answer = self.fix(item, refresh=gate)
        return answer, seen

    def test_every_refresh_path_saves_the_report_before_the_launch(self):
        self.running()
        item = self.piece()
        folder = self.work / "content" / "2026" / "fixture"
        for gate, name in (("research", "research.md"), ("factcheck", "fact-check.md")):
            with self.subTest(gate=gate):
                (folder / "research.md").write_text("Operator corrections to research\n")
                (folder / name).write_text(f"Operator corrections to {name}\n")
                (status, _, state), seen = self.launched_with(item, gate)
                self.assertEqual(status, 200, state)
                self.assertEqual(seen["backup"], f"Operator corrections to {name}\n")
                self.assertEqual(Path(state["fix"]["backup"]).read_text(), f"Operator corrections to {name}\n")
                self.assertNotIn(str(self.work), state["fix"]["backup"])

    def test_a_piece_without_a_draft_saves_its_report_too(self):
        self.running()
        item = self.piece()
        folder = self.work / "content" / "2026" / "fixture"
        (folder / "index.md").write_text("---\ntitle: Fixture piece\nstatus: review\n---\n\nNotes only.\n")
        (folder / "research.md").write_text("Operator corrections to research\n")
        (status, _, state), seen = self.launched_with(item, "research")
        self.assertEqual(status, 200, state)
        self.assertEqual(seen["backup"], "Operator corrections to research\n")
        self.assertIn("write its report to content/2026/fixture/.research.md.refresh", seen["text"])
        self.assertIn(f"--reviewed-digest :{self.index_sha()}:{self.held('research')}`", seen["text"])
        self.assertNotRegex(seen["text"], r"\b(mv|cp) ")

    def test_no_brief_writes_the_report_or_moves_a_file_onto_it(self):
        """A run refused or stopped before acceptance leaves the report as it was: the session writes only a
        candidate, opened by the stamp of the draft and bytes it read, and the recording verb installs it."""
        from sd_db import writing

        self.running()
        item = self.piece()
        folder = self.work / "content" / "2026" / "fixture"
        (folder / "research.md").write_text("Operator corrections to research\n")
        digest = writing.piece_state(self.connection, item)["writing"]["gates"]["digest"]
        for gate, name in (("research", "research.md"), ("factcheck", "fact-check.md")):
            with self.subTest(gate=gate):
                (status, _, state), seen = self.launched_with(item, gate)
                self.assertEqual(status, 200, state)
                text, report = seen["text"], f"content/2026/fixture/{name}"
                candidate = f"content/2026/fixture/.{name}.refresh"
                self.assertIn(f"to {candidate}, not to {report}: no step of yours writes {report}", text)
                self.assertIn(f"first line of {candidate}, exactly as written: `{self.stamp(digest, item)}`", text)
                self.assertIn(f"leave {report} and {candidate} as they are", text)
                self.assertNotRegex(text, r"\b(mv|cp) ")

    def test_a_correction_saved_during_the_run_is_kept(self):
        """Lane review of sd:11506, round 11: the operator edits the report while the run works. The brief's command
        names the report saved at launch, so the verb refuses to put the run's candidate over the edit."""
        self.running()
        item = self.piece()
        folder = self.work / "content" / "2026" / "fixture"
        (folder / "research.md").write_text("Research fixture report\n")
        for gate, name in (("research", "research.md"), ("factcheck", "fact-check.md")):
            with self.subTest(gate=gate):
                (folder / name).write_text(f"Launch {name}\n")
                with patch.object(fix_session, "refreshing", lambda *_, **__: None):
                    (status, _, state), seen = self.launched_with(item, gate)
                self.assertEqual(status, 200, state)
                found = __import__("re").search(r"exactly as written: `([^`]+)`", seen["text"])
                (folder / f".{name}.refresh").write_text(found[1] + "\n\nThe run's new report\n")
                (folder / name).write_text(f"Operator correction to {name}\n")
                with self.assertRaisesRegex(Exception, f"{name} changed after the run saved it"):
                    self.record(item, seen["text"])
                self.assertEqual((folder / name).read_text(), f"Operator correction to {name}\n")
                self.assertTrue((folder / f".{name}.refresh").exists())
                self.assertIn(f"leave {name} and .{name}.refresh as they are", seen["text"].replace("content/2026/fixture/", ""))

    def test_each_brief_shows_the_headline_its_stamp_names(self):
        """Review of build/sd-3113: the gate binds the headline shown, so each run is shown it and its stamp names
        it; a rename during the run leaves the brief's command refused."""

        self.running()
        item = self.piece()
        folder = self.work / "content" / "2026" / "fixture"
        (folder / "research.md").write_text("Research fixture report\n")
        for gate, name in (("research", "research.md"), ("factcheck", "fact-check.md")):
            with self.subTest(gate=gate):
                with patch.object(fix_session, "refreshing", lambda *_, **__: None):
                    (status, _, state), seen = self.launched_with(item, gate)
                self.assertEqual(status, 200, state)
                self.assertIn('the headline the piece shows: "Fixture piece"', seen["text"])
                found = __import__("re").search(r"exactly as written: `([^`]+)`", seen["text"])
                self.assertIn(" title=", found[1])
                # sd:12140: the fact-check skill takes the same stamp and the row's headline as `headline=`.
                argument = __import__("re").search(r"`headline=` with this value[^:]*: (\"(?:[^\"\\]|\\.)*\")",
                                                   seen["text"])
                self.assertEqual(json.loads(argument[1]) if argument else None,
                                 f"{found[1]} Fixture piece" if gate == "factcheck" else None)
                (folder / f".{name}.refresh").write_text(found[1] + "\n\nThe run's new report\n")
                before = (folder / name).read_bytes() if (folder / name).exists() else None
                self.connection.execute("UPDATE item SET fields=json_set(fields, '$.writing.title', 'Renamed') "
                                        "WHERE id=?", (item,))
                self.connection.commit()
                with self.assertRaisesRegex(Exception, "headline changed after the run read it"):
                    self.record(item, seen["text"])
                self.assertEqual((folder / name).read_bytes() if (folder / name).exists() else None, before)
                self.connection.execute("UPDATE item SET fields=json_set(fields, '$.writing.title', 'Fixture piece') "
                                        "WHERE id=?", (item,))
                self.connection.commit()

    def test_the_fact_check_brief_audits_every_claim(self):
        """Lead review at 334eddc0d: sd-fact-check audits material claims only by default, and the brief's ledger
        becomes a recorded pass, so it must ask for `scope=all` in the form the skill documents."""
        text = fix_session.prompt("idea", 7, refresh="factcheck", piece="2026/fixture", digest="0" * 12,
                                  stamp="<!-- s -->", index="1" * 64, headline="Fixture piece")
        self.assertIn("`input=content/2026/fixture/index.md` and `scope=all`", text)
        self.assertLess(text.index("scope=all"), text.index("`headline=`"), "headline= takes the rest, so it is last")

    def test_a_headline_with_quotes_backticks_or_a_newline_is_quoted_whole(self):
        for headline in ('A "quoted" `code` {x}', "Two\nlines", "Caf\u00e9 \u2014 na\u00efve"):
            with self.subTest(headline=headline):
                text = fix_session.prompt("idea", 7, refresh="factcheck", piece="2026/fixture", digest="0" * 12,
                                          stamp="<!-- s -->", index="1" * 64, headline=headline)
                self.assertIn(f"the headline the piece shows: {json.dumps(headline, ensure_ascii=False)}.", text)
                self.assertNotIn("\n", text)

    def test_a_refused_or_interrupted_run_leaves_the_report_and_its_copy(self):
        """herdr gives no answer (the run's outcome is not known) and herdr refuses: the report is as it was, and the
        copy taken before the launch is still there to restore from."""
        self.running()
        item = self.piece()
        report = self.work / "content" / "2026" / "fixture" / "research.md"
        report.write_text("Operator corrections to research\n")
        for case in ("timeout", "refused"):
            with self.subTest(case=case):
                def launch(directory, label, text, case=case):
                    return (504, {"error": "no answer"}) if case == "timeout" else (503, {"error": f"{fix_session.FAILED}no"})
                with patch.object(fix_session, "_launch", launch):
                    status, _, said = self.fix(item, refresh="research")
                self.assertIn(status, (503, 504), said)
                self.assertEqual(report.read_text(), "Operator corrections to research\n")
        saved = list((Path(self.tmp.name) / "xdg-state" / "sd" / "refresh-backups" / "2026" / "fixture").iterdir())
        self.assertEqual({path.read_text() for path in saved}, {"Operator corrections to research\n"})
        self.assertFalse([path for path in saved if path.name.endswith(".partial")])

    def test_a_report_that_cannot_be_saved_starts_nothing(self):
        self.running()
        item = self.piece()
        (self.work / "content" / "2026" / "fixture" / "research.md").write_text("Operator corrections\n")
        blocked = Path(self.tmp.name) / "xdg-state"
        blocked.write_text("a file where the state folder goes\n")
        status, _, said = self.fix(item, refresh="research")
        self.assertEqual(status, 400, said)
        self.assertIn("was not saved", said["error"])
        self.assertEqual(self.calls(), [])
        outside = Path(self.tmp.name) / "elsewhere.md"
        outside.write_text("Not this repository's\n")
        blocked.unlink()
        (self.work / "content" / "2026" / "fixture" / "research.md").unlink()
        (self.work / "content" / "2026" / "fixture" / "research.md").symlink_to(outside)
        status, _, said = self.fix(item, refresh="research")
        self.assertEqual(status, 400, said)
        self.assertRegex(said["error"], "points outside its repository|escapes the registered repository")
        self.assertEqual(self.calls(), [])

    def index_sha(self):
        import hashlib
        return hashlib.sha256((self.work / "content" / "2026" / "fixture" / "index.md").read_bytes()).hexdigest()

    def held(self, gate):
        """The SHA-256 of the gate's report as it stands, "" for none: what a brief names as saved at launch."""
        import hashlib
        report = self.work / "content" / "2026" / "fixture" / fix_session.REFRESH[gate][0]
        return hashlib.sha256(report.read_bytes()).hexdigest() if report.exists() else ""

    def stamp(self, digest, item):
        from datetime import datetime, timezone

        from sd_db import writing
        index = self.index_sha()
        row = self.connection.execute("SELECT * FROM item WHERE id=?", (item,)).fetchone()
        title = writing._headline(row, writing._fields(row["fields"]))
        return (f"<!-- reconciled-with-draft: {digest} on {datetime.now(timezone.utc):%Y-%m-%d} gen=0 index={index} "
                f"title={title} -->")

    def record(self, item, text):
        """Run the one recording command the brief names, as `sd writing` runs it, on the real library."""
        import argparse
        import re
        import shlex

        from sd_dashboard import pack_bin
        from sd_db import writing
        if str(pack_bin()) not in sys.path:
            sys.path.insert(0, str(pack_bin()))
            sys.path.insert(1, str(pack_bin().parent / "lib" / "sd_pack"))
        parser = argparse.ArgumentParser(exit_on_error=False)
        __import__("importlib").import_module("sd_writing").register(parser.add_subparsers(dest="group"))
        [line] = re.findall(r"`(sd writing (?:reconcile|gate) [^`]+)`", text)
        line = line.replace("--note-file <file>", "--note Sourced.").replace('"$(cat <file>)"', "'[]'")
        args = parser.parse_args(shlex.split(line.replace("pass|fail", "pass").replace("'<one line>'", "ok"))[1:])
        if args.verb == "gate":
            return writing.record_gate(self.connection, item, args.artifact, verdict=args.verdict, findings=[],
                                       reason=args.reason, who="operator", reviewed_digest=args.reviewed_digest)
        return writing.reconcile_companion(self.connection, item, args.artifact, note=args.note,
                                           reviewed_digest=args.reviewed_digest.strip())

    def test_a_piece_that_moved_during_the_run_keeps_its_report(self):
        """Review of build/sd-2906, round 3, class: acceptance checked apart from the write it guards. Each brief
        (research, fact-check, research with no draft) is followed here to its one recording command: the verb
        installs the session's candidate when nothing moved, and leaves the report as it was when index.md's bytes
        moved under the same digest, or a publication claim took the piece, during the run."""
        from sd_db import workflow as flow

        folder = self.work / "content" / "2026" / "fixture"
        index = folder / "index.md"
        drafted = "---\ntitle: Fixture piece\nstatus: review\n---\n\n## Draft\n\nAn argument.\n"
        undrafted = "---\ntitle: Fixture piece\nstatus: review\n---\n\nNotes only.\n"
        self.running()
        item = self.piece()
        # Each run's start note would hold the next press; this test presses again at once.
        running = patch.object(fix_session, "refreshing", lambda *_, **__: None)
        running.start()
        self.addCleanup(running.stop)
        for case, gate, name, text in (("research", "research", "research.md", drafted),
                                       ("factcheck", "factcheck", "fact-check.md", drafted),
                                       ("undrafted", "research", "research.md", undrafted)):
            for moved, edit in (("nothing", None),
                                ("index.md bytes changed", text.replace("Fixture piece", "Another headline")),
                                ("index.md bytes changed|nothing was stamped",
                                 text.replace("An argument.", "An\nargument.").replace("Notes only.", "Notes.\n\n## Draft\n\nNew.")),
                                ("publication claim claim-1 owns this piece", "claim")):
                if case == "undrafted" and "headline" in str(edit):
                    continue  # a run with no draft certifies nothing, so only a draft or a claim stops its install
                with self.subTest(case=case, moved=moved):
                    self.connection.execute("DELETE FROM publication_claim")
                    self.connection.commit()
                    index.write_text(text)
                    (folder / "research.md").write_text("Operator corrections to research\n")
                    (folder / name).write_text(f"Operator corrections to {name}\n")
                    (status, _, state), seen = self.launched_with(item, gate)
                    self.assertEqual(status, 200, state)
                    found = __import__("re").search(r"exactly as written: `([^`]+)`", seen["text"])
                    candidate = folder / f".{name}.refresh"
                    candidate.write_text((found[1] + "\n\n" if found else "") + "The run's new report\n")
                    self.assertEqual(bool(found), case != "undrafted")
                    if edit == "claim":
                        self.connection.execute("INSERT INTO publication_claim VALUES (?,?,?,?,?,?,?)",
                                                ("claim-1", item, item, "{}", '{"phase": "publishing"}',
                                                 "2026-12-04T00:00:00Z", "2026-12-04T00:00:00Z"))
                        self.connection.commit()
                    elif edit:
                        index.write_text(edit)
                    if moved == "nothing":
                        self.record(item, seen["text"])
                        self.assertIn("The run's new report", (folder / name).read_text())
                        self.assertFalse(candidate.exists())
                        continue
                    with self.assertRaisesRegex(flow.WorkflowError, moved):
                        self.record(item, seen["text"])
                    self.assertEqual((folder / name).read_text(), f"Operator corrections to {name}\n")
                    self.assertTrue(candidate.exists())
                    candidate.unlink()
        self.connection.execute("DELETE FROM publication_claim")
        self.connection.commit()

    def test_a_task_and_a_bad_gate_launch_nothing(self):
        self.running()
        task = self.task()
        status, _, answer = self.fix(task, refresh="research")
        self.assertEqual(status, 400)
        self.assertIn("is not a writing piece", answer["error"])
        self.assertEqual(self.fix(self.piece(), refresh="adversarial")[0], 400)
        self.assertEqual(self.calls(), [])

