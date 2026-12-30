"""GitHub's Pull requests view (sd:5608, Today's GitHub view until sd:5781): the operator's open pull requests and
issues, and those merged or closed in 7 days.

What this slice promises: `/api/today/github` lists only what the dashboard already stores -- `shadow`, the Contributions
projection, the repositories with GitHub issues on, sd-ship's delivery notes and items filed under a GitHub ref -- and
calls no collector. A pull request is listed when it waits on the operator, is assigned to them or is theirs (upstream in
a repository sd does not register); an issue when it is theirs or a third party's in a repository with GitHub issues on;
watched rows and other people's pull requests are not. Rows sort newest GitHub activity first; a row with no stamp says
so and sorts last, and a settled row with no date is counted, never placed in the window. Each row links to its item when
a contribution, a delivery note or a ref names one. A source that fails is named, never an empty list.
`today-github.js` reads once the view shows, draws each part's first 5 rows with Show all, and says each state. It runs
under JavaScriptCore against the stand-in page, as `test_v2_today_status` runs `today-status.js`. The look at 375 px is a
manual check on the pull request.

sd:5633: a pull request row carries what its Details show (author, branch, dates, what waits on the operator) and the
registered checkout of its repository; a press opens those Details with Open on GitHub, Open item, Adversarial review
(a change review of that pull request) and Copilot review, which asks GitHub once per press through
`/api/today/github/copilot-review`. No test here runs gh or codex: the request takes a stand-in `run`.

sd:5668: Merge reads its preview, asks with the pull request, its head, its author, the worktree and the item, and posts
the preview's revision once; a settled pull request or one outside a registered repository is off. The copy itself is
`test_v2_today_github_merge`.

sd:5669: Close original is off, with the reason, until the row carries its copy's merge (`landed`); then it reads its
preview, asks with the exact comment, and posts the preview's revision once. The close itself is
`test_v2_today_github_close`.
"""

from __future__ import annotations

import json
import re
import sqlite3
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from sd_dashboard import today_github, v2
from sd_dashboard.v2 import pages
from sd_db import contributions, progress, reads, repos, upsert_repo
from sd_db.writes import set_item_fields, set_setting
from support import NOW, ScreenCase, page_files, upsert_shadow
from test_v2_tasks import MARKUP_JS, SHELL, SHELL_JS, STAND_IN
from test_v2_today import OSASCRIPT
from test_workflow_actions import BrowserSession

V2 = Path(v2.__file__).resolve().parent
SCRIPT = V2 / "static" / "today-github.js"
COMMANDS_JS = (V2 / "static" / "commands.js").read_text(encoding="utf-8")
PAGE_JS = SCRIPT.read_text(encoding="utf-8") if SCRIPT.exists() else ""
# What the script's own selection (pick, sd:5654) needs beyond the stand-in page: URL and history, which name the row in
# ?row= as a browser does.
PICK = ("function URL() { this.searchParams = new URLSearchParams(location.search); }\n"
        "var history = { state: null, replaceState: (s, t, u) => { const q = u.searchParams.toString(); location.search = q ? '?' + q : ''; } };\n"
        "window.shell.openPane = () => { OUT.panes = (OUT.panes || 0) + 1; };\n")
HUB = "https://github.com"
SHA = "a" * 40


def seed(case):
    """Our repository with GitHub issues on, and one GitHub row for each case the view decides."""
    path = "/repos/anvil"
    upsert_repo(case.connection, path, remote="git@github.com:example/anvil.git")
    repos.set_github_issues(case.connection, path, "ask")

    def row(kind, number, repo="example/anvil", **columns):
        upsert_shadow(case.connection, tracker="github", url=f"{HUB}/{repo}/{kind}/{number}", repo=repo, number=number,
                      kind="pull" if kind == "pull" else "issue", title=f"{repo} {kind} {number}", **columns)

    row("pull", 1, state="open", reason="filed", filed=True, author="me", updated_at="2026-09-06T10:00:00Z")
    row("pull", 2, repo="upstream/tool", state="open", reason="filed", author="me", updated_at="2026-09-06T11:00:00Z")
    row("pull", 3, state="open", reason="assigned", author="bo", created_at="2026-09-01T09:00:00Z")
    row("pull", 4, state="open", reason="watched", author="bo", updated_at="2026-09-06T11:30:00Z")
    row("pull", 5, state="open", author="bo", updated_at="2026-09-06T11:40:00Z")
    row("pull", 6, state="open", author="bo", updated_at="2026-09-05T08:00:00Z")
    row("issues", 7, state="open", author="alice", updated_at="2026-09-05T12:00:00Z")
    row("issues", 8, state="open", reason="filed", author="me")
    row("issues", 9, repo="upstream/tool", state="open", author="carol", updated_at="2026-09-06T09:00:00Z")
    row("pull", 10, state="merged", reason="filed", author="me", merged_at="2026-09-04T10:00:00Z",
        closed_at="2026-09-04T10:00:00Z")
    row("pull", 11, state="merged", reason="filed", author="me", merged_at="2026-08-20T10:00:00Z",
        closed_at="2026-08-20T10:00:00Z")
    row("pull", 12, state="closed", reason="filed", author="me")
    row("issues", 13, state="closed", reason="filed", author="me", closed_at="2026-09-05T10:00:00Z")
    triage = case.item("Triage alice's report", kind="task")
    set_item_fields(case.connection, triage, source="task-ref", external_id="github:example/anvil#7")
    shipped = case.item("Ship the anvil fix")
    case.note(shipped, f"Code delivery {HUB}/example/anvil/pull/10 at {SHA}", kind="comment")
    case.connection.commit()
    return {"triage": triage, "shipped": shipped}


def waiting(url):
    """`tracker_items` with `url` waiting on the operator, as the Contributions projection says of a review request."""
    read = progress.tracker_items
    return mock.patch.object(progress, "tracker_items", lambda *a, **k: [
        {**row, "needs_you": row["url"] == url} for row in read(*a, **k)])


