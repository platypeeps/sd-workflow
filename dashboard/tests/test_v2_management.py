"""Machines' Fleet and Sessions, and the Repos page (sd:2118).

What this slice promises: `/api/management` answers under the shared policy and
loads its script before `shell.js`; `/api/management` is one document built
from the reads v1 already makes (the sd db repo table with each row's review
declaration and protection reading, the fleet's git state and
sessions, services and jobs), where a source that fails is
a reason and never an empty list; `/api/repos/<verb>` runs the two sd db repo
verbs and refuses a stale `before`.

`management.js` runs under JavaScriptCore (osascript, as `test_v2_tasks`
runs `tasks.js`) against the same stand-in page and shell, with the document
above as its fetch answer. The browser half -- focus, the look at 375 px --
is a manual check recorded on the pull request.
"""

from __future__ import annotations

import base64
import datetime
import json
import re
import subprocess
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from sd_dashboard import management_screen, pack_library, queue_screen, upload_link, v2
from sd_db import repos, upsert_repo, upsert_shadow, workflow, writes
from sd_db.errors import SdDbError
from support import NOW, ScreenCase, with_built_ins
from test_now_screen import JobsBackend, fleet_document, tree
from test_v2_read import READ_SHELL
from test_v2_tasks import SHELL, STAND_IN
from test_v2_today import OSASCRIPT
from test_workflow_actions import BrowserSession

V2 = Path(v2.__file__).resolve().parent
PAGE_JS = (V2 / "static" / "management.js").read_text(encoding="utf-8")
MARKUP_JS = (V2 / "static" / "markup.js").read_text(encoding="utf-8")
COMMANDS_JS = (V2 / "static" / "commands.js").read_text(encoding="utf-8")


def git_row(name, *, behind=0, dirty=0, ahead=0, branch="main"):
    """A fleet repos row with every key `repos_screen.primary` reads."""
    return {"name": name, "group": ".", "path": f"/repos/{name}", "branch": branch, "default": "main", "dirty": dirty,
            "ahead": ahead, "behind": behind, "behind_default": behind, "fetched_iso": NOW.replace("Z", "+00:00"),
            "last": "2026-09-01", "last_iso": "2026-09-01T10:00:00+00:00", "subject": "a commit", "author": "someone",
            "web": "", "truncated": [], "error": ""}


def fleet(area):
    if area == "repos":
        return {"root": "/repos", "rootExists": True, "repos": [git_row("system", behind=2), git_row("busy", behind=1, dirty=3)],
                "counts": {"repos": 2, "dirty": 1, "ahead": 0, "unread": 0}}
    return fleet_document(area, trees=[tree("gone", live=False), tree("here")])


def dark_fleet(area):
    raise ValueError("fleet collection was stopped at its budget")


def claude_row(session, name, *, status="idle", safe="yes", why=(), waiting_for="", tasks=()):
    return {"id": session, "name": name, "kind": "interactive", "pid": 100, "cwd": f"/repos/{name}", "started": "2026-09-06T11:00:00Z",
            "status": status, "waiting": status == "waiting", "waiting_for": waiting_for, "last_action": "2026-09-06T11:58:00Z",
            "age": 120, "age_text": "2m", "builder": False, "tasks": list(tasks), "agents": [], "watches": [], "checkouts": [],
            "safe": {"state": safe, "why": list(why)}}


#: What `claude_sessions.document` answers for every test here: the real one runs claude, ps and git (sd:5106).
CLAUDE = {"read": NOW, "sources": {"agents": "", "processes": "", "worktrees": ""}, "builders": {"running": 1, "why": ""},
          "sessions": [claude_row("s-wait", "hoa", status="waiting", safe="no", why=["it waits on you: permission: Bash"],
                                  waiting_for="permission: Bash",
                                  tasks=[{"item": 7, "via": "branch sd7-x", "title": "Port the page", "status": "ready"}]),
                       claude_row("s-idle", "system")]}


def claude_stub(connection, *, now, fleet=None):
    return json.loads(json.dumps(CLAUDE))


def setUpModule():
    patcher = patch("sd_dashboard.claude_sessions.document", claude_stub)
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


def stamp(backend, name, text):
    """The cron-jobs wrapper's `logs/.<job>.stamp` for `name` (sd:2210)."""
    (backend.logs_dir / f".{name}.stamp").write_text(text)


class NoServices:
    """A services backend double that lists nothing, so no launchctl call is made."""

    def names(self):
        return []


def seed(case):
    """A registered checkout with a review declaration, a blocked author run and a finished merge."""
    checkout = Path(case.tmp.name).resolve() / "checkout"
    checkout.mkdir(parents=True)
    upsert_repo(case.connection, str(checkout), remote="git@example.invalid:example/checkout.git")
    repos.set_declaration(case.connection, str(checkout), "review",
                          {"severity_floor": "high", "copilot_review": {"automatic_deep": False}})
    case.repo()
    item = case.item("Port the page", repo="/repos/system")
    blocked = case.build(item, status="blocked")
    merged = case.build(item, role="merge", status="done")
    return {"checkout": str(checkout), "item": item, "blocked": blocked, "merged": merged}


class TheDocument(ScreenCase):
    def setUp(self):
        super().setUp()
        self.ids = seed(self)
        self.jobs = JobsBackend(self.tmp.name, jobs=[("nightly-sync", "failed", 7, None), ("quiet", "idle", 0, None)])

    def document(self, read=fleet):
        return management_screen.document(self.connection, now=NOW, fleet=read, jobs=self.jobs, services=NoServices())

    def test_the_fleet_is_read_once_per_area_whichever_sections_ask(self):
        """sd:10815: Git, Sessions and Claude each ran `fleet.collect`; the sessions child ran twice a read."""
        calls = []

        def read(area):
            calls.append(area)
            return fleet(area)

        def claude(connection, *, now, fleet):
            fleet("sessions")
            return claude_stub(connection, now=now)
        doc = management_screen.document(self.connection, now=NOW, fleet=read, jobs=self.jobs, services=NoServices(),
                                         claude=claude)
        self.assertEqual(sorted(calls), ["repos", "sessions"])
        self.assertEqual((doc["sources"]["git"], doc["sources"]["sessions"], doc["sources"]["claude"]), ("", "", ""))

        def broken(area):
            calls.append(area)
            raise ValueError("fleet collection was stopped at its budget")
        calls.clear()
        doc = management_screen.document(self.connection, now=NOW, fleet=broken, jobs=self.jobs, services=NoServices(),
                                         claude=claude)
        self.assertEqual(sorted(calls), ["repos", "sessions"])
        self.assertEqual(doc["sources"]["sessions"], "fleet collection was stopped at its budget")
        self.assertIn("stopped at its budget", doc["sources"]["claude"])

    def test_every_source_is_read_and_says_so(self):
        doc = self.document()
        # pack sd:7115: the lane's builds moved to Queue, so the page reads no lane.
        # sd:15772: Machines' own tiles are a source (place-tiles.conf, realm `machines`).
        self.assertEqual(doc["sources"], {k: "" for k in ("repos", "pulls", "deep", "git", "sessions",
                                                          "claude", "services", "jobs", "satellites", "tiles", "upload")})
        self.assertEqual(doc["read"], NOW)
        # sd:3041: the runner stopped, so no archive refresh from runner.sh and no runner heartbeat.
        self.assertNotIn("archive", doc)
        self.assertNotIn("lane", doc)

    def test_pulls_are_the_open_shadow_pull_requests_by_lower_cased_slug(self):
        """sd:5100: the repo row's Adversarial review: PR picks from these; nothing calls GitHub."""
        for number, repo, kind, state in ((7, "Example/Checkout", "pull", "open"), (8, "example/checkout", "issue", "open"),
                                          (9, "example/checkout", "pull", "closed"), (3, "example/other", "pull", "open")):
            upsert_shadow(self.connection, tracker="github", url=f"https://github.com/{repo}/pull/{number}", repo=repo,
                          number=number, kind=kind, title=f"Pull {number}", state=state, author="someone")
        self.assertEqual(self.document()["pulls"], {
            "example/checkout": [{"number": 7, "title": "Pull 7", "author": "someone",
                                  "url": "https://github.com/Example/Checkout/pull/7"}],
            "example/other": [{"number": 3, "title": "Pull 3", "author": "someone",
                               "url": "https://github.com/example/other/pull/3"}]})

    def test_deep_carries_each_setting_row_or_its_default(self):
        """sd:5109: the Deep review's settings are workflow-database rows, shown beside the control."""
        writes.set_setting(self.connection, "adversarial.deep.model", "fable")
        deep = self.document()["deep"]
        self.assertEqual(deep["adversarial.deep.model"], {"value": "fable", "from": "database"})
        self.assertEqual(deep["adversarial.deep.agents"], {"value": "8", "from": "default"})
        self.assertEqual(set(deep), {"adversarial.deep.model", "adversarial.deep.effort",
                                     "adversarial.deep.bound_minutes", "adversarial.deep.agents"})

    def test_a_deep_setting_row_that_does_not_read_is_the_source_s_reason(self):
        writes.set_setting(self.connection, "adversarial.deep.agents", "many")
        doc = self.document()
        self.assertIsNone(doc["deep"])
        self.assertIn("adversarial.deep.agents wants a number of sub-agents", doc["sources"]["deep"])

    def test_satellites_carry_the_tool_s_document_and_a_bad_row_is_a_reason(self):
        """sd:5108: the Refresh satellites rows, read through `satellite_refresh.document`. What each satellite
        answers is the system checkout's to test; here the tool is the suite's fake (sd:6044)."""
        from sd_db import writes

        self.assertEqual(self.document()["satellites"], {"request": None, "satellites": []})
        sr = management_screen._satellite_refresh()
        asked = management_screen.refresh_satellites(self.connection)
        satellites = self.document()["satellites"]
        self.assertEqual(satellites, sr.document(self.connection))
        self.assertEqual(satellites["request"], asked)
        writes.set_setting(self.connection, sr.REQUEST, "not json")
        doc = self.document()
        self.assertIsNone(doc["satellites"])
        self.assertIn("Expecting value", doc["sources"]["satellites"])

    def test_a_job_carries_its_last_run_from_the_wrappers_stamp(self):
        """sd:2210: launchd keeps no run time; the cron-jobs wrapper stamps each run's start, end and exit."""
        stamp(self.jobs, "nightly-sync", "started=2026-09-06T02:15:00Z\nended=2026-09-06T02:16:30Z\nexit=7\n")
        jobs = {job["name"]: job for job in self.document()["jobs"]}
        self.assertEqual(jobs["nightly-sync"]["last_run"], {"state": "finished", "started": "2026-09-06T02:15:00Z",
                                                            "ended": "2026-09-06T02:16:30Z", "exit": 7, "reason": ""})
        quiet = jobs["quiet"]["last_run"]
        self.assertEqual((quiet["state"], quiet["started"]), ("none", None))
        self.assertIn("no run stamp", quiet["reason"])

    def test_a_stamp_with_no_end_is_open_and_a_broken_one_is_unread_with_its_reason(self):
        stamp(self.jobs, "nightly-sync", "started=2026-09-06T02:15:00Z\n")
        stamp(self.jobs, "quiet", "started=yesterday\nended=2026-09-06T02:16:30Z\nexit=0\n")
        jobs = {job["name"]: job["last_run"] for job in self.document()["jobs"]}
        self.assertEqual(jobs["nightly-sync"], {"state": "open", "started": "2026-09-06T02:15:00Z", "ended": None, "exit": None,
                                                "reason": ""})
        self.assertEqual((jobs["quiet"]["state"], jobs["quiet"]["reason"]), ("unread", "the run stamp names no start time"))
        stamp(self.jobs, "quiet", "started=2026-09-06T02:15:00Z\nended=2026-09-06T02:16:30Z\n")
        quiet = {job["name"]: job["last_run"] for job in self.document()["jobs"]}["quiet"]
        self.assertEqual((quiet["state"], quiet["reason"]), ("unread", "the run stamp has an end without an exit code"))

    def test_a_job_carries_the_end_of_its_log_from_a_whole_line(self):
        """sd:3388: the page reads a job's log as v1's Jobs card could not: the end of logs/<job>.log, whole lines only."""
        lines = [f"[nightly-sync] line {n:04d} of the run" for n in range(400)]
        (self.jobs.logs_dir / "nightly-sync.log").write_text("\n".join(lines) + "\n")
        jobs = {job["name"]: job["log"] for job in self.document()["jobs"]}
        log = jobs["nightly-sync"]
        self.assertEqual((log["state"], log["cut"], log["reason"]), ("read", True, ""))
        self.assertTrue(log["text"].endswith(lines[-1] + "\n"))
        self.assertIn(log["text"].splitlines()[0], lines)
        self.assertLessEqual(len(log["text"].encode()), management_screen.LOG_BYTES)
        self.assertEqual((jobs["quiet"]["state"], jobs["quiet"]["text"]), ("none", ""))
        self.assertIn("no log", jobs["quiet"]["reason"])

    def test_a_short_log_is_read_whole_and_a_log_that_is_not_a_file_is_unread_without_blocking(self):
        import os
        import threading

        (self.jobs.logs_dir / "nightly-sync.log").write_text("one run\nFAILED rc=7\n")
        at = datetime.datetime(2026, 9, 6, 2, 16, 30, tzinfo=datetime.timezone.utc).timestamp()
        os.utime(self.jobs.logs_dir / "nightly-sync.log", (at, at))
        os.mkfifo(self.jobs.logs_dir / "quiet.log")
        alone = {}
        # The connection belongs to this thread, so the bounded read is tried alone in another first.
        reader = threading.Thread(target=lambda: alone.update(management_screen.job_log(self.jobs.logs_dir, "quiet")), daemon=True)
        reader.start()
        reader.join(5)
        self.assertFalse(reader.is_alive(), "reading a FIFO log blocked the document")
        got = {job["name"]: job["log"] for job in self.document()["jobs"]}
        self.assertEqual(alone, got["quiet"])
        # sd:15783: `written` is when the log was last written, the age Health > Machine's Cron jobs table showed.
        self.assertEqual(got["nightly-sync"], {"state": "read", "text": "one run\nFAILED rc=7\n", "cut": False, "reason": "",
                                               "written": "2026-09-06T02:16:30Z"})
        self.assertEqual((got["quiet"]["state"], got["quiet"]["reason"]), ("unread", "the log is not a regular file"))
        self.assertNotIn("written", got["quiet"])
        self.assertEqual(management_screen.job_log(None, "quiet")["reason"], "the jobs backend names no logs folder")

    def test_a_job_carries_the_last_request_and_launchctls_answer(self):
        """sd:3388: a cancel's outcome is what the next read shows, as v1's Last request line did."""
        from sd_db import operations

        class Sends(JobsBackend):
            calls = []

            def perform(self, action, service):
                self.calls.append((action, service))
                return subprocess.CompletedProcess([], 0, "", "")

        backend = Sends(self.tmp.name, jobs=[("running-fixture", "running", None, None)])
        doc = management_screen.document(self.connection, now=NOW, fleet=fleet, jobs=backend, services=NoServices())
        running = next(job for job in doc["jobs"] if job["name"] == "running-fixture")
        self.assertIsNone(running["last_request"])
        self.assertTrue(running["capabilities"]["cancel"]["allowed"])
        operations.cancel_job(self.connection, "running-fixture", expected_revision=running["revision"], who="dashboard", backend=backend)
        doc = management_screen.document(self.connection, now=NOW, fleet=fleet, jobs=backend, services=NoServices())
        request = next(job for job in doc["jobs"] if job["name"] == "running-fixture")["last_request"]
        self.assertEqual((request["action"], request["status"], request["who"]), ("cancel", "accepted", "dashboard"))
        self.assertEqual(backend.calls, [("cancel", "fixture/running-fixture")])

    def test_the_badge_counts_failed_jobs_and_an_unread_jobs_list_is_unknown(self):
        # sd:3446: the read's rule, which every page's rail shows from Management's last read.
        jobs = [{"state": "failed"}, {"state": "interrupted"}, {"state": "running"}, {"state": "failed"}]
        self.assertEqual(management_screen._attention(jobs), {"state": "warning", "n": 2, "what": "scheduled jobs failed"})
        self.assertEqual(management_screen._attention(jobs[1:3]), {"state": "ok", "n": 0, "what": "scheduled jobs failed"})
        self.assertEqual(management_screen._attention(None), {"state": "unknown", "n": 0, "what": "scheduled jobs not read"})
        self.assertEqual(self.document()["attention"], management_screen._attention(self.document()["jobs"]))

    def test_a_repo_carries_its_row_its_review_declaration_and_its_protection_reading(self):
        rows = {row["path"]: row for row in self.document()["repos"]}
        checkout = rows[self.ids["checkout"]]
        self.assertEqual((checkout["runner_merge"], checkout["managed"]), ("manual", "no"))
        self.assertEqual((checkout["review"]["severity_floor"], checkout["review"]["automatic_deep"]), ("high", False))
        self.assertIn('"severity_floor": "high"', checkout["review"]["declaration"])
        self.assertEqual(checkout["protection"]["status"], "unknown")
        # sd:5159: a row that declares none reads as none, whether or not its checkout is on disk.
        self.assertEqual(rows["/repos/system"]["review"], {"declaration": None})

    def test_the_review_setting_is_the_rows_declaration_not_the_checkout_file(self):
        """sd:5159: pack #1577 moved `.github/sd-review.json` into the repo row; a file left in a checkout is not read."""
        checkout = Path(self.ids["checkout"])
        (checkout / ".github").mkdir()
        (checkout / ".github" / "sd-review.json").write_text('{"severity_floor": "low"}')
        bare = Path(self.tmp.name).resolve() / "bare"
        (bare / ".github").mkdir(parents=True)
        (bare / ".github" / "sd-review.json").write_text('{"severity_floor": "medium"}')
        upsert_repo(self.connection, str(bare))
        rows = {row["path"]: row for row in self.document()["repos"]}
        self.assertEqual(rows[str(checkout)]["review"]["severity_floor"], "high")
        self.assertEqual(rows[str(bare)]["review"], {"declaration": None})

    def test_an_unread_declarations_column_is_an_error_not_an_absent_declaration(self):
        """sd:5159: a column that does not read is unknown; the page offers no Add for it."""
        unread = SdDbError("repo.declarations does not read as a JSON object; set it again")
        with patch.object(management_screen.repos, "declarations", side_effect=unread):
            doc = self.document()
        self.assertEqual(doc["sources"]["repos"], "")
        review = {row["path"]: row for row in doc["repos"]}[self.ids["checkout"]]["review"]
        self.assertIsNone(review["declaration"])
        self.assertTrue(review["error"].startswith("not read: "), review["error"])

    def test_an_sd_db_without_the_declarations_reader_is_an_error_not_an_absent_declaration(self):
        """sd:5159: a pack before migration 37 has no `repos.declarations`; nothing says the row declares none."""
        with patch.object(management_screen.repos, "declarations", None):
            doc = self.document()
        review = {row["path"]: row for row in doc["repos"]}[self.ids["checkout"]]["review"]
        self.assertEqual(review["declaration"], None)
        self.assertIn("update the command pack", review["error"])

    def test_a_checkout_borrowing_a_siblings_protection_row_names_the_lender(self):
        """sd:1607: the GitHub panel says which checkout's reading it shows."""
        upsert_repo(self.connection, "/repos/widget", remote="git@github.com:example/widget.git")
        upsert_repo(self.connection, "/repos/widget-copy", remote="git@github.com:example/widget.git")
        self.connection.execute("INSERT INTO repo_protection (repo, observed_at, status, default_branch, body) "
                                "VALUES ('/repos/widget', '2026-10-04T01:00:00Z', 'protected', 'main', '{}')")
        self.connection.commit()
        rows = {row["path"]: row for row in self.document()["repos"]}
        self.assertEqual(rows["/repos/widget-copy"]["protection"]["status"], "protected")
        self.assertEqual(rows["/repos/widget-copy"]["protection"]["borrowed_from"], "/repos/widget")
        self.assertIsNone(rows["/repos/widget"]["protection"]["borrowed_from"])

    def test_a_protection_row_from_an_older_library_reads_as_the_checkouts_own(self):
        """An installed `sd_db` from before sd:1607 returns rows with no `borrowed_from`."""
        from sd_db import protection
        older = [{key: value for key, value in row.items() if key != "borrowed_from"}
                 for row in protection.rows(self.connection)]
        with patch.object(protection, "rows", lambda connection: older):
            doc = self.document()
        self.assertIsNotNone(doc["repos"], doc["sources"])
        rows = {row["path"]: row for row in doc["repos"]}
        self.assertIsNone(rows[self.ids["checkout"]]["protection"]["borrowed_from"])

    def test_git_state_is_primarys_reading_with_its_remedy_or_refusal(self):
        git = {row["name"]: row for row in self.document()["git"]["repos"]}
        self.assertEqual((git["system"]["state"], git["system"]["remedy"]), ("behind", "git -C /repos/system pull --ff-only"))
        self.assertEqual(git["busy"]["remedy"], "No pull offered: 3 uncommitted files.")

    def test_the_document_carries_no_build_history_and_no_merge_builds(self):
        """sd:5472: the author runner has been idle since 2026-09-27; the page lists neither its builds nor its merges."""
        doc = self.document()
        self.assertNotIn("builds", doc)
        self.assertNotIn("builds", doc["sources"])
        lane = queue_screen.runner(self.connection)
        self.assertNotIn("merges", lane)
        # sd:8651: blocked builds are live work for Queue, not history.
        self.assertEqual(sorted(lane), ["blocked", "live"])
        jobs = {job["name"]: job for job in doc["jobs"]}
        self.assertEqual((jobs["nightly-sync"]["state"], jobs["nightly-sync"]["capabilities"]["retry"]["allowed"]), ("failed", True))

    def test_sessions_carry_the_running_commands_and_no_worktree(self):
        """sd:15783: worktrees have one home, the Checkouts page (`/api/health/checkouts`): this document carries no row,
        count or root of them. The rows moved to `test_v2_health`
        (`test_worktrees_carry_each_registration_abandoned_first_from_the_one_fleet_read`), the missing root too
        (`test_a_checkout_root_that_does_not_exist_is_not_read_rather_than_healthy`)."""
        unread = dict(tree("odd", live=False), state="unknown", path="")
        doc = self.document(read=lambda area: fleet(area) if area == "repos"
                            else fleet_document(area, trees=[tree("here"), unread, tree("gone", live=False)]))
        self.assertEqual(sorted(set(doc["sessions"]) - {"observed", "stale"}),
                         ["processes", "processes_ceiling", "processes_error", "processes_truncated"])

    def test_sessions_say_a_cut_process_table(self):
        """pack sd:7517: the guard Operations > Sessions kept: a cut ps table is a floor."""
        def read(area):
            if area == "repos":
                return fleet(area)
            return dict(fleet_document(area, trees=[]), processes_truncated=True, rootExists=False, root="/nowhere")
        self.assertIs(self.document(read=read)["sessions"]["processes_truncated"], True)
        self.assertIs(self.document()["sessions"]["processes_truncated"], False)

    def test_a_service_carries_its_last_request(self):
        """pack sd:7517: Operations > Services showed each service's last request; Management's Details now does."""
        from sd_db import services

        request = {"action": "restart", "status": "accepted", "at": NOW, "who": "dashboard", "message": "ok"}
        row = {"name": "svc", "label": "local.example.svc", "scope": "user", "domain": "gui/501", "category": "tool",
               "state": "running", "pid": 1, "last_exit": 0, "last_signal": None, "revision": "0" * 64,
               "capabilities": {}, "last_request": request}
        with patch.object(services, "inventory", lambda connection, backend=None: {"services": [row]}):
            doc = self.document()
        self.assertEqual(doc["services"][0]["last_request"], request)

    def test_a_source_that_fails_is_a_reason_and_the_others_still_answer(self):
        doc = self.document(read=dark_fleet)
        self.assertIsNone(doc["git"])
        self.assertIsNone(doc["sessions"])
        self.assertEqual(doc["sources"]["git"], "fleet collection was stopped at its budget")
        self.assertEqual(doc["sources"]["repos"], "")
        self.assertTrue(doc["repos"])

    def test_claude_sessions_ride_along_and_an_unlisted_claude_is_a_reason_not_an_empty_list(self):
        """sd:5106: the Sessions view's Claude sessions; claude that did not answer is unknown, not no session."""
        doc = self.document()
        self.assertEqual([row["id"] for row in doc["claude"]["sessions"]], ["s-wait", "s-idle"])
        seen = []

        def dark(connection, *, now, fleet=None):
            seen.append(fleet)
            return {"read": now, "sessions": None, "sources": {"agents": "claude agents --json gave no answer in 10 s"},
                    "builders": {"running": None, "why": "x"}}

        doc = management_screen.document(self.connection, now=NOW, fleet=fleet, jobs=self.jobs, services=NoServices(), claude=dark)
        self.assertIsNone(doc["claude"])
        self.assertEqual(doc["sources"]["claude"], "claude agents --json gave no answer in 10 s")
        # sd:10815: the page's per-area read of the given fleet, so Claude shares the sessions answer Sessions got.
        self.assertEqual(seen[0]("sessions"), fleet("sessions"), "the Claude read joins the same fleet read the page makes")

    def test_a_snapshot_section_carries_when_it_was_observed_and_why_it_is_stale(self):
        def kept(area):
            return dict(fleet(area), observed="2026-09-06T11:52:00Z", **({"stale": "git did not answer"} if area == "sessions" else {}))

        doc = self.document(read=kept)
        self.assertEqual((doc["git"]["observed"], doc["git"]["stale"]), ("2026-09-06T11:52:00Z", None))
        self.assertEqual((doc["sessions"]["observed"], doc["sessions"]["stale"]), ("2026-09-06T11:52:00Z", "git did not answer"))
        self.assertNotIn("observed", self.document()["git"])
        # sd:15865: a section the snapshot answered aged says it is being read again; another has no such key.
        doc = self.document(read=lambda area: dict(kept(area), **({"refreshing": True} if area == "repos" else {})))
        self.assertEqual((doc["git"].get("refreshing"), "refreshing" in doc["sessions"]), (True, False))

    def test_the_repo_verb_writes_and_refuses_a_stale_before(self):
        got = management_screen.set_repo(self.connection, "runner-merge", self.ids["checkout"], "auto", "manual")
        self.assertEqual((got["value"], got["before"]), ("auto", "manual"))
        with self.assertRaises(workflow.StaleItem):
            management_screen.set_repo(self.connection, "runner-merge", self.ids["checkout"], "auto", "manual")
        management_screen.set_repo(self.connection, "managed", self.ids["checkout"], "yes", "no")
        rows = {row["path"]: row for row in self.document()["repos"]}
        self.assertEqual((rows[self.ids["checkout"]]["runner_merge"], rows[self.ids["checkout"]]["managed"]), ("auto", "yes"))

    def test_a_repo_carries_its_dependabot_flag_and_the_owner_gate_and_the_verb_flips_it(self):
        """sd:3984: the flag is the row's column; an example-org row is the owner's and a denied one is denied."""
        checkout = self.ids["checkout"]
        upsert_repo(self.connection, "/repos/own", remote="git@github.com:example-org/own.git")
        upsert_repo(self.connection, "/repos/denied", remote="git@github.com:example-org/sd-review-test.git")
        rows = {row["path"]: row for row in self.document()["repos"]}
        self.assertEqual([(rows[path]["dependabot"], rows[path]["dependabot_gate"]) for path in
                          (checkout, "/repos/own", "/repos/denied")], [("no", None), ("no", "owner"), ("no", "denied")])
        got = management_screen.set_repo(self.connection, "dependabot", checkout, "yes", "no")
        self.assertEqual((got["field"], got["value"], got["before"]), ("dependabot", "yes", "no"))
        with self.assertRaises(workflow.StaleItem):
            management_screen.set_repo(self.connection, "dependabot", checkout, "yes", "no")
        self.assertEqual({row["path"]: row for row in self.document()["repos"]}[checkout]["dependabot"], "yes")
        from sd_db.remote import HubOnly

        with patch("sd_db.database.served_by", return_value="hub.example.test:8765"):
            with self.assertRaises(HubOnly):
                management_screen.set_repo(self.connection, "dependabot", checkout, "no", "yes")
        self.assertEqual({row["path"]: row for row in self.document()["repos"]}[checkout]["dependabot"], "yes")

    def test_a_repo_carries_its_github_issues_setting_and_the_verb_flips_it(self):
        """sd:4840, pack sd:6849: `policy.issues` reads off, read or ask and `repos.set_github_issues` writes it,
        refusing a stale before."""
        checkout = self.ids["checkout"]
        self.assertEqual({row["path"]: row for row in self.document()["repos"]}[checkout]["github_issues"], "off")
        got = management_screen.set_repo(self.connection, "github-issues", checkout, "ask", "off")
        self.assertEqual((got["field"], got["value"], got["before"]), ("github_issues", "ask", "off"))
        with self.assertRaises(workflow.StaleItem):
            management_screen.set_repo(self.connection, "github-issues", checkout, "read", "off")
        self.assertEqual({row["path"]: row for row in self.document()["repos"]}[checkout]["github_issues"], "ask")

    def test_a_repo_carries_its_issues_scope_and_the_verb_flips_it(self):
        """pack sd:7672: `policy.issues_scope` reads all or mine and `repos.set_issues_scope` writes it,
        refusing a stale before."""
        checkout = self.ids["checkout"]
        self.assertEqual({row["path"]: row for row in self.document()["repos"]}[checkout]["issues_scope"], "all")
        got = management_screen.set_repo(self.connection, "issues-scope", checkout, "mine", "all")
        self.assertEqual((got["field"], got["value"], got["before"]), ("issues_scope", "mine", "all"))
        with self.assertRaises(workflow.StaleItem):
            management_screen.set_repo(self.connection, "issues-scope", checkout, "mine", "all")
        self.assertEqual({row["path"]: row for row in self.document()["repos"]}[checkout]["issues_scope"], "mine")

    def test_the_lane_host_reads_hub_and_moves_refusing_a_stale_before_a_bad_name_and_an_unknown_path(self):
        """sd:3075, acceptances 2 and 3. NULL reads `hub`; a move writes the name."""
        checkout = self.ids["checkout"]
        lane = lambda: {row["path"]: row for row in self.document()["repos"]}[checkout]["lane_host"]  # noqa: E731
        self.assertEqual(lane(), "hub")
        got = management_screen.set_repo(self.connection, "lane-host", checkout, "build-2", "hub")
        self.assertEqual((got["field"], got["value"], got["before"]), ("lane_host", "build-2", "hub"))
        self.assertEqual(lane(), "build-2")
        with self.assertRaises(workflow.StaleItem):
            management_screen.set_repo(self.connection, "lane-host", checkout, "build-3", "hub")
        with self.assertRaises(repos.RepoRefusal) as refused:
            management_screen.set_repo(self.connection, "lane-host", checkout, "Build_2", "build-2")
        self.assertIn("not a lane host", str(refused.exception))
        with self.assertRaises(repos.RepoRefusal):
            management_screen.set_repo(self.connection, "lane-host", checkout + "-absent", "hub", "build-2")
        # sd:3075 part 1: the hub cannot take build-2's ship lock, so it cannot move the lane back (sd:3003 part 2).
        with self.assertRaises(repos.RepoRefusal) as refused:
            management_screen.set_repo(self.connection, "lane-host", checkout, "hub", "build-2")
        self.assertIn("run the move on build-2 (sd:3003 part 2)", str(refused.exception))
        self.assertEqual(lane(), "build-2")

    def test_the_channels_form_writes_a_setting_and_refuses_a_stale_before_a_bad_folder_and_a_satellite(self):
        """sd:3465: a value writes through `repos.set_channels` and answers the render remedy; an old `before`, a folder
        `channels.validate` refuses and a satellite's write each change nothing. NULL reads `none`, the defaults."""
        from sd_db.remote import HubOnly

        checkout = self.ids["checkout"]
        row = lambda: {r["path"]: r for r in self.document()["repos"]}[checkout]  # noqa: E731
        self.assertEqual((row()["channels"], row()["channels_problem"]), ("none", None))
        got = management_screen.set_repo(self.connection, "channels", checkout,
                                          {"drive": {"folder": "Briefs/x"}, "notion": {}}, "none")
        written = '{"drive":{"folder":"Briefs/x"},"notion":{}}'
        self.assertEqual((got["field"], got["value"], got["before"]), ("channels", written, "none"))
        self.assertIn("sd-research-kit render", got["remedy"])
        self.assertEqual(row()["channels"], written)
        with self.assertRaises(workflow.StaleItem):
            management_screen.set_repo(self.connection, "channels", checkout, None, "none")
        with self.assertRaises(repos.RepoRefusal) as refused:
            management_screen.set_repo(self.connection, "channels", checkout, {"notion": {"folder": "a/b"}}, written)
        self.assertIn("one page name", str(refused.exception))
        with patch("sd_db.database.served_by", return_value="hub.example.test:8765"):
            with self.assertRaises(HubOnly) as refused:
                management_screen.set_repo(self.connection, "channels", checkout, None, written)
        self.assertIn("repo channels runs on the sd hub only", str(refused.exception))
        self.assertEqual(row()["channels"], written)
        got = management_screen.set_repo(self.connection, "channels", checkout, None, written)
        self.assertEqual((got["value"], got["before"], row()["channels"]), ("none", written, "none"))

    def test_a_channels_write_answers_the_stored_value_when_the_library_keeps_a_feed(self):
        """sd:4632: a set that omits `feed` keeps the stored one, so the answer is the row read back, not the posted object:
        the form's Undo then compares against what the row holds."""
        checkout = self.ids["checkout"]
        feed = '{"feed":{"url":"https://example.test/feed.xml"}}'
        self.connection.execute("UPDATE repo SET channels = ? WHERE path = ?", (feed, checkout))
        self.connection.commit()
        stored = lambda: self.connection.execute("SELECT channels FROM repo WHERE path = ?", (checkout,)).fetchone()[0]  # noqa: E731
        got = management_screen.set_repo(self.connection, "channels", checkout, {"notion": {}}, feed)
        kept = '{"feed":{"url":"https://example.test/feed.xml"},"notion":{}}'
        self.assertEqual(stored(), kept)
        self.assertEqual((got["value"], got["before"]), (kept, feed))
        got = management_screen.set_repo(self.connection, "channels", checkout, {"notion": {}}, kept)
        self.assertEqual(got["value"], kept, "a set that changes nothing answers the row, still")

    def test_the_channels_answer_is_read_in_the_transaction_that_wrote_it(self):
        """sd:4632: a writer between the write and the read-back would put its setting into this form's Undo as `before`."""
        checkout = self.ids["checkout"]
        seen = []
        real = repos.row_for

        def probe(connection, path):
            seen.append(connection.in_transaction)
            return real(connection, path)

        with patch.object(management_screen.repos, "row_for", probe):
            management_screen.set_repo(self.connection, "channels", checkout, {"drive": {}}, "none")
        self.assertEqual(seen, [True])

    def test_a_stored_channels_value_the_library_refuses_is_named_not_read_as_the_defaults(self):
        # sd:3465: `repo_channels` raises on such a value rather than publish to the defaults; the form says why and offers Clear.
        self.connection.execute("UPDATE repo SET channels = ? WHERE path = ?", ('{"site": {}}', self.ids["checkout"]))
        self.connection.commit()
        got = {r["path"]: r for r in self.document()["repos"]}[self.ids["checkout"]]
        self.assertEqual(got["channels"], '{"site":{}}')
        self.assertIn("'site' is not a channel", got["channels_problem"])

    def test_a_satellite_refuses_a_lane_move_and_writes_nothing(self):
        """sd:3075 part 1: a move holds the lane host's ship lock, which only the hub's dashboard reaches."""
        from sd_db.remote import HubOnly

        with patch("sd_db.database.served_by", return_value="hub.example.test:8765"):
            with self.assertRaises(HubOnly) as refused:
                management_screen.set_repo(self.connection, "lane-host", self.ids["checkout"], "build-2", "hub")
        self.assertIn("repo lane-host runs on the sd hub only", str(refused.exception))
        self.assertIsNone(self.connection.execute(
            "SELECT lane_host FROM repo WHERE path = ?", (self.ids["checkout"],)).fetchone()[0])

    def test_a_repo_carries_its_required_checks_and_its_runtime_pins(self):
        """sd:1629: the overview's columns. Required checks are the protection reading's; runtimes are the checkout's pins."""
        checkout = Path(self.ids["checkout"])
        (checkout / ".python-version").write_text("3.14\n")
        (checkout / "package.json").write_text('{"engines": {"node": ">=22"}}')
        body = {"gaps": [], "detail": {"required_contexts": ["ci", "sd/local-gate"], "strict": True}}
        self.connection.execute("INSERT INTO repo_protection (repo, observed_at, status, default_branch, body) "
                                "VALUES (?, '2026-10-04T01:00:00Z', 'protected', 'main', ?)", (str(checkout), json.dumps(body)))
        self.connection.commit()
        rows = {row["path"]: row for row in self.document()["repos"]}
        row = rows[str(checkout)]
        self.assertEqual((row["protection"]["required"], row["protection"]["strict"]), (["ci", "sd/local-gate"], True))
        self.assertEqual(row["runtimes"], {"python": {"value": "3.14", "source": ".python-version"},
                                           "node": {"value": ">=22", "source": "package.json engines.node"}})
        # A checkout not on disk has no runtime reading, and no protection observation has no required list.
        self.assertIsNone(rows["/repos/system"]["runtimes"])
        self.assertIsNone(rows["/repos/system"]["protection"]["required"])

    def test_a_runtime_pin_comes_from_the_first_file_that_names_one(self):
        cases = (
            ({".python-version": "3.12\n", ".tool-versions": "python 3.13.1\n"}, {"value": "3.12", "source": ".python-version"}, None),
            ({".tool-versions": "nodejs 22.1.0\npython 3.13.1\n", "pyproject.toml": '[project]\nrequires-python = ">=3.11"\n'},
             {"value": "3.13.1", "source": ".tool-versions"}, {"value": "22.1.0", "source": ".tool-versions"}),
            ({"pyproject.toml": '[project]\nrequires-python = ">=3.13"\n', ".nvmrc": "v20\n"},
             {"value": ">=3.13", "source": "pyproject.toml requires-python"}, {"value": "v20", "source": ".nvmrc"}),
            ({".node-version": "\n", "README.md": "python 3.9"}, None, None),
            ({"package.json": "{not json", "pyproject.toml": "[project"},
             {"error": "pyproject.toml is not valid TOML"}, {"error": "package.json is not valid JSON"}),
        )
        for number, (files, python, node) in enumerate(cases):
            with self.subTest(files=sorted(files)):
                root = Path(self.tmp.name) / f"pins-{number}"
                root.mkdir()
                for name, text in files.items():
                    (root / name).write_text(text)
                self.assertEqual(management_screen._runtimes(str(root)), {"python": python, "node": node})

    def test_a_pin_that_is_not_a_regular_file_is_refused_without_blocking(self):
        """sd:2911: a FIFO, or a link to one, is refused before any read; reading one would hang /api/management."""
        import os
        import threading

        root = Path(self.tmp.name) / "fifo-pins"
        root.mkdir()
        os.mkfifo(root / ".python-version")
        os.symlink(root / ".python-version", root / ".nvmrc")
        got = {}
        reader = threading.Thread(target=lambda: got.update(management_screen._runtimes(str(root))), daemon=True)
        reader.start()
        reader.join(5)
        self.assertFalse(reader.is_alive(), "reading a FIFO pin blocked the document")
        self.assertEqual(got, {"python": {"error": ".python-version is not a regular file"},
                               "node": {"error": ".nvmrc is not a regular file"}})

    def test_a_pin_file_past_the_limit_is_refused_after_a_bounded_read(self):
        root = Path(self.tmp.name) / "big-pins"
        root.mkdir()
        (root / "pyproject.toml").write_text("#" * (management_screen.PIN_BYTES + 10))
        reads = []
        real = management_screen.os.read

        def counted(fd, n):
            reads.append(n)
            return real(fd, n)

        with patch.object(management_screen.os, "read", counted):
            got = management_screen._runtimes(str(root))
        self.assertEqual(got["python"], {"error": "pyproject.toml is larger than a pin file"})
        self.assertLessEqual(sum(reads), 2 * (management_screen.PIN_BYTES + 1))

    def test_a_deeply_nested_manifest_is_that_repos_error_not_the_documents(self):
        """sd:2911: tomllib raises RecursionError on deep nesting, which no FAILURES entry caught; the whole document failed."""
        checkout = Path(self.ids["checkout"])
        depth = 15000
        self.assertLess(depth * 2 + 20, management_screen.PIN_BYTES)
        (checkout / "pyproject.toml").write_text("[project]\nx = " + "[" * depth + "]" * depth + "\n")
        doc = self.document()
        self.assertEqual(doc["sources"]["repos"], "")
        rows = {row["path"]: row for row in doc["repos"]}
        self.assertEqual(rows[str(checkout)]["runtimes"]["python"], {"error": "pyproject.toml nests too deeply to read"})

    def test_a_json_parser_that_recurses_too_deep_is_a_reason_too(self):
        """The C JSON scanner takes the nesting these sizes allow; a pure-Python one raises RecursionError (sd:2911)."""
        checkout = Path(self.ids["checkout"])
        (checkout / "package.json").write_text("{}")
        real = json.loads

        def deep(text, *args, **kwargs):
            # package.json is "{}"; the row's declarations column is the text naming "review".
            if text == "{}" or (isinstance(text, str) and '"review"' in text):
                raise RecursionError("maximum recursion depth exceeded")
            return real(text, *args, **kwargs)

        with patch.object(management_screen.json, "loads", deep):
            doc = self.document()
        self.assertEqual(doc["sources"]["repos"], "")
        row = {row["path"]: row for row in doc["repos"]}[str(checkout)]
        self.assertEqual(row["runtimes"]["node"], {"error": "package.json nests too deeply to read"})
        self.assertEqual(row["review"]["error"], "nests too deeply to read")

    def test_a_setting_of_the_wrong_type_is_that_repos_error_not_a_value(self):
        """sd:1629 round 2: one checkout's `{"toString": null}` reached the page, and String() of it stopped every view."""
        checkout = Path(self.ids["checkout"])
        repos.set_declaration(self.connection, str(checkout), "review",
                              {"severity_floor": 7, "copilot_review": {"automatic_deep": {"toString": None}}})
        body = {"gaps": [], "detail": {"required_contexts": ["ci", {"toString": None}], "strict": True}}
        self.connection.execute("INSERT INTO repo_protection (repo, observed_at, status, default_branch, body) "
                                "VALUES (?, '2026-10-04T01:00:00Z', 'protected', 'main', ?)", (str(checkout), json.dumps(body)))
        self.connection.commit()
        doc = self.document()
        self.assertEqual(doc["sources"]["repos"], "")
        row = {row["path"]: row for row in doc["repos"]}[str(checkout)]
        review, guarded = row["review"], row["protection"]
        self.assertEqual((review["severity_floor"], review["automatic_deep"]), (None, None))
        self.assertEqual(review["error"], "severity_floor is not a string; copilot_review.automatic_deep is not true or false")
        self.assertEqual((guarded["required"], guarded["required_error"]), (None, "a required check is not a name"))

    def test_the_document_reads_no_retired_merge_grant(self):
        """sd:4955: the pack retired `sd.assistant_merge` (pack sd:3013); `repo.runner_merge` is the one merge setting, so
        the page runs no `sd config get` and carries no grant source."""
        with patch("subprocess.run", side_effect=AssertionError("a process ran")):
            doc = management_screen.document(self.connection, now=NOW, fleet=fleet, jobs=self.jobs, services=NoServices())
        self.assertNotIn("grant", doc)
        self.assertNotIn("grant", doc["sources"])

    def test_a_satellite_refuses_the_repo_verb_and_writes_nothing(self):
        """sd:1629: the repo settings change on the hub; a satellite's dashboard refuses before it reads or writes the row."""
        from sd_db.remote import HubOnly

        with patch("sd_db.database.served_by", return_value="hub.example.test:8765"):
            with self.assertRaises(HubOnly) as refused:
                management_screen.set_repo(self.connection, "runner-merge", self.ids["checkout"], "auto", "manual")
        self.assertIn("repo runner-merge runs on the sd hub only", str(refused.exception))
        rows = {row["path"]: row for row in self.document()["repos"]}
        self.assertEqual(rows[self.ids["checkout"]]["runner_merge"], "manual")

    def test_the_stale_check_and_the_write_hold_one_write_transaction(self):
        """Copilot on PR #50: two requests could read the same old value, and the late one overwrote.

        While the verb reads the row, a second connection must not be able to
        take the write lock; before the fix it could, and wrote in between.
        """
        import sqlite3

        from sd_db import connect, repos

        other = connect(self.path, busy_timeout=0)
        self.addCleanup(other.close)
        seen = []
        read = repos.row_for

        def racing(connection, path):
            row = read(connection, path)
            try:
                other.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as locked:
                seen.append(str(locked))
            else:
                other.execute("UPDATE repo SET runner_merge = 'auto' WHERE path = ?", (row["path"],))
                other.execute("COMMIT")
                seen.append("the other writer got in")
            return row

        with patch.object(repos, "row_for", racing):
            management_screen.set_repo(self.connection, "runner-merge", self.ids["checkout"], "auto", "manual")
        self.assertEqual(seen, ["database is locked"])


