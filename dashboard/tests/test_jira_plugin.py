"""Jira is a built-in plugin (sd:16365): off, no core page lists its rows, draws its controls or calls it.

Off is `plugins_off` in the pack's machine config. The shadow rows, a repository's project key, a run file and the
categories stay as they are. A config that does not read is neither on nor off: a filing refuses, and a list says why.
"""

from __future__ import annotations

import json
import os
import unittest
from pathlib import Path
from unittest import mock

import sd_db
import test_issues  # type: ignore[import-not-found]
from sd_dashboard import (
    contribution_screen,
    issue_filing,
    issues,
    management_screen,
    shadow_run,
    tasks_screen,
    today_github,
    trackers_screen,
    v2,
)
from sd_dashboard.v2 import plugins
from sd_dashboard.v2.pages import Read
from sd_db import repos, writes
from support import NOW, ScreenCase, built_ins_off, with_built_ins  # type: ignore[import-not-found]
from test_issue_filing import FilingCase  # type: ignore[import-not-found]
from test_shadow_run import Stub  # type: ignore[import-not-found]

ADDRESS, WAS = "/api/jira/project", "/api/repos/jira-project"
BROWSE = "https://example.test/browse/"


def off():
    """Every built-in plugin turned off, and the dashboard started again."""
    built_ins_off()
    plugins.install()


def unreadable():
    path = Path(os.environ["XDG_CONFIG_HOME"]) / "sd-ai-command-pack" / "config.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{", encoding="utf-8")


class TheProject(FilingCase):
    """A repository's Jira project, written at the plugin's own address."""

    def key(self):
        return repos.jira_project(self.connection, str(self.checkout))

    def test_the_address_sets_a_key_clears_it_and_refuses_a_bad_key(self):
        body = {"path": str(self.checkout), "value": "EXAMPLE", "before": "off"}
        status, _, got = self.post(ADDRESS, body)
        self.assertEqual((status, got["value"], got["before"]), (200, "EXAMPLE", "off"))
        self.assertEqual(self.post(ADDRESS, {**body, "value": "lower", "before": "EXAMPLE"})[0], 400)
        self.assertEqual(self.post(ADDRESS, body)[0], 409, "the page showed an older value")
        self.assertEqual(self.key(), "EXAMPLE")
        status, _, got = self.post(ADDRESS, {**body, "value": "off", "before": "EXAMPLE"})
        self.assertEqual((status, got["value"], self.key()), (200, "off", None))

    def test_a_body_of_another_shape_is_refused(self):
        body = {"path": str(self.checkout), "value": "EXAMPLE", "before": "off"}
        for bad in ({}, {"path": body["path"]}, {**body, "extra": 1}, {**body, "path": 3}, {**body, "value": None}, {**body, "value": ["OPS"]},
                    {**body, "value": ""}, {**body, "before": ""}, {**body, "before": None}, {**body, "value": "off"}):
            with self.subTest(body=bad):
                self.assertEqual(self.post(ADDRESS, bad)[0], 400)
        self.assertIsNone(self.key())

    def test_the_address_it_had_before_answers_404(self):
        self.assertEqual(self.post(WAS, {"path": str(self.checkout), "value": "EXAMPLE", "before": "off"})[0], 404)
        self.assertIsNone(self.key())

    def test_off_the_address_answers_404_and_the_key_stays(self):
        self.enable(jira="EXAMPLE")
        off()
        self.assertEqual(self.post(ADDRESS, {"path": str(self.checkout), "value": "off", "before": "EXAMPLE"})[0], 404)
        self.assertEqual(self.key(), "EXAMPLE")

    def test_off_settings_neither_lists_nor_saves_the_categories_with_tickets_on(self):
        issues.categories({"categories": ["Alerts"], "before": []})(self.connection)
        self.connection.commit()

        def row():
            held = json.loads(self.request("/api/settings", headers={"Cookie": self.cookie})[2])["dashboard"]
            return next((k for k in held if k["key"] == issues.CATEGORIES_SETTING), None)

        shown = row()
        self.assertEqual(shown["value"], "Alerts")
        with_built_ins(self, "issues")
        self.assertIsNone(row())
        self.assertEqual(self.post("/api/settings/list", {"key": issues.CATEGORIES_SETTING, "text": "Paging", "before": shown["digest"]})[0], 400)
        self.assertEqual(issues.listed(writes.views(self.connection)), ["Alerts"])

    def test_off_management_carries_no_jira_project_and_tasks_no_jira_target(self):
        self.enable(jira="EXAMPLE")
        item = self.task()

        def read():
            [row] = [r for r in management_screen.document(self.connection, now=self.now)["repos"] if r["path"] == str(self.checkout)]
            held = tasks_screen.document(self.connection, now=self.now)["issue_targets"][str(self.checkout)]
            detail = tasks_screen.details(self.connection, item, now=self.now)["row"]["issue_targets"]
            return row.get("jira_project"), sorted(held), sorted(detail)

        self.assertEqual(read(), ("EXAMPLE", ["github", "jira"], ["github", "jira"]))
        off()
        self.assertEqual(read(), (None, ["github"], ["github"]))
        [row] = [r for r in management_screen.document(self.connection, now=self.now)["repos"] if r["path"] == str(self.checkout)]
        self.assertNotIn("jira_project", row)