class TheDocument(ScreenCase):
    def test_open_rows_are_the_operators_newest_activity_first_and_settled_rows_the_last_seven_days(self):
        ids = seed(self)
        with waiting(f"{HUB}/example/anvil/pull/6"):
            found = today_github.document(self.connection, now=NOW)
        self.assertEqual(found["error"], "")
        self.assertEqual(found["unread"], {})
        pulls = [(row["ref"], row["why"], row["at_what"]) for row in found["pulls"]]
        # Every open pull request in a registered repository lists, by whoever opened it, watched or not.
        self.assertEqual(pulls, [("example/anvil#5", "opened by bo", "updated"), ("example/anvil#4", "opened by bo", "updated"),
                                 ("upstream/tool#2", "upstream", "updated"), ("example/anvil#1", "yours", "updated"),
                                 ("example/anvil#6", "waiting on you", "updated"),
                                 ("example/anvil#3", "assigned to you", "opened")])
        issues = [(row["ref"], row["why"], row["at"], row["item"]) for row in found["issues"]]
        self.assertEqual(issues, [("example/anvil#7", "opened by alice", "2026-09-05T12:00:00Z", ids["triage"]),
                                  ("example/anvil#8", "yours", None, None)])
        settled = [(row["ref"], row["state"], row["at_what"], row["item"]) for row in found["settled"]]
        self.assertEqual(settled, [("example/anvil#13", "closed", "closed", None),
                                   ("example/anvil#10", "merged", "merged", ids["shipped"])])
        self.assertEqual(found["undated"], 1)
        self.assertEqual(found["days"], 7)
        self.assertEqual(found["pulls"][2]["url"], f"{HUB}/upstream/tool/pull/2")
        json.dumps(found)  # the page reads it as JSON

    def test_a_pull_request_of_theirs_with_no_ticket_is_marked_where_a_plugin_names_the_owner(self):
        """sd:16098: `<plugin>.owners` names whose pull requests need a ticket, `<plugin>.exempt_repos` the repos that do not."""
        def pull(number, repo="Example-Org/svc", **columns):
            upsert_shadow(self.connection, tracker="github", url=f"{HUB}/{repo}/pull/{number}", repo=repo, number=number, kind="pull",
                          **{"title": "Fix", "state": "open", "reason": "filed", "author": "me", "updated_at": "2026-09-06T10:00:00Z", "body_keys": [], "linked_issues": [], **columns})
        upsert_shadow(self.connection, tracker="jira", url="https://jira.example.test/browse/LOG-1", kind="issue", title="One", state="open")
        pull(1)
        pull(2, title="LOG-1 fix")
        pull(3, branch="LOG-1-fix")
        pull(4, linked_issues=[f"{HUB}/example-org/svc/issues/9"])
        pull(5, title="Read UTF-8")
        pull(6, repo="example-org/Exempt")
        pull(7, repo="elsewhere/svc")
        pull(8, state="merged", merged_at="2026-09-05T10:00:00Z")
        pull(9, reason="assigned", author="bo", filed=False)
        self.connection.commit()

        def marked():
            found = today_github.document(self.connection, now=NOW)
            return found["tickets"], sorted(row["number"] for key in ("pulls", "settled") for row in found[key] if row["no_ticket"])
        def unknown():
            found = today_github.document(self.connection, now=NOW)
            return [row["number"] for row in found["pulls"] if row["no_ticket"] is None]
        self.assertEqual(marked(), (False, []), "no plugin names an owner")
        set_setting(self.connection, "work.owners", "example-org, other-org")
        set_setting(self.connection, "work.exempt_repos", "exempt")
        self.assertEqual(marked(), (True, [1, 5, 8]))
        # sd:16115: a build names its ticket in the text alone; one that names no stored issue has none.
        # A text (14) or closing references (15) that no sync has read say nothing.
        for number, keys in ((10, ["LOG-1"]), (11, ["UTF-8", "LOG-1"]), (12, []), (13, ["LOG-9"]), (14, None)):
            pull(number, title="feat(svc): build it", branch="build/sd-42", body_keys=keys)
        pull(15, linked_issues=None)
        self.connection.commit()
        self.assertEqual((marked(), sorted(unknown())), ((True, [1, 5, 8, 12, 13]), [14, 15]))
        # Contributions alone holds these, so no sync read their text: theirs (16) is unknown, another's (17) needs nothing.
        def observe(number, author, title):
            url = f"{HUB}/example-org/svc/pull/{number}"
            contributions.observe_pull(self.connection, url, {
                "complete": True, "observed_at": NOW, "operator": {"id": "1", "login": "me"},
                "author": {"id": author, "login": "x"}, "repo": "example-org/svc", "title": title, "state": "open",
                "head": SHA, "base": SHA, "draft": False, "mergeable": "mergeable", "ci": "success", "ci_head": SHA,
                "ci_ids": ["check:1"], "why": ["mentioned"], "blocking_labels": [], "labels": [], "requested_reviewers": [],
                "reviews": [], "events": []}, expected_revision=contributions.snapshot(self.connection, "github:" + url)["revision"])
        for number, author, title in ((16, "1", "Fix"), (17, "2", "Fix"), (18, "1", "LOG-1 fix")):
            observe(number, author, title)
        self.connection.commit()
        self.assertEqual((marked(), sorted(unknown())), ((True, [1, 5, 8, 12, 13]), [14, 15, 16]))
        # A sync whose author search failed says nothing of who opened these: Contributions says it of 19 and 20, none of 21.
        for number in (19, 20, 21):
            pull(number, reason="assigned", filed=None)
        for number, author in ((19, "1"), (20, "2")):
            observe(number, author, "Fix")
        self.connection.commit()
        self.assertEqual((marked(), sorted(unknown())), ((True, [1, 5, 8, 12, 13, 19]), [14, 15, 16, 21]))
        # The row of 16 shows its item's title; a key there is no ticket of the pull request.
        with mock.patch.object(contributions, "projection", side_effect=lambda *a, _read=contributions.projection, **k: [
                {**row, "title": "LOG-1 followup"} if str(row["url"]).endswith("/16") else row for row in _read(*a, **k)]):
            self.assertEqual(sorted(unknown()), [14, 15, 16, 21])

    def test_each_row_says_whether_it_is_assigned_to_or_opened_by_the_operator(self):
        # sd:5899: Show mine keeps what is assigned to the operator or theirs; a review asked of them is not, on its own.
        seed(self)
        with waiting(f"{HUB}/example/anvil/pull/6"):
            found = today_github.document(self.connection, now=NOW)
        mine = {row["ref"]: row["mine"] for key in ("pulls", "issues", "settled") for row in found[key]}
        self.assertEqual(mine, {"example/anvil#1": True, "upstream/tool#2": True, "example/anvil#3": True,
                                "example/anvil#4": False, "example/anvil#5": False, "example/anvil#6": False,
                                "example/anvil#7": False, "example/anvil#8": True, "example/anvil#10": True,
                                "example/anvil#13": True})

    def test_a_read_that_failed_is_its_reason_never_an_empty_list(self):
        seed(self)
        with mock.patch.object(progress, "tracker_items", side_effect=sqlite3.OperationalError("database is locked")):
            found = today_github.document(self.connection, now=NOW)
        self.assertEqual(found["error"], "database is locked")
        self.assertEqual((found["pulls"], found["issues"], found["settled"]), ([], [], []))

    def test_a_source_that_failed_is_named_and_the_rest_still_lists(self):
        seed(self)
        with mock.patch.object(reads, "delivery_notes", side_effect=sqlite3.OperationalError("disk I/O error")):
            found = today_github.document(self.connection, now=NOW)
        self.assertEqual(found["unread"], {"delivery": "disk I/O error"})
        self.assertEqual([row["item"] for row in found["settled"]], [None, None])
        self.assertEqual(len(found["pulls"]), 6)

    def test_the_settings_page_serves_the_read_and_github_js_opens_its_view_first(self):
        """sd:15772: GitHub is a plugin page, so its document left the pack; the read's route stays the pack's, on the
        Settings page (`github_routes.APIS`; Tickets until sd:16363), and so do the view's scripts, which the plugin's page loads from /ui/."""
        self.assertFalse((V2 / "github.html").exists(), "the GitHub page's document is the plugin's")
        self.assertFalse((V2 / "pages" / "github.py").exists(), "the GitHub page's registration is the plugin's")
        page = next(page for page in pages.PAGES if page.section == "Settings")
        self.assertIn("/api/today/github", [api.path for api in page.api])
        self.assertTrue(SCRIPT.is_file())
        # The views read by name; Pull requests still opens first (operator 2026-12-24).
        self.assertIn("{ id: 'pulls', label: 'Pull requests', first: true }", (V2 / "static" / "github.js").read_text(encoding="utf-8"))

    def views(self):
        # pack sd:7682: Your tickets and Ticket Intake are the Tickets page's views, with the same heads and filter rows.
        # sd:15772: Pull requests, Dependabot, Tracked and Protection are views of the GitHub plugin's page, not the pack's.
        html = next(path for path in page_files("html") if path.name == "issues.html").read_text(encoding="utf-8")
        return dict(re.findall(r'<div id="view-([a-z]+)"[^>]*>(.*?)(?=<div id="view-|</main>)', html, re.S))

    def test_each_view_has_one_filter_row_its_table_joins(self):
        """pack sd:7215: a table that names no toolbar row gets its column filter as a second row (shell.js); each view's
        table names its view's one filter row, as Health's do. One the page filters itself (Ticket Intake, sd:16106)
        names the row that holds the page's text filter, #toolbar (sd:5281)."""
        views = self.views()
        self.assertEqual(sorted(views), ["intake", "issues"])
        for view, body in views.items():
            rows = re.findall(r'<div class="filters toolbar-2" id="([a-z-]+)"', body)
            self.assertEqual(len(rows), 1, view)
            tables = re.findall(r"<table[^>]*>", body)
            self.assertTrue(tables, view)
            for table in tables:
                row = "toolbar" if 'data-tfilter="page"' in table else rows[0]
                self.assertIn(f'data-toolbar="{row}"', table, view)
        # The Pull requests table today-github.js draws names the filter row the script itself fills (#github-filters).
        drawn = re.findall(r'<table class="ledger st[^"]*"[^>]*>', PAGE_JS)
        self.assertEqual(len(drawn), 1)
        self.assertIn('data-toolbar="github-filters"', drawn[0])
        self.assertIn("$('github-filters')", PAGE_JS)

    def test_refresh_sits_alone_in_each_heads_tools_beside_the_tally(self):
        """pack sd:7214: the tally sat inside .tools and pushed Sync from GitHub under it, off the right edge on Pull
        requests; as on Research, the tally is the head's own item and .tools holds the button alone. Pack sd:7708: Your
        issues' New category sits before it."""
        for view, body in self.views().items():
            cats = '<span id="issues-cats"></span>' if view == "issues" else ""
            self.assertRegex(body, r'</h2>\s*<p class="tally" id="[a-z]+-tally"></p>\s*<div class="tools">' + cats + '<span id="'
                             + view + r'-sync"></span></div>', view)