SECRET = "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY"


def keys(profile, **more):
    """A stand-in for `shared_upload.credentials`: no `aws` runs, nothing reaches AWS."""
    return {"AccessKeyId": "AKIDEXAMPLE", "SecretAccessKey": SECRET, **more}


def no_keys(profile):
    raise RuntimeError(f"aws configure export-credentials --profile {profile} exited 255: Unable to locate credentials")


def upload_config(case, text="SHARED_UPLOAD_BUCKET=example-bucket\nSHARED_UPLOAD_REGION=us-east-1\n"
                             "SHARED_UPLOAD_PROFILE=example-uploader\n"):
    """`<config>/shared-upload/.env` in the case's scratch config folder (support.ScreenCase points there)."""
    folder = Path(case.tmp.name) / "config" / "shared-upload"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / ".env").write_text(text, encoding="utf-8")
    return folder / ".env"


class TheSharedUploadDocument(ScreenCase):
    """sd:5405: the shared bucket's console link, the current upload link (one setting row) and Regenerate."""

    MOMENT = datetime.datetime(2026, 9, 6, 11, 0, tzinfo=datetime.timezone.utc)

    def document(self):
        return management_screen.document(self.connection, now=NOW, fleet=fleet, jobs=JobsBackend(self.tmp.name, jobs=[]),
                                          services=NoServices())

    def regenerate(self, credentials=keys, moment=None):
        return upload_link.regenerate(self.connection, now=moment or self.MOMENT, credentials=credentials)

    def rows(self):
        return self.connection.execute("SELECT count(*) FROM state WHERE kind = 'setting' AND key = ?",
                                       (upload_link.KEY,)).fetchone()[0]

    def test_no_config_file_is_not_set_up_and_names_the_path(self):
        doc = self.document()
        self.assertEqual(doc["sources"]["upload"], "")
        up = doc["upload"]
        path = str(Path(self.tmp.name) / "config" / "shared-upload" / ".env")
        self.assertEqual((up["set_up"], up["config"], up["link"]), (False, path, None))
        self.assertIn(path, up["remedy"])
        self.assertIn("SHARED_UPLOAD_BUCKET and SHARED_UPLOAD_REGION and SHARED_UPLOAD_PROFILE are not set", up["remedy"])
        with self.assertRaisesRegex(ValueError, "not set up"):
            self.regenerate()
        self.assertEqual(self.rows(), 0)

    def test_a_change_me_value_is_unset_and_an_exported_value_wins(self):
        upload_config(self, "SHARED_UPLOAD_BUCKET=change-me\nSHARED_UPLOAD_REGION=us-east-1\nSHARED_UPLOAD_PROFILE=p\n")
        self.assertEqual(self.document()["upload"]["remedy"].split(" is not set")[0], "SHARED_UPLOAD_BUCKET")
        with patch.dict("os.environ", {"SHARED_UPLOAD_BUCKET": "exported-bucket"}):
            up = self.document()["upload"]
        self.assertEqual((up["set_up"], up["bucket"]), (True, "exported-bucket"))

    def test_a_config_file_that_does_not_read_is_the_source_s_reason_not_unset(self):
        path = upload_config(self)
        path.write_bytes(b"SHARED_UPLOAD_BUCKET=\xff\n")
        doc = self.document()
        self.assertIsNone(doc["upload"])
        self.assertIn("utf-8", doc["sources"]["upload"])

    def test_set_up_with_no_link_shows_the_console_and_the_public_pattern(self):
        upload_config(self)
        up = self.document()["upload"]
        self.assertEqual((up["set_up"], up["bucket"], up["region"], up["prefix"]), (True, "example-bucket", "us-east-1", "inbox/"))
        self.assertEqual(up["console"], "https://s3.console.aws.amazon.com/s3/buckets/example-bucket?region=us-east-1&tab=objects")
        self.assertEqual(up["public"],
                         "https://example-bucket.s3.us-east-1.amazonaws.com/<link id>/inbox/<upload id>/<file name>")
        self.assertEqual((up["link_state"], up["link"], up["link_reason"]), ("none", None, ""))

    def test_regenerate_signs_with_the_tool_stores_one_row_and_answers_no_link(self):
        upload_config(self)
        calls = []
        status, answer = self.regenerate(lambda profile: calls.append(profile) or keys(profile))
        self.assertEqual(calls, ["example-uploader"])
        self.assertEqual((status, answer), (200, {"prefix": "inbox/", "expiry": "2026-09-13T11:00:00Z", "temporary": None}))
        self.assertEqual(self.rows(), 1)
        up = self.document()["upload"]
        self.assertEqual(up["link_state"], "current")
        link = up["link"]
        tool = upload_link._tool()
        folder = self.stored_link()["prefix"]
        url, fields, expiry = tool.presigned_post("example-bucket", "us-east-1", folder, keys("p"), 7 * 24 * 3600,
                                                  500 * 1024 * 1024, self.MOMENT)
        self.assertEqual((link["url"], link["fields"], link["expiry"]), (url, fields, expiry))
        self.assertEqual(link["curl"], upload_link._curl(tool, url, fields, folder))
        tail = tool.curl_line(url, {k: v for k, v in fields.items() if k != "key"})[4:]
        self.assertTrue(link["curl"].endswith(tail.replace("-F file=@/path/to/file", '-F "file=@\\"$g\\""') + ")"))
        self.assertTrue(link["curl"].startswith("(printf 'File to upload: ' >&2; IFS= read -r f"))
        self.assertEqual(link["public"],
                         f"https://example-bucket.s3.us-east-1.amazonaws.com/{folder}<upload id>/<file name>")
        policy = json.loads(base64.b64decode(fields["policy"]))
        self.assertIn(["starts-with", "$key", folder], policy["conditions"])
        self.assertIn({"bucket": "example-bucket"}, policy["conditions"])
        # The answer and the toast built from it never hold what grants the upload.
        self.assertNotIn(fields["x-amz-signature"], json.dumps(answer))
        self.assertNotIn(fields["policy"], json.dumps(answer))

    def test_each_upload_with_the_curl_line_lands_under_its_own_key(self):
        """Review of build/sd-2328: the key was `inbox/${filename}`, so two uploads of one file name, from one
        link or two, overwrote each other. The curl line gives each upload its own random folder under the
        prefix, which the signed policy's `starts-with` allows; S3 still fills in the file name."""
        import re
        import subprocess
        upload_config(self)
        self.regenerate()
        up = self.document()["upload"]
        keys_seen = [subprocess.run(["sh", "-c", 'curl() { for a; do case $a in key=*) echo "$a";; esac; done; }; '
                                    + up["link"]["curl"]], input=__file__ + "\n", capture_output=True, text=True,
                                   check=True).stdout.strip()
                     for _ in range(2)]
        for key in keys_seen:
            self.assertRegex(key, r"^key=[0-9a-f]{16}/inbox/[0-9a-f]{16}/\$\{filename\}$")
            self.assertTrue(key.startswith("key=" + self.stored_link()["prefix"]))
        self.assertNotEqual(keys_seen[0], keys_seen[1])
        self.assertTrue(re.search(r"x-amz-signature=", up["link"]["curl"]))

    NAMES = ("plain.pdf", "my report.pdf", "my  report (final).pdf", "Ada's \"plan\"; v2, final $1.pdf")

    def typed(self, path):
        """Each form an uploader gives `path` in: as it is, dragged into a terminal (backslash-escaped, with the
        space the terminal adds), and in single or double quotes as a shell writes them."""
        import re
        return {"raw": path,
                "dragged": re.sub(r"([^A-Za-z0-9_./-])", r"\\\1", path) + " ",
                "single-quoted": "'" + path.replace("'", "'\\''") + "'",
                "double-quoted": '"' + re.sub(r'(["$`\\])', r"\\\1", path) + '"'}

    def test_the_curl_line_reads_the_path_in_any_form_and_sends_that_file(self):
        """sd:11083, the class: the pasted path went through the shell's parser. Bare, a space split it; in our
        single quotes a dragged path kept its escapes; through `set --` a raw `(` was a syntax error and `$*` made
        two spaces one. The line now reads the path from its input, so no shell parses it, takes it as typed when
        that file exists, and only otherwise as a dragged or quoted form; curl gets it quoted, so `;` and `,` in
        a name are not `-F` syntax."""
        import shutil
        import subprocess
        import tempfile
        upload_config(self)
        self.regenerate()
        line = self.document()["upload"]["link"]["curl"]
        self.assertNotIn("/path/to/file", line, "no path is pasted into the line")
        stub = 'curl() { for a; do case $a in file=*) printf "%s\\n" "$a";; esac; done; }; '
        with tempfile.TemporaryDirectory() as folder:
            folder = str(Path(folder).resolve() / "up loads")
            Path(folder).mkdir()
            for name in self.NAMES:
                path = f"{folder}/{name}"
                Path(path).write_text("x")
                quoted = path.replace("\\", "\\\\").replace('"', '\\"')
                for shell in [s for s in ("sh", "dash", "bash", "zsh") if shutil.which(s)]:
                    for form, text in self.typed(path).items():
                        with self.subTest(shell=shell, name=name, form=form):
                            done = subprocess.run([shell, "-c", stub + line], input=text + "\n", capture_output=True,
                                                  text=True, check=False)
                            self.assertEqual((done.returncode, done.stdout.splitlines()), (0, [f'file=@"{quoted}"']),
                                             done.stderr)

    def test_the_curl_line_s_own_curl_uploads_a_file_whose_name_holds_curl_syntax(self):
        """curl's `-F file=@path` reads `;` and `,` in a bare path as its own syntax: the line quotes the path
        for curl. Run with the real curl against a local server, the file's bytes arrive under its name."""
        import http.server
        import subprocess
        import tempfile
        import threading
        got = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                got.append(self.rfile.read(int(self.headers["Content-Length"])))
                self.send_response(204)
                self.end_headers()

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        tool = upload_link._tool()
        line = upload_link._curl(tool, f"http://127.0.0.1:{server.server_port}/", {"key": "k", "policy": "p"},
                                 "0123456789abcdef/inbox/")
        with tempfile.TemporaryDirectory() as folder:
            for n, name in enumerate(self.NAMES):
                path = f"{Path(folder).resolve()}/{name}"
                Path(path).write_text(f"bytes of file {n}")
                for form, text in self.typed(path).items():
                    with self.subTest(name=name, form=form):
                        del got[:]
                        done = subprocess.run(["sh", "-c", line], input=text + "\n", capture_output=True, text=True,
                                              check=False, timeout=30)
                        self.assertEqual(done.returncode, 0, done.stderr)
                        self.assertEqual(len(got), 1)
                        self.assertIn(f"bytes of file {n}".encode(), got[0])
                        self.assertIn(name.rsplit(" ", 1)[-1].encode(), got[0], "the file name's tail is sent")

    def test_a_home_relative_path_is_read_as_the_shell_reads_it(self):
        """sd:11083, round 4: `read -r` kept the tilde of `~/report.pdf`, so the line looked for a folder named
        `~` and uploaded nothing. A typed path that is no file and starts `~/` is read under $HOME, raw or with
        escapes; a quoted one is not, as in a shell; and a file really under a folder named `~` is taken as typed."""
        import os
        import shutil
        import subprocess
        import tempfile
        upload_config(self)
        self.regenerate()
        line = self.document()["upload"]["link"]["curl"]
        stub = 'curl() { for a; do case $a in file=*) printf "%s\n" "$a";; esac; done; }; '
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder).resolve() / "ho me"
            (home / "Down loads").mkdir(parents=True)
            (home / "Down loads" / "my report.pdf").write_text("x")
            (home / "~").mkdir()
            (home / "~" / "literal.pdf").write_text("x")
            env = {**os.environ, "HOME": str(home)}
            cases = {"~/Down loads/my report.pdf\n": (0, [f'file=@"{home}/Down loads/my report.pdf"']),
                     "~/Down\\ loads/my\\ report.pdf \n": (0, [f'file=@"{home}/Down loads/my report.pdf"']),
                     "~/literal.pdf\n": (0, ['file=@"~/literal.pdf"']),
                     "'~/Down loads/my report.pdf'\n": (1, []),
                     "~/Down loads/none.pdf\n": (1, [])}
            for shell in [s for s in ("sh", "dash", "bash", "zsh") if shutil.which(s)]:
                for text, expected in cases.items():
                    with self.subTest(shell=shell, text=text):
                        done = subprocess.run([shell, "-c", stub + line], input=text, capture_output=True, text=True,
                                              check=False, env=env, cwd=home)
                        self.assertEqual((done.returncode, done.stdout.splitlines()), expected, done.stderr)

    def test_a_tool_line_without_the_one_file_placeholder_is_refused(self):
        """The line is built around the tool's `-F file=@/path/to/file`: a tool line without it is not shown."""
        class Tool:
            line = "curl https://example.test/"

            def curl_line(self, url, fields):
                return self.line
        with self.assertRaisesRegex(ValueError, "no one /path/to/file"):
            upload_link._curl(Tool(), "https://example.test/", {}, "0123456789abcdef/inbox/")

    def test_a_path_that_names_no_file_uploads_nothing_and_says_so(self):
        import subprocess
        upload_config(self)
        self.regenerate()
        line = self.document()["upload"]["link"]["curl"]
        stub = 'curl() { echo ran; }; '
        for text in ("", "\n", "/no/such/file here.pdf\n"):
            with self.subTest(text=text):
                done = subprocess.run(["sh", "-c", stub + line], input=text, capture_output=True, text=True, check=False)
                self.assertNotEqual(done.returncode, 0)
                self.assertEqual(done.stdout, "", "curl ran without a file")
                self.assertIn("no such file", done.stderr)

    def stored_link(self):
        from sd_db import writes as db_writes
        return json.loads(db_writes.read_settings(self.connection, [upload_link.KEY])[upload_link.KEY])

    def test_each_link_is_signed_for_a_folder_of_its_own(self):
        """Review of build/sd-2328, second round: every link was signed for `inbox/`, so the form of one link
        could write `inbox/report.pdf` over another link's upload, whatever folder the curl line drew. Each
        link's policy now takes keys under its own random folder only, so no link reaches another's files."""
        upload_config(self)
        folders = []
        for minute in (0, 5):
            self.regenerate(moment=self.MOMENT + datetime.timedelta(minutes=minute))
            body, link = self.stored_link(), self.document()["upload"]["link"]
            self.assertRegex(body["prefix"], r"^[0-9a-f]{16}/inbox/$")
            policy = json.loads(base64.b64decode(body["fields"]["policy"]))
            self.assertIn(["starts-with", "$key", body["prefix"]], policy["conditions"])
            self.assertNotIn(["starts-with", "$key", "inbox/"], policy["conditions"])
            self.assertEqual(body["fields"]["key"], body["prefix"] + "${filename}")
            self.assertIn(f'"key={body["prefix"]}$(', link["curl"])
            self.assertEqual(link["public"], f"https://example-bucket.s3.us-east-1.amazonaws.com/{body['prefix']}"
                                             "<upload id>/<file name>")
            folders.append(body["prefix"])
        self.assertNotEqual(*folders)

    def test_a_legacy_upload_of_the_same_name_leaves_the_new_link_s_file_intact(self):
        """Lane review at a9f4b4338: a link signed before the folders takes any key starting `inbox/` until it
        expires. A new link's folder sat under `inbox/`, so the old form could write a new link's key over its
        file. The folder now comes first, as the tool's own links (sd:11052): no new key starts `inbox/`."""
        import subprocess
        upload_config(self)
        self.regenerate()
        up = self.document()["upload"]
        key = subprocess.run(["sh", "-c", 'curl() { for a; do case $a in key=*) echo "$a";; esac; done; }; '
                              + up["link"]["curl"]], input=__file__ + "\n", capture_output=True, text=True,
                                   check=True).stdout.strip()
        stored = {key.removeprefix("key=").replace("${filename}", "report.pdf"): "new link"}
        # S3 takes a legacy form's key, whatever the holder types, when it starts with the policy's prefix.
        for typed in list(stored):
            if typed.startswith(upload_link.PREFIX):
                stored[typed] = "legacy link"
        self.assertEqual(list(stored.values()), ["new link"])

    def test_a_link_signed_for_all_of_inbox_or_a_folder_that_does_not_read_is_not_offered(self):
        """A row signed before each link had its folder takes any key under `inbox/`, and a row's prefix goes
        into the curl line's double quotes: neither is offered as the current link."""
        upload_config(self)
        self.regenerate()
        body = self.stored_link()
        for prefix in ("inbox/", "inbox/0123456789abcdef/", "$(touch owned)/inbox/", "0123456789abcdef/inbox/x/",
                       "0123456789abcdef/other/"):
            writes.set_setting(self.connection, upload_link.KEY, json.dumps({**body, "prefix": prefix}))
            up = self.document()["upload"]
            with self.subTest(prefix=prefix):
                self.assertEqual((up["link_state"], up["link"]), ("other", None))
                self.assertIn("Regenerate signs one", up["link_reason"])

    def test_a_second_regenerate_replaces_the_shown_link(self):
        upload_config(self)
        self.regenerate()
        first = self.document()["upload"]["link"]
        self.regenerate(moment=self.MOMENT + datetime.timedelta(minutes=5))
        second = self.document()["upload"]["link"]
        self.assertEqual(self.rows(), 2)
        self.assertNotEqual(first["fields"]["x-amz-signature"], second["fields"]["x-amz-signature"])
        self.assertEqual(second["expiry"], "2026-09-13T11:05:00Z")

    def test_keys_the_profile_cannot_give_are_a_502_and_write_nothing(self):
        upload_config(self)
        status, answer = self.regenerate(no_keys)
        self.assertEqual(status, 502)
        self.assertIn("No link was signed: aws configure export-credentials --profile example-uploader exited 255",
                      answer["error"])
        self.assertEqual(self.rows(), 0)
        self.assertEqual(self.document()["upload"]["link_state"], "none")

    def test_temporary_keys_say_when_the_link_stops(self):
        upload_config(self)
        status, answer = self.regenerate(lambda p: keys(p, SessionToken="token", Expiration="2026-09-06T18:00:00+00:00"))
        self.assertEqual(answer["temporary"], "2026-09-06T18:00:00+00:00")
        self.assertEqual(self.document()["upload"]["link"]["temporary"], "2026-09-06T18:00:00+00:00")

    def test_a_link_whose_temporary_keys_expired_is_expired(self):
        """Review of build/sd-2328: a link signed with temporary keys stops when they expire, yet the section
        offered it as current until its own 7-day expiry. Its expiry is the earlier of the two; keys whose
        expiry is unknown or does not read give no current link."""
        upload_config(self)
        before = datetime.datetime.fromisoformat(NOW.replace("Z", "+00:00")) - datetime.timedelta(hours=1)
        stopped = before.isoformat(timespec="seconds")
        status, answer = self.regenerate(lambda p: keys(p, SessionToken="token", Expiration=stopped),
                                         moment=before - datetime.timedelta(hours=1))
        self.assertEqual((status, answer["expiry"]), (200, stopped))
        up = self.document()["upload"]
        self.assertEqual((up["link_state"], up["link"]["expiry"]), ("expired", stopped))

    def test_regenerate_never_replaces_a_link_with_one_it_cannot_offer(self):
        """sd:11054: temporary keys whose expiry is unknown, does not read, or has passed sign a link the
        section never offers as current, yet Regenerate stored it over a usable one. It refuses with a 502
        and keeps the row."""
        upload_config(self)
        moment = datetime.datetime.fromisoformat(NOW.replace("Z", "+00:00"))
        self.assertEqual(self.regenerate(moment=moment)[0], 200)
        usable = self.document()["upload"]["link"]["url"]
        passed = (moment - datetime.timedelta(minutes=1)).isoformat(timespec="seconds")
        for expiration in (None, "soon", passed, moment.isoformat(timespec="seconds")):
            with self.subTest(expiration=expiration):
                status, answer = self.regenerate(
                    lambda p, e=expiration: keys(p, SessionToken="token", **({"Expiration": e} if e else {})),
                    moment=moment)
                self.assertEqual(status, 502)
                self.assertIn("No link was signed", answer["error"])
                self.assertIn("temporary keys", answer["error"])
                self.assertNotIn(SECRET, json.dumps(answer))
                up = self.document()["upload"]
                self.assertEqual((up["link_state"], up["link"]["url"], self.rows()), ("current", usable, 1))

    def test_a_bad_size_cap_is_refused_before_any_keys_are_read(self):
        upload_config(self, "SHARED_UPLOAD_BUCKET=b\nSHARED_UPLOAD_REGION=us-east-1\nSHARED_UPLOAD_PROFILE=p\n"
                            "SHARED_UPLOAD_MAX_MB=lots\n")
        with self.assertRaisesRegex(ValueError, "SHARED_UPLOAD_MAX_MB"):
            self.regenerate(no_keys)
        self.assertEqual(self.rows(), 0)

    def test_a_link_signed_for_another_bucket_is_not_the_current_link(self):
        upload_config(self)
        self.regenerate()
        upload_config(self, "SHARED_UPLOAD_BUCKET=other-bucket\nSHARED_UPLOAD_REGION=us-east-1\n"
                            "SHARED_UPLOAD_PROFILE=example-uploader\n")
        up = self.document()["upload"]
        self.assertEqual((up["link_state"], up["link"]), ("other", None))
        self.assertIn("signed for example-bucket in us-east-1 under inbox/", up["link_reason"])

    def test_an_expired_link_says_so(self):
        upload_config(self)
        self.regenerate(moment=self.MOMENT - datetime.timedelta(days=8))
        up = self.document()["upload"]
        self.assertEqual((up["link_state"], up["link"]["expiry"]), ("expired", "2026-09-05T11:00:00Z"))

    def test_a_row_that_does_not_read_is_unknown_not_none_signed(self):
        upload_config(self)
        for body in ("not json", json.dumps({"bucket": "example-bucket"}), json.dumps([1])):
            writes.set_setting(self.connection, upload_link.KEY, body)
            up = self.document()["upload"]
            with self.subTest(body=body):
                self.assertEqual((up["link_state"], up["link"]), ("unread", None))
                self.assertIn("does not read; Regenerate replaces it", up["link_reason"])