class TheFiling(FilingCase):
    """File Jira issue: a start, a Confirm and a Check of a Jira run each refuse while Jira is off, and call nothing."""

    def setUp(self):
        super().setUp()
        self.enable(jira="EXAMPLE")
        self.calls: list = []

        def called(*args):
            self.calls.append(args)
            raise issue_filing.Unknown("no answer")
        for table in (issue_filing.FILERS, issue_filing.FINDERS):
            patch = mock.patch.dict(table, {"jira": called})
            patch.start()
            self.addCleanup(patch.stop)

    def record(self, run):
        return json.loads((self.runs / f"{run['id']}.json").read_text())

    def test_off_a_start_and_a_confirm_refuse_and_the_draft_stays_ready(self):
        item = self.task()
        run = self.drafted(item, "jira")
        for turn, why in ((off, "Jira is off on this machine"), (unreadable, "plugins_off")):
            with self.subTest(why=why):
                turn()
                status, _, said = self.start(item, "jira")
                self.assertEqual(status, 409)
                self.assertIn(why, said["error"])
                status, _, said = self.confirm(run)
                self.assertEqual(status, 409)
                self.assertIn(why, said["error"])
        self.assertEqual((self.calls, self.record(run)["state"]), ([], "ready"))

    def test_off_a_check_refuses_and_the_run_stays_unknown(self):
        run = self.drafted(self.task(), "jira")
        self.assertEqual(self.confirm(run)[0], 504)
        self.assertEqual(len(self.calls), 2, "the filing, then the look for its issue")
        before = self.record(run)
        for turn, why in ((off, "Jira is off on this machine"), (unreadable, "plugins_off")):
            with self.subTest(why=why):
                turn()
                status, _, said = self.post(f"/api/issue-runs/{run['id']}/check", {})
                self.assertEqual(status, 409)
                self.assertIn(why, said["error"])
        self.assertEqual((len(self.calls), self.record(run)), (2, before))


class TheLoad(unittest.TestCase):
    def test_a_plugin_that_does_not_load_files_nothing_and_leaves_a_check_unknown(self):
        """The switch can move after the check for it: the load is then what refuses."""
        target = {"kind": "jira", "project": "EXAMPLE"}
        with mock.patch("sd_dashboard.plugin_module", side_effect=ImportError("sd_jira_filing is not registered here")):
            with self.assertRaisesRegex(issue_filing.NotFiled, "not registered here"):
                issue_filing.FILERS["jira"](target, "t", "b")
            with self.assertRaisesRegex(issue_filing.Unknown, "not registered here"):
                issue_filing.FINDERS["jira"](target, "token", None)


