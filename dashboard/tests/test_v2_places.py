"""The HOA and Home sub-views (Tasks, Briefs, Reports) and Tasks' Area pick (sd:6263, sd:15772).

What this slice promises: one rule places a row in an area: an item's own area wins, else the area whose plugin names
its checkout has it (sd:16355: the core knows neither area itself, so the fixture registers a page for each), and a report
is in no area's Tasks, since the area's Reports view holds it.
Briefs are the area's when their repo is the area's checkout or their series names a job of the area's report family;
Reports are the reports of the family's jobs. The family list is `report-families.conf`; a missing family is unknown
with the file it was looked for in, never an empty list.
"""

from __future__ import annotations

import dataclasses
import json
import re
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import sd_dashboard
import test_v2_tasks
from sd_dashboard import (
    issues,
    places,
    reports_screen,
    snooze,
    tasks_screen,
    v2,
)
from sd_dashboard.v2 import pages as registry
from sd_dashboard.v2 import plugins as v2_plugins
from sd_dashboard.v2.pages import Area, Page
from sd_db import (
    reporting,
    repos,
    routine_briefs,
    upsert_repo,
    upsert_shadow,
    workflow,
    writes,
)
from support import NOW, ScreenCase, before_5648, with_built_ins
from test_now_screen import JobsBackend
from test_v2_tasks import SHELL, STAND_IN, without_targets
from test_v2_today import OSASCRIPT
from test_workflow_actions import BrowserSession

STATIC = Path(v2.__file__).resolve().parent / "static"
PLACES_JS = (STATIC / "places.js").read_text(encoding="utf-8")
MARKUP_JS = (STATIC / "markup.js").read_text(encoding="utf-8")
COMMANDS_JS = (STATIC / "commands.js").read_text(encoding="utf-8")
BRIEF_DETAILS_JS = (STATIC / "brief-details.js").read_text(encoding="utf-8")
REPORT_DETAILS_JS = (STATIC / "report-details.js").read_text(encoding="utf-8")
TASK_DETAILS_JS = (STATIC / "task-details.js").read_text(encoding="utf-8")

FAMILIES = ("family|hoa|HOA|house|hoa-mission-alarms,hoa-morning-digest\n"
            "family|home|Home|house|ha-backups-prune,fun-events-nightly\n")


def brief(case, stem, repo):
    return routine_briefs.add(case.connection, stem, "---\nseries: x\n---\n\nA lead.\n", repo=repo, who="test",
                              at="2026-09-05T12:00:00Z")["item"]


def report(case, job, run, attention=False):
    return reporting.ingest(case.connection, job=job, run_id=run, started="2026-09-05T08:00:00Z",
                            ended="2026-09-05T08:01:00Z", exit_code=1 if attention else 0, text="ran\n",
                            source_path="sd db scan", attention=attention,
                            attention_basis="job exited 1" if attention else "")["item"]["id"]


def plugin_page(section, realm, route=None):
    """A plugin's page that stands for `realm`, as a plugin's `Area(realm=)` registers one (sd:15772)."""
    return Page(section=section, routes=(route or f"/{realm}",), html="x.html", item="sd:15772", area=Area("box", realm=realm))


#: The real reader, which `Fixture` replaces: no test but `TheAreas`' reads a plugin's keys.
PLUGIN_REPOS = places.plugin_repos


class Fixture(ScreenCase):
    """HOA and Home as their plugins give them: a page that stands for each area, and HOA's checkout in its `repos` key."""

    def setUp(self):
        super().setUp()
        self.patch(registry, "PAGES", new=[*v2.CORE, plugin_page("HOA", "hoa"), plugin_page("Home", "home")])
        self.patch(places, "plugin_repos", return_value={"hoa": ["/repos/hoa"]})
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.families(FAMILIES)
        self.hoa = self.repo("/repos/hoa")
        self.other = self.repo("/repos/system")
        self.hoa_item = self.item("Fix the valve log", kind="task", repo=self.hoa)
        # A house chore: it has no repo and links a home asset, so it is Home's (operator 2026-12-25, sd:15863).
        self.home_item = self.item("Clean the gutters", kind="task", fields={"asset": 3})
        self.other_item = self.item("Tune the gate", kind="task", repo=self.other)
        self.item("A settled HOA item", kind="task", repo=self.hoa, status="done")
        # A report no repo owns is not a Home issue: the family's Reports view holds it.
        self.alarm = report(self, "hoa-mission-alarms", "r1", attention=True)
        self.fun = report(self, "fun-events-nightly", "r2")
        self.stray = report(self, "weekly-scan", "r3")
        self.hoa_brief = brief(self, "2026-09-05 - Board Notes", self.hoa)
        self.digest = brief(self, "2026-09-05 - HOA Morning Digest", self.other)
        self.fun_brief = brief(self, "2026-09-05 - Fun Events Nightly", self.other)
        self.system_brief = brief(self, "2026-09-05 - Daily Intel Brief", self.other)
        # The operations backend a Reports view reads its jobs through (sd:5636); weekly-scan is in no place's family.
        self.jobs = JobsBackend(self.dir, jobs=[("hoa-mission-alarms", "failed", 1, None), ("fun-events-nightly", "idle", 0, None),
                                                ("weekly-scan", "idle", 0, None)])

    def patch(self, target, name, **how):
        patcher = mock.patch.object(target, name, **how)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def ids(self, doc):
        return sorted(row["item"] if "item" in row else row["id"] for row in doc["rows"])

    def families(self, text):
        """The report families' row (sd:5109); None clears it."""
        writes.set_setting(self.connection, "dashboard.report_families", text)

    def realms_row(self, text):
        """The realms' row (sd:5109); None clears it."""
        writes.set_setting(self.connection, "dashboard.realms", text)


def _phone(leak: list[dict], order: list[dict], revision: str) -> dict:
    """The Phone line's read as the hoa plugin's `hoa_phone.document` answers it (sd:9763), LEAK's roster given."""
    groups = [{"key": "LEAK", "label": "Water leak", "always_open": True, "in_file": True, "members": leak, "order": order},
              {"key": "BOARD", "label": "Board", "always_open": False, "in_file": False, "members": [], "order": None},
              {"key": "ARC", "label": "Architectural review", "always_open": False, "in_file": False, "members": [],
               "order": None}]
    return {"state": "read", "env": "twilio.env", "repo": "/repos/hoa", "groups": groups, "reason": "",
            "revision": revision, "rows": groups, "week": 1, "next_turn": "1970-01-12T00:00:00+00:00",
            "voicemail": False, "deploy": "python3 board/phone-line/deploy.py"}


ADA, BARE = {"number": "+13035550100", "name": "Ada <Example>"}, {"number": "+13035550101", "name": ""}
#: LEAK_ROSTER=+13035550100,+13035550101 with Ada's name, in week 1: the second number rings first.
PHONE_TWO = _phone([ADA, BARE], [BARE, ADA], "2" * 64)
#: LEAK_ROSTER=+13035550100 with no names.
PHONE_ONE = _phone([{**ADA, "name": ""}], [{**ADA, "name": ""}], "1" * 64)


class Tasks(Fixture):
    def test_hoa_tasks_are_the_open_items_of_the_hoa_checkout(self):
        doc = places.tasks(self.connection, "hoa", now=NOW)
        self.assertEqual((doc["state"], self.ids(doc)), ("read", [self.hoa_item]))

    def test_home_tasks_are_the_open_items_with_no_repo_and_no_report(self):
        doc = places.tasks(self.connection, "home", now=NOW)
        self.assertEqual((doc["state"], self.ids(doc)), ("read", [self.home_item]))

    def test_with_no_plugin_page_hoa_tasks_are_unknown_with_the_reason(self):
        self.patch(registry, "PAGES", new=v2.CORE)
        self.patch(places, "plugin_repos", return_value={})
        doc = places.tasks(self.connection, "hoa", now=NOW)
        self.assertEqual((doc["state"], doc["rows"]), ("unknown", []))
        self.assertIn("add realm|hoa|<label>|<glob>", doc["reason"])

    def test_tasks_hoa_and_home_views_hold_the_place_pages_tasks_rows(self):
        rows = tasks_screen.document(self.connection, now=NOW)["rows"]
        for area in ("hoa", "home"):
            tasks = sorted(r["id"] for r in rows if r["place"] == area and r["kind"] != "report" and r["status"] != "done" and not r["parked"])
            self.assertEqual(tasks, self.ids(places.tasks(self.connection, area, now=NOW)), area)
        self.assertEqual({r["id"]: r["place"] for r in rows if r["id"] == self.other_item}, {self.other_item: "personal"})

    def tag(self, item, area):
        workflow.edit_item(self.connection, item, {"area": area}, who="test")

    def test_an_items_own_area_puts_it_on_that_place_alone_whatever_its_repo(self):
        """pack sd:8010: a vault task tagged home is Home's, not its realm's; one tagged hoa is HOA's, on the HOA page
        too; an hoa checkout task tagged home leaves HOA; untagged rows keep the repo rule."""
        vault = self.repo("/repos/vault")
        upkeep = self.item("Flush the water heater", kind="task", repo=vault)
        gate = self.item("Paint the gate", kind="task", repo=vault)
        stays = self.item("Plan the trip", kind="task", repo=vault)
        self.tag(upkeep, "home")
        self.tag(gate, "hoa")
        self.tag(self.hoa_item, "home")
        self.assertEqual(self.ids(places.tasks(self.connection, "home", now=NOW)),
                         sorted([self.home_item, upkeep, self.hoa_item]))
        self.assertEqual(self.ids(places.tasks(self.connection, "hoa", now=NOW)), [gate])
        rows = {r["id"]: r for r in tasks_screen.document(self.connection, now=NOW)["rows"]}
        self.assertEqual([(rows[i]["area"], rows[i]["area_set"]) for i in (upkeep, gate, self.hoa_item, stays, self.home_item)],
                         [("home", True), ("hoa", True), ("home", True), (None, False), ("home", False)])
        self.realms_row("realm|acme|Acme|/repos/*\n")
        self.assertEqual(self.ids(places.tasks(self.connection, "acme", now=NOW)), sorted([stays, self.other_item]))

    def test_an_item_tagged_personal_or_a_realm_sits_in_that_place_alone(self):
        """pack sd:8062: an item's own area may be personal or a dashboard.realms id: a Work repo's task tagged
        personal leaves Work; a task with no repo tagged acme leaves Home for Acme."""
        writes.set_setting(self.connection, "dashboard.realms", "realm|acme|Acme|/repos/sys*\n")
        errand = self.item("Buy stamps", kind="task")
        self.tag(self.other_item, "personal")
        self.tag(errand, "acme")
        self.assertEqual(self.ids(places.tasks(self.connection, "acme", now=NOW)), [errand])
        self.assertEqual(self.ids(places.tasks(self.connection, "home", now=NOW)), [self.home_item])
        rows = {r["id"]: r for r in tasks_screen.document(self.connection, now=NOW)["rows"]}
        self.assertEqual([(rows[i]["area"], rows[i]["area_set"]) for i in (self.other_item, errand, self.home_item)],
                         [("personal", True), ("acme", True), ("home", False)])

    def test_a_plugin_kind_idea_with_a_topic_area_takes_its_plugins_checkout_realm(self):
        """sd:13827: a vault idea whose `area:` is a topic (Observability, no area id) and whose `fields.kind` a
        registered plugin declares sits in that plugin's checkout realm; a kind no plugin declares is Personal's
        (operator 2026-12-25: it was Home's too), and an idea with a valid own area keeps its area."""
        with_built_ins(self)
        self.realms_row("realm|work|Work|/repos/writing*\n")
        market = self.item("A market note", kind="idea", fields={"kind": "market", "area": "Observability"})
        stray = self.item("A stray note", kind="idea", fields={"kind": "other", "area": "Observability"})
        tagged = self.item("A tagged note", kind="idea", fields={"kind": "market", "area": "hoa"})
        with mock.patch.dict(places.PLUGIN_KINDS, {"market": "/repos/writing"}, clear=True):
            rows = {r["id"]: r for r in tasks_screen.document(self.connection, now=NOW, decide=True)["rows"]}
            self.assertEqual((rows[market]["realm"], rows[market]["area"]), ("work", None))
            self.assertEqual((rows[stray]["realm"], rows[stray]["area"], rows[stray]["place"]), ("personal", None, "personal"))
            self.assertEqual(rows[tagged]["area"], "hoa")
            self.assertIn(market, self.ids(places.tasks(self.connection, "work", now=NOW)))
            home = self.ids(places.tasks(self.connection, "home", now=NOW))
            self.assertNotIn(market, home)
            self.assertNotIn(stray, home)

    def test_plugin_kinds_map_each_declared_kind_to_its_checkout(self):
        """sd:13827: the first plugin declaring a kind wins; a checkout outside git falls back to the root."""
        from sd_dashboard.v2 import plugins
        entries: list[dict] = [{"root": "/repos/writing/plugin", "checkout": "/repos/writing", "kinds": ["market", "tip"]},
                   {"root": "/repos/other", "kinds": ["tip", "lead"]}, {"root": "/repos/bad", "readable": False},
                   {"root": "", "kinds": ["x"]}, {"root": "/repos/odd", "kinds": "market"}]
        self.assertEqual(plugins.plugin_kinds(entries),
                         {"market": "/repos/writing", "tip": "/repos/writing", "lead": "/repos/other"})

    def test_a_places_tasks_rows_are_the_tasks_pages_rows(self):
        # sd:5635: a Tasks row's Details on Home, HOA and a realm place are the Tasks page's own, so the view lists the
        # /api/tasks rows (tasks_screen._rows), with the revision, allowed moves, edit capability and issue targets.
        # Its `lead` is /api/tasks' too (pack sd:5648), so Details show the Lead field where Tasks does.
        page = tasks_screen.document(self.connection, now=NOW)
        listed = {r["id"]: r for r in page["rows"]}
        for area in ("hoa", "home"):
            doc = places.tasks(self.connection, area, now=NOW)
            self.assertTrue(doc["rows"], area)
            self.assertEqual([without_targets(r) for r in doc["rows"]], [listed[r["id"]] for r in doc["rows"]], area)
            self.assertEqual(doc["lead"], page["lead"], area)

    def test_a_scheduled_occurrence_is_no_place_task_until_it_opens(self):
        """sd:5670: as Tasks does, Home and HOA Tasks hide a scheduled occurrence (pack sd:5648) until the day it opens.
        A pack before sd:5648 marks nothing scheduled, so the row shows as before."""
        self.schedule(self.home_item, "2026-09-09")
        self.assertEqual(self.ids(places.tasks(self.connection, "home", now=NOW)), [])
        self.assertEqual(self.ids(places.tasks(self.connection, "home", now="2026-09-09T12:00:00Z")), [self.home_item])
        with before_5648():
            self.assertEqual(self.ids(places.tasks(self.connection, "home", now=NOW)), [self.home_item])


    def test_a_places_done_rows_are_the_weeks_done_items_kept_apart_from_its_open_rows(self):
        """sd:5752: a place's Tasks All view lists the week's done items, as Tasks does (`backlog_items`' bound); `rows`
        stays the open ones, which every count reads. HOA's are /api/hoa's `items.done`, each `ok`."""
        swept = self.item("Swept the porch", kind="task", status="done", fields={"area": "home"})
        old = self.item("Painted the fence", kind="task", status="done")
        self.age(old, 30)
        home = places.tasks(self.connection, "home", now=NOW)
        self.assertEqual((self.ids(home), [r["id"] for r in home["done"]]), ([self.home_item], [swept]))
        hoa = places.tasks(self.connection, "hoa", now=NOW)
        self.assertEqual((self.ids(hoa), len(hoa["done"])), ([self.hoa_item], 1))
        listed = {r["id"]: r for r in tasks_screen.document(self.connection, now=NOW, done=True)["rows"]}
        self.assertEqual([without_targets(r) for r in home["done"]], [listed[swept]], "a done row is the Tasks page's row too")


class Realms(Fixture):
    """sd:5064: `places.realm_of` puts a Tasks row in Personal or a realm of the dashboard.realms list."""

    RULES = [{"id": "work", "label": "Work", "globs": ["/repos/example-work/*", "/repos/system"]}]

    def setUp(self):
        super().setUp()
        self.patch(places, "plugin_repos", return_value={})  # the setting's own lines alone

    def conf(self, text):
        self.realms_row(text)
        return self.connection

    def test_a_repo_a_glob_matches_is_that_realm_and_any_other_repo_personal(self):
        self.assertEqual(places.realm_of("/repos/example-work/api", "task", self.RULES), "work")
        self.assertEqual(places.realm_of("/repos/system", "task", self.RULES), "work")
        self.assertEqual(places.realm_of("/repos/hoa", "task", self.RULES), "personal")
        self.assertEqual(places.realm_of("/repos/system-two", "task", self.RULES), "personal")

    def test_a_plugins_own_checkout_is_its_area_before_any_glob_and_without_a_realm_list(self):
        """pack sd:7687: a plugin that hands `realm_of` its own checkout gets the folder's name for it, not Personal:
        before a glob that claims it, without a realm list, and with ~ in either path. The core hands none (sd:16355)."""
        claims = [{"id": "work", "label": "Work", "globs": ["/repos/*"]}]
        for rules in (self.RULES, claims, [], None):
            with self.subTest(rules=rules):
                self.assertEqual(places.realm_of("/repos/hoa", "task", rules, "/repos/hoa"), "hoa")
        self.assertEqual(places.realm_of("~/repos/hoa", "task", None, str(Path.home() / "repos/hoa")), "hoa")
        self.assertEqual(places.realm_of(str(Path.home() / "repos/hoa"), "lane", None, "~/repos/hoa"), "hoa")
        self.assertEqual(places.realm_of("/repos/system", "task", claims, "/repos/hoa"), "work")
        self.assertEqual(places.realm_of(None, "task", claims, "/repos/hoa"), "personal")
        self.assertIsNone(places.realm_of("/repos/hoa", "report", claims, "/repos/hoa"))

    def test_a_repo_stored_with_a_tilde_matches_a_tilde_glob(self):
        # The database keeps a repo as ~/repos/...; realms() expands a glob's ~, so the repo's ~ must expand too.
        rules = places.realms(self.conf("realm|work|Work|~/repos/example-work/*\n"))["list"]
        self.assertEqual(places.realm_of("~/repos/example-work/api", "task", rules), "work")
        self.assertEqual(places.realm_of(str(Path.home() / "repos/example-work/api"), "task", rules), "work")

    def test_no_repo_is_personal_and_a_report_is_in_no_realm(self):
        self.assertEqual(places.realm_of(None, "task", self.RULES), "personal")
        self.assertEqual(places.realm_of(None, "task", None), "personal")
        self.assertIsNone(places.realm_of(None, "report", self.RULES))
        self.assertIsNone(places.realm_of("/repos/system", "report", self.RULES))

    def test_without_realms_conf_a_repo_row_is_unknown_not_personal(self):
        self.assertIsNone(places.realm_of("/repos/hoa", "task", None))
        doc = places.realms(self.connection)
        self.assertEqual((doc["state"], doc["list"], doc["source"]),
                         ("missing", [], "workflow database setting dashboard.realms"))

    def test_the_file_reads_in_order_and_one_id_on_two_lines_gets_both_globs(self):
        doc = places.realms(self.conf("# comment\nrealm|work|Work|/repos/example-work/*\nrealm|brand|Brand|~/brand\n"
                                      "realm|work|Work|/repos/system\n"))
        self.assertEqual(doc["state"], "read")
        self.assertEqual([(r["id"], r["label"]) for r in doc["list"]], [("work", "Work"), ("brand", "Brand")])
        self.assertEqual(doc["list"][0]["globs"], ["/repos/example-work/*", "/repos/system"])
        self.assertEqual(doc["list"][1]["globs"], [str(Path.home() / "brand")])

    def test_a_bad_line_or_a_reserved_id_is_skipped_and_named(self):
        doc = places.realms(self.conf("realm|work|Work\nrealm|all|Everything|/repos/*\nrealm|Work|W|/x\n"
                                      "realm|lab|Lab|/repos/lab\n"))
        self.assertEqual(doc["state"], "partial")
        self.assertEqual([r["id"] for r in doc["list"]], ["lab"])
        self.assertEqual([p.split(":")[0] for p in doc["problems"]], ["line 1", "line 2", "line 3"])

    def test_each_tasks_row_carries_its_realm_and_the_document_the_files_state(self):
        self.conf("realm|work|Work|/repos/sys*\n")
        self.families(None)
        doc = tasks_screen.document(self.connection, now=NOW)
        realm = {r["id"]: r["realm"] for r in doc["rows"]}
        self.assertEqual((realm[self.hoa_item], realm[self.home_item], realm[self.other_item]),
                         ("personal", "personal", "work"))
        # pack sd:7774: a report no rule places is Personal (`places.report_realm`), as a repo no line claims.
        self.assertEqual({r["realm"] for r in doc["rows"] if r["kind"] == "report"}, {"personal"})
        self.assertEqual(doc["realms"], {"state": "read", "source": "workflow database setting dashboard.realms",
                                         "problems": []})
        self.realms_row(None)
        doc = tasks_screen.document(self.connection, now=NOW)
        realm = {r["id"]: r["realm"] for r in doc["rows"]}
        # sd:15785: a row never set names no realm, so a repo row is Personal's; only a row that did not read is unknown.
        self.assertEqual((realm[self.hoa_item], realm[self.home_item], realm[self.other_item]), ("personal", "personal", "personal"))
        self.assertEqual(doc["realms"]["state"], "missing")

    def pull_report(self, url, run):
        return reporting.ingest(self.connection, job="pr-attention", run_id=run, started="2026-09-05T08:00:00Z",
                                ended="2026-09-05T08:00:00Z", exit_code=0, text=f"example\n{url}\n",
                                source_path="sd shadow sync", attention=True,
                                attention_basis=f"review_requested {url}")["item"]["id"]

    def report_realms(self, families=FAMILIES):
        self.families(families)
        self.conf("realm|work|Work|/repos/example-work/*\n")
        return {r["id"]: r["realm"] for r in tasks_screen.document(self.connection, now=NOW)["rows"]}

    def test_a_pr_attention_report_takes_the_realm_of_its_pull_repos_checkout(self):
        """pack sd:7774: a pr-attention report sat on Personal, as every report had no realm. Its realm is that of the
        registered checkout whose remote is the pull's repo, by realm_of's globs; a pull in no checkout stays Personal."""
        upsert_repo(self.connection, "/repos/example-work/bench", remote="git@github.com:Example/Bench.git")
        work = self.pull_report("https://github.com/example/bench/pull/617", "r9")
        elsewhere = self.pull_report("https://github.com/example/unknown/pull/3", "r10")
        realm = self.report_realms()
        self.assertEqual(realm[work], "work")
        self.assertEqual(realm[elsewhere], "personal")

    def test_another_report_takes_its_familys_key_when_that_key_is_a_realm(self):
        """pack sd:7774: a report whose job is in a family keyed by a realm id is that realm's; the hoa and home families
        are no realm, so their reports, and a job in no family, stay Personal."""
        scan, other = report(self, "weekly-scan", "r4", attention=True), report(self, "disk-check", "r5", attention=True)
        realm = self.report_realms(FAMILIES + "family|work|Work|bot|weekly-scan\n")
        self.assertEqual((realm[scan], realm[self.alarm], realm[other]), ("work", "personal", "personal"))
        self.realms_row(None)
        unread = {r["id"]: r["realm"] for r in tasks_screen.document(self.connection, now=NOW)["rows"]}
        self.assertEqual(unread[scan], "personal", "without a realm list a report is Personal's, as a repo row is (sd:15785)")

    def test_a_report_realm_is_unknown_when_its_source_did_not_read(self):
        """pack sd:7792: a family list that did not read made a report Personal, not unknown. A pull's report asks no
        family list: its checkout's realm places it."""
        rules, hoa = [{"id": "work", "label": "Work", "globs": ["/repos/example-work/*"]},
                      {"id": "hoa", "label": "HOA", "globs": ["/repos/hoa"]}], "/repos/hoa"
        basis = "review_requested https://github.com/example/hoa/pull/4"
        self.assertIsNone(places.report_realm("weekly-scan", "", rules, checkouts={}, families=None))
        self.assertEqual(places.report_realm("weekly-scan", "", rules, checkouts={}, families=[]), "personal")
        self.assertEqual(places.report_realm("pr-attention", basis, rules, checkouts={"example/hoa": hoa}, families=None), "hoa")
        self.assertIsNone(places.report_realm("pr-attention", basis, None,
                                              checkouts={"example/hoa": "/repos/example-work/hoa"}, families=None))
        # A pull in no registered checkout has no repo: Personal, as realm_of's row with no repo.
        self.assertEqual(places.report_realm("pr-attention", basis, None, checkouts={}, families=None), "personal")

    def test_a_tasks_report_reads_its_current_basis_and_fields_that_do_not_read_are_unknown(self):
        """pack sd:7792: `_job_basis` let RecursionError and TypeError escape, so one report's fields failed the whole
        Tasks read, and it read the first run's basis, not `repeats.basis`, which a later run's pull replaced."""
        first, later = ("review_requested https://github.com/example/a/pull/1",
                        "review_requested https://github.com/example/b/pull/2")
        report_fields = {"report": {"job": "pr-attention", "attention_basis": first}}
        cases = [({**report_fields, "repeats": {"count": 2, "basis": later}}, ("pr-attention", later)),
                 ({**report_fields, "repeats": {"count": 2}}, ("pr-attention", first)),
                 ({**report_fields, "repeats": None}, ("pr-attention", first))]
        for fields, want in cases:
            self.assertEqual(tasks_screen._job_basis({"fields": json.dumps(fields)}), want, fields)
        for raw in ("[" * 100000 + "]" * 100000, 7, "[1]", '{"report": 3}', "{not json"):
            self.assertEqual(tasks_screen._job_basis({"fields": raw}), (None, None), str(raw)[:20])

    def test_the_pull_url_helper_reads_a_pr_attention_basis_only(self):
        url = "https://github.com/example/bench/pull/617"
        self.assertEqual(places.pull_url("pr-attention", f"changes_requested {url}"), url)
        self.assertIsNone(places.pull_url("weekly-scan", f"changes_requested {url}"))
        for basis in ("", None, "review_requested https://example.test/x/pull/1", "checks_failing github.com/a/b/pull/2"):
            self.assertIsNone(places.pull_url("pr-attention", basis), basis)