class ThePage(BrowserSession):
    fleet_backend = staticmethod(fleet)

    def setUp(self):
        patcher = patch("sd_db.services.ServiceBackend", NoServices)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.backend = JobsBackend(self.tmp.name, jobs=[("quiet", "idle", 0, None)])
        super().setUp()
        with_built_ins(self)
        self.ids = seed(self)

    def test_the_old_address_answers_404(self):
        """sd:15977: Machines holds this script's Fleet and Sessions; test_v2_health reads that page's policy and scripts."""
        self.assertEqual(self.request("/management")[0], 404)

    def test_the_data_route_needs_a_session_and_takes_no_query(self):
        self.assertEqual(self.request("/api/management")[0], 403)
        cookie = {"Cookie": self.cookie}
        self.assertEqual(self.request("/api/management?view=lane", headers=cookie)[0], 400)
        status, _, body = self.request("/api/management", headers=cookie)
        self.assertEqual(status, 200)
        doc = json.loads(body)
        self.assertEqual(doc["sources"]["services"], "")
        self.assertIn(self.ids["checkout"], [row["path"] for row in doc["repos"]])

    def test_the_repo_write_flips_once_and_refuses_the_same_before_again(self):
        body = {"path": self.ids["checkout"], "value": "auto", "before": "manual"}
        status, _, got = self.post("/api/repos/runner-merge", body)
        self.assertEqual((status, got["value"], got["before"]), (200, "auto", "manual"))
        self.assertEqual(self.post("/api/repos/runner-merge", body)[0], 409)
        self.assertEqual(self.post("/api/repos/runner-merge", {**body, "value": "sometimes"})[0], 400)
        self.assertEqual(self.post("/api/repos/managed", {"path": self.ids["checkout"], "value": "yes", "before": "yes"})[0], 400)
        self.assertEqual(self.post("/api/repos/mode", {"path": self.ids["checkout"], "value": "x", "before": "y"})[0], 404)

    def test_the_dependabot_route_flips_once_and_refuses_a_stale_before_and_a_bad_word(self):
        """sd:3984: `/api/repos/dependabot` takes yes or no and the value the page showed."""
        body = {"path": self.ids["checkout"], "value": "yes", "before": "no"}
        status, _, got = self.post("/api/repos/dependabot", body)
        self.assertEqual((status, got["field"], got["value"], got["before"]), (200, "dependabot", "yes", "no"))
        self.assertEqual(self.post("/api/repos/dependabot", body)[0], 409)
        self.assertEqual(self.post("/api/repos/dependabot", {**body, "value": "always", "before": "yes"})[0], 400)

    def test_the_github_issues_route_flips_once_and_refuses_a_stale_before_and_a_bad_word(self):
        """sd:4840: `/api/repos/github-issues` takes off, read or ask and the value the page showed."""
        body = {"path": self.ids["checkout"], "value": "read", "before": "off"}
        status, _, got = self.post("/api/repos/github-issues", body)
        self.assertEqual((status, got["field"], got["value"], got["before"]), (200, "github_issues", "read", "off"))
        self.assertEqual(self.post("/api/repos/github-issues", body)[0], 409)
        self.assertEqual(self.post("/api/repos/github-issues", {**body, "value": "on", "before": "read"})[0], 400)

    def test_the_github_issues_route_takes_file_and_leaves_it(self):
        """Pack sd:15778: `file`, the forge issue loop, is a word the route sets and a `before` it accepts."""
        body = {"path": self.ids["checkout"], "value": "file", "before": "off"}
        status, _, got = self.post("/api/repos/github-issues", body)
        self.assertEqual((status, got["value"], got["before"]), (200, "file", "off"))
        status, _, got = self.post("/api/repos/github-issues", {**body, "value": "read", "before": "file"})
        self.assertEqual((status, got["value"], got["before"]), (200, "read", "file"))

    def test_the_issues_scope_route_flips_once_and_refuses_a_stale_before_and_a_bad_word(self):
        """pack sd:7672: `/api/repos/issues-scope` takes all or mine and the value the page showed."""
        body = {"path": self.ids["checkout"], "value": "mine", "before": "all"}
        status, _, got = self.post("/api/repos/issues-scope", body)
        self.assertEqual((status, got["field"], got["value"], got["before"]), (200, "issues_scope", "mine", "all"))
        self.assertEqual(self.post("/api/repos/issues-scope", body)[0], 409)
        self.assertEqual(self.post("/api/repos/issues-scope", {**body, "value": "some", "before": "mine"})[0], 400)

    def test_the_lane_host_route_moves_once_and_refuses_a_stale_before_and_a_bad_name(self):
        """sd:3075, acceptance 2: `Build_2` is a 400 naming the rule; a repeated move is a stale 409."""
        body = {"path": self.ids["checkout"], "value": "build-2", "before": "hub"}
        status, _, got = self.post("/api/repos/lane-host", body)
        self.assertEqual((status, got["value"], got["before"]), (200, "build-2", "hub"))
        self.assertEqual(self.post("/api/repos/lane-host", body)[0], 409)
        status, _, got = self.post("/api/repos/lane-host", {**body, "value": "Build_2", "before": "build-2"})
        self.assertEqual(status, 400)
        self.assertIn("not a lane host", got["error"])
        status, _, got = self.post("/api/repos/lane-host", {**body, "path": "/nowhere", "value": "hub", "before": "build-2"})
        self.assertEqual(status, 400)
        self.assertIn("not a registered repository", got["error"])
        self.assertEqual(self.post("/api/repos/lane-host", {**body, "value": "", "before": "build-2"})[0], 400)

    def test_the_channels_route_writes_once_and_refuses_an_old_before_a_bad_folder_and_a_satellite(self):
        """sd:3465 acceptance: a form changes a repo's row, and a second form posted with the old value is refused."""
        body = {"path": self.ids["checkout"], "value": {"notion": {"folder": "Example"}}, "before": "none"}
        status, _, got = self.post("/api/repos/channels", body)
        self.assertEqual((status, got["value"], got["before"]), (200, '{"notion":{"folder":"Example"}}', "none"))
        self.assertIn("sd-research-kit render", got["remedy"])
        status, _, got = self.post("/api/repos/channels", {**body, "value": {"drive": {}}})
        self.assertEqual((status, got.get("reload")), (409, True))
        status, _, got = self.post("/api/repos/channels", {**body, "value": {"drive": {"folder": "../up"}}, "before": '{"notion":{"folder":"Example"}}'})
        self.assertEqual(status, 400)
        self.assertIn("'..' segment", got["error"])
        self.assertEqual(self.post("/api/repos/channels", {**body, "value": "drive="})[0], 400)
        self.assertEqual(self.post("/api/repos/channels", {**body, "before": None})[0], 400)
        with patch("sd_db.database.served_by", return_value="hub.example.test:8765"):
            status, _, got = self.post("/api/repos/channels", {**body, "value": None, "before": '{"notion":{"folder":"Example"}}'})
        self.assertEqual(status, 400)
        self.assertIn("runs on the sd hub only", got["error"])
        status, _, got = self.post("/api/repos/channels", {**body, "value": None, "before": '{"notion":{"folder":"Example"}}'})
        self.assertEqual((status, got["value"]), (200, "none"))

    def test_end_session_is_a_route_that_refuses_a_post_without_its_evidence(self):
        """sd:5126: the page-registered write answers; a post that does not name a session id and pid ends nothing."""
        for body in ({}, {"id": "s-wait"}, {"id": "s-wait", "pid": "100"}):
            status, _, got = self.post("/api/machines/sessions/end", body)
            self.assertEqual(status, 400)
            self.assertIn("Name the session's id and the pid the page showed.", got["error"])

    def test_refresh_repos_answers_and_takes_no_values(self):
        """sd:5614: the post writes nothing; as an answered post it invalidates the fleet snapshot (sd:4955)."""
        status, _, got = self.post("/api/repos/refresh", {})
        self.assertEqual((status, got), (200, {"refreshed": True}))
        status, _, got = self.post("/api/repos/refresh", {"path": "/x"})
        self.assertEqual(status, 400)
        self.assertIn("takes no values", got["error"])

    def test_refresh_satellites_writes_a_new_request_and_takes_no_values(self):
        """sd:5108: each post is a new request id; a post that carries values is refused and writes nothing."""
        status, _, first = self.post("/api/machines/satellites/refresh", {})
        self.assertEqual(status, 200)
        self.assertRegex(first["id"], r"^[0-9a-f]{16}$")
        status, _, second = self.post("/api/machines/satellites/refresh", {})
        self.assertNotEqual(second["id"], first["id"])
        status, _, got = self.post("/api/machines/satellites/refresh", {"host": "sat-a"})
        self.assertEqual(status, 400)
        self.assertIn("takes no values", got["error"])
        doc = json.loads(self.request("/api/management", headers={"Cookie": self.cookie})[2])
        self.assertEqual(doc["satellites"]["request"], second)

    def test_regenerate_signs_through_the_route_and_takes_no_values(self):
        """sd:5405: the post carries nothing; the answer holds the expiry, the document the link."""
        status, _, got = self.post("/api/machines/upload/regenerate", {})
        self.assertEqual(status, 400)
        self.assertIn("Shared upload is not set up", got["error"])
        upload_config(self)
        status, _, got = self.post("/api/machines/upload/regenerate", {"prefix": "other/"})
        self.assertEqual(status, 400)
        self.assertIn("takes no values", got["error"])
        with patch.object(upload_link._tool(), "credentials", keys):
            status, _, got = self.post("/api/machines/upload/regenerate", {})
        self.assertEqual((status, sorted(got)), (200, ["expiry", "prefix", "temporary"]))
        doc = json.loads(self.request("/api/management", headers={"Cookie": self.cookie})[2])
        self.assertEqual((doc["upload"]["link_state"], doc["upload"]["link"]["expiry"]), ("current", got["expiry"]))
        with patch.object(upload_link._tool(), "credentials", no_keys):
            status, _, got = self.post("/api/machines/upload/regenerate", {})
        self.assertEqual(status, 502)
        self.assertIn("No link was signed", got["error"])

    def test_the_repo_write_is_refused_on_a_satellite(self):
        """sd:1629: the POST passes the session and CSRF checks, then the verb refuses: a 400 naming the hub, no change."""
        body = {"path": self.ids["checkout"], "value": "yes", "before": "no"}
        with patch("sd_db.database.served_by", return_value="hub.example.test:8765"):
            status, _, got = self.post("/api/repos/managed", body)
        self.assertEqual(status, 400)
        self.assertIn("runs on the sd hub only", got["error"])
        status, _, got = self.post("/api/repos/managed", body)
        self.assertEqual((status, got["value"], got["before"]), (200, "yes", "no"))


# The Management stand-in adds what the page reads beyond Tasks': a <main> to listen on, CSS.escape, and the shell's
# row and context calls.
EXTRA = r"""
var CSS = { escape: s => s };
var MAIN = El('main');
var baseQuery = document.querySelector;
document.querySelector = sel => sel === 'main' ? MAIN : baseQuery(sel);
// A sub-view lamp's value is a child the page fills: each element answers querySelector with one child per selector.
// sd:15784: a document holds the panels of its own views only (PANELS, set per page in run_page); management.js draws
// a view where its panel is, so a panel of another document is not there to find.
var PANELS = [];
var baseById = document.getElementById;
document.getElementById = id => { if (/^view-/.test(id) && !PANELS.includes(id.slice(5))) return null;
  var e = baseById.call(document, id);
  if (!e.kids) { e.kids = {}; e.querySelector = sel => { if (!e.kids[sel]) { e.kids[sel] = El(id + ' ' + sel);
    e.kids[sel].after = f => { e.html = (e.html || '') + (f.html || ''); }; } return e.kids[sel]; }; } return e; };
"""
SHELL_EXTRA = r"""
var ROW = null;
window.shell.row = (...a) => a.length ? (ROW = a[0]) : ROW;
window.shell.setContext = () => {};
OUT.urls = []; OUT.qs = [];
window.shell.url = p => { OUT.urls.push({ view: VIEW_NOW, p: p.get('page'), q: p.get('q') }); OUT.qs.push(p.toString()); };
// The shell's view switch (shell.js, view:start) as management.js meets it: the hash's view, else the first; show() fires
// 'shell:view' on a change, as a tab, a v key or a lamp does.
var VIEW_NOW = null; OUT.shown = [];
// The Area pick (areas, area, inArea, areaSet, areaCounts) stays the shared stand-in's (sd:15772).
window.shell.view = { ...window.shell.view,
  current: () => VIEW_NOW || (/^#view=([a-z]+)$/.exec(location.hash || '') || [])[1] || window.PAGE_VIEWS[0].id,
  show: id => { OUT.shown.push(id); const was = window.shell.view.current(); VIEW_NOW = id;
    if (was !== id) document.dispatchEvent(new CustomEvent('shell:view', { detail: { id } })); return true; },
  count: (id, n) => { (OUT.counts = OUT.counts || {})[id] = n; } };
"""
# The two documents that load management.js (sd:15784, sd:15977): Machines holds Fleet and Sessions; Repos is the GitHub
# plugin's page, whose document holds the one panel. Each entry is the address and the panels.
PAGES = {"machines": ("/machines", ["machines", "sessions"]), "repos": ("/github/repos", ["repos"])}
# Health's Machine document of one machine as Machines reads it (/api/machines/machine): the hub alone, nothing to watch.
HUB = "hub-a"


def press_card(host):
    """The click on a machine's card, as the Machines panel hears it."""
    return (" ELS['view-machines'].listeners.click.forEach(f => f({ target: { closest: s => s === '.machine[data-id]'"
            f" ? {{ dataset: {{ id: 'machine:{host}' }} }} : null }} }}));")


def machine_doc(*, hosts=(HUB,), state="ok", n=0, what="", areas=()):
    return {"read": NOW, "machines": {"hub": HUB, "hosts": list(hosts)}, "attention": {"state": state, "n": n, "what": what},
            "areas": list(areas)}