class TheLists(ScreenCase):
    """What the core reads from the shadow rows and names in Settings."""

    def setUp(self):
        super().setUp()
        with_built_ins(self)
        writes.upsert_repo(self.connection, "/fixture/widget", remote="git@github.com:example/widget.git")
        repos.set_channels(self.connection, "/fixture/widget", {"jira": {"project": "OPS"}, "github": {"repo": "example/widget"}})
        writes.upsert_shadow(self.connection, tracker="jira", url=BROWSE + "OPS-3", repo="OPS", kind="issue", title="A ticket",
                             state="open", reason="filed", filed=True, created_at=NOW)
        writes.upsert_shadow(self.connection, tracker="github", url="https://github.com/example/widget/issues/1", repo="example/widget",
                             number=1, kind="issue", title="An issue", state="open", reason="filed", filed=True, created_at=NOW)
        issues.categories({"categories": ["Alerts"], "before": []})(self.connection)
        self.connection.commit()

    def tickets(self):
        return v2.api("/api/issues")[1].read(Read(connection=self.connection, now=NOW, path="/api/issues", jobs=test_issues.NoJobs()))

    def test_off_tracked_and_the_filed_rows_leave_jira_out_and_the_rows_stay(self):
        def read():
            tracked, filed = trackers_screen.document(self.connection, now=NOW), contribution_screen.filed_view(self.connection, now=NOW)
            return ([sorted(row["tracker"] for row in found["rows"]) for found in (tracked, filed)],
                    [row["tracker"] for row in tracked["trackers"]], sorted(filed["trackers"]))

        both, rows = ["github", "jira"], self.connection.execute("SELECT count(*) FROM shadow").fetchone()[0]
        self.assertEqual(read(), ([both, both], both, both))
        off()
        self.assertEqual(read(), ([["github"]] * 2, ["github"], ["github"]))
        self.assertEqual(self.connection.execute("SELECT count(*) FROM shadow").fetchone()[0], rows)

    def test_a_config_that_does_not_read_is_said_by_each_list(self):
        unreadable()
        self.assertIn("plugins_off", trackers_screen.document(self.connection, now=NOW)["error"])
        filed = contribution_screen.filed_view(self.connection, now=NOW)["trackers"]
        self.assertEqual({name: value["state"] for name, value in filed.items()}, {"jira": "unread", "github": "unread"})
        self.assertIn("plugins_off", filed["jira"]["reason"])
        self.assertIn("plugins_off", today_github.document(self.connection, now=NOW)["unread"]["tickets"])

    def test_off_no_pull_request_needs_a_ticket(self):
        writes.set_setting(self.connection, "work.owners", "example")
        self.assertEqual(today_github._ticket_rule(self.connection), {"example": set()})
        off()
        self.assertEqual(today_github._ticket_rule(self.connection), {})

    def test_off_a_sync_from_the_dashboard_asks_github_alone(self):
        for turn, asked in ((None, ["github", "jira"]), (off, ["github"])):
            if turn:
                turn()
            run, stub = shadow_run.Run(), Stub()
            with mock.patch.object(sd_db, "sync_shadow", stub):
                self.assertEqual(run.start(self.connection)[0], 202)
                assert run.thread
                run.thread.join(5)
            self.assertEqual([call[1] for call in stub.calls], asked)
            self.assertEqual([row["tracker"] for row in run.status()["trackers"]], asked)

    def test_a_sync_with_a_config_that_does_not_read_asks_nobody_and_says_why(self):
        unreadable()
        run, stub = shadow_run.Run(), Stub()
        with mock.patch.object(sd_db, "sync_shadow", stub):
            run.start(self.connection)
            assert run.thread
            run.thread.join(5)
        self.assertEqual(stub.calls, [])
        self.assertIn("plugins_off", run.status()["error"])

    def test_off_tickets_draws_no_jira_row_no_jira_filter_and_no_category(self):
        """The page draws what the server answers, with Tickets on and Jira off."""
        def drawn():
            found = self.tickets()
            out = test_issues.TheGitHubPage.run_page(self, "show('issues'); await flush(); R.rows = ELS.issues.html; R.bar = ELS['issues-filters'].html;"
                                         " R.cats = ELS['issues-cats'].html;", document=found)["R"]
            return out["rows"], out["bar"], out["cats"]

        rows, bar, cats = drawn()
        self.assertIn("Uncategorized", rows)
        self.assertIn('value="Jira"', bar)
        self.assertIn("Edit categories in Settings", cats)
        path = Path(os.environ["XDG_CONFIG_HOME"]) / "sd-ai-command-pack" / "config.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"plugins_off": ["jira"]}), encoding="utf-8")
        with_built_ins(self, "issues")
        rows, bar, cats = drawn()
        self.assertIn("An issue", rows)
        for text in (rows, bar, cats):
            self.assertNotIn("Jira", text)
            self.assertNotIn("ategor", text)
            self.assertNotIn("Alerts", text)
        self.assertEqual(issues.listed(writes.views(self.connection)), ["Alerts"], "the stored names stay")


if __name__ == "__main__":
    unittest.main()