class Briefs(Fixture):
    def test_hoa_briefs_are_the_checkouts_and_those_whose_series_names_an_hoa_job(self):
        doc = places.briefs(self.connection, "hoa", now=NOW)
        self.assertEqual((doc["state"], self.ids(doc)), ("read", sorted([self.hoa_brief, self.digest])))

    def test_home_briefs_are_those_whose_series_names_a_home_job(self):
        doc = places.briefs(self.connection, "home", now=NOW)
        self.assertEqual((doc["state"], self.ids(doc)), ("read", [self.fun_brief]))

    def test_without_a_family_list_home_briefs_are_unknown_naming_the_setting(self):
        self.families(None)
        doc = places.briefs(self.connection, "home", now=NOW)
        self.assertEqual((doc["state"], doc["rows"]), ("unknown", []))
        self.assertIn("add family|home|Home|<icon>|<job>,<job>,... to dashboard.report_families on Settings", doc["reason"])


    def test_a_brief_marked_read_reads_read_here_until_its_text_grows(self):
        # Class pass of sd:11229: a brief's read state is fields.read alone, the mark Briefs, its item page and Today's
        # line read, so a brief marked read in any of them is read here too. Today's old Seen snooze marks nothing.
        stem = "2026-09-05 - Board Notes"
        def mine():
            return next(r for r in places.briefs(self.connection, "hoa", now=NOW)["rows"] if r["id"] == stem)
        row = mine()
        self.assertTrue(row["new"])
        self.assertNotIn("marked", row)
        writes.snooze(self.connection, snooze.key("today", f"brief:{stem}"), writes.SNOOZE_FOREVER, seen="x", now=NOW)
        self.assertTrue(mine()["new"], "a Today snooze is no read mark")
        routine_briefs.mark_read(self.connection, [row["item"]], who="test")
        self.assertFalse(mine()["new"])
        routine_briefs.add(self.connection, stem, "---\nseries: x\n---\n\nA lead.\n\nA second.\n", repo=self.hoa,
                           who="test", mode="extend")
        self.assertTrue(mine()["new"])


class Reports(Fixture):
    def test_hoa_reports_are_the_hoa_familys(self):
        doc = places.reports(self.connection, "hoa", now=NOW, jobs=self.jobs)
        self.assertEqual((doc["state"], self.ids(doc), doc["jobs"]),
                         ("read", [self.alarm], ["hoa-mission-alarms", "hoa-morning-digest"]))
        self.assertTrue(doc["rows"][0]["attention"])

    def test_home_reports_are_the_home_familys(self):
        doc = places.reports(self.connection, "home", now=NOW, jobs=self.jobs)
        self.assertEqual((doc["state"], self.ids(doc)), ("read", [self.fun]))

    def test_a_missing_family_list_is_unknown_naming_the_setting_never_an_empty_list(self):
        self.families(None)
        doc = places.reports(self.connection, "home", now=NOW, jobs=self.jobs)
        self.assertEqual((doc["state"], doc["rows"]), ("unknown", []))
        self.assertIn("dashboard.report_families on Settings", doc["reason"])

    def test_a_reports_details_are_the_reports_pages_document_for_the_familys_jobs_alone(self):
        # sd:5636: a Reports row's Details on HOA and Home are the Reports page's own, so the view carries that page's
        # document (reports_screen.document) for the family's jobs: their reports with bodies, installed jobs and cadence.
        doc = places.reports(self.connection, "hoa", now=NOW, jobs=self.jobs)
        details = doc["details"]
        self.assertEqual([r["id"] for r in details["reports"]], [self.alarm])
        self.assertEqual(details["reports"][0]["body"], "ran\n")
        self.assertEqual([j["name"] for j in details["jobs"]], ["hoa-mission-alarms"])
        self.assertEqual(list(details["cadence"]), ["hoa-mission-alarms"])
        self.assertEqual((details["sources"], details["attention"]["n"]), ({"reports": "", "jobs": "", "cadence": ""}, 1))
        self.assertNotIn("html", details, "a place reads no HTML folder count")

    def test_a_jobs_read_that_fails_leaves_the_reports_and_names_what_was_not_read(self):
        # sd:5636: without the job list there is no Run now and no cadence; the view says so, never "no job".
        jobs = JobsBackend(self.dir, refuse="launchctl refused")
        doc = places.reports(self.connection, "hoa", now=NOW, jobs=jobs)
        self.assertEqual((doc["state"], self.ids(doc), doc["details"]["jobs"], doc["details"]["cadence"]), ("read", [self.alarm], None, None))
        self.assertEqual(doc["reason"], "Not read: jobs (launchctl refused), cadence (the job list was not read, so no job log was).")


class TheRowWins(Fixture):
    """sd:5109: the realm and family lists are setting rows. A cleared row reads as missing, which names no realm
    (sd:15785), and a row that does not read is unknown: no page reads a file in its place (sd:11237)."""

    def setUp(self):
        super().setUp()
        self.patch(places, "plugin_repos", return_value={})  # the setting's own lines alone
        self.realms_row("realm|work|Work|/repos/sys*\n")

    def refuse(self):
        def refuse(connection, keys):
            raise sqlite3.OperationalError("database is locked")

        return mock.patch.object(writes, "read_settings", refuse)

    def realm(self, doc):
        return {r["id"]: r["realm"] for r in doc["rows"]}[self.other_item]

    def test_no_row_reads_no_file(self):
        """sd:11237: the old list files are drained; a file left where one was read is not read."""
        with self.connection:  # no row ever held: a cleared row would hide a file anyway
            self.connection.execute("DELETE FROM state WHERE kind = 'setting'")
        realms, families = self.dir / "realms.conf", self.dir / "report-families.conf"
        realms.write_text("realm|work|Work|/repos/sys*\n", encoding="utf-8")
        families.write_text(FAMILIES, encoding="utf-8")
        with mock.patch.object(places, "REALMS_CONFIG", realms, create=True), \
                mock.patch.object(reports_screen, "FAMILIES_CONFIG", families, create=True):
            doc = tasks_screen.document(self.connection, now=NOW)
            reports = places.reports(self.connection, "home", now=NOW, jobs=self.jobs)
        self.assertEqual((doc["realms"]["state"], self.realm(doc)), ("missing", "personal"))
        self.assertEqual(reports["state"], "unknown")

    def test_a_realms_row_wins_over_the_file(self):
        writes.set_setting(self.connection, "dashboard.realms", "realm|lab|Lab|/repos/system\n")
        doc = tasks_screen.document(self.connection, now=NOW)
        self.assertEqual(self.realm(doc), "lab")
        self.assertEqual(doc["realms"]["source"], "workflow database setting dashboard.realms")

    def test_a_cleared_realms_row_hides_the_file(self):
        writes.set_setting(self.connection, "dashboard.realms", "realm|lab|Lab|/repos/system\n")
        writes.set_setting(self.connection, "dashboard.realms", None)
        doc = tasks_screen.document(self.connection, now=NOW)
        self.assertEqual((doc["realms"]["state"], self.realm(doc)), ("missing", "personal"))

    def test_a_realms_row_that_does_not_read_is_unknown_and_reads_no_file(self):
        with self.refuse():
            doc = tasks_screen.document(self.connection, now=NOW)
        self.assertEqual((doc["realms"]["state"], self.realm(doc)), ("error", None))
        self.assertIn("database is locked", doc["realms"]["problems"][0])

    def test_a_families_row_wins_over_the_file(self):
        writes.set_setting(self.connection, "dashboard.report_families", "family|home|Home|house|weekly-scan\n")
        doc = places.reports(self.connection, "home", now=NOW, jobs=self.jobs)
        self.assertEqual((doc["state"], doc["jobs"], self.ids(doc)), ("read", ["weekly-scan"], [self.stray]))

    def test_a_families_row_that_does_not_read_leaves_reports_and_briefs_unknown(self):
        with self.refuse():
            reports = places.reports(self.connection, "hoa", now=NOW, jobs=self.jobs)
            briefs = places.briefs(self.connection, "hoa", now=NOW)
        # The hoa checkout's own briefs could be listed, but which series are HOA's is unknown, not "none".
        self.assertEqual((reports["state"], reports["rows"], briefs["state"], briefs["rows"]), ("error", [], "error", []))
        self.assertIn("database is locked", briefs["reason"])


class RealmFixture(Fixture):
    """A realm acme with a report family of its id, an open item, a report and two briefs."""

    def setUp(self):
        super().setUp()
        self.realms_row("realm|acme|Acme|/repos/acme-*\nrealm|lab|Lab|/repos/lab\n")
        self.families(FAMILIES + "family|acme|Acme|map|acme-nightly\n")
        self.site = self.repo("/repos/acme-site")
        self.acme_item = self.item("Ship the press kit", kind="task", repo=self.site)
        self.item("A settled Acme item", kind="task", repo=self.site, status="done")
        self.acme_report = report(self, "acme-nightly", "r4")
        self.site_brief = brief(self, "2026-09-05 - Site Notes", self.site)
        self.nightly_brief = brief(self, "2026-09-05 - Acme Nightly", self.other)


class RealmPlaces(RealmFixture):
    """sd:5663: a realm whose id is also a report family key is a place page, with HOA's and Home's three views."""

    def refuse(self):
        def refuse(connection, keys):
            raise sqlite3.OperationalError("database is locked")

        return mock.patch.object(writes, "read_settings", refuse)

    def test_the_first_line_whose_glob_matches_a_checkout_has_its_items(self):
        """sd:16355: the core gives no checkout an area of its own, so two areas whose globs match one checkout go by
        the list's order: a line for HOA above Acme's leaves HOA its rows."""
        self.realms_row("realm|hoa|HOA|/repos/hoa\nrealm|acme|Acme|/repos/*\n")
        doc = places.tasks(self.connection, "acme", now=NOW)
        self.assertEqual((doc["state"], self.ids(doc)), ("read", sorted([self.acme_item, self.other_item])))
        self.assertEqual(self.ids(places.tasks(self.connection, "hoa", now=NOW)), [self.hoa_item])

    def test_tasks_are_the_realms_open_items_the_rows_of_tasks_realm_view(self):
        doc = places.tasks(self.connection, "acme", now=NOW)
        self.assertEqual((doc["state"], doc["area"], self.ids(doc)), ("read", "acme", [self.acme_item]))
        rows = tasks_screen.document(self.connection, now=NOW)["rows"]
        self.assertEqual(sorted(r["id"] for r in rows if r["realm"] == "acme" and r["status"] != "done" and not r["parked"]),
                         self.ids(doc))

    def test_briefs_are_the_realms_repos_and_those_whose_series_names_a_family_job(self):
        doc = places.briefs(self.connection, "acme", now=NOW)
        self.assertEqual((doc["state"], self.ids(doc)), ("read", sorted([self.site_brief, self.nightly_brief])))

    def test_reports_are_the_familys(self):
        doc = places.reports(self.connection, "acme", now=NOW, jobs=self.jobs)
        self.assertEqual((doc["state"], self.ids(doc), doc["jobs"]), ("read", [self.acme_report], ["acme-nightly"]))

    def test_a_realm_the_list_does_not_name_is_unknown_with_the_line_to_add(self):
        for read in (places.tasks, places.briefs):
            doc = read(self.connection, "beta", now=NOW)
            self.assertEqual((doc["state"], doc["rows"]), ("unknown", []), read.__name__)
            self.assertIn("names no realm beta; add realm|beta|<label>|<glob> to dashboard.realms on Settings", doc["reason"])

    def test_a_realm_the_family_list_does_not_name_has_no_jobs_and_is_no_setup_error(self):
        """sd:16080: an area no scheduled job belongs to (Stormward) asked for a family line with nothing to put in it."""
        self.families(FAMILIES)
        doc = places.reports(self.connection, "acme", now=NOW, jobs=self.jobs)
        self.assertEqual((doc["state"], doc["rows"], doc["jobs"], doc["reason"]), ("read", [], [], ""))
        briefs = places.briefs(self.connection, "acme", now=NOW)
        self.assertEqual((briefs["state"], self.ids(briefs), briefs["reason"]), ("read", [self.site_brief], ""))
        # A line that did not read may be this area's: its reports are unknown, not none.
        self.families(FAMILIES + "\nfamily|acme|Acme|map|")
        doc = places.reports(self.connection, "acme", now=NOW, jobs=self.jobs)
        self.assertEqual(doc["state"], "error")
        self.assertIn("a family needs a label and at least one job", doc["reason"])
        # No family list at all is still a setup to do.
        self.families(None)
        self.assertEqual(places.reports(self.connection, "acme", now=NOW, jobs=self.jobs)["state"], "unknown")

    def test_a_realms_row_that_does_not_read_leaves_tasks_and_briefs_error_not_empty(self):
        with self.refuse():
            tasks = places.tasks(self.connection, "acme", now=NOW)
        self.assertEqual((tasks["state"], tasks["rows"]), ("error", []))
        self.assertIn("database is locked", tasks["reason"])
        with mock.patch.object(places, "realms", return_value={"state": "error", "source": "x", "problems": ["not read: locked"],
                                                               "list": []}):
            briefs = places.briefs(self.connection, "acme", now=NOW)
        self.assertEqual((briefs["state"], briefs["rows"]), ("error", []))
        self.assertIn("not read: locked", briefs["reason"])

    def test_a_realm_is_a_place_only_when_a_family_has_its_id(self):
        self.assertEqual([(r["id"], r["place"]) for r in places.realm_places(self.connection)],
                         [("acme", "map"), ("lab", None), ("hoa", "house")])
        with self.refuse():
            self.assertEqual(places.realm_places(self.connection), [])
        self.families(None)
        self.assertEqual([r["place"] for r in places.realm_places(self.connection)], [None] * 3)

    def test_hoa_and_home_keep_their_rows(self):
        self.assertEqual(self.ids(places.tasks(self.connection, "hoa", now=NOW)), [self.hoa_item])
        self.assertEqual(self.ids(places.tasks(self.connection, "home", now=NOW)), [self.home_item])
        self.assertEqual(self.ids(places.briefs(self.connection, "home", now=NOW)), [self.fun_brief])