class PageScript(ScreenCase):
    """management.js against the document `management_screen` builds for the seeded database."""

    def setUp(self):
        super().setUp()
        self.ids = seed(self)
        jobs = JobsBackend(self.tmp.name, jobs=[("nightly-sync", "failed", 7, None), ("quiet", "idle", 0, None)])
        stamp(jobs, "nightly-sync", "started=2026-09-06T02:15:00Z\nended=2026-09-06T02:16:30Z\nexit=7\n")
        self.doc = management_screen.document(self.connection, now=NOW, fleet=fleet, jobs=jobs, services=NoServices())

    #: The document a test of this class loads the script in, unless it names one (PAGES).
    page = "machines"

    def run_page(self, body, answer="null", doc=None, search="", extra="", hash="", page=None, machines=None, answers=""):
        """`page` names the document (PAGES); `machines` is Health's Machine document per host, the hub's first (a string
        is a host whose read fails with that reason). `answers` runs once ANSWER is set, before the page's script."""
        pathname, panels = PAGES[page or self.page]
        script = (STAND_IN + EXTRA + MARKUP_JS + "\nconst mk = window.markup.html;\n" + SHELL + SHELL_EXTRA + READ_SHELL + extra
                  + f"\nconst DOC0 = {json.dumps(doc or self.doc)};\n"
                  + f"const MACHINES0 = {json.dumps(machines or {HUB: machine_doc()})};\n"
                  + "const WRITE = " + answer + ";\n"
                  + f"location.search = {json.dumps(search)}; location.hash = {json.dumps(hash)};\n"
                  + f"location.pathname = location.pathname || {json.dumps(pathname)}; PANELS = {json.dumps(panels)};\n"
                  + """ANSWER = (path, body) => {
  if (path === '/api/management') return [200, DOC0];
  if (path.split('?')[0] === '/api/machines/machine') { const host = new URLSearchParams(path.split('?')[1] || '').get('host') || Object.keys(MACHINES0)[0];
    const got = MACHINES0[host]; return typeof got === 'string' ? [503, { error: got }] : [200, got]; }
  return WRITE ? WRITE(path, body) : [200, {}];
};\n""" + answers + COMMANDS_JS + PAGE_JS + "\nvar R = {};\n(async () => { try {\n(DOC_LISTENERS.DOMContentLoaded || []).forEach(f => f());\nawait flush();\n"
                  + body + "\n} catch (e) { OUT.error = String(e) + ' ' + e.stack; } })();\n"
                  + "function run() { OUT.R = R; OUT.toasts = OUT.toasts.map(t => [t.msg, !!t.undo]); return JSON.stringify(OUT); }\n")
        result = subprocess.run([OSASCRIPT, "-l", "JavaScript", "-e", script],
                                capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        out = json.loads(result.stdout)
        self.assertIsNone(out["error"])
        return out


class TheScript(PageScript):
    """Most of these draw Repos or run a repo's command: the Repos document is the default, and a Sessions case names
    Management's (sd:15784)."""

    page = "repos"

    def test_every_command_is_registered_with_its_risk_key_and_run_path(self):
        out = self.run_page("""R.reg = REG.map(c => [c.id, c.on, c.risk, c.key || null,
  typeof c.executes === 'boolean' ? c.executes : null, typeof c.undo === 'function']);""")
        self.assertEqual(out["R"]["reg"], [
            ["repo.runner-merge", "repo", "undo", "m", True, True],
            ["repo.managed", "repo", "undo", "g", True, True],
            ["repo.standard", "repo", "confirm", None, True, False],
            ["repo.lane-host", "repo", "safe", "h", False, False],
            ["repo.pull", "repo", "confirm", "l", True, False],
            ["repo.adversarial-review", "repo", "safe", None, True, False],
            ["repo.adversarial-pr", "repo", "safe", None, True, False],
            ["repo.deep-review", "repo", "safe", None, True, False],
            ["repo.land", "repo", "confirm", "n", True, False],
            ["sddb.run", "sd db change", "undo", "u", True, True],
            ["declaration.write", "declaration change", "undo", "p", True, True],
            ["sddb.withdraw", "sd db change", "safe", None, False, False],
            ["declaration.withdraw", "declaration change", "safe", None, False, False],
            ["repos.refresh", "git state", "safe", None, True, False],
            ["sats.refresh", "satellite refresh", "confirm", None, True, False],
            ["upload.regenerate", "upload link", "confirm", None, True, False],
            ["cs.end", "claude session", "confirm", "e", True, False],
        ])

    def test_land_asks_with_the_preview_previews_again_for_new_items_and_posts_its_revision(self):
        """sd:5104: the confirm shows the preview; a changed Items field reads a new preview before anything is posted."""
        answer = """(path, body) => {
  if (path.startsWith('/api/repos/land/preview')) { const items = new URLSearchParams(path.split('?')[1]).get('items');
    return [200, { spec: items === null ? '7' : items, ready: true, why: '', revision: 'r-' + (items === null ? '7' : items),
      mode: 'branch', branch: 'main', default: 'main', land_branch: 'land/sd-7', worktree: '/w', commits: [],
      groups: [{ item: 7, title: 'T', paths: ['a'] }], cli: 'sd-ship -C /w lane enqueue' }]; }
  if (path === '/api/repos/land') return [200, { ok: true, branch: 'land/sd-7', commits: [{}], lane: { status: 'pending' } }];
  return [200, {}]; }"""
        extra = """OUT.asks = []; var ASKED = ['7; 8: lib/', '7; 8: lib/'];
window.shell.ask = a => { OUT.asks.push([a.body, a.fields[0].value]); return Promise.resolve({ yes: true, values: { items: ASKED.shift(), claim: 'deliver' } }); };"""
        out = self.run_page("""const o = [...OBJ.values()].find(x => x.type === 'repo');
R.got = await cmd('repo.land').run(o); R.previews = cmd('repo.land').previews;""", answer=answer, extra=extra)
        self.assertEqual([a[1] for a in out["asks"]], ["7", "7; 8: lib/"])
        self.assertIn("land/sd-7", out["asks"][0][0])
        self.assertEqual([g for g in out["gets"] if "land" in g][1].split("items=")[1], "7%3B%208%3A%20lib%2F")
        posted = [body for path, body, _ in out["posts"] if path == "/api/repos/land"]
        self.assertEqual(posted, [{"path": posted[0]["path"], "items": "7; 8: lib/", "revision": "r-7; 8: lib/", "claim": "deliver"}])
        self.assertIn("lane pending", out["R"]["got"]["text"])
        self.assertTrue(out["R"]["previews"])

    # Standard setup (sd:5610): a preview answer with one GitHub change and one checkout pending, and the answer the
    # apply gives with each step's result. `used` is the preview's lane history, which picks the sheet's first option.
    def standard_answer(self, used=False, apply="[200, { ...PLAN, applied: true, steps: PLAN.steps.map(s => s.state === 'change' ? { ...s, result: 'changed' } : s) }]"):
        return """(() => { const PLAN = { digest: '%s', used_before: %s, managed: false, steps: [
  { key: 'D1', group: 'row', subject: 'managed', state: 'change', detail: '', before: 'no', after: 'yes' },
  { key: 'G4', group: 'github', subject: 'Delete head branches', state: 'change', detail: '', before: false, after: true },
  { key: 'G7', group: 'github', subject: 'Dependabot alerts', state: 'ok', detail: 'off: a kept choice (sd:5611); never turned on here', before: 'off', after: 'off' },
  { key: 'F1', group: 'checkout', subject: 'tracked fleet files', state: 'pending', detail: '.gitignore: a pull request carries them', before: null, after: '.gitignore' }] };
  return (path, body) => {
    if (path.startsWith('/api/repos/standard/preview')) return [200, PLAN];
    if (path === '/api/repos/standard') return %s;
    return [200, {}]; }; })()""" % ("d" * 64, "true" if used else "false", apply)

    ASKS = """OUT.asks = []; var PICK = [];
window.shell.ask = a => { OUT.asks.push({ title: a.title, body: String(a.body), ok: a.ok, keep: a.keep,
  options: (a.fields || []).map(f => (f.options || []).map(x => x.value)) });
  const next = PICK.shift() || { yes: false, values: {} }; return Promise.resolve(next); };"""

    def test_turning_managed_on_previews_the_standard_by_group_and_applies_the_digest_it_showed(self):
        """sd:5610: first manage leads with the standard; the post carries the preview's digest; the result lists each step."""
        path = self.ids["checkout"]
        out = self.run_page(f"""R.page = ELS['view-repos'].html; PICK = [{{ yes: true, values: {{ run: 'apply' }} }}];
R.got = await cmd('repo.standard').run(C.get('repo:{path}'));""", search=f"?repo={path}",
                            answer=self.standard_answer(), extra=self.ASKS)
        managed = out["R"]["page"].split('data-key="managed"')[1].split('<div class="row"')[0]
        self.assertIn('data-cmd="repo.standard"', managed)
        sheet, result = out["asks"]
        self.assertEqual(sheet["options"], [["apply", "only"]])
        self.assertEqual(sheet["title"], f"Manage {path}?")
        for line in ("Repo settings", "D1 managed: no → yes", "GitHub", "G4 Delete head branches: false → true",
                     "G7 Dependabot alerts: ok", "checkout", "F1 tracked fleet files: pending"):
            self.assertIn(line, sheet["body"])
        self.assertEqual([(p, b) for p, b, _ in out["posts"]], [("/api/repos/standard", {"path": path, "digest": "d" * 64})])
        self.assertIn("G4 Delete head branches: changed", result["body"])
        self.assertEqual(result["ok"], "Check again")
        self.assertEqual(out["R"]["got"]["text"], f"Standard applied · {path}: 2 changed")

    def test_a_repo_with_lane_history_leads_with_manage_only_which_writes_the_one_column(self):
        path = self.ids["checkout"]
        out = self.run_page(f"""PICK = [{{ yes: true, values: {{ run: 'only' }} }}];
R.got = await cmd('repo.managed').run(C.get('repo:{path}'));""", answer=self.standard_answer(used=True), extra=self.ASKS)
        self.assertEqual(out["asks"][0]["options"], [["only", "apply"]])
        self.assertEqual([(p, b) for p, b, _ in out["posts"]], [("/api/repos/managed", {"path": path, "value": "yes", "before": "no"})])
        self.assertEqual(out["R"]["got"]["text"], f"managed yes · {path}")

    def test_a_managed_repo_checks_the_standard_and_a_refused_apply_says_nothing_ran(self):
        path = self.ids["checkout"]
        doc = json.loads(json.dumps(self.doc))
        next(r for r in doc["repos"] if r["path"] == path)["managed"] = "yes"
        out = self.run_page(f"""R.page = ELS['view-repos'].html; PICK = [{{ yes: true, values: {{}} }}];
R.got = await cmd('repo.standard').run(C.get('repo:{path}'));""", doc=doc, search=f"?repo={path}", extra=self.ASKS,
                            answer=self.standard_answer(apply="[409, { error: 'sd fleet standard: a ship is running; try again' }]"))
        row = out["R"]["page"].split('data-key="standard"')[1].split('<div class="row"')[0]
        self.assertIn('data-cmd="repo.standard"', row)
        self.assertEqual(len(out["asks"]), 1)
        self.assertEqual((out["asks"][0]["ok"], out["asks"][0]["options"]), ("Apply standard", []))
        self.assertEqual(out["R"]["got"]["text"], f"Nothing ran · {path}: sd fleet standard: a ship is running; try again")

    def test_a_plan_with_nothing_to_change_asks_nothing(self):
        path = self.ids["checkout"]
        doc = json.loads(json.dumps(self.doc))
        next(r for r in doc["repos"] if r["path"] == path)["managed"] = "yes"
        answer = """(path, body) => path.startsWith('/api/repos/standard/preview')
  ? [200, { digest: 'e', used_before: true, steps: [{ key: 'G4', group: 'github', subject: 'x', state: 'ok' }, { key: 'G1', group: 'github', subject: 'y', state: 'skip' }] }] : [200, {}]"""
        out = self.run_page(f"R.got = await cmd('repo.standard').run(C.get('repo:{path}'));", doc=doc, answer=answer, extra=self.ASKS)
        self.assertEqual(out["asks"], [])
        self.assertEqual(out["R"]["got"]["text"], f"Standard holds · {path}: 1 ok, 1 skip")

    def test_the_page_reads_the_document_and_draws_repos_with_git_state(self):
        out = self.run_page("R.repos = ELS['view-repos'].html;")
        self.assertEqual(out["gets"], ["/api/management"])
        self.assertEqual(out["states"][0]["kind"], "loading")
        self.assertIsNone(out["states"][-1])
        repos = out["R"]["repos"]
        self.assertIn("2 registered", repos)
        self.assertIn("+0/−2", repos)
        self.assertIn("busy", repos)  # a checkout sd db does not list joins the list
        self.assertIn("not registered", repos)
        # The badge still counts failed scheduled jobs, which Health > Jobs lists (sd:11304).
        self.assertEqual(out["attention"][-1], {"state": "warning", "n": 1, "what": "scheduled jobs failed"})

    def test_the_repos_table_has_a_refresh_git_state_command_and_no_hint_line(self):
        """sd:5614: Refresh posts /api/repos/refresh, which makes the next read wait for a fresh git reading. sd:6697: it is
        Refresh git state, a registered command whose tip says it writes nothing."""
        answer = """(p, b) => p === '/api/repos/refresh' ? [200, { refreshed: true }] : [404, { error: 'no' }]"""
        out = self.run_page("""R.html = ELS['view-repos'].html; const c = cmd('repos.refresh');
R.label = c.label; R.does = c.does; R.got = await c.run(C.get('repos:git')); await flush();""", answer=answer)
        self.assertIn('data-cmd="repos.refresh" data-obj="repos:git"', out["R"]["html"])
        self.assertIn("<span>Refresh git state</span>", out["R"]["html"])
        # pack sd:7084: the action sits in the section head's tools, not inside a tally line.
        self.assertRegex(out["R"]["html"], r'<div class="tools"><button class="btn quiet sm" type="button" data-cmd="repos.refresh"')
        self.assertEqual(out["R"]["label"], "Refresh git state")
        self.assertIn("writes nothing", out["R"]["does"])
        self.assertEqual(out["R"]["got"], "Git state refreshed")
        self.assertNotIn("nothing here fetches", out["R"]["html"])
        self.assertNotIn("opens a registered repo's settings", out["R"]["html"])
        self.assertEqual([p[:2] for p in out["posts"]], [["/api/repos/refresh", {}]])

    def test_only_the_sorted_header_carries_aria_sort_and_a_click_moves_it(self):
        """sd:2527: each column with an order sorts through its button; aria-sort is on the sorted th alone."""
        click = "ELS['view-repos'].listeners.click[0]({ target: { closest: s => s === 'button[data-sort]' ? { dataset: { sort: 'managed' } } : null } });"
        sorted_ = r'aria-sort="(\w+)"[^>]*><button class="sorter"[^>]*data-sort="(\w+)"'
        out = self.run_page(f"R.a = ELS['view-repos'].html; {click} R.b = ELS['view-repos'].html; {click} R.c = ELS['view-repos'].html;")
        for key, want in (("a", [("ascending", "name")]), ("b", [("ascending", "managed")]), ("c", [("descending", "managed")])):
            self.assertEqual(re.findall(sorted_, out["R"][key]), want, key)
            self.assertEqual(out["R"][key].count("aria-sort"), 1, key)

    def repos(self, n):
        """The document with n more registered repos, named ~/repos/extra-00 onward."""
        first = self.doc["repos"][0]
        return dict(self.doc, repos=self.doc["repos"] + [dict(first, path=f"~/repos/extra-{i:02d}") for i in range(n)])

    def test_the_pager_is_the_shells_and_keeps_page_and_size_in_the_url(self):
        """sd:2682: shell.list's pager, with sizes 25 to 200; ?page= and ?size= in the URL, and an older ?p=/?n= link still opens."""
        click = "ELS['view-repos'].listeners.click[0]({ target: { closest: s => s === %s ? { dataset: %s } : null } });"
        out = self.run_page("R.a = ELS['view-repos'].html;" + click % ("'.list-pager [data-page]'", "{ page: '2' }")
                            + " R.b = ELS['view-repos'].html;" + click % ("'.list-pager [data-size]'", "{ size: '50' }")
                            + " R.c = ELS['view-repos'].html;", doc=self.repos(30), search="?view=repos")
        total = re.search(r'<span class="range">1–25 of (\d+)</span>', out["R"]["a"]).group(1)
        self.assertGreater(int(total), 25)
        self.assertEqual(re.findall(r'data-size="(\d+)"', out["R"]["a"]), ["25", "50", "100", "200"])
        self.assertIn(f'<span class="range">26–{total} of {total}</span>', out["R"]["b"])
        self.assertIn("page=2", out["qs"])
        self.assertIn(f'<span class="range">1–{total} of {total}</span>', out["R"]["c"])
        self.assertEqual(out["qs"][-1], "size=50")
        out = self.run_page("R.a = ELS['view-repos'].html;", doc=self.repos(30), search="?view=repos&p=2&n=50")
        self.assertIn(f'<span class="range">1–{total} of {total}</span>', out["R"]["a"])
        self.assertEqual(out["qs"][-1], "size=50")

    def test_the_filters_are_activitys_bar_whose_token_removes_the_text_and_clear_all_every_filter(self):
        """sd:2682, sd:5504: Repos' managed and merge filters are selects (sd:15980), the text a token, then Clear all (shell.list.fbar);
        the count sits on the title line while a filter hides rows, never in the bar."""
        click = "document.querySelector('main').listeners.click.forEach(f => f({ target: { closest: s => s === %s ? { dataset: %s } : null } }));"
        out = self.run_page("R.a = ELS['view-repos'].html;" + click % ("'[data-f=\"q\"]'", "{ f: 'q', v: '' }")
                            + " R.b = ELS['view-repos'].html;" + click % ("'[data-fclear]'", "{}")
                            + " R.c = ELS['view-repos'].html; R.box = (OUT.shift ?? null);", search="?view=repos&managed=yes&q=busy")
        def bar(key):
            return re.search(r'<div class="fbar".*?<div class="fsum">.*?</div></div>', out["R"][key], re.S).group(0)
        self.assertIn('data-pick="managed"><option value="">All</option><option value="yes" selected>yes</option><option value="no">no</option></select>', bar("a"))
        self.assertEqual(re.findall(r'class="tok" data-f="(\w+)"', bar("a")), ["q"])
        self.assertTrue(bar("a").endswith('<div class="fsum"><button class="linkbtn" type="button" data-fclear>Clear all</button></div></div>'))
        self.assertNotRegex(re.sub(r"<[^>]+>", " ", bar("a")), r"\b\d+ of \d+\b", "the bar holds no count")
        self.assertRegex(re.search(r'<p class="tally">.*?</p>', out["R"]["a"]).group(0), r"<span>\d+ of \d+ repos</span>")
        self.assertNotIn('class="tok"', bar("b"))
        self.assertEqual(out["qs"][-2], "managed=yes")
        self.assertTrue(bar("c").endswith('<div class="fsum"></div></div>'))
        self.assertNotRegex(re.search(r'<p class="tally">.*?</p>', out["R"]["c"]).group(0), r"\d+ of \d+ repos")
        self.assertEqual((out["qs"][-1], out["R"]["box"]), ("", ""))

    def settings_doc(self):
        """The document with the seeded checkout managed, protected with two required checks, and pinned to Python 3.14."""
        doc = json.loads(json.dumps(self.doc))
        row = next(r for r in doc["repos"] if r["path"] == self.ids["checkout"])
        row["managed"] = "yes"
        row["protection"] = dict(row["protection"], status="protected", required=["ci", "sd/local-gate"], strict=True)
        row["runtimes"] = {"python": {"value": "3.14", "source": ".python-version"}, "node": None}
        return doc

    def test_the_settings_columns_condense_each_managed_repo_to_one_row(self):
        """sd:1629: ?cols=settings swaps the git columns for the settings; floor and Copilot are read, never edited, here."""
        out = self.run_page("R.repos = ELS['view-repos'].html;", doc=self.settings_doc(), search="?view=repos&cols=settings&managed=yes")
        repos = out["R"]["repos"]
        self.assertEqual(re.findall(r'<tr data-id="repo:([^"]+)"', repos), [self.ids["checkout"]])
        cells = dict(re.findall(r'data-k="(\w+)">(.*?)</td>', repos))
        self.assertEqual(set(cells), {"managed", "merge", "lane", "floor", "copilot", "checks", "python", "node"})
        self.assertEqual((cells["managed"], cells["merge"], cells["floor"], cells["copilot"]), ("yes", "manual", "high", "false"))
        self.assertEqual(re.findall(r"<code>([^<]+)</code>", cells["checks"]), ["ci", "sd/local-gate"])
        self.assertIn("3.14", cells["python"])
        self.assertIn("not pinned", cells["node"])
        self.assertNotIn("merge grant", repos)
        self.assertIn("change through the row's review declaration", repos)
        self.assertNotIn("data-set=", repos)
        self.assertEqual(re.findall(r'<select id="([^"]+)"', repos), ["f-managed", "f-merge", "f-research", "f-cols"],
                         "the table edits nothing: its selects are the bar's")

    #: A change on one of the Repos bar's selects; R.focus is the select the redraw gives the keyboard back to.
    PICK = ("ELS['view-repos'].listeners.change.forEach(f => f({ target: { type: 'select-one', dataset: { pick: '%s' }, value: '%s', closest: () => null },"
            " currentTarget: { querySelectorAll: () => [...ELS['view-repos'].html.matchAll(/<select [^>]*data-pick=\"(\\w+)\"/g)]"
            ".map(m => ({ dataset: { pick: m[1] }, focus() { R.focus = m[1]; } })) } })); R.%s = ELS['view-repos'].html;")

    def test_managed_lane_merge_and_research_are_dropdowns_whose_pick_narrows_the_rows(self):
        """sd:15980: three yes-or-no filters without a count are selects with All, and the address keeps each."""
        def rows(html):
            return re.findall(r'<tr data-id="repo:([^"]+)"', html)
        out = self.run_page("R.first = ELS['view-repos'].html;" + self.PICK % ("managed", "yes", "yes") + self.PICK % ("managed", "no", "no")
                            + self.PICK % ("managed", "", "all") + self.PICK % ("merge", "manual", "merge"), doc=self.settings_doc(), search="?view=repos&page=2")
        got = out["R"]
        for key, name, vals in ("managed", "Managed", ("yes", "no")), ("merge", "Lane merge", ("auto", "manual")), ("research", "Research", ("yes", "no")):
            self.assertIn(f'<label class="label" for="f-{key}">{name}</label><select id="f-{key}" class="fsel" data-pick="{key}">'
                          '<option value="" selected>All</option>' + "".join(f'<option value="{v}">{v}</option>' for v in vals) + '</select>', got["first"])
        self.assertEqual(rows(got["yes"]), [self.ids["checkout"]])
        self.assertNotIn(self.ids["checkout"], rows(got["no"]))
        self.assertEqual(rows(got["all"]), rows(got["first"]), "All takes the filter off")
        self.assertEqual(out["qs"][-4:], ["managed=yes", "managed=no", "", "merge=manual"])
        self.assertEqual(got["focus"], "merge", "the redraw replaced the select, so the pick lost the keyboard")

    def test_the_column_set_is_a_control_kept_in_the_url(self):
        """sd:15980: the column set is a display mode, so it is the shell's single select with no All option."""
        out = self.run_page("R.first = ELS['view-repos'].html;" + self.PICK % ("cols", "settings", "a") + self.PICK % ("cols", "git", "b"), doc=self.settings_doc())
        self.assertIn('<label class="label" for="f-cols">Columns</label><select id="f-cols" class="fsel" data-pick="cols">'
                      '<option value="git" selected>git</option><option value="settings">settings</option></select>', out["R"]["first"])
        self.assertEqual(out["R"]["focus"], "cols", "the redraw replaced the select, so the pick lost the keyboard")
        self.assertIn('data-k="floor"', out["R"]["a"])
        self.assertIn('<option value="settings" selected>settings</option>', out["R"]["a"])
        self.assertIn('data-k="branch"', out["R"]["b"])
        self.assertNotIn('data-k="floor"', out["R"]["b"])
        self.assertEqual(out["qs"][-2:], ["cols=settings", ""])

    def test_a_reading_that_failed_is_unknown_with_its_reason(self):
        doc = self.settings_doc()
        row = next(r for r in doc["repos"] if r["path"] == self.ids["checkout"])
        row["protection"] = dict(row["protection"], status="unknown", reason="not yet observed", required=None)
        row["runtimes"] = {"python": {"error": "pyproject.toml is not valid TOML"}, "node": None}
        out = self.run_page("R.repos = ELS['view-repos'].html;", doc=doc, search="?view=repos&cols=settings&managed=yes")
        repos = out["R"]["repos"]
        cells = dict(re.findall(r'data-k="(\w+)">(.*?)</td>', repos))
        self.assertIn("▨", cells["checks"])
        self.assertIn("not yet observed", cells["checks"])
        self.assertIn("pyproject.toml is not valid TOML", cells["python"])

    def test_a_source_that_failed_renders_unknown_with_its_reason(self):
        doc = dict(self.doc, git=None, sessions=None, sources=dict(self.doc["sources"], git="stopped at its budget", sessions="stopped at its budget"))
        out = self.run_page("R.repos = ELS['view-repos'].html;", doc=doc)
        self.assertEqual(out["states"][-1]["kind"], "partial")
        self.assertIn("git, sessions", out["states"][-1]["text"])
        self.assertIn("git state not read: stopped at its budget", out["R"]["repos"])
        out = self.run_page("R.sess = ELS['view-sessions'].html;", doc=doc, page="machines")
        self.assertEqual(out["states"][-1]["kind"], "partial")
        self.assertIn("git, sessions", out["states"][-1]["text"])
        self.assertIn("Sessions were not read", out["R"]["sess"])

    def test_claude_sessions_list_waiting_first_light_the_lamp_and_open_their_facts(self):
        """sd:5106: task, last action, waits on you and safe to exit per session; Details say why it is not safe."""
        out = self.run_page("""R.sess = ELS['view-sessions'].html; const cell = ELS.annunciator.html.split('data-view="sessions"')[1].split('data-view=')[0];
R.lamp = [/data-state="([a-z]+)"/.exec(cell)[1], cell];
selectRow('cs:s-wait', false); R.details = ELS.details.html;""", search="?view=sessions", page="machines")
        sess = out["R"]["sess"]
        self.assertLess(sess.index('data-id="cs:s-wait"'), sess.index('data-id="cs:s-idle"'))
        self.assertIn("#7 Port the page", sess)
        self.assertIn('datetime="2026-09-06T11:58:00Z"', sess)
        self.assertIn("▲</span> permission: Bash", sess)
        self.assertIn("◌</span> no · it waits on you: permission: Bash", sess)
        self.assertIn("●</span> yes", sess)
        self.assertIn("1 builder running", sess)
        self.assertEqual(out["R"]["lamp"][0], "caution")
        self.assertIn("wait", out["R"]["lamp"][1])
        self.assertIn("<h2>hoa</h2>", out["R"]["details"])
        self.assertIn("Why not", out["R"]["details"])
        self.assertIn("via branch sd7-x", out["R"]["details"])

    def test_end_session_confirms_with_what_stops_then_posts_the_id_and_pid_it_showed(self):
        """sd:5126: the row's End session names the agents that stop with it, posts the session and pid, then rereads."""
        doc = json.loads(json.dumps(self.doc))
        wait = doc["claude"]["sessions"][0]
        wait["agents"] = [{"name": "b5126", "builder": True, "state": "stalled", "items": [5126], "description": "",
                           "last": "2026-09-06T11:00:00Z", "age": 3600}]
        wait["watches"] = [{"pid": 900, "command": "sd-ship lane watch"}]
        out = self.run_page("""R.sess = ELS['view-sessions'].html; const o = C.get('cs:s-wait');
R.why = cmd('cs.end').consequence(o); R.cli = cmd('cs.end').cli(o); R.primary = [cmd('cs.end').primary(o), cmd('cs.end').primary(C.get('cs:s-idle'))];
C.run(cmd('cs.end'), o); await flush();""", doc=doc, search="?view=sessions", page="machines",
                            answer="(p, b) => [200, {id: 's-wait', pid: 100, name: 'hoa', ended: 'SIGTERM sent'}]")
        claude = out["R"]["sess"].split('id="agents-h"')[0]
        self.assertIn('<th scope="col">Safe to exit</th><th scope="col" class="act">', claude)
        self.assertEqual(claude.count('<td class="act end">'), 2)
        self.assertEqual(out["confirms"], ["cs.end"])
        self.assertIn("Sends SIGTERM to hoa (PID 100). 1 agent under it stops with it: b5126 (stalled).", out["R"]["why"])
        self.assertIn("Safe to exit: no · it waits on you: permission: Bash.", out["R"]["why"])
        self.assertIn("stay; 1 lane watch it started is not signalled.", out["R"]["why"])
        self.assertEqual(out["R"]["cli"], "kill -TERM 100")
        self.assertEqual(out["R"]["primary"], [True, False])
        self.assertEqual([(p, b) for p, b, _ in out["posts"]], [("/api/machines/sessions/end", {"id": "s-wait", "pid": 100})])
        self.assertEqual(out["toasts"][0], ["End requested · hoa", False])
        # sd:15772: Management reads the machines once, for its Machines view; a write reads the document again, not them.
        self.assertEqual(out["gets"], ["/api/management", "/api/machines/machine", "/api/management"])

    def test_end_session_is_off_without_a_pid(self):
        doc = json.loads(json.dumps(self.doc))
        doc["claude"]["sessions"][1]["pid"] = None
        out = self.run_page("R.when = cmd('cs.end').when(C.get('cs:s-idle'));", doc=doc, search="?view=sessions", page="machines")
        self.assertEqual(out["R"]["when"], "claude agents gave no pid, so there is nothing to signal")

    def test_claude_sessions_not_read_render_unknown_with_the_reason(self):
        doc = dict(self.doc, claude=None, sources=dict(self.doc["sources"], claude="claude is not on PATH"))
        out = self.run_page("""R.sess = ELS['view-sessions'].html;
R.lamp = ELS.annunciator.html.split('data-view="sessions"')[1].split('data-view=')[0];""", doc=doc, search="?view=sessions", page="machines")
        self.assertIn("Claude sessions were not read", out["R"]["sess"])
        self.assertIn("claude is not on PATH", out["R"]["sess"])
        self.assertNotIn("on you", out["R"]["lamp"])

    def test_sessions_or_a_status_not_read_leave_the_lamp_unknown_not_ok(self):
        """Review class (sd:5106 round 1): a wait that was not read is not "nobody waits"."""
        quiet = self.doc["sessions"]
        cell = """R.lamp = ELS.annunciator.html.split('data-view="sessions"')[1].split('data-view=')[0]; R.sess = ELS['view-sessions'].html;"""
        out = self.run_page(cell, doc=dict(self.doc, sessions=quiet, claude=None), search="?view=sessions", page="machines")
        self.assertIn('data-state="unknown"', out["R"]["lamp"])
        self.assertIn("Claude sessions not read", out["R"]["lamp"])
        unheard = dict(CLAUDE, sessions=[dict(claude_row("s-mute", "mute", status="unknown", safe="unknown"), waiting=None)])
        out = self.run_page(cell, doc=dict(self.doc, sessions=quiet, claude=unheard), search="?view=sessions", page="machines")
        self.assertIn('data-state="unknown"', out["R"]["lamp"])
        self.assertIn("not known to wait", out["R"]["lamp"])
        self.assertIn("▨</span> not read</td>", out["R"]["sess"])
        out = self.run_page(cell, doc=dict(self.doc, sessions=quiet, claude=dict(CLAUDE, sessions=[claude_row("s-idle", "system")])),
                            search="?view=sessions", page="machines")
        self.assertIn('data-state="ok"', out["R"]["lamp"])

    def test_a_snapshot_section_says_when_it_was_observed_and_a_stale_one_is_not_green(self):
        git = dict(self.doc["git"], observed="2026-09-06T11:52:00Z", stale=None)
        sess = dict(self.doc["sessions"], observed="2026-09-06T11:31:00Z", stale="git did not answer")
        doc = dict(self.doc, git=git, sessions=sess, claude=dict(self.doc["claude"], sessions=[]))
        repos = self.run_page("R.repos = ELS['view-repos'].html;", doc=doc)["R"]["repos"]
        self.assertIn("git read 11:52 UTC", repos)
        self.assertNotIn("stale", repos)
        out = self.run_page("""R.sess = ELS['view-sessions'].html;
R.lamp = /data-view="sessions" data-state="(\\w+)"/.exec(ELS.annunciator.html)[1];""", doc=doc, page="machines")
        self.assertIn("fleet · 11:31 UTC · <span class=\"g-unknown\">▨</span> stale: git did not answer", out["R"]["sess"])
        self.assertEqual(out["R"]["lamp"], "unknown")

    def test_pull_asks_then_posts_the_registered_path_and_is_off_for_an_unregistered_checkout(self):
        """sd:5888: Pull runs through /api/actions/run; the server checks the checkout again, so the page sends only its key."""
        path = self.ids["checkout"]
        behind = {"path": path, "state": "behind", "remedy": f"git -C {path} pull --ff-only", "branch": "main", "default": "main",
                  "dirty": 0, "ahead": 0, "behind": 2, "headline": "2 behind", "detail": "", "error": None}
        loose = dict(behind, path="/elsewhere/loose")
        doc = dict(self.doc, git=dict(self.doc["git"] or {}, repos=[behind, loose]))
        out = self.run_page(f"""const was = ANSWER; ANSWER = (p, b) => p === '/api/actions/run' ? [200, {{ action: b.action, label: 'Pull', line: 'l', exit: 0, output: 'Fast-forward', cut: false }}] : was(p, b);
R.off = cmd('repo.pull').when(C.get('repo:/elsewhere/loose')); R.on = cmd('repo.pull').when(C.get('repo:{path}'));
shellRun(cmd('repo.pull'), C.get('repo:{path}')); await flush(); R.toast = lastToast().msg;""", doc=doc)
        self.assertEqual(out["R"]["off"], "this checkout is not registered; Pull works only in a registered one")
        self.assertIs(out["R"]["on"], True)
        self.assertEqual(([b for p, b, _ in out["posts"] if p == "/api/actions/run"], out["confirms"]), ([{"action": "repo.pull", "path": path}], ["repo.pull"]))
        self.assertEqual(out["R"]["toast"], "Pull · exit 0 · the output is in Details")

    def test_a_repo_flip_posts_the_verb_with_before_toasts_after_the_write_and_undoes(self):
        path = self.ids["checkout"]
        out = self.run_page(f"""C.run(cmd('repo.runner-merge'), C.get('repo:{path}')); R.early = OUT.toasts.length; await flush();
R.toast = lastToast().msg; const undo = lastToast().undo; await undo(); await flush(); await undo(); await flush();""", answer="(p, b) => [200, {}]")
        posts = [(p, b) for p, b, _ in out["posts"]]
        self.assertEqual(out["R"]["early"], 0, "the toast came before the write landed")
        self.assertEqual(posts, [("/api/repos/runner-merge", {"path": path, "value": "auto", "before": "manual"}),
                                 ("/api/repos/runner-merge", {"path": path, "value": "manual", "before": "auto"})])
        self.assertEqual(out["R"]["toast"], f"runner_merge auto · {path}")
        self.assertEqual(out["posts"][0][2], 64)

    def test_adversarial_review_posts_the_repo_key_and_is_off_for_an_unregistered_checkout(self):
        """sd:5064: a registered repo row asks for {kind: repo, target: its path key}; Details follow the run."""
        path = self.ids["checkout"]
        answer = """(p, b) => p === '/api/adversarial' ? [202, { id: 'r1', state: 'queued', item: null, filed: null }]
  : p === '/api/adversarial/r1' ? [200, { id: 'r1', state: 'done', item: 41, filed: 'written', brief_item: 77 }] : [404, { error: 'no' }]"""
        out = self.run_page(f"""const busy = [...OBJ.values()].find(o => o.type === 'repo' && !o.row.registered);
R.off = cmd('repo.adversarial-review').when(busy); selectRow('repo:{path}');
C.run(cmd('repo.adversarial-review'), C.get('repo:{path}')); await flush(); await flush(); R.det = ELS.details.html;""", answer=answer)
        self.assertEqual(out["posts"], [["/api/adversarial", {"kind": "repo", "target": path}, 64]])
        self.assertEqual(out["R"]["off"], "register this repo first (sd db repo add)")
        self.assertIn('<a href="/items/77">brief sd:77</a>', out["R"]["det"])

    def github_doc(self, pulls):
        doc = json.loads(json.dumps(self.doc))
        row = next(r for r in doc["repos"] if r["path"] == self.ids["checkout"])
        row["remote"] = "git@github.com:Example/Checkout.git"
        doc["pulls"] = pulls
        return doc

    def test_adversarial_review_pr_offers_the_repo_s_open_pull_requests_and_posts_the_one_picked(self):
        """sd:5100: the dialog's select lists the shadow rows for the repo's slug; the post names the repo and the number."""
        path = self.ids["checkout"]
        doc = self.github_doc({"example/checkout": [{"number": 12, "title": "Add x", "author": "a", "url": "u12"},
                                                    {"number": 9, "title": "Fix y", "author": "b", "url": "u9"}]})
        answer = """(p, b) => p === '/api/adversarial' ? [202, { id: 'r1', state: 'queued', item: null, filed: null }]
  : p === '/api/adversarial/r1' ? [200, { id: 'r1', state: 'done', item: null, filed: 'written', brief_item: 78 }] : [404, { error: 'no' }]"""
        out = self.run_page(f"""const o = C.get('repo:{path}'), c = cmd('repo.adversarial-pr');
R.fields = c.fields(o); R.on = c.when(o); selectRow('repo:{path}');
FIELD_VALUES = {{ pr: '9' }}; C.run(c, o); await flush(); await flush(); R.det = ELS.details.html;""",
                            answer=answer, doc=doc)
        self.assertEqual(out["confirms"], ["repo.adversarial-pr"])
        self.assertEqual(out["R"]["on"], True)
        self.assertEqual(out["R"]["fields"], [{"name": "pr", "label": "Pull request", "options": [
            {"value": "12", "label": "#12 Add x"}, {"value": "9", "label": "#9 Fix y"}]}])
        self.assertEqual(out["posts"], [["/api/adversarial", {"kind": "change", "target": path, "pr": 9}, 64]])
        self.assertIn("<h3>Adversarial review: PR</h3>", out["R"]["det"])
        self.assertIn('<a href="/items/78">brief sd:78</a>', out["R"]["det"])

    def test_adversarial_review_pr_is_off_with_its_reason(self):
        path = self.ids["checkout"]
        script = f"R.why = cmd('repo.adversarial-pr').when(C.get('repo:{path}'));"
        for doc, said in ((self.github_doc({}), "no open pull request as of the last GitHub sync"),
                          (self.github_doc(None), "pull requests not read: the reading carries none"),
                          (dict(self.doc, pulls={"example/checkout": [{"number": 1, "title": "t"}]}),
                           "not a GitHub repository, so it has no pull requests")):
            with self.subTest(said=said):
                self.assertEqual(self.run_page(script, doc=doc)["R"]["why"], said)

    def test_deep_review_asks_first_then_posts_the_repo_and_shows_its_progress(self):
        """sd:5100: the confirm names the bound and the read-only sub-agents; Details shows the run against its bound."""
        path = self.ids["checkout"]
        # The stand-in's setTimeout runs at once, so the first poll answers settled; the running draw is caught as it lands.
        answer = """(p, b) => p === '/api/adversarial' ? [202, { id: 'd1', state: 'running', item: null, filed: null,
    started: new Date(Date.now() - 600000).toISOString(), timeout: 5400 }]
  : p === '/api/adversarial/d1' ? [200, { id: 'd1', state: 'done', item: null, filed: 'written', brief_item: 79 }] : [404, { error: 'no' }]"""
        out = self.run_page(f"""const o = C.get('repo:{path}'), c = cmd('repo.deep-review');
R.asks = c.askFirst; R.says = c.consequence(o); R.off = c.when([...OBJ.values()].find(x => x.type === 'repo' && !x.row.registered));
document.addEventListener('adversarial:run', e => {{ if (e.detail.run.state === 'running') R.det = ELS.details.html; }});
selectRow('repo:{path}'); C.run(c, o); await flush(); await flush(); R.end = ELS.details.html;""", answer=answer)
        self.assertTrue(out["R"]["asks"])
        self.assertEqual(out["confirms"], ["repo.deep-review"])
        self.assertIn("up to 8 read-only helpers, for up to 90 minutes", out["R"]["says"])
        self.assertEqual(out["R"]["off"], "register this repo first (sd db repo add)")
        self.assertEqual(out["posts"], [["/api/adversarial", {"kind": "deep", "target": path}, 64]])
        self.assertIn("<h3>Deep review</h3>", out["R"]["det"])
        self.assertIn("Run d1 is running, 10 of at most 90 min.", out["R"]["det"])
        self.assertIn('<a href="/items/79">brief sd:79</a>', out["R"]["end"])

    def test_deep_review_settings_show_in_details_and_point_at_settings(self):
        """sd:5109, sd:5784: Details shows each setting and where it comes from; the Settings page changes them, so
        Management offers no dialog, button or command for them."""
        path = self.ids["checkout"]
        doc = json.loads(json.dumps(self.doc))
        doc["deep"]["adversarial.deep.model"] = {"value": "fable", "from": "database"}
        out = self.run_page(f"""R.button = ELS['view-repos'].html.includes('data-deep-settings'); R.cmd = !!cmd('repo.deep-settings');
R.obj = !!C.get('deep:settings'); selectRow('repo:{path}'); R.det = ELS.details.html;""", doc=doc)
        self.assertIn("Deep review settings: model <b>fable</b> · effort <b>max</b> (default)", out["R"]["det"])
        self.assertIn("sub-agents at most <b>8</b> (default). <a href=\"/settings\">Settings</a> changes them", out["R"]["det"])
        self.assertEqual((out["R"]["button"], out["R"]["cmd"], out["R"]["obj"]), (False, False, False))

    def test_deep_review_settings_not_read_are_named_in_details(self):
        path = self.ids["checkout"]
        doc = dict(self.doc, deep=None, sources=dict(self.doc["sources"], deep="the setting adversarial.deep.agents wants x"))
        out = self.run_page(f"selectRow('repo:{path}'); R.det = ELS.details.html;", doc=doc)
        self.assertIn("Deep review settings not read: the setting adversarial.deep.agents wants x.", out["R"]["det"])

    def test_the_repo_page_has_no_writing_pieces_row(self):
        """sd:13589: `repo.pieces_source` left with migration 057, so its row went too."""
        out = self.run_page("R.page = ELS['view-repos'].html;", search=f"?repo={self.ids['checkout']}")
        self.assertIn('data-key="lane_host"', out["R"]["page"])
        self.assertNotIn("Writing pieces from", out["R"]["page"])

    def test_the_repo_page_shows_the_lane_host_and_move_lane_runs_the_verb_and_undoes(self):
        """sd:3075, acceptance 3: the list and the page show the host; the field offers hub and each named host;
        Run posts the move with the value the page showed, and Undo moves it back."""
        doc = json.loads(json.dumps(self.doc))
        doc["repos"].append(dict(doc["repos"][0], path="/srv/other", lane_host="build-3"))
        path = self.ids["checkout"]
        out = self.run_page("""R.page = ELS['view-repos'].html; propose('lane_host', 'build-2'); R.cmd = pending[0].cmd; R.note = pending[0].note;
C.run(cmd('sddb.run'), pending[0]); await flush(); R.toast = lastToast().msg; await lastToast().undo(); await flush();""",
                            doc=doc, search=f"?repo={path}", answer="(p, b) => [200, {}]")
        page = out["R"]["page"]
        self.assertIn('data-key="lane_host"', page)
        self.assertIn('data-set="lane_host"', page)
        self.assertEqual(re.findall(r'<option value="([^"]+)"></option>', page.split('id="lane-hosts"')[1]), ["hub", "build-3"])
        self.assertEqual(out["R"]["cmd"], f"sd db repo lane-host '{path}' 'build-2'")
        # sd:3284: the queue lives in the hub database, so the move takes the pending entries with it.
        self.assertIn("Queued changes follow", out["R"]["note"])
        self.assertEqual([(p, b) for p, b, _ in out["posts"]],
                         [("/api/repos/lane-host", {"path": path, "value": "build-2", "before": "hub"}),
                          ("/api/repos/lane-host", {"path": path, "value": "hub", "before": "build-2"})])
        self.assertEqual(out["R"]["toast"], "Ran locally · Merge machine: hub → build-2")
        out = self.run_page("R.repos = ELS['view-repos'].html;", doc=doc)
        cells = re.findall(r'data-k="lane">([^<]*)</td>', out["R"]["repos"])
        self.assertIn("hub", cells)
        self.assertIn("build-3", cells)

    # The channels form's inputs: document.querySelector answers each `#ch-form [data-ch...]` selector from FORM.
    FORM = """const FORM = {}; const fill = (c, on, folder) => { FORM[`#ch-form [data-ch="${c}"]`] = { checked: on }; FORM[`#ch-form [data-chf="${c}"]`] = { value: folder }; };
const pageQuery = document.querySelector; document.querySelector = sel => FORM[sel] || pageQuery(sel);
"""

    def test_the_channels_form_shows_the_defaults_proposes_the_verb_runs_it_and_undoes(self):
        """sd:3465: a repo with no setting shows the defaults; a checkbox and a folder per channel propose the
        `sd db repo channels` line; Run posts the value with the setting the page showed and toasts the render remedy;
        Undo writes the old setting back; a form with no channel checked proposes nothing."""
        path = self.ids["checkout"]
        name = Path(path).name
        remedy = f"Run `sd-research-kit render` in {path} to publish under it, or wait for the next commit."
        out = self.run_page(self.FORM + """R.page = ELS['view-repos'].html;
fill('notion', true, ''); fill('drive', true, ' Briefs/x ');
propose('channels', 'on'); R.cmd = pending[0].cmd; R.title = pending[0].title; R.note = pending[0].note;
C.run(cmd('sddb.run'), pending[0]); await flush(); R.toast = lastToast().msg; await lastToast().undo(); await flush();
fill('notion', false, ''); fill('drive', false, ''); propose('channels', 'on'); R.left = pending.map(p => p.cmd);""",
                            search=f"?repo={path}", answer="(p, b) => [200, { value: '{\"drive\":{\"folder\":\"Briefs/x\"},\"notion\":{}}', remedy: " + json.dumps(remedy) + " }]")
        page = out["R"]["page"]
        self.assertIn('data-key="channels"', page)
        self.assertIn('<span class="no">none · defaults</span>', page)
        self.assertIn(f"in {name} and Briefs/{name}.", page)
        self.assertEqual(len(re.findall(r'<input type="checkbox" data-set="channels" data-ch="\w+" checked>', page)), 2)
        self.assertIn(f'data-chf="drive" value="" placeholder="Briefs/{name}"', page)
        self.assertNotIn("data-ch-clear", page, "no setting, nothing to clear")
        self.assertEqual(out["R"]["cmd"], f"sd db repo channels '{path}' 'notion=' 'drive=Briefs/x'")
        self.assertEqual(out["R"]["title"], "Publishing: none → notion= drive=Briefs/x")
        self.assertIn("sd-research-kit render", out["R"]["note"])
        self.assertEqual([(p, b) for p, b, _ in out["posts"]],
                         [("/api/repos/channels", {"path": path, "value": {"notion": {}, "drive": {"folder": "Briefs/x"}}, "before": "none"}),
                          ("/api/repos/channels", {"path": path, "value": None, "before": '{"drive":{"folder":"Briefs/x"},"notion":{}}'})])
        self.assertEqual(out["R"]["toast"], f"Ran locally · Publishing: none → notion= drive=Briefs/x · {remedy}")
        self.assertEqual(out["R"]["left"], [f"sd db repo channels '{path}' off"], "no box checked turns publishing off")

    FEED = '{"url":"https://example.test/feed.xml"}'

    def stored_doc(self, text):
        doc = json.loads(json.dumps(self.doc))
        next(r for r in doc["repos"] if r["path"] == self.ids["checkout"])["channels"] = text
        return doc

    def test_the_channels_form_undoes_against_the_value_the_write_answered_when_a_feed_was_kept(self):
        """sd:4632: the library keeps the stored feed, so the row after the write is not the posted object. Undo posts the
        answered value as its `before` and writes back the whole old setting, feed included."""
        path = self.ids["checkout"]
        old = '{"drive":{},"feed":' + self.FEED + '}'
        kept = '{"feed":' + self.FEED + ',"notion":{}}'
        out = self.run_page(self.FORM + """fill('notion', true, ''); fill('drive', false, '');
propose('channels', 'on'); C.run(cmd('sddb.run'), pending[0]); await flush(); await lastToast().undo(); await flush();""",
                            doc=self.stored_doc(old), search=f"?repo={path}",
                            answer="(p, b) => [200, { value: " + json.dumps(kept) + " }]")
        self.assertEqual([(p, b) for p, b, _ in out["posts"]],
                         [("/api/repos/channels", {"path": path, "value": {"notion": {}}, "before": old}),
                          ("/api/repos/channels", {"path": path, "value": {"drive": {}, "feed": json.loads(self.FEED)}, "before": kept})])

    def test_a_form_that_matches_the_stored_channels_proposes_nothing_and_a_feed_only_row_has_no_undo(self):
        """sd:4632: the stored feed is not part of the form's value, so an unchanged form is no change; a row that held
        only a feed cannot be put back by a set, so that write offers no Undo rather than one that drops the feed."""
        path = self.ids["checkout"]
        out = self.run_page(self.FORM + """fill('notion', false, ''); fill('drive', true, '');
propose('channels', 'on'); R.same = pending.length;""",
                            doc=self.stored_doc('{"drive":{},"feed":' + self.FEED + '}'), search=f"?repo={path}")
        self.assertEqual(out["R"]["same"], 0)
        out = self.run_page(self.FORM + """fill('notion', true, ''); fill('drive', false, '');
propose('channels', 'on'); C.run(cmd('sddb.run'), pending[0]); await flush(); await lastToast().undo(); await flush();""",
                            doc=self.stored_doc('{"feed":' + self.FEED + '}'), search=f"?repo={path}",
                            answer="(p, b) => [200, { value: '{}' }]")
        self.assertEqual(len(out["posts"]), 1)
        self.assertIn("nothing to reverse", out["toasts"][-1][0])

    def test_the_publishing_form_offers_no_obsidian_channel(self):
        """Lead review of sd:11255: the vault copy is gone, so the form offers notion and drive only. A row stored with
        obsidian alone reads as every channel off, not the defaults, and offers no Undo, since obsidian cannot be set."""
        path = self.ids["checkout"]
        plain = self.run_page("R.page = ELS['view-repos'].html;", search=f"?repo={path}")["R"]["page"]
        form = plain.split('id="ch-form"')[1].split("</fieldset>")[0]
        self.assertNotIn('data-ch="obsidian"', form)
        self.assertNotIn('data-chf="obsidian"', form)
        self.assertIn('data-ch="notion"', form)
        self.assertNotIn("a folder in Obsidian", plain)
        out = self.run_page("""R.page = ELS['view-repos'].html; propose('channels', null); R.back = pending[0].back;""",
                            doc=self.stored_doc('{"obsidian":{"folder":"Briefs/x"}}'), search=f"?repo={path}")
        page = out["R"]["page"]
        self.assertNotIn("none · defaults", page)
        self.assertIn("off: no channel", page)
        self.assertEqual(len(re.findall(r'data-ch="\w+" checked>', page)), 0)
        self.assertIsNone(out["R"].get("back"))

    def test_both_boxes_unchecked_proposes_off_and_a_stored_off_shows_off(self):
        """Lead review of sd:11255: with obsidian retired, unchecking both boxes is how a repo turns publishing off. It
        proposes `off`, posts {"off": {}} and keeps the feed; a row stored off shows "off: no channel", unchecked."""
        path = self.ids["checkout"]
        old = '{"drive":{},"feed":' + self.FEED + '}'
        out = self.run_page(self.FORM + """fill('notion', false, ''); fill('drive', false, '');
propose('channels', 'on'); R.cmd = pending[0].cmd; R.title = pending[0].title; R.n = pending.length;
C.run(cmd('sddb.run'), pending[0]); await flush();""",
                            doc=self.stored_doc(old), search=f"?repo={path}",
                            answer="(p, b) => [200, { value: " + json.dumps('{"feed":' + self.FEED + ',"off":{}}') + " }]")
        self.assertEqual(out["R"]["n"], 1)
        self.assertEqual(out["R"]["cmd"], f"sd db repo channels '{path}' off")
        self.assertEqual(out["R"]["title"], "Publishing: drive= → off")
        self.assertEqual([(p, b) for p, b, _ in out["posts"]],
                         [("/api/repos/channels", {"path": path, "value": {"off": {}}, "before": old})])
        for stored in ('{"off":{},"feed":' + self.FEED + '}', '{}'):
            with self.subTest(stored=stored):
                page = self.run_page("R.page = ELS['view-repos'].html;", doc=self.stored_doc(stored),
                                     search=f"?repo={path}")["R"]["page"]
                self.assertIn("off: no channel", page)
                self.assertNotIn("retired", page)
                self.assertEqual(len(re.findall(r'data-ch="\w+" checked>', page)), 0)
                self.assertNotIn("Inbound off", page)

    def test_the_channels_form_shows_a_stored_feed_as_text_and_offers_no_field_for_it(self):
        """sd:4192: an inbound key the row holds shows beside the channels, display only; a feed alone is no outbound
        setting, so the defaults show and every channel box stays on."""
        path = self.ids["checkout"]
        both = self.run_page("R.page = ELS['view-repos'].html;", search=f"?repo={path}",
                             doc=self.stored_doc('{"drive":{},"feed":' + self.FEED + '}'))["R"]["page"]
        alone = self.run_page("R.page = ELS['view-repos'].html;", search=f"?repo={path}",
                              doc=self.stored_doc('{"feed":' + self.FEED + '}'))["R"]["page"]
        for page in (both, alone):
            self.assertIn("Inbound feed", page)
            self.assertIn("<code>https://example.test/feed.xml</code>", page)
            self.assertNotIn('data-chf="feed"', page)
            self.assertNotIn('data-ch="feed"', page)
        self.assertIn("drive Briefs/", both)
        self.assertEqual(len(re.findall(r'data-ch="\w+" checked>', both)), 1)
        self.assertIn('<span class="no">none · defaults</span>', alone)
        self.assertEqual(len(re.findall(r'data-ch="\w+" checked>', alone)), 2)
        plain = self.run_page("R.page = ELS['view-repos'].html;", search=f"?repo={path}")["R"]["page"]
        self.assertNotIn("Inbound", plain)

    def test_the_email_aliases_field_proposes_the_verb_posts_only_email_and_undoes(self):
        """sd:4191: the repo's mail aliases are their own field. The write names only `email`, so the library keeps the
        channels and the other inbound keys; Undo writes the whole old setting back; an unchanged or emptied field
        proposes nothing, since only Clear setting removes the key."""
        path = self.ids["checkout"]
        old = '{"drive":{},"email":{"aliases":["acme"]}}'
        new = '{"drive":{},"email":{"aliases":["acme","kiln"]}}'
        out = self.run_page("""R.page = ELS['view-repos'].html; propose('mail_aliases', 'kiln, acme'); R.cmd = pending[0].cmd;
R.title = pending[0].title; C.run(cmd('sddb.run'), pending[0]); await flush(); await lastToast().undo(); await flush();
propose('mail_aliases', 'acme'); R.same = pending.length; propose('mail_aliases', ''); R.empty = pending.length;""",
                            doc=self.stored_doc(old), search=f"?repo={path}", answer="(p, b) => [200, { value: " + json.dumps(new) + " }]")
        page = out["R"]["page"]
        self.assertIn('data-key="mail_aliases"', page)
        self.assertIn('data-set="mail_aliases" value="acme"', page)
        self.assertNotIn("Inbound email", page)
        self.assertEqual(out["R"]["cmd"], f"sd db repo channels '{path}' 'email=acme,kiln'")
        self.assertEqual(out["R"]["title"], "Email aliases: acme → acme,kiln")
        self.assertEqual([(p, b) for p, b, _ in out["posts"]],
                         [("/api/repos/channels", {"path": path, "value": {"email": {"aliases": ["acme", "kiln"]}}, "before": old}),
                          ("/api/repos/channels", {"path": path, "value": json.loads(old), "before": new})])
        self.assertEqual((out["R"]["same"], out["R"]["empty"]), (0, 0))
        self.assertEqual(out["toasts"][-1], ["Not proposed: an alias field cannot be emptied alone. Clear setting removes the whole setting.", False])

    def test_aliases_on_a_row_with_no_setting_undo_to_none_and_a_row_without_aliases_has_no_undo(self):
        """sd:4191: a set that names `email` over NULL is undone by clearing; over a setting without aliases, writing the
        old setting back would keep the new aliases, so that write offers no Undo."""
        path = self.ids["checkout"]
        out = self.run_page("""propose('mail_aliases', 'acme'); C.run(cmd('sddb.run'), pending[0]); await flush();
await lastToast().undo(); await flush();""", search=f"?repo={path}", answer="(p, b) => [200, { value: '{\"email\":{\"aliases\":[\"acme\"]}}' }]")
        self.assertEqual([b["value"] for _, b, _ in out["posts"]], [{"email": {"aliases": ["acme"]}}, None])
        out = self.run_page("""propose('mail_aliases', 'acme'); C.run(cmd('sddb.run'), pending[0]); await flush();
await lastToast().undo(); await flush();""", doc=self.stored_doc('{"drive":{}}'), search=f"?repo={path}",
                            answer="(p, b) => [200, { value: '{}' }]")
        self.assertEqual(len(out["posts"]), 1)
        self.assertIn("nothing to reverse", out["toasts"][-1][0])

    def test_a_channels_value_the_library_refuses_shows_why_and_clear_writes_none_without_an_undo(self):
        # sd:3465: such a value is not read as the defaults; it cannot be written back, so the clear has no Undo.
        path = self.ids["checkout"]
        doc = json.loads(json.dumps(self.doc))
        row = next(r for r in doc["repos"] if r["path"] == path)
        row.update(channels='{"site":{}}', channels_problem="'site' is not a channel; expected notion or drive")
        out = self.run_page("""R.page = ELS['view-repos'].html; propose('channels', null); R.title = pending[0].title;
C.run(cmd('sddb.run'), pending[0]); await flush(); R.toast = lastToast().msg; await lastToast().undo(); await flush();""",
                            doc=doc, search=f"?repo={path}", answer="(p, b) => [200, {}]")
        page = out["R"]["page"]
        self.assertIn("Cannot be used: &#39;site&#39; is not a channel", page)
        self.assertIn("data-ch-clear", page)
        self.assertNotIn(" checked>", page.split('id="ch-form"')[1].split("</fieldset>")[0])
        self.assertEqual(out["R"]["title"], 'Publishing: {"site":{}} → none')
        self.assertEqual([(p, b) for p, b, _ in out["posts"]], [("/api/repos/channels", {"path": path, "value": None, "before": '{"site":{}}'})])
        self.assertEqual(out["R"]["toast"], 'Ran locally · Publishing: {"site":{}} → none')
        self.assertEqual(out["toasts"][-1], ['Run not undone · Publishing: {"site":{}} → none: nothing to reverse', False])

    def test_the_repo_page_shows_github_issues_and_the_toggle_runs_the_verb_and_undoes(self):
        """sd:4840: off, read or ask, written through `sd db repo github-issues`; an unread setting shows no toggle."""
        path = self.ids["checkout"]
        out = self.run_page("""R.page = ELS['view-repos'].html; propose('github_issues', 'ask'); R.cmd = pending[0].cmd;
C.run(cmd('sddb.run'), pending[0]); await flush(); R.toast = lastToast().msg; await lastToast().undo(); await flush();""",
                            search=f"?repo={path}", answer="(p, b) => [200, {}]")
        self.assertIn('data-set="github_issues"', out["R"]["page"])
        self.assertEqual(out["R"]["cmd"], f"sd db repo github-issues '{path}' ask")
        self.assertEqual([(p, b) for p, b, _ in out["posts"]],
                         [("/api/repos/github-issues", {"path": path, "value": "ask", "before": "off"}),
                          ("/api/repos/github-issues", {"path": path, "value": "off", "before": "ask"})])
        self.assertEqual(out["R"]["toast"], "Ran locally · GitHub issues: off → ask")
        self.assertIn('data-v="file"', out["R"]["page"])  # pack sd:15778: the fourth word has its segment
        doc = json.loads(json.dumps(self.doc))
        next(r for r in doc["repos"] if r["path"] == path)["github_issues"] = None
        page = self.run_page("R.page = ELS['view-repos'].html;", doc=doc, search=f"?repo={path}")["R"]["page"]
        cell = page.split('data-key="github_issues"')[1].split('<div class="row"')[0]
        self.assertIn("not read", cell)
        self.assertNotIn('data-set="github_issues"', cell)

    def test_an_undo_with_no_answer_reads_again_and_says_its_outcome_is_not_known(self):
        """pack sd:9485: the inverse loaded again only on a 409, and an undo with no answer toasted 'not undone'."""
        path = self.ids["checkout"]
        out = self.run_page("""propose('github_issues', 'ask'); C.run(cmd('sddb.run'), pending[0]); await flush();
R.before = OUT.gets.length; await lastToast().undo(); await flush(); R.after = OUT.gets.length;""",
                            search=f"?repo={path}",
                            answer="(p, b) => { if (b.value === 'off') throw new Error('offline'); return [200, {}]; }")
        self.assertGreater(out["R"]["after"], out["R"]["before"], "the page was not read again")
        self.assertEqual(out["toasts"][-1], ["Run undo outcome not known · GitHub issues: off → ask: offline", False])

    def test_the_repo_page_shows_the_issues_scope_and_the_toggle_runs_the_verb_and_undoes(self):
        """pack sd:7672: all or mine, written through `sd db repo issues-scope`; an unread setting shows no toggle."""
        path = self.ids["checkout"]
        doc = json.loads(json.dumps(self.doc))
        next(r for r in doc["repos"] if r["path"] == path)["issues_scope"] = "all"
        out = self.run_page("""R.page = ELS['view-repos'].html; propose('issues_scope', 'mine'); R.cmd = pending[0].cmd;
R.note = pending[0].note; C.run(cmd('sddb.run'), pending[0]); await flush(); R.toast = lastToast().msg;
await lastToast().undo(); await flush();""", doc=doc, search=f"?repo={path}", answer="(p, b) => [200, {}]")
        cell = out["R"]["page"].split('data-key="issues_scope"')[1].split('<div class="row"')[0]
        self.assertIn('data-set="issues_scope"', cell)
        self.assertEqual(out["R"]["cmd"], f"sd db repo issues-scope '{path}' mine")
        self.assertIn("assigned to you", out["R"]["note"])
        self.assertEqual([(p, b) for p, b, _ in out["posts"]],
                         [("/api/repos/issues-scope", {"path": path, "value": "mine", "before": "all"}),
                          ("/api/repos/issues-scope", {"path": path, "value": "all", "before": "mine"})])
        self.assertEqual(out["R"]["toast"], "Ran locally · Issue intake: all → mine")
        next(r for r in doc["repos"] if r["path"] == path)["issues_scope"] = None
        page = self.run_page("R.page = ELS['view-repos'].html;", doc=doc, search=f"?repo={path}")["R"]["page"]
        cell = page.split('data-key="issues_scope"')[1].split('<div class="row"')[0]
        self.assertIn("not read", cell)
        self.assertNotIn('data-set="issues_scope"', cell)

    def test_the_repo_page_shows_jira_project_beside_github_issues_and_the_field_runs_the_verb_and_undoes(self):
        """sd:5103: a key or off, written through `sd db repo jira-project`; an empty field is off, a lower-case key is
        upper-cased, the shown value proposes nothing, and an unread setting shows no field. Both issue settings sit
        just before the publish channels."""
        path = self.ids["checkout"]
        doc = json.loads(json.dumps(self.doc))
        next(r for r in doc["repos"] if r["path"] == path)["jira_project"] = "off"
        out = self.run_page("""R.page = ELS['view-repos'].html; propose('jira_project', 'off'); R.same = pending.length;
propose('jira_project', 'example'); R.cmd = pending[0].cmd; R.note = pending[0].note;
C.run(cmd('sddb.run'), pending[0]); await flush(); R.toast = lastToast().msg; await lastToast().undo(); await flush();""",
                            doc=doc, search=f"?repo={path}", answer="(p, b) => [200, {}]")
        page = out["R"]["page"]
        self.assertIn('data-set="jira_project"', page)
        keys = re.findall(r'data-key="(\w+)"', page)
        self.assertEqual(keys[keys.index("github_issues"):keys.index("channels") + 1], ["github_issues", "issues_scope", "jira_project", "channels"])
        self.assertEqual(out["R"]["same"], 0)
        self.assertEqual(out["R"]["cmd"], f"sd db repo jira-project '{path}' 'EXAMPLE'")
        self.assertIn("Jira project EXAMPLE", out["R"]["note"])
        self.assertEqual([(p, b) for p, b, _ in out["posts"]],
                         [("/api/jira/project", {"path": path, "value": "EXAMPLE", "before": "off"}),
                          ("/api/jira/project", {"path": path, "value": "off", "before": "EXAMPLE"})])
        self.assertEqual(out["R"]["toast"], "Ran locally · Jira project: off → EXAMPLE")
        next(r for r in doc["repos"] if r["path"] == path)["jira_project"] = None
        page = self.run_page("R.page = ELS['view-repos'].html;", doc=doc, search=f"?repo={path}")["R"]["page"]
        cell = page.split('data-key="jira_project"')[1].split('<div class="row"')[0]
        self.assertIn("not read", cell)
        self.assertNotIn('data-set="jira_project"', cell)
        # sd:16365: off, the server sends no Jira project, and the page draws no row for it.
        del next(r for r in doc["repos"] if r["path"] == path)["jira_project"]
        page = self.run_page("R.page = ELS['view-repos'].html;", doc=doc, search=f"?repo={path}")["R"]["page"]
        self.assertIn('data-key="github_issues"', page)
        self.assertNotIn("Jira", page)

    def test_the_repo_page_shows_dependabot_and_the_toggle_runs_the_verb_and_undoes(self):
        """sd:3984: yes or no for a repo outside the owner rule; an owner's or a denied repo shows the rule and no toggle."""
        path = self.ids["checkout"]
        out = self.run_page("""R.page = ELS['view-repos'].html; propose('dependabot', 'yes'); R.cmd = pending[0].cmd;
C.run(cmd('sddb.run'), pending[0]); await flush(); R.toast = lastToast().msg; await lastToast().undo(); await flush();""",
                            search=f"?repo={path}", answer="(p, b) => [200, {}]")
        self.assertIn('data-set="dependabot"', out["R"]["page"])
        self.assertEqual(out["R"]["cmd"], f"sd db repo dependabot '{path}' yes")
        self.assertEqual([(p, b) for p, b, _ in out["posts"]],
                         [("/api/repos/dependabot", {"path": path, "value": "yes", "before": "no"}),
                          ("/api/repos/dependabot", {"path": path, "value": "no", "before": "yes"})])
        self.assertEqual(out["R"]["toast"], "Ran locally · Auto-merge dependency updates: no → yes")
        doc = json.loads(json.dumps(self.doc))
        for gate, shown in (("owner", "always (owner)"), ("denied", "denied by name"), (None, "not read")):
            row = next(r for r in doc["repos"] if r["path"] == path)
            row["dependabot_gate"] = gate
            row["dependabot"] = "no" if gate else None
            page = self.run_page("R.page = ELS['view-repos'].html;", doc=doc, search=f"?repo={path}")["R"]["page"]
            cell = page.split('data-key="dependabot"')[1].split('<div class="row"')[0]
            self.assertIn(shown, cell)
            self.assertNotIn('data-set="dependabot"', cell)

    def test_a_refused_write_says_why_and_reads_again(self):
        # Turning managed off is the one-column flip; turning it on opens Standard setup (sd:5610).
        path = self.ids["checkout"]
        doc = json.loads(json.dumps(self.doc))
        next(r for r in doc["repos"] if r["path"] == path)["managed"] = "yes"
        out = self.run_page(f"C.run(cmd('repo.managed'), C.get('repo:{path}')); await flush();", doc=doc,
                            answer="(p, b) => [409, {error: 'managed is no now, not yes'}]")
        self.assertEqual(out["toasts"][-1], [f"{path} not changed: managed is no now, not yes", False])
        self.assertEqual(out["gets"], ["/api/management", "/api/management"])

class TheFindings(PageScript):
    """The Copilot and CodeQL findings on PR #50, one test each."""

    page = "repos"

    def test_a_page_past_the_last_is_clamped_before_the_slice_and_the_url_follows(self):
        out = self.run_page("R.repos = ELS['view-repos'].html;", search="?view=repos&p=3")
        self.assertIn("busy", out["R"]["repos"])
        self.assertEqual(out["urls"][-1]["p"], None)

    def test_a_view_name_from_the_url_is_one_the_document_holds_or_its_first(self):
        """sd:15784: the names are the views whose panel the document holds; any other opens the document's first."""
        for name in ("constructor", "toString", "__proto__", "nope"):
            with self.subTest(name=name):
                out = self.run_page("R.view = view; R.repos = ELS['view-repos'].html;", search=f"?view={name}")
                self.assertEqual(out["R"]["view"], "repos")
                self.assertIn("busy", out["R"]["repos"])
        for name in ("constructor", "nope", "repos", "deploys"):
            with self.subTest(name=name, page="machines"):
                out = self.run_page("R.view = view; R.drawn = ELS['view-machines'].html;", search=f"?view={name}", page="machines")
                self.assertEqual((out["R"]["view"], out["shown"]), ("machines", []))
                self.assertIn('id="machines-h"', out["R"]["drawn"])
        out = self.run_page("view = 'constructor'; try { render(); R.drew = true; } catch (e) { R.refused = e.message; }")
        self.assertEqual(out["R"], {"refused": "no such view: constructor"})

    def test_a_bulk_flip_toasts_once_after_every_write_and_undoes_only_what_landed(self):
        """Copilot 5eccfcac7af7 on PR #50: the shell's bulk group waits for each run's promise (sd:2124's contract)."""
        a, b = self.ids["checkout"], "/repos/system"
        out = self.run_page(f"""C.runBulk(cmd('repo.runner-merge'), [C.get('repo:{a}'), C.get('repo:{b}')]); R.early = OUT.toasts.length;
await flush(); R.group = OUT.toasts.map(t => t.msg); await lastUndo().undo(); await flush(); R.after = OUT.toasts.map(t => t.msg);""",
                            answer=f"(p, b) => b.path === {json.dumps(b)} ? [409, {{error: 'runner_merge is auto now'}}] : [200, {{}}]")
        self.assertEqual(out["R"]["early"], 0, "the group toast came before the writes landed")
        self.assertEqual(out["R"]["group"], ["Switch runner-merge · 1 repo · 1 of 2 refused stale, read again: /repos/system"])
        self.assertEqual([(p, body) for p, body, _ in out["posts"]], [
            ("/api/repos/runner-merge", {"path": a, "value": "auto", "before": "manual"}),
            ("/api/repos/runner-merge", {"path": b, "value": "auto", "before": "manual"}),
            ("/api/repos/runner-merge", {"path": a, "value": "manual", "before": "auto"})])
        self.assertEqual(out["R"]["after"][-1],
                         f"Switch runner-merge undone · 1 of 2 reversed · not reversed: {b} (its change did not land)")


class TheSecondRound(PageScript):
    """Copilot's review of f06cbf5 on PR #50: the review-declaration proposal. The schedule's words moved to Health (sd:11304)."""

    page = "repos"

    LAST = '{\n  "copilot_review": {\n    "automatic_deep": false\n  },\n  "severity_floor": "high"\n}\n'

    def proposal(self, text, calls):
        doc = json.loads(json.dumps(self.doc))
        row = next(r for r in doc["repos"] if r["path"] == self.ids["checkout"])
        body = json.loads(text) if text.startswith("{") and text.rstrip().endswith("}") and "!" not in text else {}
        row["review"] = {"declaration": text, "severity_floor": body.get("severity_floor"),
                         "automatic_deep": (body.get("copilot_review") or {}).get("automatic_deep")}
        return self.run_page(calls + """
R.texts = pending.map(p => p.diff.filter(d => d[0] !== 'del' && d[0] !== 'hd').map(d => d[1]).join('\\n'));
R.parsed = R.texts.map(t => { try { return JSON.parse(t); } catch (e) { return 'invalid: ' + e.message; } });""",
                             doc=doc, search=f"?repo={self.ids['checkout']}")

    def test_removing_the_last_property_leaves_valid_json(self):
        out = self.proposal(self.LAST, "propose('severity_floor', '');")
        self.assertEqual(out["R"]["parsed"], [{"copilot_review": {"automatic_deep": False}}])

    def test_adding_or_changing_the_floor_and_flipping_automatic_deep_leave_valid_json(self):
        bare = '{\n  "copilot_review": {\n    "automatic_deep": false\n  }\n}\n'
        out = self.proposal(bare, "propose('severity_floor', 'medium');")
        self.assertEqual(out["R"]["parsed"], [{"copilot_review": {"automatic_deep": False}, "severity_floor": "medium"}])
        out = self.proposal(self.LAST, "propose('severity_floor', 'low');")
        self.assertEqual(out["R"]["parsed"], [{"copilot_review": {"automatic_deep": False}, "severity_floor": "low"}])
        out = self.proposal(self.LAST, "propose('automatic_deep', 'true');")
        self.assertEqual(out["R"]["parsed"], [{"copilot_review": {"automatic_deep": True}, "severity_floor": "high"}])

    def test_the_diff_shows_only_the_lines_that_change(self):
        out = self.proposal(self.LAST, "propose('severity_floor', ''); R.diff = pending[0].diff;")
        self.assertEqual([d for d in out["R"]["diff"] if d[0] in ("add", "del")],
                         [["del", "  },"], ["del", '  "severity_floor": "high"'], ["add", "  }"]])

    def test_a_review_declaration_that_is_not_json_is_not_proposed(self):
        out = self.proposal('{\n  "severity_floor": "high",\n}\n!', "propose('severity_floor', 'low');")
        self.assertEqual(out["R"]["parsed"], [])
        self.assertEqual(out["toasts"][-1][0], "Not proposed: the review declaration is not a JSON object")

    def test_a_floor_change_gives_the_sd_db_declare_line_not_a_pull_request(self):
        """sd:5159: the policy lives on the repo row; the page drafts `sd db repo declare`, the pack's one writer."""
        out = self.proposal(self.LAST, "propose('severity_floor', 'low'); R.p = [pending[0].type, cmd('declaration.write').cli(pending[0])];")
        path = self.ids["checkout"]
        self.assertEqual(out["R"]["p"], ["declaration change", "sd db repo declare "
                                         f"'{path}' review '{{\"copilot_review\":{{\"automatic_deep\":false}},\"severity_floor\":\"low\"}}'"])

    def test_write_posts_the_declaration_with_the_reading_it_changes_and_undo_writes_the_reading_back(self):
        """sd:5887: Write runs what the sd db repo declare line does; the server refuses a row that changed since `before`."""
        out = self.proposal(self.LAST, """propose('severity_floor', 'low'); C.run(cmd('declaration.write'), pending[0]); await flush();
R.toast = lastToast().msg; R.left = pending.length; await lastToast().undo(); await flush();""".replace("C.run", "OUT.posts.length = 0; C.run"))
        path, after = self.ids["checkout"], {"copilot_review": {"automatic_deep": False}, "severity_floor": "low"}
        self.assertEqual([b for p, b, _ in out["posts"] if p == "/api/actions/run"],
                         [{"action": "declaration.write", "path": path, "kind": "review", "value": after, "before": self.LAST},
                          {"action": "declaration.write", "path": path, "kind": "review", "value": json.loads(self.LAST),
                           "before": json.dumps(after, separators=(",", ":"))}])
        self.assertEqual((out["R"]["toast"], out["R"]["left"]), ("Written · Review rules · Blocking severity: low", 0))

    def test_write_sends_the_latest_reading_and_keeps_a_refused_one(self):
        """sd:5958: Write sent the declaration the proposal was made on as `before`, so after a reread the server refused it
        (409), and the proposal was already gone from the list."""
        newer = '{\n  "categories": ["x"],\n  "severity_floor": "high"\n}\n'
        path = self.ids["checkout"]
        doc = json.loads(json.dumps(self.doc))
        next(r for r in doc["repos"] if r["path"] == path)["review"] = {"declaration": self.LAST, "severity_floor": "high",
                                                                         "automatic_deep": False}
        out = self.run_page("""propose('severity_floor', 'low');
DOC0.repos.find(r => r.path === repoParam).review = %s; await reread();
OUT.posts.length = 0; C.run(cmd('declaration.write'), pending[0]); await flush();
R.left = pending.map(p => p.key);""" % json.dumps({"declaration": newer, "severity_floor": "high"}),
                            doc=doc, search=f"?repo={path}",
                            answer="(p, b) => p === '/api/actions/run' ? [409, {error: 'the declaration changed since this reading'}] : [200, {}]")
        self.assertEqual([(b["before"], b["value"]) for p, b, _ in out["posts"] if p == "/api/actions/run"],
                         [(newer, {"categories": ["x"], "severity_floor": "low"})])
        self.assertEqual(out["R"]["left"], ["severity_floor"])

    # sd:5958 review, class pass: every way Write's `before` and `after` could come from two readings. Each case reads the
    # page's posts: the pair sent is always the declaration a line was drafted on and that line's result.
    def write_after(self, calls, review=None, answer="(p, b) => [200, {}]"):
        path = self.ids["checkout"]
        doc = json.loads(json.dumps(self.doc))
        next(r for r in doc["repos"] if r["path"] == path)["review"] = review or {"declaration": self.LAST, "severity_floor": "high",
                                                                                   "automatic_deep": False}
        out = self.run_page(calls + "\nR.left = pending.map(p => p.key);", doc=doc, search=f"?repo={path}", hash="#view=repos",
                            answer=answer)
        return [(b["before"], b["value"]) for p, b, _ in out["posts"] if p == "/api/actions/run"], out

    def test_a_cleared_declaration_is_not_written_back(self):
        # The blocker: the cleared declaration did not parse, so the line kept its old `after`, and Write sent it with
        # before '' -- the server took it and brought back the removed categories.
        sent, out = self.write_after("""DOC0.repos.find(r => r.path === repoParam).review = { declaration: '{"categories": ["x"], "severity_floor": "high"}', severity_floor: 'high' };
await reread(); propose('severity_floor', 'low');
DOC0.repos.find(r => r.path === repoParam).review = { declaration: null }; await reread();
R.cli = cmd('declaration.write').cli(pending[0]); C.run(cmd('declaration.write'), pending[0]); await flush();""")
        self.assertEqual(sent, [("", {"severity_floor": "low"})])
        self.assertNotIn("categories", out["R"]["cli"])

    def test_a_declaration_that_stops_parsing_turns_write_off(self):
        sent, out = self.write_after("""propose('severity_floor', 'low');
DOC0.repos.find(r => r.path === repoParam).review = { declaration: '{"severity_floor": "high",}' }; await reread();
R.when = cmd('declaration.write').when(pending[0]); R.cli = cmd('declaration.write').cli(pending[0]);
C.run(cmd('declaration.write'), pending[0]); await flush();""")
        self.assertEqual(sent, [])
        self.assertIn("not a JSON object now", out["R"]["when"])
        self.assertNotIn("automatic_deep", out["R"]["cli"])
        self.assertEqual(out["R"]["left"], ["severity_floor"])

    def test_the_starter_writes_onto_no_declaration(self):
        # The starter had no `after` at all: reviewDiff refused the empty declaration, and Write threw.
        click = "ELS['view-repos'].listeners.click.forEach(f => f({ target: { closest: s => s === '[data-create-review]' ? {} : null } }));"
        sent, out = self.write_after(click + "\nC.run(cmd('declaration.write'), pending[0]); await flush();", review={"declaration": None})
        self.assertEqual(sent, [("", {"severity_floor": "high"})])
        self.assertEqual(out["R"]["left"], [])

    def test_the_second_line_writes_on_the_first_lines_reading(self):
        # The first Write lands and the page reads again; the second line is drafted on that reading and sends it.
        answer = """(p, b) => { if (p === '/api/actions/run') DOC0.repos.find(r => r.path === repoParam).review =
  { declaration: JSON.stringify(b.value, null, 2), severity_floor: b.value.severity_floor, automatic_deep: b.value.copilot_review?.automatic_deep };
  return [200, {}]; }"""
        sent, out = self.write_after("""propose('severity_floor', 'low'); propose('automatic_deep', 'true');
C.run(cmd('declaration.write'), pending.find(p => p.key === 'severity_floor')); await flush();
C.run(cmd('declaration.write'), pending[0]); await flush();""", answer=answer)
        both = {"copilot_review": {"automatic_deep": True}, "severity_floor": "low"}
        self.assertEqual(sent, [(self.LAST, both), (json.dumps(both, indent=2), both)])
        self.assertEqual(out["R"]["left"], [])

    def test_two_pending_edits_draft_lines_that_each_carry_both(self):
        """sd:5159 review: each line replaced the whole declaration from the first reading, so running the second dropped
        the first edit. Every pending line now carries every pending edit; withdrawing one drops it from the rest."""
        out = self.proposal(self.LAST, """propose('severity_floor', 'low'); propose('automatic_deep', 'true');
R.both = pending.map(p => JSON.parse(cmd('declaration.write').cli(p).split(' review ')[1].slice(1, -1)));
withdraw('severity_floor', true); R.left = pending.map(p => JSON.parse(cmd('declaration.write').cli(p).split(' review ')[1].slice(1, -1)));""")
        both = {"copilot_review": {"automatic_deep": True}, "severity_floor": "low"}
        self.assertEqual(out["R"]["both"], [both, both])
        self.assertEqual(out["R"]["left"], [{"copilot_review": {"automatic_deep": True}, "severity_floor": "high"}])

    def test_a_new_reading_redrafts_the_pending_line_on_it(self):
        """sd:5159 review, class pass: a reread while a line waits must not leave it writing back the older declaration."""
        doc = json.loads(json.dumps(self.doc))
        row = next(r for r in doc["repos"] if r["path"] == self.ids["checkout"])
        row["review"] = {"declaration": '{\n  "categories": ["x"],\n  "severity_floor": "high"\n}', "severity_floor": "high"}
        out = self.proposal(self.LAST, """propose('severity_floor', 'low');
DOC0.repos.find(r => r.path === repoParam).review = %s; await reread();
R.line = JSON.parse(cmd('declaration.write').cli(pending[0]).split(' review ')[1].slice(1, -1));""" % json.dumps(row["review"]))
        self.assertEqual(out["R"]["line"], {"categories": ["x"], "severity_floor": "low"})

    def settings_page(self, review, body):
        doc = json.loads(json.dumps(self.doc))
        next(r for r in doc["repos"] if r["path"] == self.ids["checkout"])["review"] = review
        return self.run_page(body, doc=doc, search=f"?repo={self.ids['checkout']}", hash="#view=repos")

    def test_a_repos_protection_links_the_github_pages_protection_view_only_where_that_page_is(self):
        """sd:15785: the GitHub page is its plugin's (SHELL_PAGES); without it the note and its link are not drawn."""
        doc = json.loads(json.dumps(self.doc))
        next(r for r in doc["repos"] if r["path"] == self.ids["checkout"])["protection"] = {
            "status": "protected", "gaps": [], "default_branch": "main", "observed_at": NOW, "borrowed_from": None}
        kw = {"doc": doc, "search": f"?repo={self.ids['checkout']}", "hash": "#view=repos"}
        there = self.run_page("R.html = ELS['view-repos'].html;", extra="window.SHELL_PAGES = { GitHub: '/github' };\n", **kw)["R"]["html"]
        self.assertIn('Every repo\'s gaps side by side: <a href="/github#view=protection">GitHub, Protection</a>.', there)
        bare = self.run_page("R.html = ELS['view-repos'].html;", **kw)["R"]["html"]
        self.assertIn("none found", bare)
        self.assertNotIn("side by side", bare)
        self.assertNotIn('href="/github', bare)

    def test_a_row_without_a_declaration_offers_the_starter_line(self):
        click = "ELS['view-repos'].listeners.click.forEach(f => f({ target: { closest: s => s === '[data-create-review]' ? {} : null } }));"
        out = self.settings_page({"declaration": None}, f"R.html = ELS['view-repos'].html; {click} R.cli = cmd('declaration.write').cli(pending[0]);")
        self.assertIn("Add declaration", out["R"]["html"])
        self.assertNotIn("sd-review.json", out["R"]["html"])
        self.assertTrue(out["R"]["cli"].endswith(f"repo declare '{self.ids['checkout']}' review '{{\"severity_floor\":\"high\"}}'"),
                        out["R"]["cli"])

    def test_a_pending_starter_folds_into_a_declaration_a_new_reading_finds(self):
        click = "ELS['view-repos'].listeners.click.forEach(f => f({ target: { closest: s => s === '[data-create-review]' ? {} : null } }));"
        found = {"declaration": '{\n  "categories": ["x"]\n}', "severity_floor": None, "automatic_deep": None}
        out = self.settings_page({"declaration": None}, f"""{click}
DOC0.repos.find(r => r.path === repoParam).review = {json.dumps(found)}; await reread();
R.line = JSON.parse(cmd('declaration.write').cli(pending[0]).split(' review ')[1].slice(1, -1));""")
        self.assertEqual(out["R"]["line"], {"categories": ["x"], "severity_floor": "high"})

    def test_an_unread_declaration_offers_no_add(self):
        out = self.settings_page({"declaration": None, "error": "not read: the database is locked"}, "R.html = ELS['view-repos'].html;")
        self.assertIn("not read: the database is locked", out["R"]["html"])
        self.assertNotIn("Add declaration", out["R"]["html"])

# A view's rows as the browser finds them: `#view-<v> tr[data-id]` and `#view-<v> tr[data-id="<id>"]` read the view's drawn
# markup, so the page's first-row and row-still-drawn checks run as they do in a browser.
ROWS_QUERY = r"""
var pageQuery = document.querySelector;
document.querySelector = sel => { const m = sel.match(/^#view-(\w+) tr\[data-id(?:="([^"]*)")?\]$/); if (!m) return pageQuery(sel);
  const ids = [...(((ELS['view-' + m[1]] || {}).html) || '').matchAll(/<tr data-id="([^"]*)"/g)].map(x => x[1]);
  const id = m[2] === undefined ? ids[0] : ids.find(x => x === m[2]); return id === undefined ? null : { dataset: { id } }; };
"""
# Every read of the document waits until the test answers it, newest first; a read started after a write sees the write.
HELD = r"""
const held = [], copy = d => JSON.parse(JSON.stringify(d));
let wrote = false, after = copy(DOC0);
ANSWER = (path, body) => { if (path !== '/api/management') { wrote = true; return [200, {}]; }
  const doc = wrote ? after : copy(DOC0); return new Promise(ok => held.push(() => ok([200, doc]))); };
const answerNewestFirst = async () => { while (held.length) { held.pop()(); await flush(); } };
"""


class TheSharedReader(PageScript):
    """sd:2485: the page reads through shell.read (read.js, sd:2418), so it gets the reader's guards. Its rows here are
    Sessions' Claude sessions: the schedule rows these guards first used moved to Health (sd:11304), and the satellites'
    rows they used next became Machines' cards (sd:15772)."""

    WHAT = "repos, sessions, services and jobs"

    DROP = "claude.sessions = {0}.claude.sessions.filter(x => x.id !== 's-idle');"

    #: The first read answers Sessions as a kept document the server refreshes; each later read waits for `held[n](doc)`.
    AGED = """const held = [], copy = d => JSON.parse(JSON.stringify(d)), was = ANSWER; let reads = 0;
const aged = copy(DOC0); aged.sessions.observed = '2026-09-06T09:15:00Z'; aged.sessions.refreshing = true;
const fresh = copy(DOC0); fresh.sessions.observed = '2026-09-06T11:59:00Z';
ANSWER = (path, body) => path !== '/api/management' ? was(path, body)
  : ++reads === 1 ? [200, aged] : new Promise(ok => held.push(doc => ok([200, doc])));
"""

    def test_a_refreshing_section_shows_its_time_and_the_page_reads_once_more(self):
        """sd:15865: the server answers a fleet document that aged out at once and refreshes it. The page says so with the
        document's time and reads once more, which waits for the refresh; an answer that is refreshing again is the last."""
        body = "R.first = ELS['view-sessions'].html; R.reads = reads; held[0]({0}); await flush(); R.then = ELS['view-sessions'].html; R.all = reads;"
        out = self.run_page(body.replace("{0}", "fresh"), answers=self.AGED)["R"]
        self.assertIn("as of 09:15 UTC, refreshing", out["first"])
        self.assertEqual((out["reads"], out["all"]), (2, 2))
        self.assertIn("11:59 UTC", out["then"])
        self.assertNotIn("refreshing", out["then"])
        again = self.run_page(body.replace("{0}", "aged"), answers=self.AGED)["R"]
        self.assertEqual((again["all"], "as of 09:15 UTC, refreshing" in again["then"]), (2, True))

    def test_only_the_newest_read_draws(self):
        out = self.run_page(HELD + "after." + self.DROP.format("after") + """ wrote = true;
load(); await flush(); wrote = false; load(); await flush();
held[0](); await flush(); held[1](); await flush();
R.sess = ELS['view-sessions'].html; R.type = C.get('cs:s-idle').type;""")
        self.assertIn('data-id="cs:s-idle"', out["R"]["sess"], "the newest read lists s-idle")
        self.assertEqual(out["R"]["type"], "claude session")
        out = self.run_page(HELD + "after." + self.DROP.format("after") + """
load(); await flush(); wrote = true; load(); await flush();
held[1](); await flush(); held[0](); await flush();
R.sess = ELS['view-sessions'].html; R.type = C.get('cs:s-idle').type;""")
        self.assertNotIn('data-id="cs:s-idle"', out["R"]["sess"], "an older read answered last and drew over the newest")
        self.assertEqual(out["R"]["type"], "not listed")

    def test_a_row_the_read_no_longer_lists_runs_no_command(self):
        out = self.run_page("DOC0." + self.DROP.format("DOC0") + """ await load(); await flush();
R.obj = [C.get('cs:s-idle').type, C.get('cs:s-idle').label]; R.kept = C.get('cs:s-wait').type;""")
        self.assertEqual(out["R"]["obj"], ["not listed", "system (no longer listed)"])
        self.assertEqual(out["R"]["kept"], "claude session")

    def test_a_selection_whose_row_is_gone_moves_to_the_first_row(self):
        out = self.run_page("""selectRow('cs:s-idle', false); R.before = ELS.details.html.includes('<h2>system</h2>');
DOC0.""" + self.DROP.format("DOC0") + """ await load(); await flush();
R.details = ELS.details.html; R.row = ROW;""", search="?view=sessions", extra=ROWS_QUERY)
        self.assertTrue(out["R"]["before"])
        self.assertIn("<h2>hoa</h2>", out["R"]["details"], "Details still shows a session the read no longer lists")
        self.assertEqual(out["R"]["row"], "cs:s-wait")

    def test_the_first_read_selects_the_linked_row_in_its_view_only(self):
        """A guard: the link's row is the reader's first-read ask; a row of another view is not selected."""
        out = self.run_page("R.details = ELS.details.html;", search="?view=sessions&row=cs:s-idle",
                            extra=ROWS_QUERY + "\nROW = 'cs:s-idle';\n")
        self.assertIn("<h2>system</h2>", out["R"]["details"])
        other = f"repo:{self.ids['checkout']}"  # a row of Repos, which this document does not hold
        out = self.run_page("R.details = ELS.details.html;", search=f"?view=sessions&row={other}",
                            extra=ROWS_QUERY + f"\nROW = {json.dumps(other)};\n")
        self.assertIn("<h2>hoa</h2>", out["R"]["details"])

    def test_a_reread_waits_for_the_read_its_write_overtook(self):
        """The write barrier: a read in flight when the write lands answers with the old row, so it must not be the last."""
        path = self.ids["checkout"]
        out = self.run_page(HELD + f"""after.repos.find(r => r.path === {json.dumps(path)}).runner_merge = 'auto';
load(); await flush();
C.run(cmd('repo.runner-merge'), C.get('repo:{path}')); await flush();
await answerNewestFirst();
R.merge = C.get('repo:{path}').row.merge; R.toasts = OUT.toasts.map(t => t.msg);""", page="repos")
        self.assertEqual(out["R"]["merge"], "auto", "the page settled on a read that started before its write landed")
        self.assertEqual(out["R"]["toasts"], [f"runner_merge auto · {path}"])

    def test_a_failed_reread_after_a_write_keeps_the_rows_and_says_the_write_landed(self):
        path = self.ids["checkout"]
        out = self.run_page(f"""ANSWER = p => p === '/api/management' ? [500, {{error: 'database is busy'}}] : [200, {{}}];
C.run(cmd('repo.runner-merge'), C.get('repo:{path}')); await flush();
R.sess = ELS['view-sessions'].html; R.type = C.get('cs:s-idle').type;""")
        self.assertEqual(out["states"][-1]["kind"], "partial")
        self.assertEqual(out["states"][-1]["text"],
                         f"The change landed; {self.WHAT} were not read again: database is busy. Reload reads them.")
        self.assertIn('data-id="cs:s-idle"', out["R"]["sess"])
        self.assertEqual(out["R"]["type"], "not listed")
        self.assertEqual(out["toasts"][-1], [f"runner_merge auto · {path}", True])

    def test_a_failed_load_clears_the_rows_and_their_commands(self):
        body = """ANSWER = () => [500, {error: 'database is busy'}]; await load(); await flush();
R.sess = ELS['view-sessions'].html; R.mac = ELS['view-machines'].html; R.type = C.get('cs:s-idle').type;
R.lamps = PAGE_VIEWS.map(v => [v.id, new RegExp(`data-view="${v.id}" data-state="([a-z]+)"`).exec(ELS.annunciator.html)[1]]);"""
        failed = {"kind": "error", "source": "/api/management",
                  "text": "Repos, sessions, services and jobs were not read: database is busy. Reload retries it."}
        out = self.run_page(body)
        self.assertEqual(out["states"][-1], failed)
        for key in ("sess", "mac"):
            self.assertNotIn("data-id=", out["R"][key], key)
            self.assertIn("database is busy", out["R"][key], key)
        self.assertEqual(out["R"]["type"], "not listed")
        # sd:15772: the Machines lamp is Health's reading of each machine, which this failed read did not touch.
        self.assertEqual(out["R"]["lamps"], [["machines", "ok"], ["sessions", "unknown"]])
        self.assertEqual(out["attention"][-1]["state"], "unknown")
        out = self.run_page("""ANSWER = () => [500, {error: 'database is busy'}]; await load(); await flush();
R.repos = ELS['view-repos'].html; R.type = C.get('repos:git').type;
R.lamps = PAGE_VIEWS.map(v => [v.id, new RegExp(`data-view="${v.id}" data-state="([a-z]+)"`).exec(ELS.annunciator.html)[1]]);""", page="repos")
        self.assertEqual(out["states"][-1], failed)
        self.assertNotIn("busy</button>", out["R"]["repos"])
        self.assertIn("database is busy", out["R"]["repos"])
        self.assertEqual((out["R"]["type"], out["R"]["lamps"]), ("not listed", [["repos", "unknown"]]))
        self.assertEqual(out["attention"][-1]["state"], "unknown")


class TheViews(PageScript):
    """sd:5080: the areas are the shell's views (PAGE_VIEWS); the page draws no tabs of its own. sd:15784: a view is
    declared where its panel is, so Machines declares Fleet and Sessions, and the Repos document Repos alone."""

    def test_the_areas_are_page_views_and_the_page_has_no_tabs_of_its_own(self):
        page = (pack_library().parent / "plugins" / "machines" / "pages" / "machines.html").read_text(encoding="utf-8")
        self.assertNotRegex(page, r'role="tab|class="subviews|class="sv"')
        out = self.run_page("R.views = window.PAGE_VIEWS.map(v => [v.id, v.label, v.key || null]);")
        # pack sd:7115: the Ship lane view folded into Queue (its Overview since pack sd:7217).
        # sd:11304 moved Schedules to Health > Jobs.
        # sd:15772 folded Deploys into Machines; sd:15784 moved Repos to the GitHub plugin's page.
        self.assertEqual(out["R"]["views"], [["machines", "Overview", "f"], ["sessions", "Sessions", "e"]])
        self.assertEqual(re.findall(r'<section id="view-(\w+)"', page), ["machines", "machine", "status", "sessions"])
        out = self.run_page("R.views = window.PAGE_VIEWS.map(v => [v.id, v.label, v.key || null]); R.areas = window.PAGE_AREAS;", page="repos")
        self.assertEqual((out["R"]["views"], out["R"]["areas"]), ([["repos", "Repos", None]], "repos"))
        # sd:11202 moved Machine to Health.
        self.assertNotIn('id="view-lane"', page)

    def test_beside_another_scripts_views_it_acts_only_while_one_of_its_own_shows(self):
        """sd:15977: Machines holds health.js's views too, and health.js, loaded first, owns the badge. While one of its
        views shows, this script reads nothing, writes no address and leaves Details and the page's keys alone."""
        beside = "window.PAGE_VIEWS = [{ id: 'machine', label: 'This machine' }]; window.PAGE_COMMANDS = [{ label: 'theirs' }];\n"
        filter_ = "document.dispatchEvent(new CustomEvent('shell:filter', { detail: { q: '%s', view: '%s' } }));"
        out = self.run_page("R.views = PAGE_VIEWS.map(v => v.id); R.commands = PAGE_COMMANDS.map(c => c.label); R.before = OUT.gets.slice();"
                            " window.PAGE_LIST = window.PAGE_AGAIN = null; ELS.details.html = 'theirs';" + filter_ % ("disk", "machine")
                            + " R.urls = OUT.urls.length; R.det = ELS.details.html;"
                            " shell.view.show('sessions'); await flush(); R.after = OUT.gets.slice(); R.again = PAGE_AGAIN.title; R.list = PAGE_LIST.when(); R.q = text.q;"
                            " shell.view.show('machine'); R.away = PAGE_LIST.when(); R.n = OUT.urls.length;" + filter_ % ("", "machine") + " R.still = OUT.urls.length;"
                            " R.sub = (ELS.subhead || {}).textContent || '';", hash="#view=machine", extra=beside)
        got = out["R"]
        self.assertEqual((got["views"], got["commands"]), (["machine", "machines", "sessions"], ["theirs", "Show scheduled jobs"]))
        self.assertEqual((got["before"], got["urls"], got["det"]), ([], 0, "theirs"))
        self.assertEqual(got["after"][:2], ["/api/management", "/api/machines/machine"], "the first of its views to show starts the read")
        self.assertEqual((got["again"], got["list"], got["q"]), ("Refresh this page", True, ""), "another view's text is not this one's")
        self.assertEqual((got["away"], got["still"]), (False, got["n"]))
        self.assertEqual((got["sub"], out.get("attention") or []), ("", []), "the badge and the head's count are the first script's")

    def test_a_view_with_no_row_ends_the_other_scripts_selection(self):
        """Batch review of sd:15969: Fleet, not read, kept the Details and the action buttons of This machine's row."""
        beside = "window.PAGE_VIEWS = [{ id: 'machine', label: 'This machine' }];\n"
        out = self.run_page("R.sel = []; shell.commands.select = id => R.sel.push(id); ELS.details.html = 'theirs';"
                            " shell.view.show('machines'); R.det = ELS.details.html;", hash="#view=machine", extra=beside)
        self.assertEqual(out["R"]["sel"][0], None)
        self.assertIn("Nothing is selected", out["R"]["det"])

    def test_the_phone_row_grid_is_this_scripts_own_views(self):
        """sd:15977: health.css lays out This machine's and Services' rows on the same page; a bare `.ledger tbody tr` grid
        here won over it, and those rows drew a third column their cells do not fill."""
        css = (V2 / "static" / "management.css").read_text(encoding="utf-8")
        grids = re.findall(r"^\s*([^{\n]*tbody tr[^{\n]*) \{ display: grid", css, re.M)
        self.assertEqual(grids, [":is(#view-machines, #view-repos, #view-sessions) .ledger tbody tr:not([hidden])"])

    def test_a_lamp_shows_its_view_and_says_its_state(self):
        out = self.run_page("""R.before = ELS.annunciator.html;
ELS.annunciator.listeners.click.forEach(f => f({ target: { closest: s => s === 'button.cell' ? { id: '', dataset: { view: 'sessions' } } : null } }));
await flush(); R.shown = OUT.shown.slice(); R.view = view; R.after = ELS.annunciator.html;""")
        self.assertEqual(re.findall(r'data-view="(\w+)" data-state="(\w+)" aria-pressed="(\w+)"', out["R"]["before"]),
                         [("machines", "ok", "true"), ("sessions", "caution", "false")])
        self.assertNotIn('id="refresh"', out["R"]["before"])
        self.assertEqual((out["R"]["shown"], out["R"]["view"]), (["sessions"], "sessions"))
        self.assertIn('data-view="sessions" data-state="caution" aria-pressed="true"', out["R"]["after"])

    def test_an_older_view_query_opens_its_view_and_the_address_drops_it(self):
        out = self.run_page("R.view = view;", search="?view=sessions")
        self.assertEqual((out["R"]["view"], out["shown"]), ("sessions", ["sessions"]))
        self.assertFalse(any("view=" in q for q in out["qs"]), out["qs"])
        out = self.run_page("R.view = view;", search="?view=sessions", hash="#view=machines")
        self.assertEqual((out["R"]["view"], out["shown"]), ("machines", []))


class TheHealthMove(PageScript):
    """sd:11304: This machine lists the services, and Jobs the schedules; Fleet links them from a machine's Details, under
    Open (sd:15772)."""

    def test_fleet_draws_links_not_its_own_services_or_schedules(self):
        out = self.run_page("R.views = PAGE_VIEWS.map(v => v.id); R.machines = ELS['view-machines'].html; R.lamps = ELS.annunciator.html;"
                            + press_card(HUB) + " R.det = ELS.details.html;")
        self.assertEqual(out["R"]["views"], ["machines", "sessions"])
        self.assertNotIn('data-view="schedules"', out["R"]["lamps"])
        self.assertIn(f'<a href="#view=machine" data-machine-health="{HUB}">Every finding on {HUB}</a>', out["R"]["det"])
        self.assertIn('<a href="/jobs#view=jobs">Jobs</a>', out["R"]["det"])
        # sd:16360: with the Jobs plugin off neither the link nor the palette's command is there.
        off = self.run_page(press_card(HUB) + " R.det = ELS.details.html; R.labels = window.PAGE_COMMANDS.map(c => c.label);",
                            extra="window.SHELL_PAGES = { Machines: '/machines' };\n")["R"]
        self.assertIn("Every finding on", off["det"])
        self.assertNotIn("/jobs", off["det"])
        self.assertEqual(off["labels"], [])
        for where in (out["R"]["machines"], out["R"]["det"]):
            self.assertNotIn('data-id="svc:', where)
            self.assertNotIn('id="svc-h"', where)


class TheResearchFilter(PageScript):
    """pack sd:7527: Operations > Resources > Research is the Repos filter ?research=yes|no."""

    page = "repos"

    ANSWER = """(path) => path === '/api/management/research' ? (OUT.research = (OUT.research || 0) + 1, RESEARCH_ANSWER) : [200, {}]"""

    def research(self, search, answer=None):
        checkout = str(Path(self.tmp.name).resolve() / "checkout")
        doc = answer or [200, {"title": "Research", "paths": [checkout], "rows": [],
                               "sections": [{"heading": "Documents"}, {"table": {"columns": [["Document", "text"]], "search": "",
                                                                                "rows": [[{"text": "<i>Reading</i>"}]]}}]}]
        out = self.run_page("await flush(); R.html = ELS['view-repos'].html; R.reads = OUT.research || 0;",
                            answer=self.ANSWER, search=search, extra=f"var RESEARCH_ANSWER = {json.dumps(doc)};\n")
        return checkout, out["R"], re.findall(r'data-repo="([^"]+)"', out["R"]["html"])

    def test_yes_keeps_the_research_checkouts_and_draws_their_documents(self):
        checkout, got, rows = self.research("?research=yes")
        self.assertEqual((rows, got["reads"]), ([checkout], 1))
        self.assertIn("<h3>Research documents</h3>", got["html"])
        self.assertIn("<td>&lt;i&gt;Reading&lt;/i&gt;</td>", got["html"])
        self.assertIn('data-pick="research"><option value="">All</option><option value="yes" selected>yes</option>', got["html"])

    def test_no_keeps_the_rest_and_a_failed_read_says_no_row_is_either(self):
        checkout, got, rows = self.research("?research=no")
        self.assertTrue(rows)
        self.assertNotIn(checkout, rows)
        self.assertNotIn("Research documents", got["html"])
        _, got, rows = self.research("?research=yes", [503, {"error": "Research could not be observed: budget"}])
        self.assertEqual(rows, [])
        self.assertIn("The research checkouts were not read", got["html"])
        self.assertIn("Research could not be observed: budget", got["html"])

    def test_without_the_filter_nothing_is_read(self):
        _, got, rows = self.research("")
        self.assertEqual(got["reads"], 0)
        self.assertGreater(len(rows), 1)

    def test_read_again_reads_the_research_checkouts_again_while_the_filter_is_on(self):
        """Lead review of 960414d82: a failed read stayed cached, so the filter stayed unusable until a reload."""
        checkout = str(Path(self.tmp.name).resolve() / "checkout")
        good = {"title": "Research", "paths": [checkout], "rows": [], "sections": []}
        answer = ("(path) => path === '/api/management/research' ? (OUT.research = (OUT.research || 0) + 1,"
                  " OUT.research === 1 ? [503, {error: 'Research could not be observed: budget'}] : [200, GOOD]) : [200, {}]")
        body = ("await flush(); R.first = ELS['view-repos'].html; window.PAGE_AGAIN.run(); await flush(); await flush();"
                " R.html = ELS['view-repos'].html; R.reads = OUT.research || 0;")
        got = self.run_page(body, answer=answer, search="?research=yes", extra=f"var GOOD = {json.dumps(good)};\n")["R"]
        self.assertIn("The research checkouts were not read", got["first"])
        self.assertEqual(got["reads"], 2)
        self.assertEqual(re.findall(r'data-repo="([^"]+)"', got["html"]), [checkout])
        self.assertIn("<h3>Research documents</h3>", got["html"])
        got = self.run_page("await flush(); window.PAGE_AGAIN.run(); await flush(); R.reads = OUT.research || 0;",
                            answer=self.ANSWER, extra=f"var RESEARCH_ANSWER = {json.dumps([200, good])};\n")["R"]
        self.assertEqual(got["reads"], 0)

    def test_the_route_answers_the_research_tile(self):
        page = next(entry for entry in v2.registry.PAGES if entry.section == "Settings")
        route = next(api for api in page.api if api.path == "/api/management/research")
        with patch("sd_dashboard.reports_screen.collect", return_value={"paths": []}) as collect:
            self.assertEqual(route.read(None), {"paths": []})
        collect.assert_called_once_with("research")


class TheLastRun(PageScript):
    """sd:5472: Sessions and the lane-merge label. Schedules' last-run cases moved with the table to Health (sd:11304)."""

    def test_sessions_draw_no_runner_builds(self):
        """sd:5472: Sessions read build rows the idle author runner wrote; pack sd:7115 moved the live ones to Queue."""
        out = self.run_page("R.sess = ELS['view-sessions'].html;", search="?view=sessions")
        sess = out["R"]["sess"]
        for text in ("Runner builds", "runner-h", "data-hist", "Build history"):
            self.assertNotIn(text, sess)
        self.assertIn('id="claude-h"', sess)

    def test_the_merge_setting_reads_lane_merge_in_the_column_the_group_the_tally_the_chip_and_the_details(self):
        """sd:5472: the label only; the setting key runner_merge and the merge: token stay."""
        out = self.run_page("""R.repos = ELS['view-repos'].html;
selectRow('repo:' + DOC0.repos[0].path, false); R.details = ELS.details.html;""", search="?view=repos&merge=manual", page="repos")
        repos = out["R"]["repos"]
        self.assertRegex(repos, r'data-sort="merge"[^>]*>Lane merge')
        self.assertIn('<label class="label" for="f-merge">Lane merge</label>', repos)
        self.assertIn("lane merge auto", repos)
        self.assertIn('data-pick="merge"><option value="">All</option><option value="auto">auto</option><option value="manual" selected>manual</option>', repos)
        self.assertIn("<dt>Lane merge</dt>", out["R"]["details"])
        for key in ("repos", "details"):
            self.assertNotIn("Runner merge", out["R"][key])
            self.assertNotIn("runner merge", out["R"][key])


class TheOperationsRows(PageScript):
    """pack sd:7517: the rows Operations > Sessions and > Services showed, drawn on Management alone."""

    def test_sessions_draw_no_worktree_and_the_lamp_speaks_for_sessions_and_commands_alone(self):
        """sd:15783: worktrees have one home, the Checkouts page. Sessions draws no worktree row, table or Prune, and its
        lamp counts the running commands. The table's cases moved to `test_v2_health`
        (`test_checkouts_lists_each_worktree_in_its_worktrees_area`)."""
        doc = dict(self.doc, claude=dict(CLAUDE, sessions=[claude_row("s-idle", "system")]))
        out = self.run_page("""R.sess = ELS['view-sessions'].html; R.lamp = ELS.annunciator.html.split('data-view="sessions"')[1].split('data-view=')[0];
R.ids = objects().map(o => o.id).filter(id => /^(wt|tree):/.test(id)); R.cmds = REG.map(c => c.id).filter(id => id.startsWith('wt.'));""", doc=doc, search="?view=sessions")
        sess = out["R"]["sess"]
        for gone in ("worktree", "Worktree", 'id="wt-h"', 'id="wts-h"', 'data-id="wt:', 'data-id="tree:', "/wt/gone"):
            self.assertNotIn(gone, sess)
        self.assertEqual((out["R"]["ids"], out["R"]["cmds"]), ([], []))
        self.assertIn('data-state="ok"', out["R"]["lamp"])
        self.assertIn("<b>0</b> sd-*", out["R"]["lamp"])
        self.assertNotIn("abandoned", out["R"]["lamp"])
        # The other two sections stay.
        self.assertIn('id="claude-h"', sess)
        self.assertIn('id="agents-h"', sess)

    def test_a_cut_process_table_is_a_floor_and_never_says_nothing_runs(self):
        """The guard sessions_screen held (Codex review of PR #500): a cut table cannot support an absence."""
        cases = [([], "≥ 0 running", "The table was cut at 64 KB, so no command below the cut was read."),
                 ([{"pid": "4242", "elapsed": "01:02", "command": "sd-review --json"}], "≥ 1 running", "sd-review --json")]
        for procs, tally, said in cases:
            with self.subTest(rows=len(procs)):
                doc = json.loads(json.dumps(self.doc))
                doc["sessions"].update(processes=list(procs), processes_truncated=True)
                sess = self.run_page("R.sess = ELS['view-sessions'].html;", doc=doc, search="?view=sessions")["R"]["sess"]
                self.assertIn(tally, sess)
                self.assertIn(said, sess)
                self.assertNotIn("No sd-* command is running.", sess)

class TheSatellites(PageScript):
    """sd:5108: Refresh satellites and each satellite's last refresh result. sd:15772: they are Machines' (Deploys until
    then): a satellite's result is on its card and in its Details, the request in the note under the cards."""

    def doc_with(self, *satellites, request=None):
        return dict(self.doc, satellites={"request": request, "satellites": list(satellites)})

    @staticmethod
    def sat(host, state, **result):
        return {"host": host, "state": state, "reason": "", "result": result or None}

    @staticmethod
    def machines(*satellites):
        """Health's Machine document of the hub and of each satellite it lists."""
        hosts = (HUB, *satellites)
        return {host: machine_doc(hosts=hosts) for host in hosts}

    @staticmethod
    def card(html, host):
        return html.split(f'data-id="machine:{host}"')[1].split("</article>")[0]

    def test_machines_draws_each_result_on_its_card_and_the_lamp_counts_a_failure(self):
        request = {"id": "ab12cd34ef56ab78", "at": "2026-09-06T02:00:00Z"}
        doc = self.doc_with(self.sat("sat-a", "done", request=request["id"], attempt=1, started="2026-09-06T02:01:00Z",
                                     finished="2026-09-06T02:04:00Z", exit=0, step="machine-setup", line="done: 0 failures"),
                            self.sat("sat-b", "done", request=request["id"], attempt=2, started="2026-09-06T02:01:00Z",
                                     finished="2026-09-06T02:09:00Z", exit=1, step="machine-setup", line="1 stage failed: cron"),
                            {"host": "sat-c", "state": "unread", "reason": "Expecting value", "result": None},
                            request=request)
        out = self.run_page("R.mac = ELS['view-machines'].html; R.lamps = ELS.annunciator.html;" + press_card("sat-b")
                            + " R.det = ELS.details.html; R.opened = ELS['view-machines'].html;",
                            doc=doc, machines=self.machines("sat-a", "sat-b", "sat-c"))
        mac = out["R"]["mac"]
        self.assertIn("<span>4 machines</span><span>3 satellites</span>", mac)
        self.assertEqual(re.findall(r'data-id="machine:([\w-]+)"', mac), [HUB, "sat-a", "sat-b", "sat-c"])
        self.assertIn('Last refresh request sent <time class="rel" datetime="2026-09-06T02:00:00Z"></time>', mac)
        self.assertNotIn("<dt>Refresh</dt>", self.card(mac, HUB), "the hub is asked for no refresh")
        self.assertIn('<dt>Refresh</dt><dd><span class="g-ok" aria-hidden="true">●</span> done <time class="rel" datetime="2026-09-06T02:04:00Z"></time></dd>',
                      self.card(mac, "sat-a"))
        self.assertIn('<dt>Refresh</dt><dd><span class="g-warning" aria-hidden="true">■</span> done <time class="rel" datetime="2026-09-06T02:09:00Z"></time></dd>',
                      self.card(mac, "sat-b"))
        self.assertIn('<dt>Refresh</dt><dd><span class="g-unknown" aria-hidden="true">▨</span> unread</dd>', self.card(mac, "sat-c"))
        self.assertIn('data-view="machines" data-state="warning"', out["R"]["lamps"])
        self.assertIn("<b>4</b> machines · ■ 1 refresh failed", out["R"]["lamps"])
        det = out["R"]["det"]
        self.assertIn("<h2>sat-b</h2>", det)
        self.assertIn('<dt>Last refresh</dt><dd>done · <time class="rel" datetime="2026-09-06T02:09:00Z" data-long></time> · exit 1</dd>', det)
        self.assertIn('<dt>Step</dt><dd>machine-setup</dd><dt>Last line</dt><dd class="mono">1 stage failed: cron</dd>', det)
        self.assertIn('<h3>Act</h3><div class="bar"></div>', det)

    def test_a_satellites_read_that_failed_is_unknown_with_its_reason(self):
        doc = dict(self.doc, satellites=None, sources=dict(self.doc["sources"], satellites="the hub did not answer"))
        out = self.run_page("R.mac = ELS['view-machines'].html;", doc=doc, machines=self.machines("sat-a"))
        self.assertIn("Satellites were not read", out["R"]["mac"])
        self.assertIn("the hub did not answer", out["R"]["mac"])
        self.assertNotIn("<dt>Refresh</dt>", out["R"]["mac"])
        self.assertNotIn("Satellites were not read", self.run_page("R.mac = ELS['view-machines'].html;")["R"]["mac"])

    def test_with_no_satellite_machines_draws_the_hub_alone_and_offers_no_refresh(self):
        """sd:11303: no satellite listed: no Refresh satellites and no history panel; sd:11304: the services are
        Health's, which the hub's Details link."""
        out = self.run_page("R.mac = ELS['view-machines'].html; R.lamps = ELS.annunciator.html;"
                            " R.ids = [...OBJ.keys()].filter(k => k.startsWith('sat'));" + press_card(HUB) + " R.det = ELS.details.html;",
                            doc=self.doc_with())
        mac = out["R"]["mac"]
        self.assertNotIn("Refresh satellites", mac)
        self.assertNotIn("sats:request", mac)
        self.assertNotIn("deploy history", mac.lower())
        self.assertNotIn('id="sat-h"', mac)
        self.assertIn("<span>1 machine</span></p>", mac)
        self.assertEqual(re.findall(r'data-id="machine:([\w-]+)"', mac), [HUB])
        for part in ("fleet-links", "fleet-sats", "fleet-note"):
            self.assertNotIn(part, mac)
        self.assertIn('href="#view=machine"', out["R"]["det"])
        self.assertNotIn("<h3>Act</h3>", out["R"]["det"])
        self.assertEqual(out["R"]["ids"], [])
        self.assertIn("<b>1</b> machine · nothing to watch", out["R"]["lamps"])
        self.assertNotIn("no deploy source", out["R"]["lamps"])

    def test_a_request_never_sent_is_not_said_to_be_sent(self):
        """sd:11303: "none sent" is not ok: with no request the note names none, and no card says a refresh ran."""
        out = self.run_page("R.mac = ELS['view-machines'].html;",
                            doc=self.doc_with(self.sat("sat-a", "unread")), machines=self.machines("sat-a"))
        mac = out["R"]["mac"]
        self.assertIn('<p class="fleet-note">Each satellite reaches the hub\'s database over the tailnet.</p>', mac)
        self.assertNotIn("Last refresh request sent", mac)
        self.assertNotIn("g-ok", self.card(mac, "sat-a").split("<dt>Refresh</dt>")[1].split("</dd>")[0])
        self.assertNotIn("deploy history", mac.lower())

    def test_refresh_satellites_confirms_then_posts_and_toasts_after_the_write(self):
        out = self.run_page("R.mac = ELS['view-machines'].html; R.why = cmd('sats.refresh').consequence(C.get('sats:request'));"
                            " C.run(cmd('sats.refresh'), C.get('sats:request')); R.early = OUT.toasts.length; await flush();",
                            doc=self.doc_with(self.sat("sat-a", "unread")), machines=self.machines("sat-a"),
                            answer="(p, b) => [200, {id: 'ab12cd34ef56ab78', at: '2026-09-06T02:00:00Z'}]")
        self.assertIn('<button class="btn quiet" type="button" data-cmd="sats.refresh" data-obj="sats:request">Refresh satellites</button>',
                      out["R"]["mac"])
        self.assertEqual(out["confirms"], ["sats.refresh"])
        self.assertIn("updates to the hub's versions", out["R"]["why"])
        self.assertEqual([(p, b) for p, b, _ in out["posts"]], [("/api/machines/satellites/refresh", {})])
        self.assertEqual(out["R"]["early"], 0, "the toast came before the write landed")
        self.assertEqual(out["toasts"][0], ["Refresh requested · ab12cd34ef56ab78", False])
        self.assertEqual([g for g in out["gets"] if not g.startswith("/api/machines/machine")], ["/api/management", "/api/management"])
        self.assertEqual([g for g in out["gets"] if g.startswith("/api/machines/machine")], ["/api/machines/machine", "/api/machines/machine?host=sat-a"])


class TheMachines(PageScript):
    """sd:15772: Machines is the hub and its satellites in one picture, each card what Health last read on that machine;
    the fallback hub is marked and holds its test, a tile of the realm `machines`. sd:15784: a view is drawn where its
    panel is, and a link to Repos is there only where the Repos page is."""

    SAT = "sat-b"
    #: The stand-ins this class needs past the shared ones: the address bar, the browser's store and the Area pick.
    BROWSER = ("var history = { state: null, replaceState: (s, t, u) => { OUT.address = u; } };\n"
               "var STORE = {}, localStorage = { getItem: k => (k in STORE ? STORE[k] : null), setItem: (k, v) => { STORE[k] = String(v); } };\n")
    PRESS = """var B = { dataset: { tile: 'fallback', tileAct: 'Test fallback' }, disabled: false, setAttribute: (k, v) => { B[k] = v; } };
const pressTile = () => ELS.details.listeners.click.forEach(f => f({ target: { closest: s => s === 'button[data-tile-act]' ? B : null } }));
"""

    def fleet(self):
        """Health's Machine document of the hub, with a disk and two services, and of one satellite with a full disk."""
        hosts = (HUB, self.SAT)
        disk = {"id": "disk", "name": "Disk", "at": "2026-09-06T11:50:00Z", "rows": [{"state": "caution", "what": "Mac data is 85% full"}],
                "extra": {"volumes": [{"name": "Spare", "capacity": 40}, {"name": "Mac data", "capacity": 85}]}}
        svc = {"id": "svc", "name": "Services", "at": "2026-09-06T11:55:00Z",
               "rows": [{"state": "ok", "what": "dashboard running"}, {"state": "warning", "what": "telemetry is down"}]}
        full = {"id": "disk", "name": "Disk", "rows": [], "extra": {"volumes": [{"name": "Data", "capacity": 93.4}]}}
        return {HUB: machine_doc(hosts=hosts, areas=[disk, svc], state="warning", n=2, what="findings want you"),
                self.SAT: machine_doc(hosts=hosts, areas=[full])}

    def tiled(self, last=None, host=SAT):
        """The page's document with the fallback tile on `host` ("" is a line that names none: the hub's)."""
        tile = {"id": "fallback", "label": "Fallback hub", "url": "", "probe": None, "here": False, "host": host, "why": "",
                "actions": [{"label": "Test fallback", "command": "sh promote.sh --rehearse", "help": "Rehearses the takeover.",
                             "last": last or {"state": "none", "host": host}}]}
        return dict(self.doc, tiles={"read": NOW, "area": "machines", "state": "read", "reason": "", "problems": [], "rows": [tile]})

    card = staticmethod(lambda html, host: html.split(f'data-id="machine:{host}"')[1].split("</article>")[0])

    def test_the_hub_and_each_satellite_are_cards_in_one_picture(self):
        doc = json.loads(json.dumps(self.doc))
        doc["repos"][0].update(managed="yes", lane_host=self.SAT)
        out = self.run_page("R.m = ELS['view-machines'].html; R.counts = OUT.counts;", doc=doc, machines=self.fleet())
        html = out["R"]["m"]
        self.assertEqual(out["gets"][:3], ["/api/management", "/api/machines/machine", "/api/machines/machine?host=sat-b"])
        self.assertIn('<p class="tally"><span>2 machines</span><span>1 satellite</span></p>', html)
        top, below = html.split('<div class="fleet-sats">')
        self.assertIn(f'<div class="fleet-hub"><article class="machine" data-id="machine:{HUB}"', top)
        self.assertIn(f'data-id="machine:{self.SAT}"', below)
        # One line down from the hub, one across, and one to each satellite.
        self.assertIn('<svg class="fleet-links" viewBox="0 0 100 40" preserveAspectRatio="none" aria-hidden="true">'
                      '<path d="M 50 0 V 20 M 50 20 H 50 M 50 20 V 40"/></svg>', top)
        self.assertIn("Each satellite reaches the hub's database over the tailnet.", below)
        hub, sat = self.card(html, HUB), self.card(html, self.SAT)
        self.assertIn('<span class="g-warning" aria-hidden="true">', hub)
        self.assertIn(f'<h3><button type="button">{HUB}</button></h3><span class="tag">hub</span></header>', hub)
        self.assertIn('<p class="said">2 findings want you</p>', hub)
        # The fullest volume is the bar, and the newest area reading is when the card was read.
        self.assertIn('role="img" aria-label="Mac data: 85% used"><rect class="track" width="100" height="4"/><rect class="fill" width="85" height="4"/></svg>Mac data · 85% used', hub)
        self.assertIn("<dt>Services</dt><dd>1 of 2 running</dd>", hub)
        self.assertIn("<dt>Lanes</dt><dd>none</dd>", hub)
        self.assertIn('<dt>Read</dt><dd><time class="rel" datetime="2026-09-06T11:55:00Z"></time></dd>', hub)
        self.assertIn(f'<h3><button type="button">{self.SAT}</button></h3><span class="tag">satellite</span></header>', sat)
        self.assertIn('<p class="said">nothing to watch</p>', sat)
        self.assertIn('aria-label="Data: 93% used"><rect class="track" width="100" height="4"/><rect class="fill high" width="93" height="4"/>', sat)
        self.assertIn("<dt>Services</dt><dd>none read</dd>", sat)
        self.assertIn("<dt>Lanes</dt><dd>1 repo lands here</dd>", sat)
        self.assertIn(f'<dt>Read</dt><dd><time class="rel" datetime="{NOW}"></time></dd>', sat)
        self.assertEqual(out["R"]["counts"]["machines"], 2)

    #: Each machine read waits until the test answers it: `held.get(host)(doc)`, the hub's under ''.
    HELD = """const held = new Map(), was = ANSWER;
ANSWER = (path, body) => path.split('?')[0] !== '/api/machines/machine' ? was(path, body)
  : new Promise(ok => held.set(new URLSearchParams(path.split('?')[1] || '').get('host') || '', () => ok(was(path, body))));
"""

    #: The page's own read waits until the test answers it: `page[0]()`, or `page[0]([500, { error }])` to fail it.
    PAGE_HELD = """const page = [], own = ANSWER;
ANSWER = (path, body) => path !== '/api/management' ? own(path, body) : new Promise(ok => page.push(got => ok(got || own(path, body))));
"""
    MACHINE_READS = "OUT.gets.filter(g => g.split('?')[0] === '/api/machines/machine').length"

    def test_the_machine_reads_start_when_the_pages_own_read_has_answered_or_failed(self):
        """sd:15865: the Machines view started the hub's Machine read, 3.7 s of git and du, with the page, and the two
        reads competed: `/api/management` took 3.4 s against 2.5 s. The page's own content is read first."""
        body = f"R.before = {self.MACHINE_READS}; page[0]({{0}}); await flush(); R.after = {self.MACHINE_READS}; R.cards = ELS['view-machines'].html;"
        out = self.run_page(body.replace("{0}", ""), machines=self.fleet(), answers=self.PAGE_HELD)["R"]
        self.assertEqual((out["before"], out["after"] > 0), (0, True))
        self.assertIn(f'data-id="machine:{self.SAT}"', out["cards"])
        failed = self.run_page(body.replace("{0}", "[500, { error: 'the store did not answer' }]"), machines=self.fleet(),
                               answers=self.PAGE_HELD)["R"]
        self.assertEqual((failed["before"], failed["after"] > 0), (0, True))

    def test_each_machines_card_is_drawn_at_once_and_filled_by_its_own_read(self):
        """sd:15785: the page waited for the hub's Machine read, the slow one, and then every other machine's before it
        drew a card. Each card is drawn with the page and says it is being read until its own read answers."""
        machines = {**self.fleet(), "sat-c": "no reading of sat-c is stored"}
        machines[HUB]["machines"]["hosts"] = [HUB, self.SAT, "sat-c"]
        # The page's own read lists the satellites that refresh: sat-b, and one the hub's read does not list.
        doc = dict(self.doc, satellites={"request": None, "satellites": [{"host": host, "state": "never", "reason": "", "result": None}
                                                                          for host in (self.SAT, "sat-gone")]})
        out = self.run_page("""R.sessions = ELS['view-sessions'].html; R.before = ELS['view-machines'].html; R.lamp0 = ELS.annunciator.html;"""
                            + press_card("this machine") + """ R.here = ELS.details.html;
held.get('sat-gone')(); held.get('')(); await flush(); R.hub = ELS['view-machines'].html; R.lamp1 = ELS.annunciator.html; R.count = OUT.counts.machines;
R.named = ELS.details.html;""" + press_card(self.SAT) + """ R.det = ELS.details.html;
held.get('sat-c')(); await flush(); R.failed = ELS['view-machines'].html;
held.get('sat-b')(); await flush(); R.all = ELS['view-machines'].html; R.lamp2 = ELS.annunciator.html; R.filled = ELS.details.html;""",
                            doc=doc, machines=machines, answers=self.HELD)
        self.assertEqual(sorted(g for g in out["gets"] if g.startswith("/api/machines/machine")),
                         ["/api/machines/machine", "/api/machines/machine?host=sat-b", "/api/machines/machine?host=sat-c", "/api/machines/machine?host=sat-gone"],
                         "each machine is read once")
        out = out["R"]
        self.assertIn('id="claude-h"', out["sessions"], "Sessions is drawn while no machine is read")
        # Before any machine's read answers: the hub's card with no name yet, and the satellites the page's read lists.
        self.assertEqual(re.findall(r'data-id="machine:([\w -]+)"', out["before"]), ["this machine", self.SAT, "sat-gone"])
        for host in ("this machine", self.SAT):
            card = self.card(out["before"], host)
            self.assertIn('<span class="g-queued" aria-hidden="true">◌</span>', card)
            self.assertIn('<p class="said">reading</p>', card)
            self.assertNotIn("not read", card)
        self.assertIn('<span class="tag">hub</span>', self.card(out["before"], "this machine"))
        self.assertIn("◌ reading", out["lamp0"])
        self.assertIn("Hub · reading</p><h2>this machine</h2>", out["here"])
        # The hub's read names the hub and lists the machines: its card is filled, and each other waits for its own read.
        self.assertEqual(re.findall(r'data-id="machine:([\w -]+)"', out["hub"]), [HUB, self.SAT, "sat-c"], "a machine the hub does not list has no card")
        self.assertIn('<p class="said">2 findings want you</p>', self.card(out["hub"], HUB))
        self.assertIn(f"Hub · 2 findings want you</p><h2>{HUB}</h2>", out["named"], "the shown hub's Details take its name")
        for host in (self.SAT, "sat-c"):
            self.assertIn('<p class="said">reading</p>', self.card(out["hub"], host))
        self.assertEqual(out["count"], 3)
        self.assertIn("<b>3</b> machines · ■ 1 to look at", out["lamp1"])
        self.assertIn("Satellite · reading</p><h2>sat-b</h2>", out["det"])
        # One machine's failed read fills its card alone; the other still waits for its own.
        self.assertIn('<p class="said">not read: no reading of sat-c is stored</p>', self.card(out["failed"], "sat-c"))
        self.assertIn('<p class="said">reading</p>', self.card(out["failed"], self.SAT))
        self.assertIn('<p class="said">nothing to watch</p>', self.card(out["all"], self.SAT))
        self.assertNotIn("reading", out["lamp2"])
        self.assertIn("Satellite · nothing to watch</p><h2>sat-b</h2>", out["filled"], "the shown machine's Details fill with its card")

    def test_the_lamp_counts_the_machines_still_being_read_when_none_read_wants_a_look(self):
        machines = self.fleet()
        machines[HUB] = machine_doc(hosts=(HUB, self.SAT))
        out = self.run_page("held.get('')(); await flush(); R.lamp = ELS.annunciator.html;", machines=machines, answers=self.HELD)["R"]
        self.assertIn('data-view="machines" data-state="queued"', out["lamp"])
        self.assertIn("<b>2</b> machines · ◌ 1 reading", out["lamp"])

    def test_a_hub_read_that_failed_says_why_and_draws_no_card(self):
        out = self.run_page("R.m = ELS['view-machines'].html; R.lamp = ELS.annunciator.html;", machines={HUB: "the store is locked"})["R"]
        self.assertIn("The machines were not read", out["m"])
        self.assertIn("the store is locked", out["m"])
        self.assertNotIn('class="machine"', out["m"])
        self.assertIn("▨ not read", out["lamp"])

    def test_read_again_reads_the_machines_again_and_a_writes_reread_does_not(self):
        """sd:15865: the machines were read once a page load, so a hub read that failed at load stayed "The machines
        were not read" until the browser reloaded: Read again read the page's own document alone."""
        body = (f"R.was = ELS['view-machines'].html; MACHINES0[{json.dumps(HUB)}] = {json.dumps(machine_doc())};"
                f" await reread(); await flush(); R.write = {self.MACHINE_READS}; window.PAGE_AGAIN.run(); await flush(); await flush();"
                f" R.reads = {self.MACHINE_READS}; R.m = ELS['view-machines'].html;")
        out = self.run_page(body, machines={HUB: "the store is locked"})["R"]
        self.assertIn("The machines were not read", out["was"])
        self.assertEqual(out["write"], 1, "a write's reread reads the page's document alone")
        self.assertEqual(out["reads"], 2, "Read again asks the hub again")
        self.assertNotIn("The machines were not read", out["m"])
        self.assertIn('class="machine', out["m"])

    #: Each hub read waits until the test answers it: `hubs[i]()`, or `hubs[i]([503, { error }])` to fail it.
    HUBS = """const hubs = [], real = ANSWER;
ANSWER = (path, body) => path !== '/api/machines/machine' ? real(path, body) : new Promise(ok => hubs.push(got => ok(got || real(path, body))));
"""

    def test_of_two_hub_reads_the_newer_answer_shows_whenever_the_older_one_fails(self):
        """sd:15865: Read again starts a second read of the machines while the first is out. The older read's failure
        cleared the machines: after the newer answer it put "The machines were not read" over the cards, and before it
        the newer answer read the cleared machines and drew nothing."""
        failed = "hubs[0]([503, { error: 'the store is locked' }]); await flush();"
        for order in ("hubs[1](); await flush(); " + failed, failed + " hubs[1](); await flush();"):
            out = self.run_page("window.PAGE_AGAIN.run(); await flush(); R.reads = hubs.length; " + order + " R.m = ELS['view-machines'].html;",
                                machines=self.fleet(), answers=self.HUBS)["R"]
            self.assertEqual(out["reads"], 2, order)
            self.assertNotIn("The machines were not read", out["m"], order)
            self.assertIn(f'data-id="machine:{HUB}"', out["m"], order)

    def test_a_machine_that_was_not_read_is_unknown_with_its_reason(self):
        machines = {**self.fleet(), self.SAT: "no reading of sat-b is stored"}
        out = self.run_page("R.m = ELS['view-machines'].html;" + press_card(self.SAT) + " R.det = ELS.details.html;", machines=machines)
        sat = self.card(out["R"]["m"], self.SAT)
        self.assertIn('<span class="g-unknown" aria-hidden="true">', sat)
        self.assertIn('<p class="said">not read: no reading of sat-b is stored</p>', sat)
        self.assertIn("<dt>Disk</dt><dd>not read</dd>", sat)
        self.assertIn("Satellite · not read: no reading of sat-b is stored", out["R"]["det"])

    def test_a_machines_details_show_its_services_findings_and_what_runs_here(self):
        out = self.run_page(press_card(HUB) + " R.hub = ELS.details.html; R.sel = ELS['view-machines'].html;" + press_card(self.SAT) + " R.sat = ELS.details.html;",
                            machines=self.fleet())
        hub, sat = out["R"]["hub"], out["R"]["sat"]
        self.assertIn(f"Hub · 2 findings want you</p><h2>{HUB}</h2>", hub)
        self.assertIn("<dt>Role</dt><dd>Holds the workflow database and lands every lane not given to a satellite.</dd>", hub)
        self.assertIn('<h3>Services</h3><ul class="reasons"><li><span class="g-ok" aria-hidden="true">●</span> dashboard running</li>', hub)
        self.assertRegex(hub, r'<h3>Findings</h3><ul class="reasons"><li><span class="g-caution" aria-hidden="true">.</span> Disk: Mac data is 85% full</li>'
                              r'<li><span class="g-warning" aria-hidden="true">.</span> Services: telemetry is down</li></ul>')
        self.assertIn("<h3>Here</h3><dl><dt>Sessions</dt><dd>", hub)
        self.assertIn(f"Satellite · nothing to watch</p><h2>{self.SAT}</h2>", sat)
        self.assertIn("<dt>Role</dt><dd>Reaches the hub&#39;s database over the tailnet.</dd>", sat)
        self.assertIn('<p class="why">Nothing to watch on this machine.</p>', sat)
        self.assertNotIn("<h3>Here</h3>", sat)
        self.assertNotIn('<a href="/jobs#view=jobs">Jobs</a>', sat)

    def test_the_health_link_of_a_machine_says_which_machine_health_opens_on(self):
        """Health's Machine view shows the machine its chooser last kept (`health.machine`): the hub is no name."""
        press = "ELS.details.listeners.click.forEach(f => f({ target: { closest: s => s === 'a[data-machine-health]' ? { dataset: { machineHealth: '%s' } } : null } }));"
        out = self.run_page(press % self.SAT + " R.sat = STORE['health.machine'];" + press % HUB + " R.hub = STORE['health.machine'];",
                            machines=self.fleet(), extra=self.BROWSER)
        self.assertEqual((out["R"]["sat"], out["R"]["hub"]), (self.SAT, ""))

    def test_the_fallback_hub_is_marked_on_its_card_and_holds_its_test(self):
        cases = (({"state": "none", "host": self.SAT}, "not run yet", ""),
                 ({"state": "pending", "host": self.SAT, "requested": "2026-09-06T11:59:00Z"},
                  '<dd>asked <time class="rel" datetime="2026-09-06T11:59:00Z"></time>; sat-b starts it within five minutes</dd>', ' aria-busy="true" disabled'),
                 ({"state": "running", "host": self.SAT, "started": "2026-09-06T11:59:30Z"},
                  '<dd>running on sat-b since <time class="rel" datetime="2026-09-06T11:59:30Z"></time></dd>', ' aria-busy="true" disabled'),
                 ({"state": "done", "host": self.SAT, "exit": 0, "ended": "2026-09-06T11:40:00Z", "output": "rehearsed <ok>\n", "cut": True},
                  '</span> passed <time class="rel" datetime="2026-09-06T11:40:00Z"></time></dd>', ""),
                 ({"state": "done", "host": self.SAT, "exit": 3, "ended": "2026-09-06T11:40:00Z"}, "</span> failed, exit 3 <time", ""),
                 ({"state": "refused", "host": self.SAT, "reason": "the folder is not here"}, "</span> not run: the folder is not here</dd>", ""),
                 ({"state": "unknown", "host": self.SAT, "reason": "the rows were not read"}, "<dd>not known: the rows were not read</dd>", ""))
        for last, said, off in cases:
            with self.subTest(last=last["state"], exit=last.get("exit")):
                out = self.run_page("R.m = ELS['view-machines'].html;" + press_card(self.SAT) + " R.det = ELS.details.html;",
                                    doc=self.tiled(last), machines=self.fleet())
                hub, sat, det = self.card(out["R"]["m"], HUB), self.card(out["R"]["m"], self.SAT), out["R"]["det"]
                self.assertIn('<span class="tag">satellite</span><span class="tag fallback" title="Takes over as hub when the hub is lost">fallback hub</span></header>', sat)
                self.assertNotIn("allback", hub)
                self.assertIn("<dt>Fallback test</dt>", sat)
                self.assertIn(said, sat)
                self.assertIn('<h3>Fallback hub</h3><p class="why">sat-b takes over as hub when the hub is lost. The test rehearses that on sat-b and leaves it as it is.</p>', det)
                self.assertIn('<button class="btn" type="button" data-tile="fallback" data-tile-act="Test fallback" title="Rehearses the takeover."'
                              f"{off}>Test fallback</button>", det)
                if last.get("output"):
                    self.assertIn('<details><summary>Output, the end</summary><pre class="mono">rehearsed &lt;ok&gt;\n</pre></details>', det)
        # A line that names no host is the hub's; a document that carries no tile marks no machine.
        out = self.run_page("R.m = ELS['view-machines'].html;", doc=self.tiled(host=""), machines=self.fleet())
        self.assertIn("fallback hub", self.card(out["R"]["m"], HUB))
        self.assertNotIn("allback", self.card(out["R"]["m"], self.SAT))
        self.assertNotIn("allback", self.run_page("R.m = ELS['view-machines'].html;", machines=self.fleet())["R"]["m"])

    def test_test_fallback_posts_the_tile_action_and_says_who_runs_it(self):
        """The button posts what an Overview tile posts; this test answers the post itself, and no machine runs anything."""
        body = press_card(self.SAT) + self.PRESS + """OUT.gets = []; pressTile(); R.held = [B.disabled, B['aria-busy']]; await flush();
R.posts = OUT.posts.map(p => p.slice(0, 2)); R.toast = lastToast().msg; R.reads = OUT.gets.filter(g => g === '/api/management').length; R.det = ELS.details.html;"""
        for answer, toast in (("[202, { host: 'sat-b', state: 'pending' }]", "Test fallback: asked sat-b; it starts within five minutes"),
                              ("[202, { state: 'starting' }]", "Test fallback started"),
                              ("[409, { error: 'Test fallback already runs' }]", "Test fallback did not start: Test fallback already runs")):
            with self.subTest(answer=answer):
                out = self.run_page(body, answer=f"(path, body) => path === '/api/place/tiles' ? {answer} : [200, {{}}]",
                                    doc=self.tiled(), machines=self.fleet())
                self.assertEqual(out["R"]["posts"], [["/api/place/tiles", {"realm": "machines", "tile": "fallback", "action": "Test fallback"}]])
                self.assertEqual(out["R"]["held"], [True, "true"])
                self.assertEqual(out["R"]["toast"], toast)
                # The page reads again after the answer, and the machine's Details are drawn from that reading.
                self.assertEqual(out["R"]["reads"], 1)
                self.assertIn(f"<h2>{self.SAT}</h2>", out["R"]["det"])
        # Another view opened before the reading ends: its Details stay (sd:16005).
        out = self.run_page(press_card(self.SAT) + self.PRESS + """pressTile(); window.shell.view.show('changelog');
ELS.details.html = 'the other view'; await flush(); R.det = ELS.details.html;""",
                            answer="(path, body) => [202, { state: 'starting' }]", doc=self.tiled(), machines=self.fleet())
        self.assertEqual(out["R"]["det"], "the other view")
        # A button that is off posts nothing.
        out = self.run_page(press_card(self.SAT) + self.PRESS + "B.disabled = true; pressTile(); await flush(); R.posts = OUT.posts;",
                            doc=self.tiled(), machines=self.fleet())
        self.assertEqual(out["R"]["posts"], [])

    def test_the_document_carries_the_machines_tiles_and_no_other_realms(self):
        conf = Path(self.tmp.name) / "place-tiles.conf"
        conf.write_text("tile|machines|fallback|Fallback hub|/nowhere/system|-|sat-b\nact|fallback|Test fallback|sh promote.sh --rehearse|Rehearses the takeover.\n"
                        "tile|hoa|site|Site|/nowhere/site|-\nact|site|Deploy|make deploy\n")
        jobs = JobsBackend(self.tmp.name, jobs=[])
        with patch.object(management_screen.place_tiles, "CONFIG", conf):
            doc = management_screen.document(self.connection, now=NOW, fleet=fleet, jobs=jobs, services=NoServices())
        self.assertEqual(doc["sources"]["tiles"], "")
        self.assertEqual([(row["id"], row["host"], [a["label"] for a in row["actions"]]) for row in doc["tiles"]["rows"]],
                         [("fallback", "sat-b", ["Test fallback"])])
        self.assertEqual(doc["tiles"]["rows"][0]["actions"][0]["last"], {"state": "none", "host": "sat-b"})

    def test_a_link_to_repos_is_there_only_where_the_repos_page_is(self):
        """sd:15784: Repos is the GitHub plugin's page. Without the plugin, Management names no Repos link and no command
        that opens one; with it, both open the plugin's page."""
        body = (press_card(HUB) + " R.det = ELS.details.html; R.labels = window.PAGE_COMMANDS.map(c => c.label);"
                " (window.PAGE_COMMANDS.find(c => c.label === 'Open system repo settings') || { run() {} }).run(); R.href = location.href || null;")
        bare = self.run_page(body, machines=self.fleet())["R"]
        self.assertNotIn("Repos</a>", bare["det"])
        self.assertIn('<a href="#view=sessions">Sessions</a>', bare["det"])
        self.assertEqual(bare["labels"], ["Show scheduled jobs"])
        self.assertIsNone(bare["href"])
        there = self.run_page(body, machines=self.fleet(), extra="window.SHELL_PAGES = { Jobs: '/jobs', Repos: '/github/repos' };\n")["R"]
        self.assertIn(' · <a href="/github/repos#view=repos">Repos</a> · <a href="#view=sessions">Sessions</a>', there["det"])
        self.assertEqual(there["labels"], ["Show scheduled jobs", "Open system repo settings"])
        self.assertEqual(there["href"], "/github/repos?repo=~%2Frepos%2Fsystem#view=repos")
        # On the Repos page itself the command opens the repo there.
        own = self.run_page("R.labels = window.PAGE_COMMANDS.map(c => c.label); window.PAGE_COMMANDS[1].run(); R.href = location.href;", page="repos")["R"]
        self.assertEqual((own["labels"][1], own["href"]), ("Open system repo settings", "?repo=~%2Frepos%2Fsystem#view=repos"))

    def test_each_document_draws_its_own_views_and_reads_what_they_need(self):
        """sd:15784: the script draws a view where its panel is. Management holds Machines and Sessions; the Repos document
        holds Repos alone, declares the Area pick for it and asks Health for no machine."""
        body = "R.drawn = ['machines', 'repos', 'sessions'].filter(v => (ELS['view-' + v] || {}).html); R.views = PAGE_VIEWS.map(v => v.id); R.areas = window.PAGE_AREAS || null;"
        here = self.run_page(body, machines=self.fleet())
        self.assertEqual((here["R"]["drawn"], here["R"]["views"], here["R"]["areas"]), (["machines", "sessions"], ["machines", "sessions"], None))
        repos = self.run_page(body, page="repos")
        self.assertEqual((repos["R"]["drawn"], repos["R"]["views"], repos["R"]["areas"]), (["repos"], ["repos"], "repos"))
        self.assertEqual(repos["gets"], ["/api/management"])

    def test_repos_narrow_to_the_area_picked_and_every_area_is_counted(self):
        """sd:15772: the rail's Area pick narrows the Repos rows; the counts are of every row, whichever area shows."""
        pick = "window.SHELL_AREAS = [{ id: 'personal', label: 'Personal' }, { id: 'work', label: 'Work' }];\n"
        doc = json.loads(json.dumps(self.doc))
        doc["repos"] = [dict(doc["repos"][0], path=f"/repos/{name}", area=area) for name, area in (("one", "personal"), ("two", "work"), ("three", "work"))]
        out = self.run_page("""const rows = () => [...ELS['view-repos'].html.matchAll(/data-repo="([^"]+)"/g)].map(m => m[1]).sort();
R.all = rows(); window.shell.view.areaSet('work'); R.work = rows(); R.n = OUT.counts.repos;""",
                            doc=doc, page="repos", extra=pick)
        # The fleet's two checkouts are rows too; no registration gives them an area.
        self.assertEqual(out["R"]["all"], ["/repos/busy", "/repos/one", "/repos/system", "/repos/three", "/repos/two"])
        self.assertEqual((out["R"]["work"], out["R"]["n"]), (["/repos/three", "/repos/two"], 2))
        self.assertEqual((out["picked"], out["areaCounts"]["repos"]), (["work"], {"all": 5, "personal": 1, "work": 2}))

    def test_the_route_gives_each_repo_its_area(self):
        """sd:15772: `/api/management` tags each repo with the area the rail's pick narrows by (`places.placer`)."""
        page = next(entry for entry in v2.registry.PAGES if entry.section == "Settings")
        route = next(api for api in page.api if api.path == "/api/management")
        assert route.read is not None
        read = types.SimpleNamespace(connection=self.connection, now=NOW, fleet=fleet, jobs=JobsBackend(self.tmp.name, jobs=[]), services=NoServices())
        with patch("sd_dashboard.places.placer", return_value=lambda repo=None, **_: f"area of {repo}") as placer:
            doc = route.read(read)
        placer.assert_called_once_with(self.connection)
        self.assertEqual([repo["area"] for repo in doc["repos"]], [f"area of {repo['path']}" for repo in doc["repos"]])
        self.assertTrue(doc["repos"])


class TheSharedUpload(PageScript):
    """sd:5405: the bucket's console link, the current upload link and Regenerate. sd:15772: they sit under Machines'
    cards (Deploys until then)."""

    LINK = {"url": "https://example-bucket.s3.us-east-1.amazonaws.com/", "expiry": "2026-09-13T11:00:00Z",
            "signed": "2026-09-06T11:00:00+00:00", "temporary": None,
            "fields": {"key": "inbox/${filename}", "x-amz-signature": "f00dfeed"},
            "curl": "(" + upload_link.ASK + "curl --form-string 'key=inbox/${filename}' --form-string "
                    "'x-amz-signature=f00dfeed' -F \"file=@\\\"$g\\\"\" https://example-bucket.s3.us-east-1.amazonaws.com/)",
            "public": "https://example-bucket.s3.us-east-1.amazonaws.com/inbox/<file name>"}

    def up(self, **over):
        up = {"config": "/config/shared-upload/.env", "set_up": True, "remedy": "", "prefix": "inbox/", "lifetime": "168h",
              "bucket": "example-bucket", "region": "us-east-1",
              "console": "https://s3.console.aws.amazon.com/s3/buckets/example-bucket?region=us-east-1&tab=objects",
              "public": "https://example-bucket.s3.us-east-1.amazonaws.com/inbox/<file name>",
              "link": self.LINK, "link_state": "current", "link_reason": ""}
        return dict(self.doc, upload={**up, **over})

    def test_a_current_link_shows_its_console_link_curl_line_and_expiry(self):
        out = self.run_page("R.dep = ELS['view-machines'].html; selectRow('upload:link', false); R.det = ELS.details.html;",
                            doc=self.up())
        dep, det = out["R"]["dep"], out["R"]["det"]
        self.assertIn('<h2 id="up-h">Shared upload', dep)
        self.assertIn('href="https://s3.console.aws.amazon.com/s3/buckets/example-bucket?region=us-east-1&amp;tab=objects"', dep)
        self.assertIn('<tr data-id="upload:link">', dep)
        self.assertIn('<time class="rel" datetime="2026-09-13T11:00:00Z" data-future data-long></time>', dep)
        self.assertIn("Links handed out before keep working until they expire.", dep)
        # sd:11083: the line asks for the file's path; its quotes and `&` reach the copy button whole.
        import html
        self.assertIn(f'data-copy="{html.escape(self.LINK["curl"]).replace("&#x27;", "&#39;")}"', dep)
        self.assertIn("(printf &#39;File to upload: &#39;", dep)
        self.assertIn("The line asks for the file: type its path, paste it or drag the file in.", dep)
        self.assertNotIn("/path/to/file", dep)
        self.assertIn("x-amz-signature=f00dfeed", dep)
        self.assertIn("inbox/&lt;file name&gt;", dep)
        self.assertIn("<dt>Config</dt><dd class=\"mono\">/config/shared-upload/.env</dd>", det)
        self.assertIn("deactivate the uploader's access key in IAM", det)

    def test_the_palette_lists_what_the_machines_page_serves_only_while_it_is_on(self):
        """sd:16361: the Repos document lists these objects too, and with the Machines plugin off nothing answers their
        commands: End session, Refresh satellites and Regenerate posted to an address that is gone."""
        doc = {**self.up(), "satellites": {**self.doc["satellites"], "satellites": [{"host": "sat-a"}]}}
        body = "R.types = [...new Set(objects().map(o => o.type))];"
        own = {"claude session", "satellite refresh", "upload link"}
        on = self.run_page(body, doc=doc, page="repos", extra="window.SHELL_PAGES = { Machines: '/machines' };\n")["R"]["types"]
        self.assertLessEqual(own | {"repo"}, set(on))
        off = self.run_page(body, doc=doc, page="repos", extra="window.SHELL_PAGES = { Repos: '/github/repos' };\n")["R"]["types"]
        self.assertIn("repo", off)
        self.assertEqual(own & set(off), set())

    def test_the_help_says_no_upload_replaces_another(self):
        """Review of build/sd-2328: the section never said where an upload lands; each one gets its own folder."""
        out = self.run_page("R.dep = ELS['view-machines'].html;", doc=self.up())
        self.assertIn("each upload lands in its own folder, so none replaces another", out["R"]["dep"])
        self.assertIn("Each link has a folder of its own, so it cannot replace a file another link uploaded",
                      out["R"]["dep"])
        self.assertIn("can replace a file uploaded with the same link", out["R"]["dep"])

    def test_not_set_up_is_a_plain_line_naming_the_config_path(self):
        remedy = "SHARED_UPLOAD_BUCKET is not set. Export it, or copy local-shared-upload/.env.example to /config/shared-upload/.env and fill it in."
        out = self.run_page("R.dep = ELS['view-machines'].html; R.has = !!C.get('upload:link');",
                            doc=self.up(set_up=False, remedy=remedy, link=None, link_state="none"))
        self.assertIn(f'<p class="empty">Not set up. {remedy}</p>', out["R"]["dep"])
        self.assertNotIn('data-id="upload:link"', out["R"]["dep"])
        self.assertFalse(out["R"]["has"])

    def test_an_unread_link_and_an_unread_source_are_unknown(self):
        out = self.run_page("R.dep = ELS['view-machines'].html;",
                            doc=self.up(link=None, link_state="unread", link_reason="the dashboard.shared_upload_link row does not read; Regenerate replaces it"))
        self.assertIn('<td class="g g-unknown">▨<span class="sr">unread</span></td>', out["R"]["dep"])
        self.assertIn("row does not read; Regenerate replaces it", out["R"]["dep"])
        doc = dict(self.doc, upload=None, sources=dict(self.doc["sources"], upload="UnicodeDecodeError: utf-8"))
        out = self.run_page("R.dep = ELS['view-machines'].html;", doc=doc)
        self.assertIn("Shared upload was not read", out["R"]["dep"])
        self.assertIn("UnicodeDecodeError: utf-8", out["R"]["dep"])

    def test_regenerate_confirms_then_posts_and_toasts_the_expiry_not_the_link(self):
        out = self.run_page("R.why = cmd('upload.regenerate').consequence(C.get('upload:link'));"
                            " C.run(cmd('upload.regenerate'), C.get('upload:link')); R.early = OUT.toasts.length; await flush();",
                            doc=self.up(),
                            answer="(p, b) => [200, {prefix: 'inbox/', expiry: '2026-09-13T11:05:00Z', temporary: null}]")
        self.assertEqual(out["confirms"], ["upload.regenerate"])
        self.assertIn("Links already handed out keep working until they expire.", out["R"]["why"])
        self.assertEqual([(p, b) for p, b, _ in out["posts"]], [("/api/machines/upload/regenerate", {})])
        self.assertEqual(out["R"]["early"], 0, "the toast came before the write landed")
        self.assertEqual(out["toasts"][0], ["Upload link signed · expires 2026-09-13 11:05 UTC", False])
        self.assertEqual(out["gets"], ["/api/management", "/api/machines/machine", "/api/management"])