class TheDetails(ScreenCase):
    """sd:5633: what a pull request row's Details show, read from the same stores."""

    def test_a_pull_request_row_carries_its_facts_and_its_registered_checkout(self):
        seed(self)
        upsert_shadow(self.connection, tracker="github", url=f"{HUB}/example/anvil/pull/1", repo="example/anvil", number=1,
                      kind="pull", title="example/anvil pull 1", state="open", reason="filed", filed=True, author="me",
                      branch="fix-anvil", created_at="2026-09-01T08:00:00Z", updated_at="2026-09-06T10:00:00Z")
        self.connection.commit()
        found = today_github.document(self.connection, now=NOW)
        mine = next(row for row in found["pulls"] if row["ref"] == "example/anvil#1")
        stored = repos.row_for(self.connection, "/repos/anvil")["path"]
        self.assertEqual((mine["author"], mine["branch"], mine["created_at"], mine["updated_at"], mine["checkout"]),
                         ("me", "fix-anvil", "2026-09-01T08:00:00Z", "2026-09-06T10:00:00Z", stored))
        self.assertEqual((mine["merged_at"], mine["attention"]), (None, []))
        upstream = next(row for row in found["pulls"] if row["ref"] == "upstream/tool#2")
        self.assertIsNone(upstream["checkout"])
        merged = next(row for row in found["settled"] if row["ref"] == "example/anvil#10")
        self.assertEqual(merged["merged_at"], "2026-09-04T10:00:00Z")

    def test_a_pull_request_is_ready_when_approved_green_and_mergeable_and_not_read_is_never_ready(self):
        """pack sd:6711: the Ready to merge filter's answer, from what sd shadow sync stored."""
        seed(self)
        for number, review, checks, mergeable in ((1, "approved", "success", "mergeable"), (3, "approved", "none", "mergeable"),
                                                  (4, "approved", "failure", "mergeable"), (5, "approved", "success", "conflicting"),
                                                  (6, "review_required", "success", "mergeable")):
            upsert_shadow(self.connection, tracker="github", url=f"{HUB}/example/anvil/pull/{number}", repo="example/anvil",
                          number=number, kind="pull", title=f"example/anvil pull {number}", state="open",
                          review_decision=review, checks=checks, mergeable=mergeable)
        self.connection.commit()
        found = {row["number"]: row for row in today_github.document(self.connection, now=NOW)["pulls"]}
        self.assertEqual({n: found[n]["ready"] for n in (1, 2, 3, 4, 5, 6)},
                         {1: True, 2: None, 3: True, 4: False, 5: False, 6: False})
        self.assertEqual((found[1]["review"], found[1]["checks"], found[1]["mergeable"]), ("approved", "success", "mergeable"))
        self.assertEqual((found[2]["review"], found[2]["checks"], found[2]["mergeable"]), (None, None, None))


def answered(stdout="", returncode=0, stderr=""):
    """A stand-in for subprocess.run: records each call and answers as gh would."""
    calls = []

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        if isinstance(returncode, BaseException):
            raise returncode
        return subprocess.CompletedProcess(argv, returncode, stdout, stderr)
    return run, calls


PULL_ONE = json.dumps({"number": 1, "base": {"repo": {"full_name": "example/anvil"}}})


class TheCopilotReview(ScreenCase):
    """sd:5633: one Copilot review request per press, for a pull request the shadow sync saw open."""

    def test_an_open_pull_request_asks_github_once_through_the_reviewer_endpoint(self):
        seed(self)
        run, calls = answered(PULL_ONE)
        status, body = today_github.copilot_review(self.connection, "example/anvil", 1, run=run)
        self.assertEqual((status, body), (200, {"repo": "example/anvil", "number": 1, "requested": today_github.COPILOT}))
        self.assertEqual(len(calls), 1)
        argv, kwargs = calls[0]
        self.assertEqual(argv[4:], ["api", "repos/example/anvil/pulls/1/requested_reviewers", "--method", "POST",
                                    "--input", "-"])
        self.assertEqual(json.loads(kwargs["input"]), {"reviewers": ["copilot-pull-request-reviewer[bot]"]})
        self.assertEqual(kwargs["timeout"], today_github.COPILOT_TIMEOUT)

    def test_a_pull_request_the_shadow_does_not_hold_open_is_refused_before_gh_runs(self):
        seed(self)
        run, calls = answered(PULL_ONE)
        for repo, number in (("example/anvil", 10), ("example/anvil", 99), ("other/anvil", 1)):
            with self.subTest(repo=repo, number=number):
                status, body = today_github.copilot_review(self.connection, repo, number, run=run)
                self.assertEqual(status, 409)
                self.assertIn("Copilot was not asked", body["error"])
        self.assertEqual(calls, [])

    def test_a_refusal_is_not_asked_and_any_other_failure_is_not_known(self):
        seed(self)
        cases = ((answered(returncode=1, stderr="gh: Validation Failed (HTTP 422)"), 409, "Copilot was not asked"),
                 (answered(returncode=127, stderr="sh: gh: not found"), 409, "Copilot was not asked"),
                 (answered(returncode=1, stderr="gh: HTTP 502"), 502, "not known"),
                 (answered(returncode=subprocess.TimeoutExpired("gh", 60)), 502, "not known"),
                 (answered(json.dumps({"number": 2, "base": {"repo": {"full_name": "example/anvil"}}})), 502, "not known"),
                 (answered("not json"), 502, "not known"))
        for (run, _), want, says in cases:
            with self.subTest(want=want, says=says):
                status, body = today_github.copilot_review(self.connection, "example/anvil", 1, run=run)
                self.assertEqual(status, want)
                self.assertIn(says, body["error"])

    def test_the_request_takes_a_repo_and_a_number_and_nothing_else(self):
        for values in ({}, {"repo": "example/anvil"}, {"repo": "example/anvil", "number": "1"},
                       {"repo": "example/anvil", "number": 0}, {"repo": "example anvil", "number": 1},
                       {"repo": "../x/y", "number": 1}, {"repo": "example/anvil", "number": 1, "reviewers": ["me"]},
                       {"repo": "example/anvil", "number": True}):
            with self.subTest(values=values), self.assertRaises(ValueError):
                today_github.copilot_request(values)


class TheRoute(BrowserSession):
    def test_the_session_the_page_opens_reads_the_rows(self):
        seed(self)
        status, _, body = self.request("/api/today/github", headers={"Cookie": self.cookie})
        self.assertEqual(status, 200, body)
        found = json.loads(body)
        self.assertEqual([row["ref"] for row in found["issues"]], ["example/anvil#7", "example/anvil#8"])
        refused, _, _ = self.request("/api/today/github")
        self.assertNotEqual(refused, 200)

    def test_the_copilot_request_is_a_post_that_checks_its_body_and_the_shadow_first(self):
        seed(self)
        self.assertEqual(self.post("/api/today/github/copilot-review", {"repo": "example/anvil"})[0], 400)
        with mock.patch.object(subprocess, "run", side_effect=AssertionError("gh must not run")):
            status, _, body = self.post("/api/today/github/copilot-review", {"repo": "example/anvil", "number": 10})
        self.assertEqual(status, 409, body)


def entry(n, **changes):
    return {"key": f"{HUB}/example/anvil/pull/{n}", "kind": "pull", "repo": "example/anvil", "number": n,
            "ref": f"example/anvil#{n}", "title": f"Pull {n}", "url": f"{HUB}/example/anvil/pull/{n}", "why": "yours",
            "state": "open", "at": "2026-10-19T15:00:00Z", "at_what": "updated", "item": None, "mine": True, **changes}