class TheAreas(RealmFixture):
    """sd:15772: an area is its plugin's. `places.placer` gives a shared page's row its area id, and Personal, the
    framework's own place, holds what no registered plugin page's area claims."""

    ACME, HOA, HOME = plugin_page("Acme", "acme"), plugin_page("HOA", "hoa"), plugin_page("Home", "home")

    def setUp(self):
        super().setUp()
        # No test reads another's kept reading of the plugins' repos, nor this machine's plugin config: a plugin
        # declares no `repos` key unless a test says so.
        self.patch(places, "_REPOS", new={"at": float("-inf"), "found": {}})
        self.pack = self.patch(sd_dashboard, "pack_call", side_effect=ValueError("no such plugin"))
        self.patch(places, "plugin_repos", new=PLUGIN_REPOS)
        self.plugins()

    def own(self, globs):
        """Each area's own repo globs, as its plugin's `repos` key gives them."""
        self.patch(places, "plugin_repos", return_value=globs)

    def plugins(self, *pages):
        self.patch(registry, "PAGES", new=[*v2.CORE, *pages])

    def refuse(self):
        return RealmPlaces.refuse(self)

    def test_an_area_is_one_a_registered_plugin_page_stands_for(self):
        self.assertEqual(places.plugin_areas(), {})
        self.plugins(self.ACME, plugin_page("Bare", "", "/bare"))
        self.assertEqual(places.plugin_areas(), {"acme": "Acme"})

    def test_an_areas_type_is_the_one_its_plugin_declares(self):
        """sd:16132: work or personal comes from the plugin's `Area(type=)`, whatever the area's id. A second page of the
        area that declares none does not clear it."""
        def typed(realm, kind, route):
            return dataclasses.replace(plugin_page(realm.title(), realm, route), area=Area("box", realm=realm, type=kind))

        self.assertEqual(places.area_types(), {})
        self.plugins(typed("acme", "work", "/acme"), typed("acme", "", "/acme/two"), typed("hoa", "personal", "/hoa"), typed("lab", "", "/lab"),
                     plugin_page("Bare", "", "/bare"))
        self.assertEqual(places.area_types(), {"acme": "work", "hoa": "personal", "lab": "personal"})
        self.plugins(typed("work", "personal", "/wk"))
        self.assertEqual(places.area_types(), {"work": "personal"}, "a declared type wins over the id")

    def test_the_area_work_that_declares_no_type_is_personal(self):
        """sd:16149: the id `work` says nothing about the type."""
        self.plugins(plugin_page("Work", "work"))
        self.assertEqual(places.area_types(), {"work": "personal"})

    def test_the_shell_is_told_personal_first_then_each_plugin_area_by_name(self):
        held = [{"id": "acme", "label": "The row's label", "place": "map"}, {"id": "lab", "label": "Lab", "place": None}]

        def told(key):
            return json.loads(re.search(rf"^window\.{key} = (.*);$", v2.sections(realms=held).decode(), re.M)[1])

        self.assertEqual(told("SHELL_AREAS"), [{"id": "personal", "label": "Personal", "type": "personal"}])
        self.plugins(plugin_page("Zebra", "acme"), plugin_page("apple", "zoo"), plugin_page("Bare", "", "/bare"))
        self.assertEqual(told("SHELL_AREAS"), [{"id": "personal", "label": "Personal", "type": "personal"}, {"id": "zoo", "label": "apple", "type": "personal"},
                                               {"id": "acme", "label": "Zebra", "type": "personal"}])
        # A realm a plugin page stands for goes by the page's name on every page that lists realms.
        self.assertEqual(told("SHELL_REALMS"), [{"id": "acme", "label": "Zebra", "place": "map"}, {"id": "lab", "label": "Lab", "place": None}])

    def test_a_row_is_its_repos_area_and_a_realm_with_no_plugin_page_is_personal(self):
        self.repo("/repos/lab")
        self.plugins(self.ACME)
        area = places.placer(self.connection)
        self.assertEqual([area(repo=repo) for repo in (self.site, "/repos/lab", self.other, self.hoa, None)],
                         ["acme", "personal", "personal", "personal", "personal"])
        # The hoa checkout is HOA's once the hoa plugin names it; without the plugin there is no such area.
        self.plugins(self.ACME, self.HOA)
        self.own({"hoa": ["/repos/hoa"]})
        self.assertEqual(places.placer(self.connection)(repo=self.hoa), "hoa")

    def test_a_rows_own_area_wins_and_one_no_plugin_stands_for_falls_back_to_the_repo(self):
        self.plugins(self.ACME)
        area = places.placer(self.connection)
        self.assertEqual(area(repo=self.site, own="Personal"), "personal", "the vault writes Personal")
        self.assertEqual(area(repo=self.other, own=" ACME "), "acme")
        self.assertEqual((area(repo=self.site, own="lab"), area(repo=self.other, own="lab")), ("acme", "personal"))

    def test_a_job_of_an_areas_family_is_that_areas_and_any_other_job_personal(self):
        self.plugins(self.ACME)
        area = places.placer(self.connection)
        self.assertEqual([area(job=job) for job in ("acme-nightly", "weekly-scan", "hoa-mission-alarms")], ["acme", "personal", "personal"])
        self.plugins(self.ACME, self.HOA)
        self.assertEqual(places.placer(self.connection)(job="hoa-mission-alarms"), "hoa")

    def test_a_github_repo_is_the_area_of_its_registered_checkout(self):
        upsert_repo(self.connection, self.site, remote="git@github.com:Example/Acme-Site.git")
        self.plugins(self.ACME)
        area = places.placer(self.connection)
        self.assertEqual((area(slug="example/ACME-site"), area(slug="example/unknown")), ("acme", "personal"))

    def test_rows_that_did_not_read_leave_the_area_unknown_not_personal(self):
        self.plugins(self.ACME)
        with self.refuse():
            area = places.placer(self.connection)
        self.assertIsNone(area(repo=self.site))
        self.assertIsNone(area(job="acme-nightly"))
        self.assertEqual(area(), "personal", "a row with no repo is Personal whatever was read")

    def test_with_no_realms_row_and_no_plugin_a_repo_row_is_personal(self):
        """sd:15785: a row never set names no realm, which is read, not unknown: every repo row is Personal's. Only a row
        that did not read leaves the area unknown (the test above)."""
        self.realms_row(None)
        area = places.placer(self.connection)
        self.assertEqual([area(repo=repo) for repo in (self.site, self.other, None)], ["personal", "personal", "personal"])
        rows = {row["id"]: row["realm"] for row in tasks_screen.document(self.connection, now=NOW)["rows"]}
        self.assertEqual((rows[self.acme_item], rows[self.other_item]), ("personal", "personal"))

    def test_a_plugins_repos_key_names_its_areas_globs_and_the_reading_is_kept(self):
        def keys(module, name, prefix):
            if prefix == "lab":
                raise ValueError("lab declares no config")
            return {"repos": {"value": {"acme": " ~/repos/acme-*, /srv/acme ,", "hoa": ""}[prefix]}, "other": {"value": "x"}}

        self.pack.side_effect = keys
        self.plugins(self.ACME, self.HOA, plugin_page("Lab", "lab"), plugin_page("Bare", "", "/bare"))
        found = places.plugin_repos()
        # One read per plugin page that stands for an area, by its route's name; `~` is the home folder. A plugin with
        # no list, and one whose keys did not read, name no repos.
        self.assertEqual(found, {"acme": [str(Path.home() / "repos/acme-*"), "/srv/acme"]})
        self.assertEqual([call.args for call in self.pack.call_args_list],
                         [("sd_main_config", "config_values", name) for name in ("acme", "hoa", "lab")])
        self.assertEqual(places.plugin_repos(), found)
        self.assertEqual(self.pack.call_count, 3, "a second read inside REPOS_SECONDS read every manifest again")
        places._REPOS["at"] -= places.REPOS_SECONDS
        places.plugin_repos()
        self.assertEqual(self.pack.call_count, 6)

    def test_a_plugins_own_repos_replace_the_rows_globs_for_its_area_and_add_an_area_the_row_lacks(self):
        self.plugins(self.ACME, self.HOA)
        self.own({"acme": ["/srv/acme"], "hoa": ["/repos/hoa-*"]})
        found = places.realms(self.connection)
        self.assertEqual((found["state"], found["list"]),
                         ("read", [{"id": "acme", "label": "Acme", "globs": ["/srv/acme"]}, {"id": "lab", "label": "Lab", "globs": ["/repos/lab"]},
                                   {"id": "hoa", "label": "HOA", "globs": ["/repos/hoa-*"]}]))
        area = places.placer(self.connection)
        self.assertEqual((area(repo="/srv/acme"), area(repo=self.site)), ("acme", "personal"), "the row's glob still placed a repo")

    def test_rows_of_a_checkout_the_plugin_names_are_its_area_s(self):
        """sd:16355: the core names no checkout. The area's plugin names it, whatever its folder is called, and its rows
        are that area's on Tasks, on its place views and in the placer; without the plugin's list they are Personal's."""
        self.plugins(plugin_page("Board", "board"))
        self.own({"board": ["/repos/hoa"]})
        self.assertEqual(self.ids(places.tasks(self.connection, "board", now=NOW)), [self.hoa_item])
        rows = {row["id"]: (row["realm"], row["place"]) for row in tasks_screen.document(self.connection, now=NOW)["rows"]}
        self.assertEqual((rows[self.hoa_item], rows[self.other_item]), (("board", "board"), ("personal", "personal")))
        self.assertEqual(self.ids(places.briefs(self.connection, "board", now=NOW)), [self.hoa_brief])
        self.own({})
        self.realms_row(None)
        rows = {row["id"]: (row["realm"], row["place"]) for row in tasks_screen.document(self.connection, now=NOW)["rows"]}
        self.assertEqual(rows[self.hoa_item], ("personal", "personal"))

    def test_a_plugins_repos_key_that_did_not_read_leaves_its_rows_unknown_not_personal(self):
        """Review of sd:16355: the failed read was dropped, so the area's rows sat in Personal and its own page was empty,
        both unsaid. A plugin that declares no such key names no repos, which is no failed read."""
        self.plugins(plugin_page("Board", "board"))
        self.pack.side_effect = ValueError("database is locked")
        why = "board.repos did not read: database is locked"
        for text in ("realm|lab|Lab|/repos/lab\n", None):
            self.realms_row(text)
            with self.subTest(text=text), mock.patch.object(v2_plugins, "LOADED", [{"prefix": "board", "repos_key": True}]):
                places._REPOS["at"] = float("-inf")
                found = places.realms(self.connection)
                self.assertEqual((found["state"], found["problems"], found["list"]), ("error", [why], []))
                area = places.placer(self.connection)
                self.assertEqual((area(repo="/repos/hoa"), area(repo="/repos/hoa", own="board"), area()), (None, "board", "personal"))
                rows = {row["id"]: (row["realm"], row["place"]) for row in tasks_screen.document(self.connection, now=NOW)["rows"]}
                self.assertEqual(rows[self.hoa_item], (None, None))
                for view in (places.tasks, places.briefs):
                    for place in ("board", "personal"):
                        doc = view(self.connection, place, now=NOW)
                        self.assertEqual((doc["state"], doc["reason"], doc["rows"]), ("error", f"realms {why}", []))
        with mock.patch.object(v2_plugins, "LOADED", [{"prefix": "board", "repos_key": False}]):
            places._REPOS["at"] = float("-inf")
            self.assertEqual(places.realms(self.connection)["state"], "missing")
            self.assertEqual(places.placer(self.connection)(repo="/repos/hoa"), "personal")

    def test_an_item_s_own_area_names_a_plugin_area(self):
        """sd:16355: an item whose `area` field holds a plugin area's id is in that area, with no repo list and no realm
        line for it; an area no plugin and no realm line names is not configured, never an empty list."""
        self.plugins(plugin_page("Board", "board"))
        self.own({})
        self.realms_row(None)
        errand = self.item("Read the minutes", kind="task", fields={"area": "board"})
        tagged = self.item("Sign the lease", kind="task", repo=self.other, fields={"area": "board"})
        doc = places.tasks(self.connection, "board", now=NOW)
        self.assertEqual((doc["state"], self.ids(doc)), ("read", sorted([errand, tagged])))
        self.assertNotIn("issues", doc, "an area with no repo has no repo's issues")
        self.assertNotIn(errand, self.ids(places.tasks(self.connection, "personal", now=NOW)))
        gone = places.tasks(self.connection, "gone", now=NOW)
        self.assertEqual((gone["state"], gone["rows"]), ("unknown", []))
        self.assertIn("not configured", gone["reason"])

    def test_plugin_repos_alone_are_a_read_list_and_a_row_not_read_stays_an_error(self):
        self.plugins(self.ACME)
        self.own({"acme": ["/srv/acme"]})
        self.realms_row(None)
        found = places.realms(self.connection)
        self.assertEqual((found["state"], found["list"]), ("read", [{"id": "acme", "label": "Acme", "globs": ["/srv/acme"]}]))
        with self.refuse():
            self.assertEqual(places.realms(self.connection)["state"], "error")

    def test_without_a_plugins_own_repos_the_realm_rows_lines_stand(self):
        self.plugins(self.ACME)
        self.assertEqual([(r["id"], r["globs"]) for r in places.realms(self.connection)["list"]],
                         [("acme", ["/repos/acme-*"]), ("lab", ["/repos/lab"])])

    def work(self, doc):
        """The ids of a Tasks view's work rows; a report that needs attention is a row of another kind."""
        return sorted(row["id"] for row in doc["rows"] if row["kind"] != "report")

    def test_personals_tasks_are_the_open_items_no_plugins_area_claims(self):
        self.plugins(self.ACME)
        doc = places.tasks(self.connection, "personal", now=NOW)
        self.assertEqual((doc["state"], doc["area"], self.work(doc)),
                         ("read", "personal", sorted([self.hoa_item, self.home_item, self.other_item])))
        # An item's own area counts before its repo's: one tagged acme leaves Personal, an acme one tagged personal joins it.
        workflow.edit_item(self.connection, self.home_item, {"area": "acme"}, who="test")
        workflow.edit_item(self.connection, self.acme_item, {"area": "personal"}, who="test")
        self.assertEqual(self.work(places.tasks(self.connection, "personal", now=NOW)),
                         sorted([self.hoa_item, self.other_item, self.acme_item]))

    def test_personals_tasks_hold_no_report_as_no_areas_do(self):
        """sd:15785: Personal took every report that needs attention, also one whose job a plugin area's family holds,
        so it showed in Personal's Tasks and in that area's Reports. A report is in no area's Tasks (`places.area_of`);
        Personal's Reports view lists its own."""
        self.plugins(self.ACME)
        doc = places.tasks(self.connection, "personal", now=NOW)
        self.assertEqual(doc["state"], "read")
        self.assertEqual([row["id"] for row in doc["rows"] + doc["done"] if row["kind"] == "report"], [])

    def test_without_a_plugin_page_every_open_item_is_personals(self):
        self.assertEqual(self.work(places.tasks(self.connection, "personal", now=NOW)),
                         sorted([self.hoa_item, self.home_item, self.other_item, self.acme_item]))

    def chores(self):
        """A row tagged home, one that links a home asset, one of a kind the Home plugin declares, and an errand."""
        tagged = self.item("Flush the water heater", kind="task")
        workflow.edit_item(self.connection, tagged, {"area": "home"}, who="test")
        care = self.item("Clean the pond filter", kind="task", fields={"asset": 7})
        kind = self.item("Net the pond", kind="idea", fields={"kind": "pond"})
        self.patch(places, "PLUGIN_KINDS", new={"pond": "/plugins"})
        self.patch(places, "KIND_PLUGINS", new={"pond": "home"})
        return [tagged, care, kind], self.item("Buy stamps", kind="task")

    def test_a_row_with_no_repo_is_homes_as_a_house_chore_and_else_personals_alone(self):
        """Operator 2026-12-25: a row with no repo is in one area. It is Home's when it is a house chore (its own area
        is home, it links a home asset, or its kind is the Home plugin's); any other is Personal's. It was in both."""
        self.plugins(self.ACME, self.HOME)
        chores, errand = self.chores()
        chores.append(self.home_item)
        home, personal = (set(self.work(places.tasks(self.connection, area, now=NOW))) for area in ("home", "personal"))
        self.assertEqual((sorted(home), sorted(personal & {*chores, errand})), (sorted(chores), [errand]))
        rows = {r["id"]: r["place"] for asked in (False, True)
                for r in tasks_screen.document(self.connection, now=NOW, decide=asked)["rows"]}
        self.assertEqual([rows[i] for i in (*chores, errand)], ["home"] * 4 + ["personal"])
        # Every open row is in one area, so the areas' counts add up to All.
        self.assertNotIn(None, rows.values())
        self.assertEqual(home & personal, set())

    def test_without_the_home_plugin_every_row_with_no_repo_is_personals(self):
        self.plugins(self.ACME)
        chores, errand = self.chores()
        self.assertLessEqual({*chores, errand, self.home_item}, set(self.work(places.tasks(self.connection, "personal", now=NOW))))
        rows = {r["id"]: r["place"] for asked in (False, True)
                for r in tasks_screen.document(self.connection, now=NOW, decide=asked)["rows"]}
        self.assertEqual({rows[i] for i in (*chores, errand, self.home_item)}, {"personal"})

    def test_an_item_put_in_an_area_asks_under_that_area_on_decide(self):
        """Decide placed a question by its item's repo alone; Tasks takes the item's own area first. One rule."""
        from sd_dashboard.v2.pages import Read

        self.plugins(self.ACME, self.HOME)
        moved, chore = self.item("Tune the gate latch", kind="task", repo=self.other), self.item("Clean the gutters twice", kind="task")
        errand = self.item("Buy stamps", kind="task")
        workflow.edit_item(self.connection, moved, {"area": "acme"}, who="test")
        workflow.edit_item(self.connection, chore, {"area": "home"}, who="test")
        asked = {item: self.note(item, "Which?\nOption: A (Recommended)\nOption: B", kind="question")
                 for item in (moved, chore, self.other_item, errand)}
        with mock.patch.object(registry, "PAGES", new=[]):  # the read alone: the areas stay the two fixture pages
            with_built_ins(self)
            _, decide = v2.api("/api/decide/decisions")
        found = {row["note"]: row["area"] for row in decide.read(Read(connection=self.connection, now=NOW))["decisions"]}
        self.assertEqual([found[asked[item]] for item in (moved, chore, self.other_item, errand)],
                         ["acme", "home", "personal", "personal"])

    def test_a_plugins_rows_are_in_one_area_on_messages_and_on_tickets(self):
        """A page under an area's entry (`Area(under=)`) was that area's on Messages and Personal's on Tickets."""
        with_built_ins(self)  # before the fixture pages: they take its place, and its read still lists their rows
        _, tickets = v2.api("/api/issues")
        from sd_dashboard.v2.pages import Read

        pond = Page(section="Pond", routes=("/pond",), html="x.html", item="sd:15863", area=Area("box", under="Home"),
                    issues=lambda read: [{"key": "pond:1", "title": "A leak"}])
        self.plugins(self.HOME, pond)
        self.assertEqual(places.owner_areas(), {"home": "home", "pond": "home"})
        with mock.patch.object(issues, "with_views", return_value={}), mock.patch.object(issues, "sync_job", return_value={}):
            rows = tickets.read(Read(connection=self.connection, now=NOW))["issues"]
        self.assertEqual([(row["key"], row["area"]) for row in rows], [("pond:1", "home")])

    def test_a_later_page_that_names_no_area_leaves_its_plugins_area_in_place(self):
        """Outside review (sd:15862): the plugin's last page won, so a second page that sits in a rail group, with no
        realm and no entry to sit under, erased the area its first page stands for."""
        board = Page(section="Acme Board", routes=("/acme/board",), html="x.html", item="sd:15862", area=Area("box", group="Work"))
        self.plugins(self.ACME, board, self.HOME)
        self.assertEqual(places.owner_areas(), {"acme": "acme", "home": "home"})
        self.plugins(board, self.ACME)  # in either order
        self.assertEqual(places.owner_areas(), {"acme": "acme"})

    def set_area(self, value, *prefixes):
        """Each of these plugins' `area` keys answers `value`; an exception is a key that did not read."""
        self.patch(places, "_AREA_KEYS", new={"at": float("-inf"), "found": {}})
        self.patch(v2_plugins, "LOADED", new=[{"prefix": prefix, "area_key": True} for prefix in prefixes])
        self.pack.side_effect = value if isinstance(value, Exception) else lambda *_: {"area": {"value": value}}

    def test_a_plugins_area_setting_places_its_page_that_declares_no_area(self):
        """sd:16137: a public page must not name a private area in its code, so the plugin's own `area` key names it."""
        flags = Page(section="Flags", routes=("/fl",), html="x.html", item="sd:16137")
        self.plugins(self.ACME, flags)
        for value, found in (("acme", {"fl": ("acme", "")}), (" acme ", {"fl": ("acme", "")}), ("personal", {"fl": ("personal", "")}),
                             (None, {}), ("", {}), ("  ", {})):
            with self.subTest(value=value):
                self.set_area(value, "fl")
                self.assertEqual(places.setting_areas(), found)
                self.assertEqual(places.owner_areas(), {"acme": "acme", **{prefix: area for prefix, (area, _) in found.items()}})

    def test_an_area_setting_that_names_no_area_or_did_not_read_places_nothing_and_says_why(self):
        self.plugins(self.ACME, Page(section="Flags", routes=("/fl",), html="x.html", item="sd:16137"))
        for value, why in (("nowhere", "fl.area names nowhere, which is no area here. The areas are: acme, personal."),
                           ("Acme", "fl.area names Acme, which is no area here. The areas are: acme, personal."),
                           ("ac", "fl.area names ac, which is no area here. The areas are: acme, personal."),
                           (ValueError("fl.area was not read: locked"), "fl.area did not read: fl.area was not read: locked")):
            with self.subTest(value=value):
                self.set_area(value, "fl")
                self.assertEqual(places.setting_areas(), {"fl": ("", why)})
                self.assertEqual(places.owner_areas(), {"acme": "acme"})

    def test_an_area_declared_in_code_is_not_changed_by_the_setting(self):
        """The key is read for a plugin that declares it and has a page with no `Area`, and once in REPOS_SECONDS."""
        board = Page(section="Board", routes=("/bd",), html="x.html", item="sd:16137", area=Area("box", group="Work"))
        self.plugins(self.ACME, self.HOME, board, Page(section="Home Two", routes=("/home/two",), html="x.html", item="sd:16137"),
                     Page(section="Old", routes=("/old",), html="x.html", item="sd:16137"))
        self.set_area("acme", "bd", "home")
        self.assertEqual(places.owner_areas(), {"acme": "acme", "home": "home"}, "the area a page stands for wins for its plugin's rows")
        self.assertEqual(places.setting_areas(), {"home": ("acme", "")})
        self.assertEqual([call.args for call in self.pack.call_args_list], [("sd_main_config", "config_values", "home")])
        places._AREA_KEYS["at"] -= places.REPOS_SECONDS
        places.setting_areas()
        self.assertEqual(self.pack.call_count, 2)

    def test_personals_tasks_are_an_error_when_the_realm_row_did_not_read(self):
        with self.refuse():
            doc = places.tasks(self.connection, "personal", now=NOW)
        self.assertEqual((doc["state"], doc["rows"]), ("error", []))
        self.assertIn("realms", doc["reason"])

    def test_personals_briefs_and_reports_are_an_error_when_the_realm_or_family_row_did_not_read(self):
        """Outside review (sd:15862): `placer` answers None for each row then, every row was filtered out, and Personal
        drew the failed read as an empty list where every other area says error."""
        self.plugins(self.ACME)
        unread = {"state": "error", "source": "x", "problems": ["not read: locked"], "list": []}
        for name, patch in (("both rows", self.refuse()), ("the realm row", mock.patch.object(places, "realms", return_value=unread)),
                            ("the family row", mock.patch.object(reports_screen, "families", return_value=unread))):
            with self.subTest(unread=name), patch:
                briefs = places.briefs(self.connection, "personal", now=NOW)
                reports = places.reports(self.connection, "personal", now=NOW, jobs=self.jobs)
                self.assertEqual((briefs["state"], briefs["rows"], reports["state"], reports["rows"]), ("error", [], "error", []))
                self.assertRegex(briefs["reason"], "locked")
                self.assertRegex(reports["reason"], "locked")

    def test_personals_briefs_are_those_of_no_areas_repo_and_no_areas_job(self):
        self.plugins(self.ACME)
        doc = places.briefs(self.connection, "personal", now=NOW)
        self.assertEqual((doc["state"], doc["area"], self.ids(doc)),
                         ("read", "personal", sorted([self.hoa_brief, self.digest, self.fun_brief, self.system_brief])))
        self.assertEqual(doc["reader"]["state"], "read")
        self.plugins(self.ACME, self.HOA, self.HOME)
        self.own({"hoa": ["/repos/hoa"]})
        self.assertEqual(self.ids(places.briefs(self.connection, "personal", now=NOW)), [self.system_brief])

    def test_personals_reports_are_those_of_no_areas_job_with_their_details(self):
        self.plugins(self.ACME, self.HOA, self.HOME)
        doc = places.reports(self.connection, "personal", now=NOW, jobs=self.jobs)
        self.assertEqual((doc["state"], doc["area"], self.ids(doc), doc["jobs"]), ("read", "personal", [self.stray], ["weekly-scan"]))
        details = doc["details"]
        self.assertEqual(([r["id"] for r in details["reports"]], [j["name"] for j in details["jobs"]], list(details["cadence"])),
                         ([self.stray], ["weekly-scan"], ["weekly-scan"]))
        self.plugins(self.ACME)
        self.assertEqual(self.ids(places.reports(self.connection, "personal", now=NOW, jobs=self.jobs)),
                         sorted([self.alarm, self.fun, self.stray]))

    def test_a_pull_requests_report_is_personals_unless_its_checkout_is_an_areas(self):
        upsert_repo(self.connection, self.site, remote="git@github.com:example/acme-site.git")
        claimed = Realms.pull_report(self, "https://github.com/example/acme-site/pull/4", "r9")
        own = Realms.pull_report(self, "https://github.com/example/unknown/pull/3", "r10")
        self.plugins(self.ACME)
        ids = self.ids(places.reports(self.connection, "personal", now=NOW, jobs=self.jobs))
        self.assertIn(own, ids)
        self.assertNotIn(claimed, ids)


class RealmIssues(RealmFixture):
    """sd:6164: a realm place's Tasks also lists the operator's open GitHub and Jira issues that /api/issues reads
    (issue sources and the shadow sync), only those of the realm's repos, each with its source; issue Hide (sd:6175)
    marks a row hidden, which the page leaves out until Hidden or All."""

    MINE = {"/repos/acme-site": [
        {"tracker": "jira", "url": "https://example.test/browse/ACME-8", "number": None, "title": "Fix the kit",
         "state": "open", "reason": "filed", "last_seen": "2026-09-06T08:00:00+00:00"},
        {"tracker": "github", "url": "https://github.com/example/acme-site/issues/12", "number": 12, "title": "Crash on start",
         "state": "open", "reason": "assigned", "last_seen": "2026-09-05T08:00:00+00:00"}],
        "/repos/system": [
        {"tracker": "github", "url": "https://github.com/example/system/issues/3", "number": 3, "title": "Not the realm's",
         "state": "open", "reason": "assigned", "last_seen": "2026-09-04T08:00:00+00:00"}]}

    def setUp(self):
        super().setUp()
        with_built_ins(self)
        upsert_repo(self.connection, self.site, remote="git@github.com:example/acme-site.git")
        for number, state in ((30, "open"), (31, "closed")):
            upsert_shadow(self.connection, tracker="github", url=f"https://github.com/example/acme-site/issues/{number}",
                          repo="example/acme-site", number=number, kind="issue", title=f"Site {number}", state=state,
                          reason="filed", filed=True, author="me", closed_at="2026-09-05T10:00:00Z" if state == "closed" else None)
        upsert_shadow(self.connection, tracker="github", url="https://github.com/upstream/tool/issues/5", repo="upstream/tool",
                      number=5, kind="issue", title="Upstream", state="open", reason="filed", filed=True, author="me")
        writes.set_view(self.connection, "issue:jira:acme-8", hidden=True)
        self.connection.commit()

    def doc(self, area="acme"):
        with mock.patch.object(repos, "mine_issues", create=True, return_value=self.MINE):
            return places.tasks(self.connection, area, now=NOW)

    def test_the_realms_open_issues_from_both_trackers_each_with_its_source_and_hidden(self):
        doc = self.doc()
        self.assertEqual([(r["tracker"], r["ref"], r["hidden"]) for r in doc["issues"]],
                         [("Jira", "ACME-8", True), ("GitHub", "#12", False), ("GitHub", "#30", False)])
        self.assertEqual((doc["issues_reason"], doc["issues_store"]), ("", {"available": True, "reason": ""}))
        self.assertEqual(self.ids(doc), [self.acme_item], "the item rows stay as they were")

    def test_off_the_place_counts_no_ticket(self):
        """sd:16363: the count links to Tickets, so with that plugin off the read leaves the issues out."""
        self.assertIn("issues", self.doc())
        v2_plugins.install([])
        doc = self.doc()
        self.assertNotIn("issues", doc)
        self.assertEqual(self.ids(doc), [self.acme_item])

    def test_a_failed_issue_read_is_named_and_an_area_with_no_repos_lists_none(self):
        with mock.patch.object(repos, "mine_issues", create=True, side_effect=sqlite3.OperationalError("database is locked")):
            doc = places.tasks(self.connection, "acme", now=NOW)
        self.assertEqual([r["ref"] for r in doc["issues"]], ["#30"])
        self.assertIn("database is locked", doc["issues_reason"])
        self.assertNotIn("issues", self.doc("home"))


class TheRoutes(BrowserSession):
    def test_sections_js_names_the_realms_only_to_a_signed_in_page(self):
        """sd:5064: the realm labels are the operator's own, so a request without a session gets an empty list."""
        writes.set_setting(self.connection, "dashboard.realms", "realm|work|Work|/repos/example-work/*\n")
        signed = self.request("/ui/sections.js", headers={"Cookie": self.cookie})[2]
        bare = self.request("/ui/sections.js")[2]
        def realms(body):
            return json.loads(re.search(r"^window\.SHELL_REALMS = (.*);$", body, re.M).group(1))
        self.assertEqual(realms(signed), [{"id": "work", "label": "Work", "place": None}])
        self.assertEqual(realms(bare), [])
        self.assertNotIn("example-work", signed, "a glob is a path; the page needs only the id and label")

    def test_a_realm_with_a_family_of_its_id_carries_its_icon_as_place(self):
        """sd:5663: the rail lists a realm place only when its realm and family lines both read."""
        writes.set_setting(self.connection, "dashboard.realms", "realm|acme|Acme|/repos/acme-*\nrealm|lab|Lab|/repos/lab\n")
        writes.set_setting(self.connection, "dashboard.report_families", "family|acme|Acme|map|acme-nightly\n")
        body = self.request("/ui/sections.js", headers={"Cookie": self.cookie})[2]
        realms = json.loads(re.search(r"^window\.SHELL_REALMS = (.*);$", body, re.M).group(1))
        self.assertEqual(realms, [{"id": "acme", "label": "Acme", "place": "map"}, {"id": "lab", "label": "Lab", "place": None}])

    def test_a_realm_places_views_are_routes_that_need_a_session(self):
        for view in ("tasks", "briefs", "reports"):
            path = f"/api/place/acme/{view}"
            self.assertEqual(self.request(path)[0], 403, path)
            status, _, body = self.request(path, headers={"Cookie": self.cookie})
            doc = json.loads(body)
            # No realm list and no family list: unknown, with the line to add, never an empty list.
            self.assertEqual((status, doc["area"], doc["state"], doc["rows"]), (200, "acme", "unknown", []), path)
            self.assertIn("add ", doc["reason"], path)
            # Tasks' own All pick or a malformed id is not a realm.
            self.assertEqual(self.request(f"/api/place/all/{view}", headers={"Cookie": self.cookie})[0], 404)
            # sd:15772: Personal is a place of its own, the framework's: what no plugin's area claims. It needs no realm line.
            self.assertEqual(self.request(f"/api/place/personal/{view}")[0], 403, view)
            status, _, body = self.request(f"/api/place/personal/{view}", headers={"Cookie": self.cookie})
            self.assertEqual((status, json.loads(body)["area"]), (200, "personal"), view)
            self.assertEqual(self.request(f"/api/place/Acme/{view}", headers={"Cookie": self.cookie})[0], 404)
        status, _, page = self.request("/places?realm=acme", headers={"Cookie": self.cookie})
        self.assertEqual(status, 200)
        self.assertIn('src="/ui/place.js', page)