def doc(**changes):
    return {"now": "2026-10-19T16:00:00Z", "days": 7, "pulls": [], "issues": [], "settled": [], "undated": 0,
            "unread": {}, "error": "",
            "collector": {"state": "fresh", "last_success_at": "2026-10-19T15:30:00Z", "reason": ""}, **changes}


class TheScript(unittest.TestCase):
    """today-github.js against the stand-in page: what it reads and what it draws."""

    def run_page(self, body, answer):
        script = (STAND_IN + MARKUP_JS + "\nconst mk = window.markup.html;\n" + SHELL + COMMANDS_JS
                  + "\nANSWER = " + answer + ";\n" + PICK + PAGE_JS
                  + "\nvar R = {};\nconst show = () => document.dispatchEvent(new CustomEvent('shell:view', { detail: { id: 'pulls', first: true } }));\n"
                  + "const press = key => ELS['github-sections'].listeners.click[0]({ target: { closest: s => s === '[data-gh-open]'"
                    " ? { dataset: { ghOpen: key } } : null } });\n"
                  + "const page = n => ELS['github-sections'].listeners.click[0]({ target: { closest: s => s === '.list-pager [data-page]'"
                    " ? { dataset: { page: String(n) } } : null } });\n"
                  + "const filter = (f, v) => ELS['github-filters'].listeners.click[0]({ target: { closest: s => s.includes(`[data-f=\"${f}\"]`)"
                    " ? { dataset: { f, v } } : null } });\n"
                  + "window.shell.url = q => { location.search = q ? '?' + q : ''; };\n"
                  + "(async () => { try {\n(DOC_LISTENERS.DOMContentLoaded || []).forEach(f => f());\nawait flush();\n"
                  + body + "\n} catch (e) { OUT.error = String(e) + ' ' + e.stack; } })();\n"
                  + "function run() { OUT.R = R; return JSON.stringify(OUT); }\n")
        result = subprocess.run([OSASCRIPT, "-l", "JavaScript", "-e", script],
                                capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        out = json.loads(result.stdout)
        self.assertIsNone(out["error"])
        return out

    def draw(self, found, search=""):
        return self.run_page(f"location.search = '{search}'; show(); await flush(); R.sections = ELS['github-sections'].html;"
                             " R.tally = ELS['github-tally'].html;", f"(path, body) => [200, {json.dumps(found)}]")

    def test_nothing_is_read_until_the_view_shows(self):
        out = self.run_page("R.sections = ELS['github-sections'].html;", f"(path, body) => [200, {json.dumps(doc())}]")
        self.assertEqual(out["gets"], [])
        self.assertIn("Reading GitHub", out["R"]["sections"])

    def test_the_pull_requests_are_one_table_of_25_rows_a_page_and_list_no_issue(self):
        # sd:5899: one table paged by the shell's pager; the issues list on Your issues (issues.with_github).
        found = doc(pulls=[entry(n, title="<b>odd</b>" if n == 2 else f"Pull {n}", item=42 if n == 3 else None) for n in range(1, 31)],
                    issues=[entry(40, kind="issue", key=f"{HUB}/example/anvil/issues/40", ref="example/anvil#40")])
        out = self.run_page("show(); await flush(); R.first = ELS['github-sections'].html; page(2); R.second = ELS['github-sections'].html;"
                            " R.search = location.search;", f"(path, body) => [200, {json.dumps(found)}]")
        self.assertEqual(out["gets"], ["/api/today/github"])
        first, second = out["R"]["first"], out["R"]["second"]
        self.assertEqual((first.count("<table"), first.count("<tr data-key="), second.count("<tr data-key=")), (1, 25, 5))
        self.assertIn('<span class="range">1–25 of 30</span>', first)
        self.assertIn('<span class="range">26–30 of 30</span>', second)
        self.assertEqual(out["R"]["search"], "?page=2")
        self.assertIn(f'<button type="button" data-gh-open="{HUB}/example/anvil/pull/1">Pull 1</button>', first)
        self.assertIn("&lt;b&gt;odd&lt;/b&gt;", first)
        self.assertIn('<a href="/items/42">sd:42</a>', first)
        self.assertNotIn("example/anvil#40", first + second)

    def test_with_closed_adds_the_merged_and_closed_pull_requests_of_the_window(self):
        # sd:5899: State open is the default; with closed adds the settled pull requests and says the window.
        found = doc(pulls=[entry(1)], settled=[entry(2, state="merged", at_what="merged"),
                                               entry(3, kind="issue", state="closed", ref="example/anvil#3")], undated=1)
        out = self.run_page("show(); await flush(); R.open = ELS['github-sections'].html; R.bar = ELS['github-filters'].html;"
                            " filter('prs', 'closed'); R.closed = ELS['github-sections'].html; R.tally = ELS['github-tally'].html;"
                            " R.search = location.search;", f"(path, body) => [200, {json.dumps(found)}]")
        self.assertNotIn("pull/2", out["R"]["open"])
        self.assertIn('data-f="prs" data-v="open" aria-pressed="true">open <span class="n">1</span>', out["R"]["bar"])
        self.assertIn('data-v="closed" aria-pressed="false">with closed <span class="n">2</span>', out["R"]["bar"])
        self.assertIn("pull/2", out["R"]["closed"])
        self.assertNotIn("example/anvil#3", out["R"]["closed"])
        self.assertIn("Merged or closed: the last 7 days", out["R"]["closed"])
        self.assertIn("1 merged or closed row with no date recorded", out["R"]["closed"])
        self.assertIn("2 pull requests", out["R"]["tally"])
        self.assertEqual(out["R"]["search"], "?prs=closed")

    def test_ready_to_merge_keeps_only_approved_green_mergeable_rows_and_names_the_ones_not_read(self):
        """pack sd:6711: the State segment's ready to merge; a row whose merge state was not read is counted, never kept."""
        found = doc(pulls=[entry(1, ready=True, review="approved", checks="success", mergeable="mergeable"),
                           entry(2, ready=False, review="approved", checks="failure", mergeable="mergeable"),
                           entry(3, ready=None, review=None, checks=None, mergeable=None),
                           entry(4, ready=False, review="approved", checks="success", mergeable="conflicting")],
                    settled=[entry(5, state="merged", at_what="merged", ready=True)])
        out = self.run_page(
            "show(); await flush(); R.bar = ELS['github-filters'].html; filter('prs', 'ready'); R.ready = ELS['github-sections'].html;"
            " R.search = location.search; R.pressed = ELS['github-filters'].html;",
            f"(path, body) => [200, {json.dumps(found)}]")
        self.assertIn('data-f="prs" data-v="ready" aria-pressed="false">ready to merge <span class="n">1</span>', out["R"]["bar"])
        self.assertEqual([n for n in (1, 2, 3, 4, 5) if f"pull/{n}\"" in out["R"]["ready"]], [1])
        self.assertIn("1 open pull request whose review, checks or merge state was not read", out["R"]["ready"])
        self.assertIn('data-v="ready" aria-pressed="true"', out["R"]["pressed"])
        self.assertEqual(out["R"]["search"], "?prs=ready")

    def test_no_ticket_keeps_the_marked_rows_with_every_other_filter_and_hides_without_a_rule(self):
        """sd:16098: the pull requests with no ticket, as a filter of this list."""
        found = doc(tickets=True, pulls=[entry(1, no_ticket=True), entry(2, no_ticket=False), entry(4, mine=False, no_ticket=False)],
                    settled=[entry(3, state="merged", at_what="merged", no_ticket=True)])
        out = self.run_page(
            "show(); await flush(); R.bar = ELS['github-filters'].html; filter('ticket', 'none'); R.open = ELS['github-sections'].html;"
            " R.search = location.search; R.on = ELS['github-filters'].html; R.tally = ELS['github-tally'].html;"
            " filter('prs', 'closed'); R.closed = ELS['github-sections'].html; R.both = location.search;"
            " filter('ticket', 'any'); R.off = location.search;", f"(path, body) => [200, {json.dumps(found)}]")["R"]
        self.assertIn('aria-label="Ticket"', out["bar"])
        self.assertIn('data-f="ticket" data-v="none" aria-pressed="false" title="Yours, in a repo whose pull requests need a ticket, naming none">no ticket <span class="n">1</span>', out["bar"])
        self.assertEqual([n for n in (1, 2, 3, 4) if f"pull/{n}\"" in out["open"]], [1])
        self.assertIn("1 of 3 open pull requests", out["tally"])
        self.assertIn('data-v="none" aria-pressed="true"', out["on"])
        self.assertIn('data-v="open" aria-pressed="true">open <span class="n">1</span>', out["on"], "the other counts follow it")
        self.assertEqual([n for n in (1, 2, 3, 4) if f"pull/{n}\"" in out["closed"]], [1, 3])
        self.assertEqual((out["search"], out["both"], out["off"]), ("?ticket=none", "?ticket=none&prs=closed", "?prs=closed"))
        clean = self.draw(doc(tickets=True, pulls=[entry(2, no_ticket=False)]), "?ticket=none")["R"]
        self.assertIn("Every open pull request that needs a ticket has one.", clean["sections"])
        # sd:16115: a text no sync has read is unknown: said and counted, never "has one".
        unread = self.draw(doc(tickets=True, pulls=[entry(2, no_ticket=False), entry(5, no_ticket=None)]), "?ticket=none")["R"]["sections"]
        self.assertIn("1 pull request whose author, text or closed issues were not read", unread)
        self.assertNotIn("has one", unread)
        # An address that names the filter where no plugin names an owner lists every row and draws no control.
        bare = self.run_page("location.search = '?ticket=none'; show(); await flush(); R.bar = ELS['github-filters'].html; R.rows = ELS['github-sections'].html;",
                             f"(path, body) => [200, {json.dumps(doc(pulls=[entry(1)]))}]")["R"]
        self.assertNotIn('data-f="ticket"', bare["bar"])
        self.assertIn("pull/1", bare["rows"])

    def test_mine_is_the_default_and_all_adds_what_others_opened(self):
        # sd:5757, sd:5899: mine keeps what is assigned to you or opened by you (the read's `mine`); a pull request
        # someone else opened, a review asked of you among them, shows under All only.
        found = doc(pulls=[entry(1), entry(2, why="opened by bo", mine=False), entry(3, why="waiting on you", mine=False),
                           entry(4, why="assigned to you")])
        out = self.run_page(
            "show(); await flush(); R.mine = ELS['github-sections'].html; R.bar = ELS['github-filters'].html; R.tally = ELS['github-tally'].html;"
            " filter('gh', 'all'); R.all = ELS['github-sections'].html; R.search = location.search;",
            f"(path, body) => [200, {json.dumps(found)}]")
        mine, every = out["R"]["mine"], out["R"]["all"]
        self.assertEqual([n for n in (1, 2, 3, 4) if f"pull/{n}\"" in mine], [1, 4])
        self.assertIn('data-f="gh" data-v="mine" aria-pressed="true">mine <span class="n">2</span>', out["R"]["bar"])
        self.assertIn('data-v="all" aria-pressed="false">all <span class="n">4</span>', out["R"]["bar"])
        self.assertIn("2 of 4 open pull requests", out["R"]["tally"])
        self.assertEqual([n for n in (1, 2, 3, 4) if f"pull/{n}\"" in every], [1, 2, 3, 4])
        self.assertEqual(out["R"]["search"], "?gh=all")

    def test_waiting_rows_are_caution_settled_rows_say_how_and_a_missing_stamp_is_not_recorded(self):
        found = doc(pulls=[entry(1, why="waiting on you"), entry(2, at=None, at_what=None)],
                    settled=[entry(3, state="merged", at_what="merged")], undated=2)
        out = self.draw(found, "?prs=closed")
        sections, tally = out["R"]["sections"], out["R"]["tally"]
        self.assertIn('class="g g-caution" title="open">▲', sections)
        self.assertIn('class="g g-queued" title="open">◌', sections)
        self.assertIn('class="g g-ok" title="merged">●', sections)
        self.assertIn("merged · yours", sections)
        self.assertIn('activity not recorded', sections)
        self.assertIn("2 merged or closed rows with no date recorded, not placed", sections)
        self.assertIn('<span class="g-caution">▲ 1 waiting on you</span>', tally)
        self.assertIn("3 pull requests", tally)

    def test_a_stale_sync_and_an_unread_source_are_said(self):
        found = doc(pulls=[entry(1)], unread={"delivery": "disk I/O error"},
                    collector={"state": "stale", "last_success_at": "2026-10-17T15:30:00Z", "reason": ""})
        out = self.draw(found)
        self.assertIn("Items of merged pull requests (delivery notes) not read: disk I/O error", out["R"]["sections"])
        self.assertIn('class="g-caution">▲ sync stale · synced <time', out["R"]["tally"])
        never = self.draw(doc(collector={"state": "never", "last_success_at": None, "reason": ""}))
        self.assertIn("▨ sync never", never["R"]["tally"])

    def test_a_failed_read_says_why_and_draws_no_count(self):
        out = self.run_page("show(); await flush(); R.sections = ELS['github-sections'].html; R.tally = ELS['github-tally'].html;",
                            "(path, body) => [500, { error: 'database is locked' }]")
        self.assertIn("GitHub could not be read: database is locked. Read again tries again.", out["R"]["sections"])
        self.assertEqual(out["R"]["tally"], "")
        refused = self.draw(doc(error="no such column: filed"))
        self.assertIn("GitHub could not be read: no such column: filed. Read again tries again.", refused["R"]["sections"])



def repos_doc():
    """Three repositories, two pull requests in the first, one in each of the others."""
    mix = [(1, "example/anvil"), (2, "example/anvil"), (3, "example/forge"), (4, "example/press")]
    return doc(pulls=[entry(n, repo=repo, ref=f"{repo}#{n}", key=f"{HUB}/{repo}/pull/{n}", url=f"{HUB}/{repo}/pull/{n}")
                      for n, repo in mix])


class TheAreaPick(unittest.TestCase):
    """sd:15772: the shell's Area pick narrows Pull requests. Every list and count of the view is of the picked area's rows;
    the pick itself gets each area's count from the whole read; a new pick draws again and reads nothing."""

    ROWS = [entry(1, area="personal"), entry(2, area="print"), entry(3, area="print"), entry(4)]
    SETTLED = [entry(5, state="merged", at_what="merged", area="print"), entry(6, state="merged", at_what="merged", area="personal")]
    # The shared stand-in's pick (test_v2_tasks.SHELL) over two areas: AREA_PICK(id) picks as the dropdown does.
    AREAS = ("window.SHELL_AREAS = [{ id: 'personal', label: 'Personal' }, { id: 'print', label: '3D-Printing' }];\n"
             "const AREA_PICK = id => window.shell.view.areaSet(id);\n")
    run_page = TheScript.run_page

    def page(self, body, found=None):
        found = doc(pulls=self.ROWS, settled=self.SETTLED) if found is None else found
        return self.run_page(self.AREAS + "const rows = () => [...ELS['github-sections'].html.matchAll(/pull\\/(\\d+)\">Pull/g)].map(m => +m[1]);\n"
                             + body, f"(path, body) => [200, {json.dumps(found)}]")

    def test_all_areas_lists_every_row_and_a_pick_only_its_own(self):
        out = self.page("show(); await flush(); R.all = rows(); AREA_PICK('print'); R.print = rows(); R.tally = ELS['github-tally'].html;"
                        " R.bar = ELS['github-filters'].html; AREA_PICK('personal'); R.personal = rows(); AREA_PICK(''); R.back = rows();")
        self.assertEqual(out["R"]["all"], [1, 2, 3, 4])
        self.assertEqual(out["R"]["print"], [2, 3])
        self.assertEqual(out["R"]["personal"], [1])
        self.assertEqual(out["R"]["back"], [1, 2, 3, 4], "a row with no area lists under All areas only")
        self.assertIn("<span>2 open pull requests</span>", out["R"]["tally"])
        self.assertIn('data-f="prs" data-v="open" aria-pressed="true">open <span class="n">2</span>', out["R"]["bar"])
        self.assertEqual(out["gets"], ["/api/today/github"], "a pick draws from the read the page holds")

    def test_the_settled_rows_follow_the_pick_too(self):
        out = self.page("show(); await flush(); filter('prs', 'closed'); R.all = rows(); AREA_PICK('print'); R.print = rows();"
                        " R.bar = ELS['github-filters'].html;")
        self.assertEqual(sorted(out["R"]["all"]), [1, 2, 3, 4, 5, 6])
        self.assertEqual(sorted(out["R"]["print"]), [2, 3, 5])
        self.assertIn('aria-pressed="true">with closed <span class="n">3</span>', out["R"]["bar"])

    def test_a_page_that_opens_with_a_pick_draws_only_its_rows(self):
        out = self.page("AREA_PICK('print'); show(); await flush(); R.rows = rows();")
        self.assertEqual(out["R"]["rows"], [2, 3])

    def test_the_pick_gets_each_areas_count_of_the_whole_read(self):
        out = self.page("AREA_PICK('print'); show(); await flush();")
        self.assertEqual(out["areaCounts"], {"pulls": {"all": 4, "personal": 1, "print": 2}})

    def test_a_read_that_failed_counts_no_row_and_a_pick_after_it_draws_nothing_new(self):
        out = self.page("show(); await flush(); R.said = ELS['github-sections'].html; AREA_PICK('print'); R.then = ELS['github-sections'].html;",
                        found=doc(error="database is locked"))
        self.assertEqual(out["areaCounts"], {"pulls": None})
        self.assertIn("database is locked", out["R"]["said"])
        self.assertEqual(out["R"]["then"], out["R"]["said"])

    def test_a_pick_before_the_view_was_read_reads_and_draws_nothing(self):
        out = self.page("AREA_PICK('print'); R.sections = ELS['github-sections'] ? ELS['github-sections'].html : null;")
        self.assertEqual(out["gets"], [])
        self.assertNotIn("<table", out["R"]["sections"] or "")


class TheRepoColumnAndFilter(unittest.TestCase):
    """sd:6173: a Repo column, a repo multi-select kept in ?repo=, and a row's actions (its primary, then the menu)."""

    run_page = TheScript.run_page
    draw = TheScript.draw
    # shell.js's own rowActions on this page's commands: live() is what the shell's live() is, the commands the row's
    # type registered that are on for it.
    ROW_ACTIONS = re.search(r"  function rowActions\(id, \{ icons = false \} = \{\}\) \{.*?\n  \}\n", SHELL_JS, re.S).group(0)
    REAL = ("const html = mk, tipOf = (c, o) => c.does, live = o => REG.filter(c => c.on === o.type && C.offWhy(c, o) === ''),"
            " ICON = n => mk`<svg class=\"i\"><use href=\"#i-${n}\"/></svg>`;\n" + ROW_ACTIONS + "\nC.rowActions = rowActions;\n")
    # A change on the repo box, as the browser sends it.
    BOX = ("const box = (value, checked) => ELS['github-filters'].listeners.change[0]({ currentTarget: ELS['github-filters'],"
           " target: { type: 'checkbox', checked, value, dataset: { pick: 'repo' }, getAttribute: () => null } });\n")

    def test_a_group_row_names_each_repository_so_no_repo_column_repeats_it(self):
        # pack sd:7664: the repo groups took the Repo column's place (sd:6173).
        out = self.draw(repos_doc())
        sections = out["R"]["sections"]
        self.assertNotIn('<th scope="col">Repo</th>', sections)
        self.assertNotIn('<td class="src">', sections)
        self.assertEqual(re.findall(r'<tr class="repo" data-repo="([^"]+)"', sections),
                         ["example/anvil", "example/forge", "example/press"])

    def test_a_two_repo_selection_hides_the_third_and_survives_a_reload(self):
        found = repos_doc()
        out = self.run_page(self.BOX + "show(); await flush(); R.bar = ELS['github-filters'].html;"
                            " box('example/anvil', true); box('example/forge', true); R.sections = ELS['github-sections'].html;"
                            " R.after = ELS['github-filters'].html; R.tally = ELS['github-tally'].html; R.search = location.search;",
                            f"(path, body) => [200, {json.dumps(found)}]")
        def keys(html):
            return [n for n in (1, 2, 3, 4) if f"pull/{n}\"" in html]
        self.assertIn('data-pick="repo" value="example/press"', out["R"]["bar"])
        self.assertIn("2 picked", out["R"]["after"])
        def groups(html):
            return re.findall(r'<tr class="repo" data-repo="([^"]+)"', html)
        self.assertEqual((groups(out["R"]["sections"]), keys(out["R"]["sections"])), (["example/anvil", "example/forge"], [1, 2]))
        self.assertIn("3 of 4 open pull requests", out["R"]["tally"])
        self.assertIn("example%2Fanvil%2Cexample%2Fforge", out["R"]["search"])
        again = self.draw(found, search=out["R"]["search"])
        self.assertEqual(groups(again["R"]["sections"]), ["example/anvil", "example/forge"])

    def test_no_repo_selected_lists_every_repo_and_unpicking_goes_back(self):
        out = self.run_page(self.BOX + "show(); await flush(); R.all = ELS['github-sections'].html;"
                            " box('example/press', true); R.one = ELS['github-sections'].html; R.s1 = location.search;"
                            " box('example/press', false); R.back = ELS['github-sections'].html; R.s2 = location.search;",
                            f"(path, body) => [200, {json.dumps(repos_doc())}]")
        def count(html):
            return html.count('<tr class="repo"'), html.count("<tr data-key=")
        # The open group a pick removed gives way to the first group left (pack sd:7664).
        self.assertEqual((count(out["R"]["all"]), count(out["R"]["one"]), count(out["R"]["back"])), ((3, 2), (1, 1), (3, 1)))
        self.assertIn("repo=example%2Fpress", out["R"]["s1"])
        self.assertEqual(out["R"]["s2"], "")

    def test_a_row_has_the_open_on_github_button_and_a_menu_for_the_other_commands(self):
        found = doc(pulls=[entry(1, item=7, checkout="~/repos/anvil", landed={"item": 7, "url": PR, "commit": "c" * 40})])
        out = self.run_page(self.REAL + "show(); await flush(); R.sections = ELS['github-sections'].html;"
                            f" R.live = live(C.get('gh:{PR}')).map(c => c.id);",
                            f"(path, body) => [200, {json.dumps(found)}]")
        sections = out["R"]["sections"]
        self.assertIn('<th scope="col"><span class="sr">Actions</span></th>', sections)
        self.assertEqual(len([cell for cell in re.findall(r'<td class="act">.*?</td>', sections, re.S)
                              if cell != '<td class="act"></td>']), 1)
        self.assertEqual(re.findall(r'data-cmd="([^"]+)"', sections), ["github pull request.open"])
        self.assertIn('aria-label="Open on GitHub"', sections)
        self.assertIn(f'data-menu-for="gh:{PR}"', sections)
        self.assertEqual(out["R"]["live"], ["github pull request.open", "github pull request.item",
                                           "github pull request.adversarial-review", "github pull request.copilot-review",
                                           "github pull request.merge", "github pull request.close-original"])


class TheRepoGroups(unittest.TestCase):
    """pack sd:7664: the pull requests group by repository, one group open at a time, as Today's Queue view opens a repo:
    a press on a repo opens it and closes the one that was open, a press on the open one closes it."""

    run_page = TheScript.run_page
    draw = TheScript.draw
    OPEN = ("const open = repo => ELS['github-sections'].listeners.click[0]({ target: { closest: s => s === '[data-open]'"
            " ? { dataset: { open: repo } } : null } });\n")

    @staticmethod
    def keys(html):
        return [n for n in (1, 2, 3, 4) if f'data-key="{HUB}/' in html and f'/pull/{n}" data-id' in html]

    @staticmethod
    def groups(html):
        return re.findall(r'<tr class="repo" data-repo="([^"]+)" aria-expanded="(true|false)"', html)

    def test_each_repository_is_one_group_row_and_the_first_opens(self):
        out = self.draw(repos_doc())
        sections = out["R"]["sections"]
        self.assertEqual(self.groups(sections), [("example/anvil", "true"), ("example/forge", "false"),
                                                 ("example/press", "false")])
        self.assertEqual(self.keys(sections), [1, 2])
        self.assertIn('data-tgrid="off"', sections)
        self.assertRegex(sections, re.compile(r'data-repo="example/anvil".*?<td class="detail">2 open pull requests</td>', re.S))
        self.assertRegex(sections, r'<button type="button" class="disc" data-open="example/forge" aria-expanded="false"'
                                   r' aria-label="Open example/forge">')

    def test_opening_a_group_closes_the_one_that_was_open_and_a_second_press_closes_it(self):
        out = self.run_page(self.OPEN + "show(); await flush(); open('example/forge'); R.forge = ELS['github-sections'].html;"
                            " open('example/forge'); R.none = ELS['github-sections'].html;",
                            f"(path, body) => [200, {json.dumps(repos_doc())}]")
        self.assertEqual(self.groups(out["R"]["forge"]), [("example/anvil", "false"), ("example/forge", "true"),
                                                          ("example/press", "false")])
        self.assertEqual(self.keys(out["R"]["forge"]), [3])
        self.assertEqual([state for _, state in self.groups(out["R"]["none"])], ["false"] * 3)
        self.assertEqual(self.keys(out["R"]["none"]), [])

    def test_a_selected_pull_request_opens_its_group(self):
        out = self.draw(repos_doc(), f"?row=gh:{HUB}/example/press/pull/4")
        self.assertEqual([repo for repo, state in self.groups(out["R"]["sections"]) if state == "true"], ["example/press"])
        self.assertEqual(self.keys(out["R"]["sections"]), [4])


PR = f"{HUB}/example/anvil/pull/1"


class ThePullRequestDetails(unittest.TestCase):
    """sd:5633: a press on a pull request row opens its Details and the commands the shell runs on it."""

    run_page = TheScript.run_page

    # The stand-in's setTimeout runs at once, so a review run's poll answers settled: a queued answer would poll forever.
    def page(self, body, posts="path => path === '/api/adversarial' ? [202, { id: 'r1', state: 'queued' }]"
                               " : [200, { id: 'r1', state: 'failed', reason: 'stopped in the test' }]", found=None):
        found = found or doc(pulls=[entry(1, item=42, author="me", branch="fix-anvil", created_at="2026-10-18T09:00:00Z",
                                          updated_at="2026-10-19T15:00:00Z", attention=["Review requested"],
                                          checkout="~/repos/anvil", title="Fix <b>it</b>")],
                             settled=[entry(3, state="merged", at_what="merged", merged_at="2026-10-17T10:00:00Z",
                                            checkout="~/repos/anvil")],
                             issues=[entry(20, kind="issue", url=f"{HUB}/example/anvil/issues/20")])
        return self.run_page("show(); await flush();\n" + body,
                             f"(path, body) => path === '/api/today/github' ? [200, {json.dumps(found)}] : ({posts})(path, body)")

    def test_a_press_shows_the_pull_requests_facts_a_new_tab_link_and_its_commands(self):
        # The stand-in has no rows to mark in place, so a redraw (the pager) shows the selection the next draw keeps.
        out = self.page(f"press({json.dumps(PR)}); R.details = ELS.details.html; page(1); R.sections = ELS['github-sections'].html;"
                        f" R.obj = C.get('gh:{PR}'); R.ids = REG.map(c => c.id);"
                        f" R.issue = C.get('gh:{HUB}/example/anvil/issues/20') || null;")
        details = out["R"]["details"]
        self.assertIn("Pull request · open", details)
        self.assertIn("<h2>Fix &lt;b&gt;it&lt;/b&gt;</h2>", details)
        for fact in ("<dt>Repo</dt><dd>example/anvil</dd>", "<dt>Number</dt><dd>#1</dd>", "<dt>Author</dt><dd>me</dd>",
                     "<dt>Branch</dt><dd>fix-anvil</dd>", '<time class="rel" data-long datetime="2026-10-18T09:00:00Z">',
                     "<dt>Waiting on</dt><dd>Review requested</dd>", '<a href="/items/42">sd:42</a>'):
            self.assertIn(fact, details)
        self.assertIn(f'<a href="{PR}" target="_blank" rel="noopener noreferrer">Open example/anvil#1 on GitHub</a>', details)
        self.assertIn('<div class="bar"></div>', details)
        self.assertIn(f'<tr data-key="{PR}" data-id="gh:{PR}" data-pr aria-selected="true">', out["R"]["sections"])
        self.assertEqual(out["R"]["obj"]["type"], "github pull request")
        self.assertEqual((out["R"]["obj"]["checkout"], out["R"]["obj"]["number"]), ("~/repos/anvil", 1))
        self.assertIsNone(out["R"]["issue"])
        self.assertEqual([i for i in out["R"]["ids"] if i.startswith("github pull request.")],
                         ["github pull request.open", "github pull request.item", "github pull request.adversarial-review",
                          "github pull request.copilot-review", "github pull request.merge",
                          "github pull request.close-original"])

    def test_adversarial_review_starts_a_change_review_of_that_pull_request_and_only_an_open_one(self):
        out = self.page(f"C.run(cmd('github pull request.adversarial-review'), C.get('gh:{PR}'));"
                        f" C.run(cmd('github pull request.adversarial-review'), C.get('gh:{HUB}/example/anvil/pull/3'));")
        self.assertEqual(out["posts"], [["/api/adversarial", {"kind": "change", "target": "~/repos/anvil", "pr": 1, "item": 42}, 64]])
        said = [t["msg"] for t in out["toasts"]]
        self.assertIn("Review started · run r1", said)
        self.assertIn("off: the pull request is merged; a review reads an open one", said)
        unregistered = self.page(f"C.run(cmd('github pull request.adversarial-review'), C.get('gh:{PR}'));",
                                 found=doc(pulls=[entry(1, checkout=None)]))
        self.assertEqual(unregistered["posts"], [])
        self.assertIn("example/anvil is not a registered repository", unregistered["toasts"][-1]["msg"])

    def test_copilot_review_asks_first_then_posts_once_and_a_settled_pull_request_is_off(self):
        out = self.page(f"C.run(cmd('github pull request.copilot-review'), C.get('gh:{PR}')); await flush();"
                        f" C.run(cmd('github pull request.copilot-review'), C.get('gh:{HUB}/example/anvil/pull/3'));",
                        posts="() => [200, { repo: 'example/anvil', number: 1 }]")
        self.assertEqual(out["confirms"], ["github pull request.copilot-review"])
        self.assertEqual(out["posts"], [["/api/today/github/copilot-review", {"repo": "example/anvil", "number": 1}, 64]])
        self.assertEqual(out["toasts"][0]["msg"], "Copilot review requested · example/anvil#1")
        self.assertEqual(out["toasts"][-1]["msg"], "off: the pull request is merged; Copilot reviews an open one")

    def test_a_refused_or_unknown_copilot_request_says_so(self):
        refused = self.page(f"C.run(cmd('github pull request.copilot-review'), C.get('gh:{PR}')); await flush();",
                            posts="() => [409, { error: 'gh exited 1: HTTP 422; Copilot was not asked' }]")
        self.assertIn("not changed: gh exited 1: HTTP 422; Copilot was not asked", refused["toasts"][-1]["msg"])
        lost = self.page(f"C.run(cmd('github pull request.copilot-review'), C.get('gh:{PR}')); await flush();",
                         posts="() => { throw new Error('Failed to fetch'); }")
        self.assertIn("no answer (Failed to fetch), so whether Copilot was asked is not known", lost["toasts"][-1]["msg"])

    # sd:5668: Merge's preview and write, as pr_merge answers them; `ASKS` records each confirm and answers `YES`.
    MERGE = ("path => path.startsWith('/api/today/github/merge/preview') ? [200, { repo: 'example/anvil', number: 1,"
             " title: 'Fix <b>it</b>', author: 'dependabot[bot]', head: '" + "b" * 40 + "', branch: 'pr/1', mode: 'copy',"
             " worktree: '/home/worktrees/anvil-pr-1', worktree_listed: false, item: null, ref: 'github:example/anvil#1',"
             " item_title: 'Merge example/anvil#1: Fix it', revision: '" + "r" * 64 + "', cli: 'git fetch && sd-ship lane enqueue' }]"
             " : path === '/api/today/github/merge' ? [200, { ok: true, head: '" + "b" * 40 + "', branch: 'pr/1', item: 77,"
             " filed: true, lane: { status: 'pending' } }] : [500, { error: 'unexpected ' + path }]")
    ASKS = ("OUT.asks = []; var YES = true; window.shell.ask = a => { OUT.asks.push({ title: a.title, body: String(a.body), ok: a.ok,"
            " keep: a.keep, cli: a.cli() }); return Promise.resolve({ yes: YES, values: {} }); };\n")

    def test_merge_asks_with_the_preview_then_posts_its_revision_once(self):
        out = self.page(self.ASKS + f"R.got = await cmd('github pull request.merge').run(C.get('gh:{PR}')); R.previews = cmd('github pull request.merge').previews;",
                        posts=self.MERGE)
        self.assertEqual([g for g in out["gets"] if "merge" in g], ["/api/today/github/merge/preview?repo=example%2Fanvil&number=1"])
        ask = out["asks"][0]
        self.assertEqual((ask["title"], ask["ok"], ask["keep"], ask["cli"]),
                         ("Merge example/anvil#1?", "Merge", "Don't merge", "git fetch && sd-ship lane enqueue"))
        for fact in ('example/anvil#1 "Fix <b>it</b>" by dependabot[bot], head bbbbbbbbbbbb.', "pr/1",
                     "/home/worktrees/anvil-pr-1", "Item: files a new task, Merge example/anvil#1: Fix it, under github:example/anvil#1.",
                     "The original stays open"):
            self.assertIn(fact, ask["body"])
        self.assertEqual([(p, b) for p, b, _ in out["posts"]],
                         [("/api/today/github/merge", {"repo": "example/anvil", "number": 1, "revision": "r" * 64})])
        self.assertEqual(out["R"]["got"]["text"], "Copied · example/anvil#1 at bbbbbbbbbbbb into pr/1 · sd:77 filed · lane pending; Queue shows it")
        self.assertTrue(out["R"]["previews"])

    def test_merge_kept_posts_nothing_and_a_settled_or_unregistered_pull_request_is_off(self):
        kept = self.page(self.ASKS + f"YES = false; R.got = await cmd('github pull request.merge').run(C.get('gh:{PR}'));"
                         f" C.run(cmd('github pull request.merge'), C.get('gh:{HUB}/example/anvil/pull/3'));", posts=self.MERGE)
        self.assertEqual(kept["posts"], [])
        self.assertEqual(kept["R"]["got"]["text"], "Merge not run · example/anvil#1")
        self.assertEqual(kept["toasts"][-1]["msg"], "off: the pull request is merged; Merge copies an open one")
        unregistered = self.page(f"C.run(cmd('github pull request.merge'), C.get('gh:{PR}'));", found=doc(pulls=[entry(1, checkout=None)]))
        self.assertEqual((unregistered["gets"][1:], unregistered["posts"]), ([], []))
        self.assertIn("example/anvil is not a registered repository, so the merge queue cannot take it", unregistered["toasts"][-1]["msg"])

    def test_a_merge_the_server_could_not_finish_says_merge_again_resumes(self):
        lost = self.MERGE.replace("path === '/api/today/github/merge' ? [200,", "path === '/api/today/github/merge' ? [502, { error: 'Merge stopped part way: stopped' }] : false ? [200,")
        out = self.page(self.ASKS + f"R.got = await cmd('github pull request.merge').run(C.get('gh:{PR}'));", posts=lost)
        self.assertEqual(out["R"]["got"]["text"],
                         "Not known how far Merge got · example/anvil#1: Merge stopped part way: stopped. Merge again resumes what was copied.")

    # sd:5669: Close original's preview and write, as pr_close answers them.
    CLOSE = ("path => path.startsWith('/api/today/github/close/preview') ? [200, { repo: 'example/anvil', number: 1,"
             " merged: 'https://github.com/example/anvil/pull/12', commit: '" + "c" * 40 + "',"
             " text: 'Thank you. This change landed through https://github.com/example/anvil/pull/12.', revision: '" + "r" * 64 + "',"
             " cli: 'gh api repos/example/anvil/pulls/1 --method PATCH -f state=closed' }]"
             " : path === '/api/today/github/close' ? [200, { closed: true, commented: true }] : [500, { error: 'unexpected ' + path }]")
    LANDED = {"item": 77, "url": f"{HUB}/example/anvil/pull/12", "commit": "c" * 40}

    def test_close_original_is_off_until_the_lane_merged_the_copy(self):
        out = self.page(f"C.run(cmd('github pull request.close-original'), C.get('gh:{PR}'));"
                        f" C.run(cmd('github pull request.close-original'), C.get('gh:{HUB}/example/anvil/pull/3'));",
                        posts=self.CLOSE)
        self.assertEqual((out["gets"][1:], out["posts"]), ([], []))
        said = [t["msg"] for t in out["toasts"]]
        self.assertIn("off: the merge queue has not merged a copy of it yet: Merge copies it, and the queue merges the copy", said)
        self.assertIn("off: the pull request is merged; nothing to close", said)

    def test_close_original_asks_with_the_exact_comment_then_posts_its_revision_once(self):
        found = doc(pulls=[entry(1, checkout="~/repos/anvil", landed=self.LANDED)])
        out = self.page(self.ASKS + f"R.got = await cmd('github pull request.close-original').run(C.get('gh:{PR}'));",
                        posts=self.CLOSE, found=found)
        self.assertEqual([g for g in out["gets"] if "close" in g], ["/api/today/github/close/preview?repo=example%2Fanvil&number=1"])
        ask = out["asks"][0]
        self.assertEqual((ask["title"], ask["ok"], ask["keep"], ask["cli"]),
                         ("Close example/anvil#1?", "Close", "Don't close", "gh api repos/example/anvil/pulls/1 --method PATCH -f state=closed"))
        self.assertEqual(ask["body"], "Posts this comment on example/anvil#1, then closes it, not merged: Thank you. This change"
                                      " landed through https://github.com/example/anvil/pull/12.")
        self.assertEqual([(p, b) for p, b, _ in out["posts"]],
                         [("/api/today/github/close", {"repo": "example/anvil", "number": 1, "revision": "r" * 64})])
        self.assertEqual(out["R"]["got"]["text"], "Closed · example/anvil#1 with a comment linking https://github.com/example/anvil/pull/12"
                                                  " · the row updates after the next GitHub sync")
        kept = self.page(self.ASKS + f"YES = false; R.got = await cmd('github pull request.close-original').run(C.get('gh:{PR}'));",
                         posts=self.CLOSE, found=found)
        self.assertEqual((kept["posts"], kept["R"]["got"]["text"]), ([], "Close original not run · example/anvil#1"))

    def test_a_close_the_server_could_not_finish_says_close_again_posts_no_second_comment(self):
        lost = self.CLOSE.replace("path === '/api/today/github/close' ? [200,", "path === '/api/today/github/close' ? [502, { error: 'Commented; whether it closed is not known' }] : false ? [200,")
        found = doc(pulls=[entry(1, checkout="~/repos/anvil", landed=self.LANDED)])
        out = self.page(self.ASKS + f"R.got = await cmd('github pull request.close-original').run(C.get('gh:{PR}'));", posts=lost, found=found)
        self.assertEqual(out["R"]["got"]["text"], "Not known how far Close original got · example/anvil#1: Commented; whether it closed is not known."
                                                  " Close original again posts no second comment.")

    def test_a_row_a_later_read_drops_is_retired_so_no_command_runs_on_it(self):
        out = self.run_page("show(); await flush(); R.before = C.get('gh:" + PR + "').type;"
                            " ANSWER = (path, body) => [200, " + json.dumps(doc()) + "];"
                            " window.githubPulls.again(); await flush(); R.after = C.get('gh:" + PR + "');",
                            f"(path, body) => [200, {json.dumps(doc(pulls=[entry(1)]))}]")
        self.assertEqual(out["R"]["before"], "github pull request")
        self.assertEqual(out["R"]["after"]["type"], "not listed")


if __name__ == "__main__":
    unittest.main()