class ThePlaceScript(Fixture):
    """places.js on the HOA and Home pages: the switch, and each view reading its own document only when shown."""

    #: The views each page's markup declares: [id, label, api]. HOA's Tasks is drawn by hoa.js, so it reads nothing here.
    VIEWS = {"hoa": [["overview", "Overview", None], ["tasks", "Tasks", None], ["briefs", "Briefs", "/api/hoa/briefs"], ["reports", "Reports", "/api/hoa/reports"],
                     ["votes", "Votes", "/api/hoa/votes"]],
             "home": [["overview", "Overview", None], ["tasks", "Tasks", "/api/home/tasks"], ["briefs", "Briefs", "/api/home/briefs"], ["reports", "Reports", "/api/home/reports"]],
             # A realm place (place.html, sd:6162): every view reads its own document, the Overview too.
             "acme": [[v, v.title(), f"/api/place/acme/{v}"] for v in ("overview", "tasks", "briefs", "reports")]}

    def run_page(self, body, docs, place="hoa", setup="", before=""):
        script = (STAND_IN + MARKUP_JS + "\nconst mk = window.markup.html;\n" + SHELL
                  + f"\nconst DOCS = {json.dumps(docs)}, PLACE = {json.dumps(place)}, VIEWS = {json.dumps(self.VIEWS[place])};\n"
                  + """ANSWER = path => path in DOCS ? DOCS[path] : [404, { error: 'no answer' }];
location.hash = '';
document.body.dataset.place = PLACE;
document.documentElement = { hasAttribute: () => false };
const SECTIONS = VIEWS.map(([v, label, api]) => Object.assign(El('view-' + v), { dataset: Object.assign({ placeView: v, label }, api ? { api } : {}) }));
document.querySelectorAll = sel => sel === '[data-place-view]' ? SECTIONS : [];
const shown = () => SECTIONS.filter(x => !x.hidden).map(x => x.dataset.placeView);
// The shell's view switch (shell.js view:start): the first view shows at load, and each change fires 'shell:view'.
let VIEW = VIEWS[0][0];
window.shell.view = { current: () => VIEW, show: () => true, count: () => {} };
const go = async hash => { VIEW = hash.replace('#view=', ''); document.dispatchEvent(new CustomEvent('shell:view', { detail: { id: VIEW } })); await flush(); };
""" + before + "\n" + COMMANDS_JS + BRIEF_DETAILS_JS + REPORT_DETAILS_JS + TASK_DETAILS_JS + PLACES_JS + "\nvar R = {};\n(async () => { try {\n" + setup + "\n(DOC_LISTENERS['shell:ready'] || []).forEach(f => f());\nawait flush();\n"
                  + body + "\n} catch (e) { OUT.error = String(e) + ' ' + e.stack; } })();\n"
                  + "function run() { OUT.R = R; return JSON.stringify(OUT); }\n")
        result = subprocess.run([OSASCRIPT, "-l", "JavaScript", "-e", script],
                                capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        out = json.loads(result.stdout)
        self.assertIsNone(out["error"])
        return out

    def test_off_an_area_page_draws_no_briefs_view(self):
        """sd:16354: with the Briefs plugin off the view is not one of the page's, its block leaves the page, and nothing reads it."""
        gone = """window.SHELL_PAGES = { Home: '/home' };
SECTIONS.forEach(x => { x.remove = () => SECTIONS.splice(SECTIONS.indexOf(x), 1); });
const some = document.querySelectorAll;
document.querySelectorAll = sel => sel.startsWith('[data-place-view="briefs"]') ? SECTIONS.filter(x => x.dataset.placeView === 'briefs') : some(sel);"""
        out = self.run_page("await go('#view=tasks'); R.views = window.PAGE_VIEWS.map(v => v.id); R.blocks = SECTIONS.map(x => x.dataset.placeView);"
                            " R.shown = shown();", self.docs("home"), place="home", before=gone)
        kept = ["overview", "tasks", "reports"]
        self.assertEqual((out["R"]["views"], out["R"]["blocks"], out["R"]["shown"]), (kept, kept, ["tasks"]))
        self.assertNotIn("/api/home/briefs", out["gets"])

    def docs(self, area="hoa"):
        more = {"tasks": {}, "briefs": {}, "reports": {"jobs": self.jobs}}
        found = {f"/api/{area}/{view}": [200, getattr(places, view)(self.connection, area, now=NOW, **more[view])] for view in more}
        if area == "hoa":  # the area's plugin answers this one, over the core's `vote` rows (sd:16355)
            found["/api/hoa/votes"] = [200, {"read": NOW, "area": area, "state": "read", "reason": "", "repo": self.hoa,
                                            "rows": self.votes()}]
        return found

    def vote(self, key, state, tally=None, **fields):
        columns = {"repo": self.hoa, "key": key, "state": state, "tally": tally and json.dumps(tally), "created_at": NOW, "updated_at": NOW, **fields}
        self.connection.execute(f"INSERT INTO vote ({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))})", tuple(columns.values()))
        self.connection.commit()

    def votes(self):
        """The rows as the hoa plugin's read gives them: open first, then the newest, the tally parsed."""
        rows = self.connection.execute("SELECT * FROM vote ORDER BY (state = 'open') DESC, date DESC, key")
        return [{**dict(row), "tally": row["tally"] and json.loads(row["tally"])} for row in rows]


    # pack sd:8050: HOA's Votes view: Open | All, open votes first, read-only.
    def test_the_votes_view_shows_open_votes_and_all_adds_the_closed_ones_with_each_column(self):
        self.vote("CI-1", "closed", {"Ada": "yes", "Ben": "yes", "Cy": "no"}, date="2026-10-02", topic="Crime policy",
                  motion="Buy the <crime> policy.", type="email vote", moved="Ada", seconded="Ben",
                  votes="Ada, Ben Yes; Cy No", outcome="adopted", source="mail 1")
        self.vote("PG-1", "open", date="2026-09-29", topic="Inventory hours", motion="Approve the hours.", votes="not recorded",
                  outcome="pending: not sent")
        out = self.run_page(self.ACTS + """await go('#view=votes'); R.open = ELS['votes-rows'].html; R.tally = ELS['votes-tally'].html;
seg('votes', 'all'); await flush(); R.all = ELS['votes-rows'].html;""", self.docs())
        r = out["R"]
        self.assertEqual(out["gets"], ["/api/hoa/votes"])
        self.assertIn("PG-1", r["open"])
        self.assertNotIn("CI-1", r["open"])
        self.assertIn('Open <span class="n">1</span>', r["open"])
        self.assertIn('All <span class="n">2</span>', r["open"])
        self.assertLess(r["all"].index("PG-1"), r["all"].index("CI-1"))
        for part in ("Crime policy", "Buy the &lt;crime&gt; policy.", "email vote", "Ada / Ben", "Yes: Ada, Ben", "No: Cy",
                     "adopted", "mail 1", "not recorded", "2026-10-02"):
            self.assertIn(part, r["all"], part)
        self.assertIn('<table class="ledger place-rows" data-toolbar="votes-filters">', r["all"])
        self.assertIn("1 open vote", r["tally"])

    def test_add_and_edit_vote_post_the_fields_and_the_revision_read_and_read_the_view_again(self):
        # pack sd:8058: Add vote posts every field typed with no revision; Edit posts only the fields changed, with the
        # revision the view read, as `sd votes edit --if-revision`. Each reads the view again; a stale edit does too.
        self.vote("PG-1", "open", motion="Approve the hours.", outcome="pending: not sent")
        docs = self.docs()
        docs["/api/hoa/vote"] = [200, {"vote": {}}]
        out = self.run_page(self.ACTS + """await go('#view=votes'); R.rows = ELS['votes-rows'].html;
FIELD_VALUES = { key: 'CI-9', motion: 'Buy the <crime> policy.', outcome: 'adopted', state: '' };
shellRun(cmd('vote.add'), C.get('votes')); await flush(); R.addCli = cmd('vote.add').cli(C.get('votes'), FIELD_VALUES);
FIELD_VALUES = { outcome: 'adopted', state: 'closed' };
shellRun(cmd('vote.edit'), C.get('vote:PG-1')); await flush(); R.editCli = cmd('vote.edit').cli(C.get('vote:PG-1'), FIELD_VALUES);
ANSWER = path => path === '/api/hoa/vote' ? [409, { error: 'vote PG-1 is at revision 2, not 1; read it again' }] : DOCS[path];
shellRun(cmd('vote.edit'), C.get('vote:PG-1')); await flush();""", docs)
        self.assertRegex(out["R"]["rows"], r'(?s)<tr>.*PG-1.*<i data-act="vote.edit"></i></td></tr>')
        self.assertEqual(out["posts"][0][:2], ["/api/hoa/vote", {"key": "CI-9", "revision": None,
                                                                  "fields": {"motion": "Buy the <crime> policy.", "outcome": "adopted"}}])
        self.assertEqual(out["posts"][1][:2], ["/api/hoa/vote", {"key": "PG-1", "revision": 1, "fields": {"outcome": "adopted", "state": "closed"}}])
        self.assertEqual(out["gets"].count("/api/hoa/votes"), 4, "each write did not read the view again")
        self.assertEqual([t["msg"] for t in out["toasts"]][:2], ["Vote added · CI-9", "Vote edited · PG-1"])
        self.assertEqual(out["toasts"][2]["msg"], "PG-1 not changed: vote PG-1 is at revision 2, not 1; read it again")
        self.assertIn("sd votes add 'CI-9' --motion 'Buy the <crime> policy.' --outcome 'adopted' --belongs-to '/repos/hoa'", out["R"]["addCli"])
        self.assertIn("sd votes edit 'PG-1' --if-revision 1 --outcome 'adopted' --state 'closed' --belongs-to '/repos/hoa'", out["R"]["editCli"])

    def test_an_areas_page_writes_to_its_own_plugins_addresses(self):
        """sd:16355: the page's area, not a fixed one, names the routes its votes and its phone line go to."""
        self.VIEWS = {**self.VIEWS, "board": [["overview", "Overview", None], ["votes", "Votes", "/api/board/votes"],
                                              ["phone", "Phone line", "/api/board/phone"]]}
        docs = {"/api/board/votes": [200, {"read": NOW, "area": "board", "state": "read", "reason": "", "rows": [], "repo": "/repos/board"}],
                "/api/board/vote": [200, {"vote": {}}], "/api/board/phone": [200, PHONE_ONE],
                "/api/board/phone/plan": [200, {"revision": PHONE_ONE["revision"], "output": ""}]}
        out = self.run_page(self.ACTS + """await go('#view=votes'); FIELD_VALUES = { key: 'CI-9', motion: 'Buy it.', state: '' };
R.sends = cmd('vote.add').sends(C.get('votes'));
shellRun(cmd('vote.add'), C.get('votes')); await flush();
await go('#view=phone'); shellRun(cmd('phone.plan'), C.get('phone')); await flush();""", docs, place="board")
        self.assertEqual([post[0] for post in out["posts"]], ["/api/board/vote", "/api/board/phone/plan"])
        self.assertEqual(out["R"]["sends"], "POST /api/board/vote")

    def test_the_phone_line_view_names_members_and_redeploys_only_after_its_plan(self):
        # sd:9763: the rosters with names in ring order; Edit posts the roster typed with the revision read; Redeploy is
        # off until Plan redeploy ran at this read, then asks first and posts that plan's revision with confirm.
        doc = PHONE_TWO
        self.VIEWS = {**self.VIEWS, "hoa": [*self.VIEWS["hoa"], ["phone", "Phone line", "/api/hoa/phone"]]}
        docs = {**self.docs(), "/api/hoa/phone": [200, doc], "/api/hoa/phone/roster": [200, {"revision": "r"}],
                "/api/hoa/phone/plan": [200, {"revision": doc["revision"], "output": "update: LEAK_ROSTER"}],
                "/api/hoa/phone/redeploy": [200, {"said": "Phone line redeployed"}]}
        out = self.run_page(self.ACTS + """await go('#view=phone'); R.rows = ELS['phone-rows'].html;
R.leakForm = cmd('phone.edit').fields(C.get('phone:LEAK'))[0].value;
shellRun(cmd('phone.redeploy'), C.get('phone')); await flush();
FIELD_VALUES = { members: 'Cy Example, +17205550199\\nAda Example, +13035550100' };
shellRun(cmd('phone.edit'), C.get('phone:BOARD')); await flush();
shellRun(cmd('phone.plan'), C.get('phone')); await flush();
R.consequence = cmd('phone.redeploy').consequence(C.get('phone'));
shellRun(cmd('phone.redeploy'), C.get('phone')); await flush();""", docs)
        r = out["R"]
        self.assertIn("Ada &lt;Example&gt; <code>+13035550100</code>", r["rows"])
        self.assertLess(r["rows"].index("+13035550101"), r["rows"].index("+13035550100"), "week 1 rings the second first")
        # sd:11083: BOARD_ROSTER and ARC_ROSTER are not in the file, so Twilio keeps ringing its own: not "no one".
        self.assertNotIn("straight to voicemail", r["rows"])
        self.assertIn("not in the env file: the live line rings the ARC_ROSTER Twilio holds", r["rows"])
        self.assertEqual(out["toasts"][0]["msg"], "off: run Plan redeploy first, at this read")
        self.assertEqual(out["posts"][0][:2], ["/api/hoa/phone/roster", {"group": "BOARD", "revision": doc["revision"], "members": [
            {"name": "Cy Example", "number": "+17205550199"}, {"name": "Ada Example", "number": "+13035550100"}]}])
        self.assertEqual([p[0] for p in out["posts"][1:]], ["/api/hoa/phone/plan", "/api/hoa/phone/redeploy"])
        self.assertEqual(out["posts"][2][1], {"revision": doc["revision"], "confirm": True})
        self.assertIn("phone.redeploy", out["confirms"])
        self.assertIn("update: LEAK_ROSTER", r["consequence"])
        self.assertEqual(r["leakForm"], "Ada <Example>, +13035550100\n+13035550101", "an unnamed member is its number alone")

    def test_j_and_k_walk_each_row_once_where_the_page_and_a_view_both_list_it(self):
        # sd:11135: a place table is .ledger and .place-rows, so HOA's own rows and the view's listed each row twice,
        # and j on the last roster wrapped to the first.
        out = self.run_page("""const rows = [1, 2, 3].map(i => ({ dataset: { id: `phone:${i}` } }));
document.querySelectorAll = sel => sel === '.ledger tbody tr[data-id]' || sel === '.place-rows tbody tr[data-id]' ? rows : [];
R.ids = [...window.PAGE_LIST.rows()].map(el => el.dataset.id);""", self.docs(),
                            before="window.PAGE_LIST = { rows: () => document.querySelectorAll('.ledger tbody tr[data-id]') };")
        self.assertEqual(out["R"]["ids"], ["phone:1", "phone:2", "phone:3"])

    def test_a_redeploy_with_no_clear_answer_says_the_line_may_have_changed(self):
        # sd:9763 round 5: a 504 (deploy.py ran past its limit) or a 502 (it exited after writing some variables) may
        # have changed Twilio's line. The toast says so, never "not changed", and the plan stays in that unknown state:
        # Redeploy is off until the line is checked and planned again, so no blind second deploy.
        doc = PHONE_ONE
        self.VIEWS = {**self.VIEWS, "hoa": [*self.VIEWS["hoa"], ["phone", "Phone line", "/api/hoa/phone"]]}
        for status in (504, 502):
            with self.subTest(status=status):
                docs = {**self.docs(), "/api/hoa/phone": [200, doc],
                        "/api/hoa/phone/plan": [200, {"revision": doc["revision"], "output": "update: LEAK_ROSTER"}],
                        "/api/hoa/phone/redeploy": [status, {"error": "deploy.py ran past 120 s; it may have deployed."}]}
                out = self.run_page(self.ACTS + """await go('#view=phone');
shellRun(cmd('phone.plan'), C.get('phone')); await flush();
shellRun(cmd('phone.redeploy'), C.get('phone')); await flush();
R.when = cmd('phone.redeploy').when(C.get('phone'));""", docs)
                said = out["toasts"][-1]["msg"]
                self.assertNotIn("not changed", said)
                self.assertIn("may have changed", said)
                self.assertIn("check", said)
                self.assertIn("may have changed", out["R"]["when"])

    def test_a_failed_phone_step_after_a_plan_leaves_no_plan_to_redeploy(self):
        # sd:9763 review: class, a plan still offered for a live Redeploy after a later step failed. Instances: a failed
        # dry run (its plan was never shown), a failed Edit (the file may have changed), and a refused Redeploy (its 4xx
        # says the plan no longer holds). Each leaves Redeploy off until Plan runs again.
        doc = PHONE_ONE
        self.VIEWS = {**self.VIEWS, "hoa": [*self.VIEWS["hoa"], ["phone", "Phone line", "/api/hoa/phone"]]}
        steps = {"plan": ("/api/hoa/phone/plan", "shellRun(cmd('phone.plan'), C.get('phone'));"),
                 "edit": ("/api/hoa/phone/roster", "FIELD_VALUES = { members: '+13035550100' }; shellRun(cmd('phone.edit'), C.get('phone:LEAK'));"),
                 "redeploy": ("/api/hoa/phone/redeploy", "shellRun(cmd('phone.redeploy'), C.get('phone'));")}
        for name, (path, act) in steps.items():
            with self.subTest(step=name):
                docs = {**self.docs(), "/api/hoa/phone": [200, doc],
                        "/api/hoa/phone/plan": [200, {"revision": doc["revision"], "output": "update: LEAK_ROSTER"}]}
                out = self.run_page(self.ACTS + f"""await go('#view=phone');
shellRun(cmd('phone.plan'), C.get('phone')); await flush();
R.before = cmd('phone.redeploy').when(C.get('phone'));
ANSWER = p => p === {json.dumps(path)} ? [{502 if name == "plan" else 500 if name == "edit" else 400}, {{ error: 'refused' }}] : DOCS[p];
{act} await flush();
R.after = cmd('phone.redeploy').when(C.get('phone'));""", docs)
                self.assertIs(out["R"]["before"], True)
                self.assertEqual(out["R"]["after"], "run Plan redeploy first, at this read")

    def test_editing_one_vote_field_leaves_another_fields_stored_lines_alone(self):
        # pack sd:8058 review: an <input> drops newlines, so a multiline motion read back changed and an outcome edit
        # posted the motion stripped too. The form shows each text field as the browser would, then Edit posts only the
        # field typed.
        self.vote("PG-1", "open", motion="Approve the hours.\nSecond line.", notes="a\nb", outcome="pending: not sent")
        docs = self.docs()
        docs["/api/hoa/vote"] = [200, {"vote": {}}]
        out = self.run_page("""await go('#view=votes');
const c = cmd('vote.edit'), o = C.get('vote:PG-1');
FIELD_VALUES = Object.fromEntries(c.fields(o).map(f => [f.name, f.multiline ? f.value : String(f.value || '').replace(/[\\r\\n]/g, '')]));
FIELD_VALUES.outcome = 'adopted';
R.multi = c.fields(o).filter(f => f.multiline).map(f => f.name);
shellRun(c, o); await flush();""", docs)
        self.assertEqual(out["posts"][0][:2], ["/api/hoa/vote", {"key": "PG-1", "revision": 1, "fields": {"outcome": "adopted"}}])
        self.assertEqual(out["R"]["multi"], ["topic", "motion", "type", "moved", "seconded", "votes", "outcome", "follow_up", "source", "notes"])

    def test_no_vote_and_no_open_vote_say_which(self):
        out = self.run_page("await go('#view=votes'); R.none = ELS['votes-rows'].html;", self.docs())
        self.assertIn("No vote is recorded for this checkout.", out["R"]["none"])
        self.vote("CI-1", "closed", outcome="adopted")
        out = self.run_page("await go('#view=votes'); R.closed = ELS['votes-rows'].html;", self.docs())
        self.assertIn("No open vote. All lists the 1 closed vote.", out["R"]["closed"])

    def test_a_click_on_a_row_opens_what_its_link_opens(self):
        # sd:5481: a row opens its page with its Details; a click on the link itself or with a modifier is the browser's.
        out = self.run_page("""R.went = []; location.assign = h => R.went.push(h); globalThis.getSelection = () => ({ toString: () => '' });
const tr = { querySelector: () => ({ href: '/tasks?row=5' }) };
const click = (onLink, more = {}) => (DOC_LISTENERS['click'] || []).forEach(f => f(Object.assign({ button: 0, target: { closest: sel => sel === '.place-rows tbody tr' ? tr : onLink ? {} : null } }, more)));
click(false); click(true); click(false, { metaKey: true });""", self.docs())
        self.assertEqual(out["R"]["went"], ["/tasks?row=5"])

    #: A Briefs row as the click handler sees it: its id, and the link the row used to follow.
    BRIEF_CLICK = """const clickRow = id => { const tr = { dataset: { id }, querySelector: () => ({ href: '/briefs?row=' + encodeURIComponent(id) }) };
  (DOC_LISTENERS['click'] || []).forEach(f => f({ button: 0, target: { closest: sel => sel === '.place-rows tbody tr' ? tr : null } })); };
R.went = []; location.assign = h => R.went.push(h); globalThis.getSelection = () => ({ toString: () => '' });
R.panes = []; window.shell.openPane = p => R.panes.push(p);
"""

    def test_a_briefs_row_shows_its_details_in_the_pane_and_the_page_stays(self):
        # sd:5620: a Briefs row on HOA or Home fills Details with the Briefs page's own Details and commands, rather than
        # opening Briefs; a link in Details still opens it there.
        for place, stem in (("hoa", "2026-09-05 - Board Notes"), ("home", "2026-09-05 - Fun Events Nightly")):
            out = self.run_page(self.BRIEF_CLICK + f"""await go('#view=briefs'); R.rows = ELS['briefs-rows'].html;
clickRow({json.dumps(stem)}); await flush();
R.det = document.getElementById('details').html || ''; R.reg = REG.map(c => c.id); R.obj = (C.get({json.dumps(stem)}) || {{}}).type;""", self.docs(place), place=place)
            r = out["R"]
            self.assertEqual(r["went"], [], place)
            self.assertEqual(r["panes"], ["tab-details"], place)
            self.assertIn(f'<tr data-id="{stem}" aria-selected="false">', r["rows"], place)
            self.assertIn("Brief · ", r["det"], place)
            self.assertIn(f"<h2>{stem}</h2>", r["det"], place)
            self.assertIn(f'href="/briefs?row={stem.replace(" ", "%20")}"', r["det"], place)
            self.assertEqual(r["obj"], "brief", place)
            for command in ("brief.read", "brief.task", "brief.adversarial-review", "brief.publish"):
                self.assertIn(command, r["reg"], place)
            self.assertNotIn("brief.open", r["reg"], place)  # sd:11255: no vault copy to open

    def test_j_k_and_enter_walk_the_briefs_rows_through_the_shells_list(self):
        # sd:5620: the shell's grammar (shell.js walk): j / k select a row, Details follows without opening the pane, and
        # Enter (shell:open) opens it.
        board, digest = "2026-09-05 - Board Notes", "2026-09-05 - HOA Morning Digest"
        out = self.run_page(self.BRIEF_CLICK + f"""await go('#view=briefs');
window.PAGE_LIST.select({json.dumps(digest)}); await flush();
R.cur = window.PAGE_LIST.current(); R.det = ELS.details.html || ''; R.quiet = R.panes.slice();
open({json.dumps(board)}); await flush(); R.cur2 = window.PAGE_LIST.current(); R.det2 = ELS.details.html || '';""", self.docs())
        r = out["R"]
        self.assertEqual((r["cur"], r["quiet"]), (digest, []))
        self.assertIn(f"<h2>{digest}</h2>", r["det"])
        self.assertEqual((r["cur2"], r["panes"]), (board, ["tab-details"]))
        self.assertIn(f"<h2>{board}</h2>", r["det2"])

    def test_a_reports_row_shows_the_reports_pages_details_in_the_pane_and_the_page_stays(self):
        # sd:5636: a Reports row on HOA or Home fills Details with the Reports page's own Details and commands, rather than
        # opening Reports; a link in Details still opens it there.
        for place, n, job in (("hoa", self.alarm, "hoa-mission-alarms"), ("home", self.fun, "fun-events-nightly")):
            out = self.run_page(self.BRIEF_CLICK + f"""await go('#view=reports'); R.rows = ELS['reports-rows'].html;
clickRow('r{n}'); await flush();
R.det = ELS.details.html || ''; R.reg = REG.map(c => c.id); R.obj = (C.get('r{n}') || {{}}).type; R.job = (C.get('job:{job}') || {{}}).type;""", self.docs(place), place=place)
            r = out["R"]
            self.assertEqual(r["went"], [], place)
            self.assertEqual(r["panes"], ["tab-details"], place)
            self.assertIn(f'<tr data-id="r{n}" aria-selected="false">', r["rows"], place)
            self.assertIn(f"Database report #{n} · ", r["det"], place)
            for part in ("<h3>Report source</h3>", "<h3>Last 7 days</h3>", "Since the previous report", f"<h3>Job · {job}</h3>",
                         f'href="/jobs?row=r{n}#view=reports"'):
                self.assertIn(part, r["det"], place)
            self.assertEqual((r["obj"], r["job"]), ("report", "report-job"), place)
            for command in ("report.ack", "report.resolve", "report.show", "report.log", "report.task", "report.fix", "report-job.retry"):
                self.assertIn(command, r["reg"], place)

    def test_off_jobs_a_reports_details_link_no_jobs_page(self):
        """sd:16360: the area keeps its reports with their commands; "Open on Jobs" would open a 404."""
        body = self.BRIEF_CLICK + f"await go('#view=reports'); clickRow('r{self.alarm}'); await flush(); R.det = ELS.details.html || ''; R.reg = REG.map(c => c.id);"
        r = self.run_page(body, self.docs("hoa"), place="hoa", before="window.SHELL_PAGES = { Briefs: '/briefs', Decide: '/decide', Tickets: '/issues' };")["R"]
        self.assertIn(f"Database report #{self.alarm} · ", r["det"])
        self.assertNotIn("/jobs", r["det"])
        self.assertIn("report.ack", r["reg"])

    def test_a_reports_run_now_is_its_own_beside_hoas_source_jobs(self):
        # sd:5636: HOA's source rows are 'job' objects with HOA's own Run now (hoa.js, jobs.retry); a report's job is another
        # type, so neither page's Run now runs on the other's object, and a report's posts its job's retry route.
        setup = "C.register({ id: 'jobs.retry', on: 'job', run: () => { throw new Error('HOA source handler'); } });"
        docs = self.docs()
        docs["/api/jobs/hoa-mission-alarms/retry"] = [200, {"answered": True}]
        out = self.run_page(self.BRIEF_CLICK + f"""await go('#view=reports'); clickRow('r{self.alarm}'); await flush();
R.ids = REG.map(c => c.id); const job = C.get('job:hoa-mission-alarms');
R.on = REG.filter(c => c.on === job.type).map(c => c.id);
shellRun(cmd('report-job.retry'), job); await flush();""", docs, setup=setup)
        r = out["R"]
        self.assertEqual(len(r["ids"]), len(set(r["ids"])), "each command id is registered once")
        self.assertEqual(r["on"], ["report-job.retry"])
        self.assertEqual([p[0] for p in out["posts"]], ["/api/jobs/hoa-mission-alarms/retry"])

    def test_a_reread_that_fails_keeps_the_report_selected_and_says_it_is_not_known(self):
        # sd:5636: a failed read is unknown, not "gone": Details say why, no command runs (its pick is dropped, as read.js
        # drops one), and the next read selects it again.
        out = self.run_page(self.BRIEF_CLICK + f"""await go('#view=reports'); clickRow('r{self.fun}'); await flush();
R.unpicked = []; C.pick = id => R.unpicked.push(id); document.dispatchEvent(new CustomEvent('shell:picked', {{ detail: ['r{self.fun}'] }}));
const ok = DOCS['/api/home/reports']; DOCS['/api/home/reports'] = [503, {{ error: 'store busy' }}];
await window.places.reread('reports'); await flush(); R.det = ELS.details.html || ''; R.cur = window.PAGE_LIST.current(); R.type = C.get('r{self.fun}').type;
DOCS['/api/home/reports'] = ok; await window.places.reread('reports'); await flush(); R.det2 = ELS.details.html || ''; R.type2 = C.get('r{self.fun}').type;""", self.docs("home"), place="home")
        r = out["R"]
        self.assertIn("The reports were not read again, so the selected row is not known: /api/home/reports did not answer", r["det"])
        self.assertEqual((r["cur"], r["type"], r["type2"], r["unpicked"]), (f"r{self.fun}", "not listed", "report", [f"r{self.fun}"]))
        self.assertIn(f"Database report #{self.fun} · ", r["det2"])

    def test_acknowledge_in_a_reports_details_posts_the_reports_route_and_reads_the_view_again(self):
        # sd:5636: the command is the Reports page's (report-details.js), with the report's revision; the view reads again,
        # and Details show the report as the new read lists it. (HOA's alarm report waits on its followup: Acknowledge is off.)
        docs = self.docs("home")
        revision = docs["/api/home/reports"][1]["details"]["reports"][0]["revision"]
        docs[f"/api/reports/{self.fun}/acknowledge"] = [200, {"revision": "after-ack"}]
        out = self.run_page(self.BRIEF_CLICK + f"""await go('#view=reports'); clickRow('r{self.fun}'); await flush();
shellRun(cmd('report.ack'), C.get('r{self.fun}')); await flush(); R.det = ELS.details.html || '';""", docs, place="home")
        self.assertEqual(out["posts"], [[f"/api/reports/{self.fun}/acknowledge", {"revision": revision}, 64]])
        self.assertEqual(out["gets"], ["/api/home/reports", "/api/home/reports"])
        self.assertEqual(out["toasts"][-1]["msg"], f"Acknowledged · #{self.fun}")
        self.assertIn(f"Database report #{self.fun} · ", out["R"]["det"])

    def test_a_failed_fix_launch_in_a_reports_details_reads_the_view_again(self):
        # pack sd:7783: a failed launch (5xx) notes its cause on the report, so the revision the view holds moved; the
        # view reads again, or the next Fix is refused stale. A refusal that wrote nothing (400) reads nothing.
        for status, reads in ((503, 2), (400, 1)):
            docs = self.docs("home")
            docs[f"/api/sessions/items/{self.fun}/fix"] = [status, {"error": "Fix failed: herdr.sh launch: session sd is not running."}]
            out = self.run_page(self.BRIEF_CLICK + f"""await go('#view=reports'); clickRow('r{self.fun}'); await flush();
shellRun(cmd('report.fix'), C.get('r{self.fun}')); await flush(); await flush();""", docs, place="home")
            self.assertEqual([p[0] for p in out["posts"]], [f"/api/sessions/items/{self.fun}/fix"], status)
            self.assertEqual(out["gets"], ["/api/home/reports"] * reads, status)

    def task_docs(self):
        docs = self.docs("home")
        docs[f"/api/tasks/{self.home_item}"] = [200, tasks_screen.details(self.connection, self.home_item, now=NOW)]
        return docs

    def test_a_tasks_row_shows_the_tasks_pages_details_in_the_pane_and_the_page_stays(self):
        # sd:5635: a Tasks row on Home fills Details with the Tasks page's own Details and commands, rather than opening
        # Tasks; a link in Details still opens it there. HOA's Tasks rows are hoa.js's, which attaches it itself (sd:5671).
        n = self.home_item
        out = self.run_page(self.BRIEF_CLICK + f"""await go('#view=tasks'); R.rows = ELS['tasks-rows'].html;
clickRow('{n}'); await flush();
R.det = ELS.details.html || ''; R.reg = REG.map(c => c.id); R.obj = (C.get('{n}') || {{}}).type; R.cur = window.PAGE_LIST.current();""",
                            self.task_docs(), place="home")
        r = out["R"]
        self.assertEqual((r["went"], r["panes"], r["cur"], r["obj"]), ([], ["tab-details"], str(n), "item"))
        self.assertIn(f'<tr data-id="{n}" aria-selected="false">', r["rows"])
        self.assertIn(f"/api/tasks/{n}", out["gets"])
        for part in ("<h2>Clean the gutters</h2>", '<dl class="fields">', f"<dd>#{n}</dd>", '<select id="det-status" class="fld">',
                     "<h3>Status history", f'href="/items/{n}">Open #{n}</a>', "from /api/home/tasks."):
            self.assertIn(part, r["det"])
        for command in ("item.status.done", "item.edit", "item.note"):
            self.assertIn(command, r["reg"])
        hoa = self.run_page("await go('#view=tasks'); R.reg = REG.map(c => c.id);", self.docs())
        self.assertEqual([c for c in hoa["R"]["reg"] if c.startswith("item.")], [])

    def test_a_status_move_in_a_tasks_details_posts_the_item_route_and_reads_the_view_again(self):
        # sd:5635: the move is the Tasks page's (task-details.js), with the row's revision; the view reads again.
        n, docs = self.home_item, self.task_docs()
        row = docs["/api/home/tasks"][1]["rows"][0]
        to = next(s for s in row["allowed"] if s != row["status"])
        docs[f"/api/items/{n}/status"] = [200, {"revision": "after-move", "item": {"status": to, "priority": row["priority"], "due": row["due"],
                                                                                    "recurrence": row["recurrence"], "title": row["title"]}}]
        out = self.run_page(self.BRIEF_CLICK + f"""await go('#view=tasks'); clickRow('{n}'); await flush();
shellRun(cmd('item.status.{to}'), C.get('{n}')); await flush(); R.det = ELS.details.html || '';""", docs, place="home")
        self.assertEqual([p[:2] for p in out["posts"]], [[f"/api/items/{n}/status", {"status": to, "revision": row["revision"]}]])
        self.assertEqual(out["gets"].count("/api/home/tasks"), 2)
        self.assertIn("<h2>Clean the gutters</h2>", out["R"]["det"])

    #: sd:5752: each row's act cell names its primary command, as shell.js's rowActions picks it (the first live one whose
    #: primary holds); a click on a filter bar segment; shell.url's writes.
    ACTS = """C.rowActions = id => { const o = C.get(id), p = o && REG.find(c => c.on === o.type && (!c.when || c.when(o) === true) && c.primary?.(o));
  return mk`<i data-act="${p ? p.id : ''}"></i>`; };
const seg = (f, v) => (DOC_LISTENERS['click'] || []).forEach(h => h({ button: 0, target: { closest: sel => sel === '.place-view[data-api] [data-f]' ? { dataset: { f, v } } : null } }));
R.urls = []; window.shell.url = q => R.urls.push(String(q));
"""

    def acked_docs(self):
        """Home's documents with one done task and the fun report acknowledged."""
        self.swept = self.item("Swept the porch", kind="task", status="done", fields={"area": "home"})
        reporting.acknowledge(self.connection, self.fun, expected_revision=workflow.item_state(self.connection, self.fun)["revision"], who="test")
        self.open_report = report(self, "fun-events-nightly", "r4")
        return self.docs("home")

    def test_tasks_and_reports_show_their_open_rows_and_all_shows_every_row_kept_in_the_url(self):
        # sd:5752: Open is the default; All adds the week's done tasks or the acknowledged reports, and the URL keeps it.
        docs = self.acked_docs()
        out = self.run_page(self.ACTS + """await go('#view=tasks'); R.open = ELS['tasks-rows'].html;
seg('tasks', 'all'); await flush(); R.all = ELS['tasks-rows'].html; R.gets = OUT.gets.slice();
seg('tasks', 'open'); await flush(); R.back = ELS['tasks-rows'].html;
await go('#view=reports'); R.reports = ELS['reports-rows'].html; seg('reports', 'all'); await flush(); R.reportsAll = ELS['reports-rows'].html;""",
                            docs, place="home")
        r = out["R"]
        def row(n):
            return f'<tr data-id="{n}" '
        self.assertEqual([row(self.home_item) in r["open"], row(self.swept) in r["open"]], [True, False])
        self.assertIn('data-f="tasks" data-v="open" aria-pressed="true"', r["open"])
        self.assertIn('Open <span class="n">1</span>', r["open"])
        self.assertIn('All <span class="n">2</span>', r["open"])
        self.assertEqual([row(self.home_item) in r["all"], row(self.swept) in r["all"]], [True, True])
        self.assertEqual(r["gets"], ["/api/home/tasks"], "a filter draws the read it has; it reads nothing")
        self.assertNotIn(row(self.swept), r["back"])
        self.assertEqual([row(f"r{self.open_report}") in r["reports"], row(f"r{self.fun}") in r["reports"]], [True, False])
        self.assertEqual([row(f"r{self.open_report}") in r["reportsAll"], row(f"r{self.fun}") in r["reportsAll"]], [True, True])
        self.assertEqual(r["urls"], ["tasks=all", "", "reports=all"])
        # A page opened with ?tasks=all shows All at once.
        out = self.run_page("await go('#view=tasks'); R.tasks = ELS['tasks-rows'].html;", docs, place="home",
                            before="location.search = '?tasks=all';")
        self.assertIn(row(self.swept), out["R"]["tasks"])
        self.assertIn('data-f="tasks" data-v="all" aria-pressed="true"', out["R"]["tasks"])

    def test_each_views_table_puts_its_column_filter_in_the_open_all_row(self):
        # pack sd:7210: one filter row per view. The table names the Open | All row as its toolbar, so the shell's column
        # filter joins that row (shell.js tapply), as HOA's Tasks; a .fbar there took the row's full width and pushed it under.
        out = self.run_page(self.ACTS + """await go('#view=tasks'); R.tasks = ELS['tasks-rows'].html;
await go('#view=briefs'); R.briefs = ELS['briefs-rows'].html; await go('#view=reports'); R.reports = ELS['reports-rows'].html;""",
                            self.acked_docs(), place="home")
        for view in ("tasks", "briefs", "reports"):
            html = out["R"][view]
            self.assertIn(f'<div class="filters toolbar-2" id="{view}-filters" role="group" aria-label="Filters">'
                          f'<div class="fseg" role="group" aria-label="Shown"><button type="button" data-f="{view}" data-v="open"', html, view)
            self.assertIn(f'<table class="ledger place-rows" data-toolbar="{view}-filters">', html, view)
            self.assertNotIn('class="fbar"', html, view)

    def test_a_tasks_due_cell_and_a_reports_when_cell_are_date_cells(self):
        # sd:6185: shell.css's date-cell rule keeps them on one line; the Due cell carries its class too.
        out = self.run_page("await go('#view=tasks'); R.tasks = ELS['tasks-rows'].html; "
                            "await go('#view=reports'); R.reports = ELS['reports-rows'].html;", self.acked_docs(), place="home")
        self.assertIn('<td class="hide-sm due">', out["R"]["tasks"])
        self.assertIn('<td class="when">', out["R"]["reports"])

    def test_each_tasks_and_reports_rows_primary_act_is_its_acknowledge(self):
        # sd:5752: a task's Done (task-details.js' own move), whatever its status, and a report's Acknowledge (report.ack).
        docs = self.acked_docs()
        out = self.run_page(self.ACTS + """await go('#view=tasks'); R.tasks = ELS['tasks-rows'].html;
await go('#view=reports'); R.reports = ELS['reports-rows'].html;""", docs, place="home")
        r = out["R"]
        self.assertIn('<td class="what"><button type="button">Clean the gutters</button></td>', r["tasks"])
        self.assertRegex(r["tasks"], rf'(?s)<tr data-id="{self.home_item}" .*?<i data-act="item.status.done"></i></td></tr>')
        self.assertRegex(r["reports"], rf'(?s)<tr data-id="r{self.open_report}" .*?<i data-act="report.ack"></i></td></tr>')
        self.assertIn('<th scope="col" class=""><span class="sr">Actions</span></th>', r["tasks"])

    def test_done_moves_a_task_out_of_open_and_undo_brings_it_back(self):
        # sd:5752: Done is the Tasks page's move, with its Undo; the view reads again after each, and Open follows the read.
        n, docs = self.home_item, self.docs("home")
        row = docs["/api/home/tasks"][1]["rows"][0]
        state = workflow.item_state(self.connection, n)
        moved = workflow.change_status(self.connection, n, "done", expected_revision=state["revision"], who="test")
        done_doc = places.tasks(self.connection, "home", now=NOW)
        docs[f"/api/items/{n}/status"] = [200, {"revision": moved["revision"], "item": {"status": "done", "priority": row["priority"],
                                                                                         "due": row["due"], "recurrence": row["recurrence"], "title": row["title"]}}]
        out = self.run_page(self.ACTS + f"""const open = DOCS['/api/home/tasks'];
await go('#view=tasks'); R.before = ELS['tasks-rows'].html;
DOCS['/api/home/tasks'] = {json.dumps([200, done_doc])};
shellRun(cmd('item.status.done'), C.get('{n}')); await flush(); R.after = ELS['tasks-rows'].html;
DOCS['/api/home/tasks'] = open; lastUndo().undo(); await flush(); R.undone = ELS['tasks-rows'].html;""", docs, place="home")
        r, mark = out["R"], f'<tr data-id="{n}" '
        self.assertEqual([mark in r["before"], mark in r["after"], mark in r["undone"]], [True, False, True])
        self.assertEqual([p[1]["status"] for p in out["posts"]], ["done", row["status"]])
        self.assertIn('All <span class="n">1</span>', r["after"])

    def seen_docs(self):
        """HOA's documents with Board Notes marked read, the way Briefs' Mark read writes it."""
        routine_briefs.mark_read(self.connection, [self.hoa_brief], who="test")
        return self.docs("hoa")

    def test_briefs_show_the_new_and_all_adds_the_read_kept_in_the_url(self):
        # Open is the briefs no read mark holds (fields.read, sd:11229); All adds the read ones, and ?briefs=all keeps it.
        docs, seen, unseen = self.seen_docs(), "2026-09-05 - Board Notes", "2026-09-05 - HOA Morning Digest"
        out = self.run_page(self.ACTS + """await go('#view=briefs'); R.open = ELS['briefs-rows'].html;
seg('briefs', 'all'); await flush(); R.all = ELS['briefs-rows'].html;""", docs)
        r, row = out["R"], lambda stem: f'<tr data-id="{stem}" '
        self.assertEqual([row(unseen) in r["open"], row(seen) in r["open"]], [True, False])
        self.assertIn('data-f="briefs" data-v="open" aria-pressed="true"', r["open"])
        self.assertEqual([row(unseen) in r["all"], row(seen) in r["all"]], [True, True])
        self.assertEqual(r["urls"], ["briefs=all"])
        out = self.run_page("await go('#view=briefs'); R.briefs = ELS['briefs-rows'].html;", docs, before="location.search = '?briefs=all';")
        self.assertIn(row(seen), out["R"]["briefs"])

    def test_mark_read_is_a_briefs_row_act_and_posts_the_one_read_mark(self):
        # Class pass of sd:11229: Seen wrote Today's snooze, so Briefs still showed the brief new. Mark read writes the
        # brief's fields.read, the mark every brief view reads; the view reads again after it.
        docs, stem = self.docs("hoa"), "2026-09-05 - HOA Morning Digest"
        row = next(r for r in docs["/api/hoa/briefs"][1]["rows"] if r["id"] == stem)
        docs["/api/briefs/read"] = [200, {"marked": [row["item"]], "already": []}]
        out = self.run_page(self.ACTS + f"""await go('#view=briefs'); R.rows = ELS['briefs-rows'].html; const reads = OUT.gets.length;
R.cmds = REG.filter(c => c.on === 'brief').map(c => c.id);
shellRun(cmd('brief.mark-read'), C.get({json.dumps(stem)})); await flush(); R.reads = OUT.gets.length - reads;""", docs)
        r = out["R"]
        self.assertIn("brief.mark-read", r["cmds"])
        self.assertFalse({"brief.seen", "brief.unseen"} & set(r["cmds"]))
        self.assertEqual(len(row["sha256"]), 64)
        self.assertEqual([p[:2] for p in out["posts"]], [["/api/briefs/read", {"items": [{"item": row["item"], "sha256": row["sha256"]}]}]])
        self.assertEqual(r["reads"], 1)

    def test_a_bulk_mark_read_reads_the_view_again_once_after_the_group(self):
        # pack sd:7852: each row's mark read the view again as it landed, so a bulk mark of N briefs started N reads.
        docs, stem = self.docs("hoa"), "2026-09-05 - HOA Morning Digest"
        docs["/api/briefs/read"] = [200, {"marked": [], "already": []}]
        out = self.run_page(self.ACTS + f"""await go('#view=briefs'); const o = C.get({json.dumps(stem)}), reads = OUT.gets.length;
C.runBulk(cmd('brief.mark-read'), [o, o, o, o, o, o]); await flush(); R.reads = OUT.gets.length - reads;""", docs)
        self.assertEqual(len(out["posts"]), 6)
        self.assertEqual(out["R"]["reads"], 1)

    def test_the_overview_reads_no_view_and_each_view_reads_its_own_document_when_shown(self):
        out = self.run_page("""R.first = shown(); R.gets0 = OUT.gets.slice();
await go('#view=tasks'); R.second = shown(); R.gets1 = OUT.gets.slice();
await go('#view=reports'); R.reports = ELS['reports-rows'].html; R.third = shown();""", self.docs())
        r = out["R"]
        self.assertEqual([r["gets0"], r["first"], r["second"], r["gets1"], r["third"]], [[], ["overview"], ["tasks"], [], ["reports"]])
        self.assertEqual(out["gets"], ["/api/hoa/reports"])
        self.assertIn(f'<tr data-id="r{self.alarm}" aria-selected="false">', r["reports"])

    def test_a_view_of_panels_reads_each_panel_when_it_shows_and_read_again_reads_them_all(self):
        """sd:11195: HOA's Board view holds three panels, Board votes, Briefs and Reports, each with its own read; the
        view read only a document of its own, so none of the three read."""
        before = """const panel = (id, api) => Object.assign(El(id + '-panel'), { dataset: { placePanel: id, api } });
const BOARD = [panel('votes', '/api/hoa/votes'), panel('briefs', '/api/hoa/briefs'), panel('reports', '/api/hoa/reports')];
SECTIONS.length = 0;
SECTIONS.push(Object.assign(El('view-now'), { dataset: { placeView: 'now', label: 'Now' } }),
  Object.assign(El('view-board'), { dataset: { placeView: 'board', label: 'Board' }, querySelectorAll: s => s === '[data-place-panel]' ? BOARD : [] }));
VIEW = 'now';"""
        out = self.run_page("""R.views = window.PAGE_VIEWS; R.gets0 = OUT.gets.slice();
await go('#view=board'); R.gets1 = OUT.gets.slice(); R.reports = ELS['reports-rows'].html;
await window.places.again(); R.gets2 = OUT.gets.slice();""", self.docs(), before=before)
        r = out["R"]
        board = ["/api/hoa/votes", "/api/hoa/briefs", "/api/hoa/reports"]
        self.assertEqual(r["views"], [{"id": "now", "label": "Now"}, {"id": "board", "label": "Board"}])
        self.assertEqual((r["gets0"], r["gets1"], r["gets2"]), ([], board, board * 2))
        self.assertIn(f'<tr data-id="r{self.alarm}" aria-selected="false">', r["reports"])

    def test_a_read_of_board_leaves_the_pane_to_the_panel_picked_last(self):
        """Lead review of sd:11195: Board holds Briefs and Reports; a brief picked, then a report, kept the brief selected,
        so a read of Board in which Briefs answered last picked the brief again over the report (places.js settle), or,
        with the brief gone, cleared the report's Details. A view holds one selection: a pick clears the other panels'."""
        board, digest = "2026-09-05 - Board Notes", "2026-09-05 - HOA Morning Digest"
        before = """const panel = (id, api) => Object.assign(El(id + '-panel'), { dataset: { placePanel: id, api } });
const BOARD = [panel('briefs', '/api/hoa/briefs'), panel('reports', '/api/hoa/reports')];
SECTIONS.length = 0;
SECTIONS.push(Object.assign(El('view-board'), { dataset: { placeView: 'board', label: 'Board' }, querySelectorAll: s => s === '[data-place-panel]' ? BOARD : [] }));
VIEW = 'board';"""
        docs = self.docs()
        gone = json.loads(json.dumps(docs["/api/hoa/briefs"]))
        gone[1]["rows"] = [r for r in gone[1]["rows"] if r["id"] != board]
        for case, briefs in (("kept", docs["/api/hoa/briefs"]), ("gone", gone)):
            with self.subTest(case):
                out = self.run_page(self.BRIEF_CLICK + f"""await go('#view=board');
clickRow({json.dumps(board)}); await flush(); clickRow('r{self.alarm}'); await flush(); R.picked = ELS.details.html;
const answer = ANSWER, late = [];
ANSWER = path => path === '/api/hoa/briefs' ? new Promise(done => late.push(() => done({json.dumps(briefs)}))) : answer(path);
const again = window.places.again(); await flush(); late.forEach(f => f()); await again; await flush();
R.det = ELS.details.html; R.briefs = ELS['briefs-rows'].html; R.cur = window.PAGE_LIST.current();
ANSWER = answer; window.PAGE_LIST.select({json.dumps(digest)}); await flush(); R.cur2 = window.PAGE_LIST.current();
await window.places.again(); await flush(); R.reports = ELS['reports-rows'].html; R.det2 = ELS.details.html;""",
                                    docs, before=before)
                r = out["R"]
                self.assertEqual(r["det"], r["picked"])
                self.assertNotIn('aria-selected="true"', r["briefs"])
                self.assertEqual((r["cur"], r["cur2"]), (f"r{self.alarm}", digest))
                # The report picked first is no longer selected, and a read keeps the brief picked after it.
                self.assertNotIn('aria-selected="true"', r["reports"])
                self.assertIn(f"<h2>{digest}</h2>", r["det2"])

    def test_the_page_declares_its_views_for_the_shell_before_shell_js(self):
        # places.js loads before shell.js, which reads window.PAGE_VIEWS when it loads (shell.js view:start).
        # sd:15772: the shell lists a page's views by name, so Overview is marked as the one that opens first.
        for place in ("hoa", "home"):
            out = self.run_page("R.views = window.PAGE_VIEWS;", self.docs(place), place=place)
            self.assertEqual(out["R"]["views"], [{"id": v, "label": label, **({"api": api} if api else {}), **({"first": True} if v == "overview" else {})}
                                                 for v, label, api in self.VIEWS[place]], place)
            self.assertEqual([v["id"] for v in out["R"]["views"] if v.get("first")], ["overview"], place)

    def test_with_the_shells_view_switch_the_page_draws_none_and_reads_the_view_the_shell_shows(self):
        # The shell's 'shell:view' fired at DOMContentLoaded, before shell:ready: the view it shows then is read at shell:ready.
        setup = "window.shell.view = { current: () => 'briefs', show: () => true, count: () => {} };"
        out = self.run_page("""R.sw = (ELS['viewswitch'] || {}).html || ''; R.first = shown(); R.gets0 = OUT.gets.slice();
document.dispatchEvent(new CustomEvent('shell:view', { detail: { id: 'reports', first: true, api: '/api/hoa/reports' } })); await flush();
R.second = shown(); R.reports = ELS['reports-rows'].html;""", self.docs(), setup=setup)
        r = out["R"]
        self.assertFalse(r["sw"])
        self.assertEqual([r["first"], r["gets0"], r["second"], out["gets"]],
                         [["briefs"], ["/api/hoa/briefs"], ["reports"], ["/api/hoa/briefs", "/api/hoa/reports"]])
        self.assertIn(f'<tr data-id="r{self.alarm}" aria-selected="false">', r["reports"])

    def test_a_view_reads_again_each_time_it_shows(self):
        out = self.run_page("""await go('#view=briefs'); await go('#view=overview'); await go('#view=briefs');""", self.docs())
        self.assertEqual(out["gets"], ["/api/hoa/briefs", "/api/hoa/briefs"])

    def test_home_tasks_read_their_own_document_when_shown(self):
        out = self.run_page("""await go('#view=tasks'); R.tasks = ELS['tasks-rows'].html; R.tally = ELS['tasks-tally'].html;""",
                            self.docs("home"), place="home")
        self.assertEqual(out["gets"], ["/api/home/tasks"])
        self.assertIn(f'<tr data-id="{self.home_item}" aria-selected="false"><td class="ref num">sd:{self.home_item}</td>', out["R"]["tasks"])
        self.assertNotIn("Fix the valve log", out["R"]["tasks"])
        self.assertEqual("", out["R"]["tally"], "sd:5524: the Tasks tab carries the count")

    def test_a_view_that_did_not_read_is_unknown_with_its_reason_never_an_empty_table(self):
        docs = self.docs()
        self.families(None)
        docs["/api/hoa/briefs"] = [200, places.briefs(self.connection, "home", now=NOW)]
        docs["/api/hoa/reports"] = [500, {"error": "the server failed"}]
        out = self.run_page("""await go('#view=briefs'); R.briefs = ELS['briefs-rows'].html;
await go('#view=reports'); R.reports = ELS['reports-rows'].html;""", docs)
        self.assertIn("▨ Not read.</b> not configured: no report families are set", out["R"]["briefs"].replace("&lt;", "<").replace("&gt;", ">"))
        self.assertNotIn("<table", out["R"]["briefs"])
        self.assertIn("▨ Not read.</b> /api/hoa/reports did not answer: the server failed", out["R"]["reports"])

    def test_an_area_page_calls_itself_an_area_in_what_it_shows(self):
        """sd:16081: Briefs said "No brief is filed for this place."; the word is area."""
        docs = self.docs()
        docs["/api/hoa/briefs"] = [200, {**docs["/api/hoa/briefs"][1], "rows": []}]
        out = self.run_page("await go('#view=briefs'); R.briefs = ELS['briefs-rows'].html;", docs)
        self.assertIn("No brief is filed for this area.", out["R"]["briefs"])
        text = (v2.HERE / "place.html").read_text(encoding="utf-8")
        shown = re.sub(r"<!--.*?-->|<code>.*?</code>|<[^>]*>", " ", text, flags=re.S) + " ".join(re.findall(r'data-(?:empty|label)="([^"]*)"', text))
        self.assertNotRegex(shown, r"(?i)\b(realms?|places?)\b")

    def test_a_place_with_no_scheduled_job_says_so_in_place_of_an_empty_list_of_jobs(self):
        docs = self.docs()
        docs["/api/hoa/reports"] = [200, {"read": NOW, "area": "hoa", "state": "read", "reason": "", "rows": [], "jobs": [], "limit": 200, "details": None}]
        out = self.run_page("await go('#view=reports'); R.reports = ELS['reports-rows'].html;", docs)
        self.assertIn("No scheduled job reports for this area.", out["R"]["reports"])
        # Personal's jobs are read off the newest reports, so none there does not say it has no job.
        docs["/api/hoa/reports"][1]["area"] = "personal"
        out = self.run_page("await go('#view=reports'); R.reports = ELS['reports-rows'].html;", docs)
        self.assertIn("No report among the newest 200.", out["R"]["reports"])

    def test_read_again_reads_the_shown_view_again_and_a_view_without_a_read_reads_nothing(self):
        # sd:5638: the shell's Read again on HOA, Home and a realm place reads the shown place view's document again.
        out = self.run_page("""await go('#view=briefs'); let before = OUT.gets.length;
await window.places.again(); await flush(); R.briefs = OUT.gets.slice(before);
await go('#view=overview'); before = OUT.gets.length;
await window.places.again(); await flush(); R.overview = OUT.gets.slice(before);""", self.docs())
        self.assertEqual((out["R"]["briefs"], out["R"]["overview"]), (["/api/hoa/briefs"], []))


class TheOverviewScript(Fixture):
    """sd:6162, sd:6164: places.js draws a realm place's Overview tiles from /api/place/<id>/overview, and a button posts the
    tile's names, says what came of it and reads the view again."""

    TILES = {"state": "read", "area": "acme", "read": NOW, "reason": "", "problems": [], "rows": [
        {"id": "app", "label": "Staging site", "url": "https://staging.example.test", "here": True, "why": "",
         "probe": {"answers": False, "status": "nothing listens there"},
         "actions": [{"label": "Deploy", "command": "npm run staging:deploy", "help": "Builds the site and puts it on staging.", "last": {"state": "done", "exit": 0, "started": NOW, "ended": NOW, "output": "deployed\n", "cut": False}},
                     {"label": "Tear down", "command": "npm run staging:down", "last": {"state": "done", "exit": 3, "started": NOW, "ended": NOW, "output": "", "cut": False}},
                     {"label": "Refresh", "command": "npm run staging:up", "last": {"state": "running", "started": NOW, "output": "", "cut": False}},
                     {"label": "Smoke", "command": "npm run staging:smoke", "last": {"state": "unknown", "reason": "it ended with no exit record", "started": NOW, "output": "", "cut": False}}]},
        {"id": "far", "label": "Simulator", "url": "", "here": False, "why": "/x is not on this machine, so its actions run elsewhere",
         "probe": None, "actions": [{"label": "Start", "command": "./run.sh", "last": {"state": "none"}}]}]}

    #: A click on the button `label` of tile `tile`, as the document listener sees it.
    CLICK = """const clickAct = (tile, label, off) => { const li = { dataset: { tile, label: tile === 'app' ? 'Staging site' : 'Simulator' } };
  const b = { dataset: { tileAct: label, tip: off || '' }, closest: () => li, getAttribute: () => off ? 'true' : null, setAttribute: () => {} };
  (DOC_LISTENERS['click'] || []).forEach(f => f({ button: 0, target: { closest: sel => sel === '[data-tile-act]' ? b : null } })); };
"""

    def run_overview(self, body, answer=(202, {"started": NOW})):
        docs = {"/api/place/acme/overview": [200, self.TILES], "/api/place/tiles": list(answer)}
        return ThePlaceScript.run_page(self, self.CLICK + body, docs, place="acme")

    run_page = ThePlaceScript.run_page
    VIEWS = ThePlaceScript.VIEWS

    def test_each_tile_shows_its_link_whether_it_answers_and_each_commands_last_run(self):
        out = self.run_overview("R.rows = ELS['overview-rows'].html;")
        rows = out["R"]["rows"]
        self.assertEqual(out["gets"], ["/api/place/acme/overview"])
        self.assertIn('<a class="btn quiet sm" href="https://staging.example.test" target="_blank" rel="noopener">', rows)
        self.assertIn("not answering: nothing listens there", rows)
        for words in ("Done, exit 0", "Failed, exit 3", "Running since", "Not known: it ended with no exit record."):
            self.assertIn(words, rows)
        self.assertIn("<summary>Output</summary><pre>deployed\n</pre>", rows)
        # A tile whose folder is not here says why, and its button is off with the reason.
        self.assertIn("<p class=\"why\">/x is not on this machine, so its actions run elsewhere.</p>", rows)
        self.assertIn('data-tile-act="Start" aria-disabled="true"', rows)
        # pack sd:7675: an action that runs turns its button's icon; one that ended does not.
        self.assertRegex(rows, r'data-tile-act="Refresh" aria-busy="true"[^>]*><svg[^>]*>.*?</svg>Refresh</button>')
        self.assertNotRegex(rows, r'data-tile-act="Deploy" aria-busy')

    def test_a_buttons_hover_says_what_it_does_then_the_command(self):
        # Pack sd:7536: the act line's help leads; with none, the hover names the action plainly. The command is the
        # second line.
        rows = self.run_overview("R.rows = ELS['overview-rows'].html;")["R"]["rows"]
        self.assertIn('data-tile-act="Deploy" data-tip="Builds the site and puts it on staging.\nnpm run staging:deploy"', rows)
        self.assertIn('data-tile-act="Smoke" data-tip="Runs the Smoke action in this tile&#39;s folder.\nnpm run staging:smoke"', rows)
        hosted = self.run_page("R.rows = ELS['overview-rows'].html;", {"/api/place/acme/overview": [200, self.hosted({"state": "none"})]},
                               place="acme")["R"]["rows"]
        self.assertIn('data-tip="Asks far-host to run the Start action in this tile&#39;s folder there.\n./run.sh studio"', hosted)

    def test_a_button_posts_the_tiles_names_toasts_the_start_and_reads_again(self):
        out = self.run_overview("clickAct('app', 'Deploy'); await flush();")
        self.assertEqual(out["posts"], [["/api/place/tiles", {"realm": "acme", "tile": "app", "action": "Deploy"}, 64]])
        self.assertEqual(out["toasts"][-1]["msg"], "Staging site · Deploy started. Read again shows how it ended.")
        self.assertEqual(out["gets"], ["/api/place/acme/overview"] * 2)

    @staticmethod
    def hosted(*lasts):
        """sd:6387: an Overview with one tile on another machine's host, one Start per last run given."""
        return {"state": "read", "area": "acme", "read": NOW, "reason": "", "problems": [], "rows": [
            {"id": "sim", "label": "Simulator", "url": "", "here": False, "host": "far-host", "why": "", "probe": None,
             "actions": [{"label": f"Start{i or ''}", "command": "./run.sh studio", "last": {**last, "host": "far-host"}}
                         for i, last in enumerate(lasts)]}]}

    def test_a_hosted_tiles_button_posts_its_names_and_the_tile_reads_pending_on_its_host(self):
        docs = {"/api/place/acme/overview": [200, self.hosted({"state": "none"})],
                "/api/place/tiles": [202, {"requested": "ab12", "at": NOW, "host": "far-host", "command": "./run.sh studio"}]}
        pending = self.hosted({"state": "pending", "requested": NOW})
        out = self.run_page(self.CLICK + f"""R.before = ELS['overview-rows'].html;
DOCS['/api/place/acme/overview'] = [200, {json.dumps(pending)}];
clickAct('sim', 'Start'); await flush(); R.after = ELS['overview-rows'].html;""", docs, place="acme")
        before, after = out["R"]["before"], out["R"]["after"]
        self.assertIn("Runs on far-host; a press takes up to five minutes to start.", before)
        self.assertNotIn("aria-disabled", before, "a hosted tile's button is off")
        self.assertIn("Not run on far-host from here yet.", before)
        self.assertEqual(out["posts"], [["/api/place/tiles", {"realm": "acme", "tile": "sim", "action": "Start"}, 64]])
        self.assertEqual(out["toasts"][-1]["msg"], "Simulator · Start asked of far-host; it starts within about five minutes.")
        self.assertIn("Asked far-host <time", after)
        self.assertIn("; it starts within five minutes.", after)

    def test_a_hosted_actions_answer_reads_with_its_host(self):
        doc = self.hosted({"state": "starting", "started": NOW}, {"state": "running", "started": NOW, "output": "", "cut": False},
                          {"state": "done", "exit": 0, "started": NOW, "ended": NOW, "output": "up\n", "cut": False},
                          {"state": "refused", "reason": "example-simulator.sh studio is already running"},
                          {"state": "unknown", "reason": "its result reads state 'odd'"})
        out = self.run_page("R.rows = ELS['overview-rows'].html;", {"/api/place/acme/overview": [200, doc]}, place="acme")
        for words in ("Starting on far-host since", "Running on far-host since", "Done on far-host, exit 0",
                      "Not run on far-host: example-simulator.sh studio is already running.",
                      "Not known on far-host: its result reads state &#39;odd&#39;."):
            self.assertIn(words, out["R"]["rows"])

    def test_a_checkout_tile_shows_update_and_one_that_starts_and_stops_refresh(self):
        # Pack sd:7665: every service on a realm place gets Update (pull the latest code, restart nothing), and one
        # with Start and Stop also Refresh (stop, update, start). The Overview is the server's, from a real file.
        from sd_dashboard import place_tiles

        svc, site = self.dir / "svc", self.dir / "site"
        for folder in (svc, site):
            (folder / ".git").mkdir(parents=True)
        conf = self.dir / "place-tiles.conf"
        conf.write_text(f"tile|acme|svc|Service|{svc}|-\nact|svc|Start|./svc.sh start\nact|svc|Stop|./svc.sh stop\n"
                        f"tile|acme|site|Site|{site}|-\nact|site|Deploy|./deploy.sh\n", encoding="utf-8")
        with mock.patch.dict("os.environ", {"XDG_STATE_HOME": str(self.dir / "state")}):
            doc = place_tiles.document("acme", now=NOW, config=conf)
        out = self.run_page(self.CLICK + "R.rows = ELS['overview-rows'].html; clickAct('svc', 'Refresh'); await flush();",
                            {"/api/place/acme/overview": [200, doc], "/api/place/tiles": [202, {"started": NOW}]}, place="acme")
        tiles = dict(part.split('"', 1) for part in out["R"]["rows"].split('data-tile="')[1:])
        self.assertIn('data-tile-act="Update" data-tip="Pulls the latest code into this folder; restarts nothing, '
                      'and refuses local changes.\ngit pull --ff-only"', tiles["svc"])
        self.assertIn('data-tile-act="Refresh" data-tip="Stops Service, runs its Update, then starts it again.', tiles["svc"])
        self.assertIn('data-tile-act="Update"', tiles["site"])
        self.assertNotIn('data-tile-act="Refresh"', tiles["site"], "a tile that starts nothing got Refresh")
        self.assertEqual(out["posts"], [["/api/place/tiles", {"realm": "acme", "tile": "svc", "action": "Refresh"}, 64]])

    ISSUES = {"state": "read", "area": "acme", "read": NOW, "reason": "", "rows": [], "done": [], "lead": False, "issues_reason": "",
              "issues_store": {"available": True, "reason": ""}, "issues": [
                  {"tracker": "Jira", "ref": "ACME-8", "key": "jira:ACME-8", "title": "Fix the kit", "repo": "acme-site", "reason": "filed",
                   "url": "https://example.test/browse/ACME-8", "hidden": True},
                  {"tracker": "GitHub", "ref": "#12", "key": "github:example/acme-site#12", "title": "Crash <b>on</b> start", "repo": "acme-site",
                   "reason": "assigned", "url": "https://github.com/example/acme-site/issues/12", "hidden": False}]}

    def test_tasks_counts_the_areas_open_tickets_and_its_link_picks_the_area_on_tickets(self):
        """Operator 2026-12-24 (sd:15772): an area's tickets list on Tickets alone, by its Area pick. The place's Tasks
        view says how many are open, a hidden one not counted, and the link there picks this area: the shell keeps each
        page's Area pick under its path. With storage blocked the link still opens Tickets, on All areas."""
        docs = {"/api/place/acme/overview": [200, self.TILES], "/api/place/acme/tasks": [200, self.ISSUES]}
        out = self.run_page("""await go('#view=tasks'); R.rows = ELS['tasks-rows'].html;
const a = { href: 'https://example.test/issues?isst=filed', dataset: { areaPick: 'acme' } };
const click = () => (DOC_LISTENERS['click'] || []).forEach(f => f({ button: 0, target: { closest: sel => sel === 'a[data-area-pick]' ? a : null } }));
click(); R.blocked = Object.assign({}, KEPT);
globalThis.localStorage = { setItem: (k, v) => { KEPT[k] = v; } }; click(); R.kept = KEPT;""", docs, place="acme",
                            before="var KEPT = {}; function URL(href) { this.pathname = href.replace(/^https:\\/\\/[^/]+/, '').split('?')[0]; }")
        rows = out["R"]["rows"]
        self.assertIn('<p class="note place-issues-head"><a href="/issues" data-area-pick="acme">1 open ticket</a> in this area, listed on Tickets.</p>', rows)
        # The rows themselves, their Open | Hidden and their table left the place for Tickets.
        for gone in ("<h3>Issues</h3>", "place-issues-filters", 'data-aside="issues-hidden"', "ACME-8", "#12", "Crash"):
            self.assertNotIn(gone, rows)
        self.assertEqual(out["R"]["blocked"], {}, "a click with storage blocked threw or kept a pick")
        self.assertEqual(out["R"]["kept"], {"sd.area./issues": "acme"})
        self.assertEqual(out["posts"], [])
        # A place whose Tasks read no issue list (HOA, Home) says nothing of tickets.
        plain = self.run_page("await go('#view=tasks'); R.rows = ELS['tasks-rows'].html;",
                              {"/api/place/acme/tasks": [200, {k: v for k, v in self.ISSUES.items() if k != "issues"}]}, place="acme")
        self.assertNotIn("listed on Tickets", plain["R"]["rows"])

    def test_a_refused_or_unanswered_start_says_why_and_an_off_button_posts_nothing(self):
        out = self.run_overview("clickAct('app', 'Deploy'); await flush();", answer=(409, {"error": "Staging site Deploy is already running"}))
        self.assertEqual(out["toasts"][-1]["msg"], "Staging site · Deploy not run: Staging site Deploy is already running")
        out = self.run_overview("clickAct('far', 'Start', '/x is not on this machine'); await flush();")
        self.assertEqual((out["posts"], out["toasts"][-1]["msg"]), ([], "Simulator · Start not run: /x is not on this machine."))


class TheTasksRealm(Fixture):
    """sd:6263, sd:15772: Tasks' Area pick (All areas, Personal and each plugin area), which took the place of its realm
    sub tabs: tasks.js against the rows `tasks_screen` builds."""

    #: The areas /ui/sections.js hands the page: Personal, then each plugin page that stands for a realm, by name. The
    #: realms.conf line of `realm_doc` puts /repos/system in Work.
    AREAS = ("globalThis.SHELL_AREAS = [{ id: 'personal', label: 'Personal' }, { id: 'hoa', label: 'HOA' },"
             " { id: 'home', label: 'Home' }, { id: 'work', label: 'Work', type: 'work' }];\n")
    #: An area picked, as the shell's Area pick makes the choice.
    PICK = "const area = async v => { window.shell.view.areaSet(v); await flush(); };\n"
    TITLES = ("Fix the valve log", "Clean the gutters", "Tune the gate")
    #: The plugin pages that stand for those areas on the server, where each row's `place` is decided (sd:15863).
    PAGES = (plugin_page("HOA", "hoa"), plugin_page("Home", "home"), plugin_page("Work", "work"))

    def realm_doc(self, pages=PAGES, row="realm|work|Work|/repos/sys*\n"):
        self.realms_row(row)
        own = {"hoa": ["/repos/hoa"]} if pages else {}
        with mock.patch.object(registry, "PAGES", [*v2.CORE, *pages]), mock.patch.object(places, "plugin_repos", return_value=own):
            return tasks_screen.document(self.connection, now=NOW)

    def run_tasks(self, body, **kw):
        kw.setdefault("prelude", self.AREAS)
        return test_v2_tasks.TheScript.run_page(self, self.PICK + body, **kw)

    def test_the_area_pick_narrows_the_board_and_each_area_carries_its_open_tasks(self):
        self.item("Buy stamps", kind="task")  # no repo and no mark of a house chore: Personal's alone
        self.doc, self.details = self.realm_doc(), {}
        out = self.run_tasks("""R.first = ELS['view-board'].html; R.sub = ELS.subhead.html; R.filters = ELS.filters.html; R.urls = [OUT.urls[OUT.urls.length - 1]];
for (const v of ['work', 'hoa', 'home', 'personal', '']) { await area(v); R[v || 'all'] = ELS['view-board'].html; R.urls.push(OUT.urls[OUT.urls.length - 1]); }""")
        r = out["R"]
        # Realm is no filter of the bar: it holds Kind, Repo and the rest, under every area.
        self.assertNotIn('data-pick="realm"', r["filters"])
        self.assertIn('data-pick="kind"', r["filters"])
        # sd:15772: the page opens on All areas, which lists every row and says so.
        self.assertEqual([t in r["first"] for t in self.TITLES], [True, True, True])
        self.assertTrue(r["sub"].startswith("All areas · "), r["sub"])
        # sd:5064: Personal is every row no area claims. pack sd:7687: the hoa checkout's row sits in HOA alone.
        # Operator 2026-12-25 (sd:15863): a row is in one area. The house chore with no repo is Home's and not
        # Personal's; the unmarked row with no repo is Personal's and not Home's. Each was in both.
        titles = (*self.TITLES, "Buy stamps")
        self.assertEqual([t in r["work"] for t in titles], [False, False, True, False])
        self.assertEqual([t in r["hoa"] for t in titles], [True, False, False, False])
        self.assertEqual([t in r["home"] for t in titles], [False, True, False, False])
        self.assertEqual([t in r["personal"] for t in titles], [False, False, False, True])
        self.assertEqual(r["all"], r["first"], "All areas picked again draws what the page opened on")
        # Each area carries its open tasks beside its name (sd:5524), and the areas add up to All; the shell keeps the
        # pick, so the query names no area. The report row is where Reports puts it: its job's family is HOA's.
        # sd:8018: HOA counts its open rows only; the done one stays on the board.
        counts = out["areaCounts"][""]
        self.assertEqual(counts, {"all": 5, "personal": 1, "work": 1, "hoa": 2, "home": 1})
        self.assertEqual(sum(n for area, n in counts.items() if area != "all"), counts["all"])
        self.assertEqual(out["picked"], ["work", "hoa", "home", "personal", ""])
        self.assertEqual(r["urls"], ["view=board"] * 6)

    def test_a_realm_no_plugin_page_stands_for_leaves_its_rows_to_personal(self):
        """sd:15772: an area is its plugin's. Without the plugin there is no such area in the pick, and the rows of its
        realm, the hoa checkout's too, are Personal's."""
        self.doc, self.details = self.realm_doc(pages=()), {}
        out = self.run_tasks("""R.areas = window.shell.view.areas().map(a => a.id);
await area('work'); R.work = window.shell.view.area(); await area('personal'); R.personal = ELS['view-board'].html;""",
                             prelude="globalThis.SHELL_AREAS = [{ id: 'personal', label: 'Personal' }];\n")
        r = out["R"]
        self.assertEqual(r["areas"], ["", "personal"])
        self.assertEqual(r["work"], "", "a realm with no plugin page was picked as an area")
        self.assertEqual([t in r["personal"] for t in self.TITLES], [True, True, True])
        self.assertEqual(out["areaCounts"][""], {"all": 4, "personal": 4})

    def test_a_vault_task_with_its_own_home_area_sits_in_home_alone(self):
        """pack sd:8010: a vault task tagged home (`sd task edit N --area home`) shows under Home and in no Personal or
        realm area; an untagged vault task stays in Personal, and the house chore with no repo is Home's alone
        (operator 2026-12-25: it was in Personal too)."""
        vault = self.repo("/repos/vault")
        upkeep = self.item("Flush the water heater", kind="task", repo=vault)
        self.item("Plan the trip", kind="task", repo=vault)
        work = self.item("Tag the work task", kind="task", repo=self.other)
        workflow.edit_item(self.connection, upkeep, {"area": "home"}, who="test")
        workflow.edit_item(self.connection, work, {"area": "home"}, who="test")
        self.doc, self.details = self.realm_doc(), {}
        out = self.run_tasks("for (const v of ['personal', 'work', 'hoa', 'home']) { await area(v); R[v] = ELS['view-board'].html; }")
        r, titles = out["R"], ("Flush the water heater", "Plan the trip", "Clean the gutters", "Tag the work task")
        self.assertEqual([t in r["personal"] for t in titles], [False, True, False, False])
        self.assertEqual([t in r["work"] for t in titles], [False, False, False, False])
        self.assertEqual([t in r["hoa"] for t in titles], [False, False, False, False])
        self.assertEqual([t in r["home"] for t in titles], [True, False, True, True])
        # Seven rows, each in one area: Personal's vault task; Work's gate; HOA's valve log and its alarm report.
        self.assertEqual(out["areaCounts"][""], {"all": 7, "personal": 1, "work": 1, "hoa": 2, "home": 3})

    def test_a_task_tagged_personal_or_a_realm_sits_in_that_area_alone(self):
        """pack sd:8062: the Work repo's task tagged personal sits in Personal, not Work; a task with no repo tagged
        work sits in Work, not Personal or Home; a tag naming a realm with no area falls back to the repo rule."""
        writes.set_setting(self.connection, "dashboard.realms", "realm|work|Work|/repos/sys*\n")
        errand = self.item("Buy stamps", kind="task")
        workflow.edit_item(self.connection, self.other_item, {"area": "personal"}, who="test")
        workflow.edit_item(self.connection, errand, {"area": "work"}, who="test")
        stale = self.item("Water the ferns", kind="task", repo=self.other)
        workflow.edit_item(self.connection, stale, {"area": "gone"}, who="test")
        self.doc, self.details = self.realm_doc(), {}
        out = self.run_tasks("for (const v of ['personal', 'work', 'home']) { await area(v); R[v] = ELS['view-board'].html; }")
        r, titles = out["R"], ("Tune the gate", "Buy stamps", "Clean the gutters", "Water the ferns")
        self.assertEqual([t in r["personal"] for t in titles], [True, False, False, False])
        self.assertEqual([t in r["work"] for t in titles], [False, True, False, True])
        self.assertEqual([t in r["home"] for t in titles], [False, False, True, False])

    def test_an_address_or_an_older_link_picks_its_area_once(self):
        """Metrics and Today link /tasks?...&realm=all, and a bookmark may hold #view=hoa or #view=home, a realm tab's
        address until sd:15772. Either makes the Area pick's choice once: ?realm= before #view=, `all` as All areas. An
        id that names no area leaves the pick where it was. The page takes an old #view= off the address, since it
        declares no view the shell would know."""
        self.doc, self.details = self.realm_doc(), {}
        for search, hash_, shown, picked in (
                ("?realm=hoa", "", [True, False, False], ["hoa"]), ("", "#view=all", [True, True, True], None),
                ("?realm=all", "", [True, True, True], None), ("?realm=all", "#view=work", [True, True, True], None),
                ("", "#view=hoa", [True, False, False], ["hoa"]), ("", "#view=home", [False, True, False], ["home"]),
                ("", "#view=work", [False, False, True], ["work"]), ("?realm=home", "#view=all", [False, True, False], ["home"]),
                ("", "#view=nope", [True, True, True], None), ("?realm=nope", "", [True, True, True], None)):
            with self.subTest(search=search, hash=hash_):
                out = self.run_tasks("R.board = ELS['view-board'].html;", search=search, hash=hash_)
                self.assertEqual([t in out["R"]["board"] for t in self.TITLES], shown)
                self.assertEqual(out.get("picked"), picked)
                self.assertEqual(out.get("address"), f"/tasks{search}" if hash_ else None)

    def test_the_kept_pick_opens_the_page_until_an_address_names_another(self):
        """sd:15772: the shell keeps the page's pick, so Tasks opens on it; ?realm=all, Today's and Metrics' drilldowns,
        which count every area, opens All areas over it."""
        self.doc, self.details = self.realm_doc(), {}
        kept = self.AREAS + "var KEPT_AREA = 'work';\n"
        out = self.run_tasks("R.board = ELS['view-board'].html; R.sub = ELS.subhead.html;", prelude=kept)
        self.assertEqual([t in out["R"]["board"] for t in self.TITLES], [False, False, True])
        self.assertNotIn("All areas", out["R"]["sub"])
        self.assertIsNone(out.get("picked"), "the kept pick was made again")
        out = self.run_tasks("R.board = ELS['view-board'].html;", prelude=kept, search="?view=board&realm=all")
        self.assertEqual([t in out["R"]["board"] for t in self.TITLES], [True, True, True])
        self.assertEqual(out["picked"], [""])

    def test_a_today_drilldown_with_realm_all_lists_every_area_until_one_is_picked(self):
        """pack sd:7216: Today's and Metrics' drilldowns count every realm and link ?realm=all. The list holds every
        area's rows, a work-realm item too, and the head says All areas. sd:15772: the pick is the shell's to keep, so
        the address the page writes names no realm, under a filter or after a pick."""
        self.item("Buy stamps", kind="task")
        self.doc, self.details = self.realm_doc(), {}
        out = self.run_tasks("""R.cur = window.shell.view.area(); R.list = ELS['view-list'].html; R.sub = ELS.subhead.html;
const box = document.getElementById('shift-in'); box.value = 'the'; box.listeners.input[0]({ target: box }); await flush();
R.kept = OUT.urls[OUT.urls.length - 1]; box.value = ''; box.listeners.input[0]({ target: box }); await flush();
await area('personal'); R.cur2 = window.shell.view.area(); R.list2 = ELS['view-list'].html; R.sub2 = ELS.subhead.html;
R.left = OUT.urls[OUT.urls.length - 1];""", search="?view=list&realm=all")
        r = out["R"]
        self.assertEqual([t in r["list"] for t in self.TITLES], [True, True, True])
        self.assertEqual(r["cur"], "")
        self.assertIn("All areas", r["sub"])
        self.assertIn("q=the", r["kept"])
        self.assertNotIn("realm=", r["kept"])
        self.assertEqual([t in r["list2"] for t in (*self.TITLES, "Buy stamps")], [False, False, False, True])
        self.assertEqual(r["cur2"], "personal")
        self.assertNotIn("All areas", r["sub2"])
        self.assertNotIn("realm=", r["left"])

    def test_tasks_declares_the_area_pick_and_no_view_of_its_own(self):
        """sd:15772: the areas are the shell's (SHELL_AREAS), so tasks.js builds no tab from SHELL_REALMS: a realm named
        for a layout panel (list, board, matrix, btn, menu) has no view-<id> panel of Tasks to hide."""
        self.doc, self.details = self.realm_doc(), {}
        prelude = ("globalThis.SHELL_REALMS = [{ id: 'all', label: 'Sneaky' }, { id: 'hoa', label: 'Hoa2' }, { id: 'list', label: 'List' },"
                   " { id: 'Bad id', label: 'Bad' }, { id: 'work', label: 'Work' }, { id: 'menu', label: 'Menu' }];\n")
        r = self.run_tasks("R.views = window.PAGE_VIEWS === undefined; R.areas = window.PAGE_AREAS; R.board = ELS['view-board'].html;",
                           prelude=prelude)["R"]
        self.assertEqual((r["views"], r["areas"]), (True, True))
        self.assertEqual([t in r["board"] for t in self.TITLES], [True, True, True])

    def test_without_realms_conf_personal_holds_every_row_but_hoas_and_names_no_fault(self):
        # pack sd:7216: a row in no realm area (no realm list set, or a realm with no area) sits in Personal, not only All.
        # pack sd:7687: the hoa checkout's row is HOA's without a realm list too.
        # Operator 2026-12-25: the house chore with no repo is Home's alone, with or without a realm list.
        self.doc, self.details = self.realm_doc(row=None), {}
        r = self.run_tasks("R.board = ELS['view-board'].html; R.sub = ELS.subhead.html; await area('work'); R.work = ELS['view-board'].html;", hash="#view=personal")["R"]
        self.assertEqual([t in r["board"] for t in self.TITLES], [False, False, True])
        self.assertEqual([t in r["work"] for t in self.TITLES], [False, False, False])
        # sd:15785: a list never set is no fault, and nothing needs setting; a list that did not read still says why.
        self.assertNotIn("repos in no realm", r["sub"])
        self.doc["realms"] = {"state": "error", "source": "workflow database setting dashboard.realms", "problems": ["database is locked"]}
        unread = self.run_tasks("R.sub = ELS.subhead.html;", hash="#view=personal")["R"]["sub"]
        self.assertIn("repos in no realm: workflow database setting dashboard.realms database is locked", unread)

    def test_personal_and_work_carry_their_sweep_and_run_sweep_posts_the_realm(self):
        """sd:5096, sd:5097: the subhead names the realm's last sweep on Personal and Work only; Run sweep posts the
        realm, and is off while that realm's run goes. A running sweep reads again after SWEEP_POLL, not at once."""
        self.doc, self.details = self.realm_doc(), {}
        never = {"running": False, "error": "", "command": "python3 sd_mail_realm_sweep.py run personal",
                 "last": {"state": "never"}}
        going = {"running": True, "error": "", "command": "python3 sd_mail_realm_sweep.py run work",
                 "last": {"state": "running", "started": "2026-09-06T11:30:00+00:00"}}
        self.doc["sweeps"] = {"personal": never, "work": going}
        prelude = self.AREAS + "var TIMERS = []; setTimeout = (f, ms) => { TIMERS.push(ms); return TIMERS.length; };\n"
        answer = "(path, body) => path === '/api/tasks/sweep' ? [202, { started: '2026-09-06T12:01:00+00:00', repo: '/x', command: 'c' }] : null"
        out = self.run_tasks("""R.personal = ELS.subhead.html;
await area('work'); R.work = ELS.subhead.html;
await area('hoa'); R.hoa = ELS.subhead.html;
await area(''); R.all = ELS.subhead.html;
R.objects = [...OBJ.keys()].filter(k => k.startsWith('sweep:')); R.timers = TIMERS.slice();
C.run(cmd('realm-sweep.run'), C.get('sweep:work')); await flush();
C.run(cmd('realm-sweep.run'), C.get('sweep:personal')); await flush();""", answer=answer, prelude=prelude, hash="#view=personal")
        r = out["R"]
        self.assertIn('data-sweep="personal">Personal sweep not run yet', r["personal"])
        self.assertIn('data-sweep="work">Work sweep running since 11:30 UTC', r["work"])
        self.assertNotIn("data-sweep", r["hoa"])
        self.assertNotIn("data-sweep", r["all"], "All areas is no realm with a sweep")
        self.assertEqual(sorted(r["objects"]), ["sweep:personal", "sweep:work"])
        self.assertEqual(r["timers"], [15000])
        self.assertEqual([p[:2] for p in out["posts"]], [["/api/tasks/sweep", {"realm": "personal"}]])
        self.assertIn(["off: a sweep is running now", False], out["toasts"])
        self.assertIn(["Personal sweep started 12:01 UTC · Tasks reads again until it ends", False], out["toasts"])

    def test_an_area_of_type_work_carries_the_work_sweep_whatever_its_id(self):
        """sd:16132: the subhead asked for the id `work`, so a work area of another id had no Run sweep; one of type
        personal has none, whatever its id."""
        self.doc, self.details = self.realm_doc(), {}
        never = {"running": False, "error": "", "command": "c", "last": {"state": "never"}}
        self.doc["sweeps"] = {"personal": never, "work": never}
        out = self.run_tasks("""await area('acme'); R.acme = ELS.subhead.html; await area('work'); R.work = ELS.subhead.html;
C.run(cmd('realm-sweep.run'), C.get('sweep:work')); await flush();""", hash="#view=personal",
                             answer="(path, body) => path === '/api/tasks/sweep' ? [202, { started: '2026-09-06T12:01:00+00:00' }] : null",
                             prelude="globalThis.SHELL_AREAS = [{ id: 'personal', label: 'Personal', type: 'personal' },"
                                     " { id: 'acme', label: 'Acme', type: 'work' }, { id: 'work', label: 'Garden work', type: 'personal' }];\n")
        self.assertIn('data-sweep="work">Work sweep not run yet', out["R"]["acme"])
        self.assertNotIn("data-sweep", out["R"]["work"])
        self.assertEqual([p[:2] for p in out["posts"]], [["/api/tasks/sweep", {"realm": "work"}]])

    def test_a_done_sweep_names_the_sources_it_did_not_read(self):
        """sd:5096 review: a done run with a gap says so, rather than a plain done that hides an unread source."""
        self.doc, self.details = self.realm_doc(), {}
        done = {"running": False, "error": "", "command": "c",
                "last": {"state": "done", "finished": "2026-09-06T11:40:00+00:00", "gaps": ["jira", "github"]}}
        self.doc["sweeps"] = {"personal": done, "work": {**done, "last": {**done["last"], "gaps": []}}}
        r = self.run_tasks("R.personal = ELS.subhead.html; await area('work'); R.work = ELS.subhead.html;", hash="#view=personal")["R"]
        self.assertIn("Personal sweep done 2026-09-06 11:40 UTC · not read: jira, github", r["personal"])
        self.assertIn("Work sweep done 2026-09-06 11:40 UTC ", r["work"])
        self.assertNotIn("not read", r["work"])


PLACE_JS = (STATIC / "place.js").read_text(encoding="utf-8")
PLACE_HTML = (STATIC.parent / "place.html").read_text(encoding="utf-8")
SHELL_PLACES = re.search(r"^  // places:start\n(.*?)^  // places:end$", (STATIC / "shell.js").read_text(encoding="utf-8"), re.S | re.M)
SHELL_ATTENTION = re.search(r"^  // attention:start\n(.*?)^  // attention:end$", (STATIC / "shell.js").read_text(encoding="utf-8"), re.S | re.M)
SHELL_PLUGINS = re.search(r"^  // plugins:start\n(.*?)^  // plugins:end$", (STATIC / "shell.js").read_text(encoding="utf-8"), re.S | re.M)


class TheRealmPlaceScripts(unittest.TestCase):
    """sd:5663: place.js names the page and its views after ?realm=, and shell.js puts each realm place in the rail."""

    def run_script(self, script):
        result = subprocess.run([OSASCRIPT, "-l", "JavaScript", "-e", script], capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        out = json.loads(result.stdout)
        self.assertIsNone(out["error"])
        return out["R"]

    def place(self, search, realms):
        return self.run_script(STAND_IN + MARKUP_JS + f"""
location.search = {json.dumps(search)}; window.SHELL_REALMS = {json.dumps(realms)};
document.documentElement = {{ hasAttribute: () => false }};
const BLOCKS = {json.dumps(re.findall(r'data-place-view="([a-z]+)"', PLACE_HTML))}.map(v => Object.assign(El('view-' + v), {{ dataset: {{ placeView: v, label: v }} }}));
const LINKS = {json.dumps(re.findall(r'<a href="([^"]*)" data-area-pick', PLACE_HTML))}.map(href => ({{ href, dataset: {{ areaPick: '' }} }}));
window.SHELL_AREAS = [{{ id: 'personal', label: 'Personal' }}, {{ id: 'acme', label: 'Acme' }}];
document.querySelectorAll = sel => sel === '[data-place-view]' ? BLOCKS : sel === '[data-area-pick]' ? LINKS : [];
var R = {{}};
try {{
{PLACE_JS}
{PLACES_JS}
R.page = document.body.dataset.page || null; R.place = document.body.dataset.place || null; R.title = document.title || null;
R.h1 = ELS.title ? ELS.title.textContent : null; R.sub = ELS.subhead ? ELS.subhead.textContent : null;
R.links = LINKS.map(a => [a.href, a.dataset.areaPick]); R.lists = ELS.lists ? ELS.lists.hidden : null;
R.pick = ELS['lists-pick'] ? ELS['lists-pick'].textContent : '';
R.again = !!window.PAGE_AGAIN; R.views = window.PAGE_VIEWS || null; R.state = window.PAGE_STATE ? [window.PAGE_STATE.title, String(window.PAGE_STATE.text.text || window.PAGE_STATE.text)] : null;
}} catch (e) {{ OUT.error = String(e) + ' ' + e.stack; }}
function run() {{ OUT.R = R; return JSON.stringify(OUT); }}
""")

    def test_an_area_page_links_its_rows_on_the_core_pages_with_the_area_picked(self):
        """sd:15783: the page drew Tasks, Briefs and Reports the core pages list by their Area pick. It links them there."""
        links = ["/tasks", "/decide#view=ideas", "/decide#view=followups", "/briefs?range=all", "/jobs#view=reports", "/issues"]
        self.assertEqual(self.place("?realm=personal", [])["links"], [[href, "personal"] for href in links])
        r = self.place("?realm=acme", [{"id": "acme", "label": "Acme", "place": "map"}])
        self.assertEqual((r["links"], r["lists"]), ([[href, "acme"] for href in links], False))
        # An area no plugin page stands for is in no Area pick: the core pages place its rows under Personal (placer).
        lab = self.place("?realm=lab", [{"id": "lab", "label": "Lab", "place": "map"}])
        self.assertEqual({pick for _, pick in lab["links"]}, {"personal"})
        self.assertIn("its rows count as Personal. These open Personal, which holds other rows too", lab["pick"])
        self.assertIn('id="lists-pick"', PLACE_HTML)
        self.assertNotIn("Personal", r["pick"], "an area with its own pick keeps the page's sentence")
        self.assertIsNot(self.place("", [])["lists"], False, "the page that lists the areas offers no area's rows")
        for view in ("tasks", "briefs", "reports"):
            self.assertNotIn(f'id="view-{view}"', PLACE_HTML)

    def off_line(self, *off):
        """The Overview's line of links, as an area page shows it with these built-in plugins off."""
        [line] = re.findall(r'<p class="note" id="lists".*?</p>', PLACE_HTML)
        pages = {name: "/x" for name in ("Tasks", "Briefs", "Decide", "Jobs", "Tickets") if name not in off}
        return self.run_script(STAND_IN + MARKUP_JS + f"""
window.SHELL_PAGES = {json.dumps(pages)};
document.body.dataset.place = 'acme'; document.documentElement = {{ hasAttribute: () => false }};
// The line as its nodes: each link, and the text after it.
let NODES = [...{json.dumps(line)}.matchAll(/<a href="([^"]*)"[^>]*>([^<]*)<\\/a>([^<]*)/g)].flatMap(m => [{{ href: m[1], data: m[2] }}, {{ data: m[3] }}]);
NODES.forEach(n => {{ n.remove = () => {{ NODES = NODES.filter(o => o !== n); }};
  Object.defineProperty(n, 'nextSibling', {{ get: () => NODES[NODES.indexOf(n) + 1] }});
  Object.defineProperty(n, 'previousSibling', {{ get: () => NODES[NODES.indexOf(n) - 1] }}); }});
document.querySelectorAll = sel => {{ const at = (/^\\[data-area-pick\\]\\[href\\^="([^"]+)"\\]$/.exec(sel) || [])[1]; return at ? NODES.filter(n => (n.href || '').startsWith(at)) : []; }};
var R = {{}};
try {{
{PLACES_JS}
R.text = NODES.map(n => n.data).join('');
}} catch (e) {{ OUT.error = String(e) + ' ' + e.stack; }}
function run() {{ OUT.R = R; return JSON.stringify(OUT); }}
""")["text"]

    def test_off_an_area_page_draws_no_link_to_a_plugin_that_is_off(self):
        """sd:16354, sd:16357, sd:16363: with the plugin off the link would open a 404. The words around it close up."""
        self.assertEqual(self.off_line(), "Tasks, Ideas, Followups, Briefs, Reports and Tickets.")
        self.assertEqual(self.off_line("Briefs"), "Tasks, Ideas, Followups, Reports and Tickets.")
        self.assertEqual(self.off_line("Tickets"), "Tasks, Ideas, Followups, Briefs and Reports.")
        self.assertEqual(self.off_line("Briefs", "Tickets"), "Tasks, Ideas, Followups and Reports.")
        self.assertEqual(self.off_line("Decide"), "Tasks, Briefs, Reports and Tickets.")
        self.assertEqual(self.off_line("Briefs", "Decide"), "Tasks, Reports and Tickets.")
        self.assertEqual(self.off_line("Briefs", "Decide", "Tickets"), "Tasks and Reports.")
        # sd:16360: Reports is the Jobs plugin's.
        self.assertEqual(self.off_line("Jobs"), "Tasks, Ideas, Followups, Briefs and Tickets.")
        self.assertEqual(self.off_line("Jobs", "Tickets"), "Tasks, Ideas, Followups and Briefs.")
        self.assertEqual(self.off_line("Briefs", "Decide", "Jobs"), "Tasks and Tickets.")
        self.assertEqual(self.off_line("Briefs", "Decide", "Jobs", "Tickets"), "Tasks.")

    def test_a_realm_place_names_the_page_and_points_each_view_at_its_route(self):
        r = self.place("?realm=acme", [{"id": "acme", "label": "Acme", "place": "map"}])
        self.assertEqual((r["page"], r["place"], r["title"], r["h1"]), ("Acme", "acme", "Acme · system", "Acme"))
        self.assertEqual(r["views"], [{"id": "overview", "label": "overview", "api": "/api/place/acme/overview", "first": True}])
        self.assertIsNone(r["state"])
        self.assertTrue(r["again"], "a realm place declares no Read again (sd:5638)")

    def test_a_realm_without_a_family_or_not_listed_keeps_its_views_and_says_why(self):
        r = self.place("?realm=acme", [{"id": "acme", "label": "Acme", "place": None}])
        self.assertIn("dashboard.report_families has no family acme", r["sub"])
        self.assertNotIn("Reports says", r["sub"])
        self.assertEqual(len(r["views"]), 1)
        r = self.place("?realm=acme", [])
        self.assertEqual((r["page"], r["h1"]), ("acme", "acme"))
        self.assertIn("dashboard.realms names no area acme", r["sub"])
        self.assertEqual(r["views"][0]["api"], "/api/place/acme/overview")
        # A label the rail could not find by [data-section="..."] is left to the id.
        self.assertEqual(self.place("?realm=acme", [{"id": "acme", "label": 'A"cme', "place": "map"}])["page"], "acme")

    def test_personal_is_a_place_of_its_own_that_no_realm_line_names(self):
        r = self.place("?realm=personal", [])
        self.assertEqual((r["page"], r["place"], r["title"], r["h1"]), ("Personal", "personal", "Personal · system", "Personal"))
        self.assertEqual(r["sub"], "Your own area: what no plugin's area claims.")
        self.assertEqual([view["api"] for view in r["views"]], ["/api/place/personal/overview"])

    def test_without_a_realm_the_page_lists_the_realm_places_and_reads_no_view(self):
        r = self.place("", [{"id": "acme", "label": "Acme", "place": "map"}, {"id": "lab", "label": "Lab", "place": None}])
        self.assertEqual((r["place"], r["views"], r["state"][0], r["again"]), (None, None, "Pick an area", False))
        self.assertIn('href="/places?realm=acme">Acme</a>', r["state"][1])
        self.assertNotIn("Lab", r["state"][1])
        r = self.place("?realm=../x", [])
        self.assertEqual((r["place"], r["state"][0]), (None, "This area has no page"))

    @staticmethod
    def area(icon, **more):
        """A plugin page's `area` as /ui/sections.js writes it: `asdict(pages.Area)`."""
        return {"icon": icon, "key": "", "realm": "", "group": "", "under": "", "after": "", "before": "", **more}

    def rail(self, plugins, groups, pages, realms=(), more=""):
        """shell.js's places block, then its plugins block, over `groups` and `pages`: the rail's groups and each page's address."""
        assert SHELL_PLACES is not None and SHELL_PLUGINS is not None, "shell.js lost a places or plugins block"
        return self.run_script(f"""var window = globalThis, OUT = {{ error: null }}, R = {{}};
window.SHELL_REALMS = {json.dumps(list(realms))}; window.SHELL_PLUGINS = {json.dumps(plugins)};
const PAGES = {json.dumps(pages)};
const GROUPS = {json.dumps(groups)};
try {{
{SHELL_PLACES.group(1)}
{SHELL_PLUGINS.group(1)}
R.groups = GROUPS; R.pages = PAGES; {more}
}} catch (e) {{ OUT.error = String(e) + ' ' + e.stack; }}
function run() {{ OUT.R = R; return JSON.stringify(OUT); }}
""")

    def test_the_rail_lists_personal_and_each_plugin_area_under_areas_by_name(self):
        """sd:15772 (operator 2026-12-24): the Areas group, before Fleet, holds Personal, the core's place page, and each
        plugin page whose `area` names no group and no entry, by name, with the icon and g key its area gives. An area is
        its plugin's: a realm with a report family and no plugin page has no entry. A label with a quote or a route off
        this origin is left out."""
        groups = [["Work", [["Tasks", "list-todo", "k"]]], ["Fleet", [["Health", "heart-pulse", "e"]]]]
        realms = [{"id": "acme", "label": "Acme", "place": "map"}, {"id": "lab", "label": "Lab", "place": None}]
        plugins = [{"label": "Work", "route": "/wk", "area": self.area("briefcase", realm="work")},
                   {"label": "Acme", "route": "/acme", "area": self.area("map", key="q", realm="acme")},
                   {"label": 'Q"', "route": "/q", "area": self.area("map")},
                   {"label": "Far", "route": "https://example.test/", "area": self.area("map")},
                   {"label": "Rel", "route": "//example.test/", "area": self.area("map")}, None]
        r = self.rail(plugins, groups, {"Tasks": "/tasks", "Health": "/health"}, realms)
        self.assertEqual([g for g, _ in r["groups"]], ["Work", "Areas", "Fleet"])
        self.assertEqual(r["groups"][1][1], [["Acme", "map", "q"], ["Personal", "user", ""], ["Work", "briefcase", ""]])
        self.assertEqual(r["pages"], {"Tasks": "/tasks", "Health": "/health", "Personal": "/places?realm=personal", "Work": "/wk", "Acme": "/acme"})
        # No plugin: Personal alone, and the realm place Acme, a rail entry until sd:15772, has none.
        r = self.rail([], groups, {"Tasks": "/tasks", "Health": "/health"}, realms)
        self.assertEqual(r["groups"][1], ["Areas", [["Personal", "user", ""]]])
        self.assertNotIn("Acme", r["pages"])
        shell = (STATIC / "shell.js").read_text(encoding="utf-8")
        self.assertNotIn("['Places',", shell, "the Places group left the rail for Areas")

    def test_a_plugin_page_whose_area_setting_names_no_area_says_so_on_the_page(self):
        """sd:16137: the page stays under Plugins, and a strip on it, and on no other page, names the unknown area."""
        (block,) = re.findall(r"^  // unplaced:start\n(.*?)^  // unplaced:end$", (STATIC / "shell.js").read_text(encoding="utf-8"), re.S | re.M)
        plugins = [None, {"label": "Flags", "route": "/fl", "unplaced": "fl.area names <b>x</b>"}, {"label": "Example", "route": "/ex"}]
        for page, drawn in (("Flags", ["fl.area names <b>x</b>"]), ("Example", []), ("Tasks", [])):
            with self.subTest(page=page):
                r = self.run_script(f"""var window = globalThis, DRAWN = [];
window.SHELL_PLUGINS = {json.dumps(plugins)}; const page = {json.dumps(page)}, main = {{ prepend: el => DRAWN.push(el.textContent) }};
const document = {{ createElement: () => ({{}}) }};
{{ {block} }}
function run() {{ return JSON.stringify({{ R: DRAWN, error: null }}); }}
""")
                self.assertEqual(r, drawn)

    def test_a_plugin_page_sits_where_its_area_says_and_a_page_with_none_under_plugins(self):
        """sd:15772: `group` puts a plugin page in that group; `under` makes it the sub-entry of a core entry, in that
        entry's list, or of another plugin's top entry, in Areas; `after` or `before` alone joins that entry's group and
        is kept as the page's own position. A plugin page a core entry already names keeps that one entry and gives it
        its route. sd:12383: a page with no `area` is listed under Plugins, once."""
        groups = [["Now", [["Today", "sunrise", "t"]]], ["Work", [["Tasks", "list-todo", "k"]]],
                  ["Knowledge", [["Files", "archive", ""], ["Studio", "mic", "z", "Files"]]], ["Fleet", []]]
        plugins = [{"label": "Mail", "route": "/mail", "area": self.area("mail", group="Work")},
                   {"label": "On-call", "route": "/oncall", "area": self.area("siren", under="Today")},
                   {"label": "Pager", "route": "/pager", "area": self.area("bell", after="Tasks")},
                   {"label": "Acme", "route": "/acme", "area": self.area("map", realm="acme")},
                   {"label": "Acme Site", "route": "/acme/site", "area": self.area("globe", under="Acme")},
                   {"label": "Lost", "route": "/lost", "area": self.area("map", under="Nowhere")},
                   {"label": "Studio", "route": "/songs", "area": self.area("mic", under="Files")},
                   {"label": "Example", "route": "/ex"}]
        r = self.rail(plugins, groups, {"Today": "/", "Tasks": "/tasks", "Example": "/ex"}, more="R.placed = PLACED;")
        got = dict(r["groups"])
        self.assertEqual([g for g, _ in r["groups"]], ["Now", "Work", "Knowledge", "Areas", "Plugins", "Fleet"])
        self.assertEqual(got["Now"], [["Today", "sunrise", "t"], ["On-call", "siren", "", "Today"]])
        self.assertEqual(got["Work"], [["Tasks", "list-todo", "k"], ["Mail", "mail", "", ""], ["Pager", "bell", "", ""]])
        self.assertEqual(got["Knowledge"], [["Files", "archive", ""], ["Studio", "mic", "z", "Files"]])
        # An entry `under` names that the rail does not hold is no parent: the page is an area by name.
        self.assertEqual(got["Areas"], [["Acme", "map", ""], ["Acme Site", "globe", "", "Acme"], ["Lost", "map", ""], ["Personal", "user", ""]])
        self.assertEqual(got["Plugins"], [["Example", "package", ""]])
        self.assertEqual(r["placed"], [["Pager", "Tasks", "", "Work"]])
        self.assertEqual((r["pages"]["Studio"], r["pages"]["On-call"], r["pages"]["Acme Site"]), ("/songs", "/oncall", "/acme/site"))

    def test_a_plugin_page_under_a_core_sub_entry_sits_beside_it_under_its_top_entry(self):
        """sd:15862: the rail has two levels, and only a top entry draws sub-entries. A plugin page whose area names a
        core sub-entry (Reports, under Activity; Documents, under Files) was filed under that name and no entry drew
        it. It sits beside the entry it names, under that entry's own top entry."""
        groups = [["Now", [["Today", "sunrise", "t"]]], ["Knowledge", [["Files", "archive", ""], ["Documents", "file-text", "d", "Files"]]],
                  ["Fleet", [["Activity", "activity", "a"], ["Reports", "clipboard-list", "p", "Activity"]]]]
        plugins = [{"label": "Alerts", "route": "/alerts", "area": self.area("siren", under="Reports")},
                   {"label": "Scans", "route": "/scans", "area": self.area("scan", under="Documents", group="Knowledge")},
                   {"label": "Logs", "route": "/logs", "area": self.area("scroll", under="Activity")},
                   # A sub-entry names itself as no parent, and a page under a plugin's own sub-entry is an area by name.
                   {"label": "Acme", "route": "/acme", "area": self.area("map")},
                   {"label": "Acme Site", "route": "/acme/site", "area": self.area("globe", under="Acme")},
                   {"label": "Acme Yard", "route": "/acme/yard", "area": self.area("trees", under="Acme Site")}]
        r = self.rail(plugins, groups, {"Today": "/", "Files": "/files", "Documents": "/documents", "Activity": "/activity", "Reports": "/jobs"})
        got = dict(r["groups"])
        drawn = {top[0]: sorted(entry[0] for _, items in r["groups"] for entry in items if len(entry) > 3 and entry[3] == top[0])
                 for _, items in r["groups"] for top in items if len(top) < 4 or not top[3]}
        self.assertEqual(drawn["Activity"], ["Alerts", "Logs", "Reports"])
        self.assertEqual(drawn["Files"], ["Documents", "Scans"])
        self.assertEqual(drawn["Acme"], ["Acme Site"])
        self.assertEqual(got["Areas"], [["Acme", "map", ""], ["Acme Site", "globe", "", "Acme"], ["Acme Yard", "trees", ""], ["Personal", "user", ""]])
        # Every plugin page has an entry the rail draws: a top one, or a sub-entry of a top one.
        tops = {entry[0] for _, items in r["groups"] for entry in items if len(entry) < 4 or not entry[3]}
        for _, items in r["groups"]:
            for entry in items:
                self.assertTrue(len(entry) < 4 or not entry[3] or entry[3] in tops, f"{entry[0]} sits under {entry[3:]}, which is no top entry")

    def test_a_plugin_page_that_names_a_realm_takes_that_realms_place(self):
        """sd:14763, sd:15772: a plugin page labelled Work and a realm place Work shared one label. The page that names
        the realm is the rail's entry now, at its own route, listed once: not under Plugins too, and the realm's
        built-in place page is no entry beside it."""
        realms = [{"id": "work", "label": "Work", "place": "map"}]
        plugins = [{"label": "Work", "route": "/wk", "area": self.area("briefcase", realm="work")}, {"label": "Example", "route": "/ex"}]
        r = self.rail(plugins, [["Work", [["Tasks", "list-todo", "k"]]], ["Fleet", []]], {"Tasks": "/tasks", "Work": "/wk", "Example": "/ex"}, realms)
        self.assertEqual(r["groups"][1], ["Areas", [["Personal", "user", ""], ["Work", "briefcase", ""]]])
        self.assertEqual(r["groups"][2], ["Plugins", [["Example", "package", ""]]])
        self.assertEqual(r["pages"]["Work"], "/wk")

    def test_the_rail_and_palette_list_each_plugin_page_under_plugins(self):
        """sd:12383: a plugin page sat in no GROUPS entry, so neither the rail nor the palette listed it. Each one
        SHELL_PLUGINS names joins a Plugins group before Fleet, with no g key; a label the rail already lists, one
        the rail cannot find by [data-section="..."], a route not under / and a non-string are left out."""
        assert SHELL_PLUGINS is not None, "shell.js has no plugins:start block"
        block = SHELL_PLUGINS.group(1)
        entries = [{"label": "Example", "route": "/ex"}, {"label": "Tasks", "route": "/tk"}, {"label": 'Q"', "route": "/q"},
                   {"label": "Far", "route": "https://example.test/"}, {"label": "Rel", "route": "//example.test/"},
                   {"label": "Back", "route": "/\\example.test/"},
                   {"label": 7, "route": "/n"}, None, {"label": "Ex2", "route": "/ex2"}, {"label": "Example", "route": "/dup"}]
        r = self.run_script(f"""var window = globalThis, OUT = {{ error: null }}, R = {{}};
window.SHELL_PLUGINS = {json.dumps(entries)};
const PAGES = {{ Tasks: '/tasks', Example: '/ex' }};
const GROUPS = [['Work', [['Tasks', 'list-todo', 'k']]], ['Fleet', [['Help', 'circle-help', 'f']]]];
try {{
{block}
R.groups = GROUPS; R.pages = PAGES;
}} catch (e) {{ OUT.error = String(e) + ' ' + e.stack; }}
function run() {{ OUT.R = R; return JSON.stringify(OUT); }}
""")
        self.assertEqual([g for g, _ in r["groups"]], ["Work", "Plugins", "Fleet"])
        self.assertEqual(r["groups"][1][1], [["Example", "package", ""], ["Ex2", "package", ""]])
        self.assertEqual(r["pages"], {"Tasks": "/tasks", "Example": "/ex", "Ex2": "/ex2"})
        r = self.run_script(f"""var window = globalThis, OUT = {{ error: null }}, R = {{}};
const PAGES = {{}}; const GROUPS = [['Fleet', []]];
try {{
{block}
R.groups = GROUPS;
}} catch (e) {{ OUT.error = String(e) + ' ' + e.stack; }}
function run() {{ OUT.R = R; return JSON.stringify(OUT); }}
""")
        self.assertEqual(r["groups"], [["Fleet", []]], "no plugin page, no Plugins group")
        shell = (STATIC / "shell.js").read_text(encoding="utf-8")
        self.assertLess(shell.index("// plugins:end"), shell.index("const hrefOf = name => PAGES[name];"))

    def test_a_live_badge_on_a_rail_link_without_a_g_key_draws_and_does_not_throw(self):
        """Lead review of build/sd-3735 (sd:12383): attention() put the badge before the link's <kbd>, and a plugin
        page's or realm place's link has none, so a page badge threw a TypeError when the shell started. The badge
        goes last on such a link, as the rail draws it, and before the <kbd> on a link with a g key."""
        assert SHELL_ATTENTION is not None, "shell.js has no attention:start block"
        block = SHELL_ATTENTION.group(1)
        r = self.run_script(f"""var window = globalThis, OUT = {{ error: null }}, R = {{ puts: [], titles: [] }};
const link = kbd => ({{ querySelector: s => s === 'kbd' ? kbd : null, name: 'link' }});
const LINKS = {{ Example: link(null), Tasks: link({{ name: 'kbd' }}) }};
var page = 'Example';
const rail = {{ querySelector: s => LINKS[s.match(/"(.*)"/)[1]] || null }};
const put = (el, m, where) => R.puts.push([el.name, m, where]);
const badge = a => 'badge ' + a.n;
const titleCount = n => R.titles.push(n);
try {{
{block}
attention({{ state: 'warning', n: 3, what: 'stale' }});
page = 'Tasks'; attention({{ state: 'caution', n: 2, what: 'due' }});
page = 'Nowhere'; attention({{ state: 'warning', n: 1, what: 'x' }});
}} catch (e) {{ OUT.error = String(e) + ' ' + e.stack; }}
function run() {{ OUT.R = R; return JSON.stringify(OUT); }}
""")
        self.assertEqual(r["puts"], [["link", "badge 3", "append"], ["kbd", "badge 2", "before"]])
        self.assertEqual(r["titles"], [3, 0])

    def test_place_js_sets_the_views_before_places_js_reads_them(self):
        text = (STATIC.parent / "place.html").read_text(encoding="utf-8")
        self.assertLess(text.index('src="/ui/sections.js"'), text.index('src="/ui/place.js"'))
        self.assertLess(text.index('src="/ui/place.js"'), text.index('src="/ui/places.js"'))

    def test_a_rail_entry_or_palette_row_without_a_key_draws_no_kbd(self):
        shell = (STATIC / "shell.js").read_text(encoding="utf-8")
        self.assertIn("${key ? html`<kbd>g ${key}</kbd>` : ''}", shell)
        self.assertIn("${k ? html`<kbd>g ${k}</kbd>` : ''}", shell)
        self.assertIn(".filter(([, , k]) => k).map(([k2, , k]) => [k, k2])", shell)


class ThePages(unittest.TestCase):
    def test_page_views_are_declared_before_shell_js_and_each_page_has_the_switch_host(self):
        for page, script in (("place", "place.js"), ("place", "places.js")):
            text = (STATIC.parent / f"{page}.html").read_text(encoding="utf-8")
            self.assertLess(text.index(f'src="/ui/{script}"'), text.index('src="/ui/shell.js"'), page)
            self.assertEqual(text.count('id="viewswitch"'), 1, page)

    def test_tasks_asks_for_the_area_pick_before_shell_js(self):
        """sd:6263, sd:15772: Tasks' areas narrow one board through the shell's Area pick, which goes first in the page's
        #toolbar. tasks.js sets PAGE_AREAS before shell.js reads it, and declares no view: a realm is no sub tab."""
        text = (STATIC.parent / "tasks.html").read_text(encoding="utf-8")
        self.assertEqual(text.count('id="toolbar"'), 1)
        self.assertEqual(text.count('id="viewswitch"'), 1)
        self.assertLess(text.index('src="/ui/tasks.js"'), text.index('src="/ui/shell.js"'))
        script = (STATIC / "tasks.js").read_text(encoding="utf-8")
        self.assertRegex(script, r"(?m)^window\.PAGE_AREAS = true;$")
        self.assertNotIn("window.PAGE_VIEWS", script)


class TheRule(unittest.TestCase):
    def test_area_of(self):
        self.assertEqual(places.area_of("/repos/hoa", "task", "/repos/hoa"), "hoa")
        # Operator 2026-12-25 (sd:15863): a row with no repo and no area of its own is no place's here: Personal's alone.
        self.assertIsNone(places.area_of(None, "task", "/repos/hoa"))
        self.assertIsNone(places.area_of("", "followup", None))
        self.assertIsNone(places.area_of(None, "report", "/repos/hoa"))
        self.assertIsNone(places.area_of("/repos/system", "task", "/repos/hoa"))
        self.assertIsNone(places.area_of("/repos/hoa", "task", None))

    def test_area_of_expands_a_tilde_on_either_side_as_realm_of_does(self):
        # sd:7707: a row stored as ~/repos/hoa against an absolute registered path (or the reverse) is still HOA's.
        home = str(Path.home() / "repos/hoa")
        self.assertEqual(places.area_of("~/repos/hoa", "task", home), "hoa")
        self.assertEqual(places.area_of(home, "task", "~/repos/hoa"), "hoa")
        self.assertIsNone(places.area_of("~/repos/hoa-two", "task", home))

    def test_an_items_own_area_wins_over_the_repo_rule_and_a_report_stays_in_none(self):
        """pack sd:8010: `own` is the item's `fields.area`; it places the row whatever its repo, a report excepted."""
        self.assertEqual(places.area_of("/repos/vault", "task", "/repos/hoa", "home"), "home")
        self.assertEqual(places.area_of("/repos/hoa", "task", "/repos/hoa", "home"), "home")
        self.assertEqual(places.area_of("/repos/vault", "followup", None, "hoa"), "hoa")
        self.assertEqual(places.area_of(None, "task", None, "hoa"), "hoa")
        self.assertIsNone(places.area_of("/repos/vault", "report", "/repos/hoa", "home"))
        self.assertIsNone(places.area_of(None, "task", None, None))

    def test_an_items_own_area_is_its_tag_or_home_for_a_house_chore_with_no_repo(self):
        """Operator 2026-12-25: a row with no repo is a house chore when it links a home asset or its kind is one the
        plugin that stands for Home declares; with a repo, or with neither mark, only its own tag counts."""
        def own(repo, **fields):
            return places.own_area(repo, {"fields": json.dumps(fields)})

        home = Page(section="Home", routes=("/home",), html="x.html", item="sd:15863", area=Area("box", realm="home"))
        with mock.patch.object(registry, "PAGES", [*v2.CORE, home]), mock.patch.dict(places.KIND_PLUGINS, {"pond": "home", "song": "tunes"}, clear=True):
            self.assertEqual([own(None, asset=3), own(None, kind="pond"), own(None, area="hoa", asset=3)], ["home", "home", "hoa"])
            self.assertEqual([own(None), own(None, kind="song"), own(None, kind="other"), own("/repos/x", asset=3), own("/repos/x", kind="pond")],
                             [None] * 5)
        with mock.patch.dict(places.KIND_PLUGINS, {"pond": "home"}, clear=True):
            self.assertIsNone(own(None, kind="pond"), "a kind is a chore's only while its plugin's page stands for Home")
        self.assertIsNone(places.own_area(None, {"fields": "[1"}))

    def test_a_series_names_a_job_lower_cased_with_hyphens(self):
        self.assertEqual(places.series_job("HOA Morning Digest"), "hoa-morning-digest")
        self.assertEqual(places.series_job("  Fun  Events Nightly "), "fun-events-nightly")


if __name__ == "__main__":
    unittest.main()
