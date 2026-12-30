"""The rail split by job (sd:5781).

What this slice promises: the rail's Now group is Today, Decide and Briefs (Queue left it in pack sd:7234), and its
Work group holds Tasks and Tickets. Today has no tabs since sd:5921. Decide holds Decisions and Scoring, the Review page renamed; its
rail badge counts both. sd:15772: GitHub is a plugin's page, so the pack registers none and its rail lists none; Issues is
Tickets, which holds Your tickets and Ticket Intake and hosts the GitHub reads. Today's `#view=decisions`, `#view=github`
and `#view=issues` open the view on its new page. The `moved:start` blocks run under JavaScriptCore (osascript) with a
stand-in location and history.
"""

from __future__ import annotations

import json
import re
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from sd_dashboard import issues, now_screen, review_screen, v2
from sd_dashboard.v2.pages import Read
from sd_db import repos
from support import NOW, ScreenCase, page_files, with_built_ins
from test_now_screen import JobsBackend, fleet_document
from test_v2_registry import GROUP_BLOCK, Registers, registry
from test_v2_review import seed
from test_v2_today import OSASCRIPT
from test_workflow_actions import BrowserSession

V2 = Path(v2.__file__).resolve().parent


def js(name):
    """A served script by name, a built-in plugin's among them."""
    return "".join(path.read_text(encoding="utf-8") for path in page_files("js") if path.name == name)


def views(script):
    """The ids and labels of a page script's window.PAGE_VIEWS."""
    found = re.search(r"window\.PAGE_VIEWS = (\[.*?\]);", script, re.S)
    return re.findall(r"id: '([a-z-]+)', label: '([^']+)'", found.group(1)) if found else []


def panels(page):
    return [view for path in page_files("html") if path.name == page
            for view in re.findall(r'<div id="view-([a-z-]+)"', path.read_text(encoding="utf-8"))]


def entries(name):
    """Each entry the rail's group `name` is written with: (name, icon, g key, the entry it sits under or '')."""
    found = re.search(rf"\['{name}',\s*\[(.*?)\]\],", GROUP_BLOCK, re.S)
    return re.findall(r"\['([A-Za-z ]+)', '([a-z0-9-]+)', '([a-z]?)'(?:, '([A-Za-z ]+)')?\]", found.group(1))


def group(name):
    """The group's entries, sub-entries too, as (name, icon, g key)."""
    return [entry[:3] for entry in entries(name)]


def under(name, parent=""):
    """The names of the group's entries that sit under `parent`: with none, its top entries."""
    return [entry[0] for entry in entries(name) if entry[3] == parent]


def moved(script, *, path="/today", search="", hash="", pages=None):
    """What a page script's moved:start block asks of the address: each replace or replaceState it makes. `pages` is
    the registry's pages by name (SHELL_PAGES), a plugin's among them."""
    block = re.search(r"^// moved:start\n(.*?)^// moved:end$", script, re.S | re.M)
    if block is None:
        return None
    stand_in = (f"var window = globalThis; window.SHELL_PAGES = {json.dumps(pages or {})};\n"
                f"var calls = [], location = {{ pathname: {json.dumps(path)}, search: {json.dumps(search)}, hash: {json.dumps(hash)},"
                " replace: u => calls.push(['replace', u]) };\n"
                "var history = { state: null, replaceState: (a, b, u) => calls.push(['replaceState', u]) };\n")
    result = subprocess.run([OSASCRIPT, "-l", "JavaScript", "-e", stand_in + block.group(1) + "\nJSON.stringify(calls)"],
                            capture_output=True, text=True, timeout=60, check=False)
    if result.returncode:
        raise AssertionError(result.stderr)
    return json.loads(result.stdout)


class TheRail(unittest.TestCase):
    def test_now_is_today_decide_and_messages_with_briefs_under_today(self):
        # pack sd:7234: Queue left the rail; Today's Queue view holds it. sd:11382: Messages follows Briefs, g j.
        # sd:15977 (operator 2026-12-26): Briefs is Today's sub-entry; it keeps g i.
        self.assertEqual((under("Now"), under("Now", "Today")), (["Today", "Decide", "Messages"], ["Briefs"]))
        self.assertIn(("Briefs", "inbox", "i"), group("Now"))
        self.assertIn(("Messages", "message-square", "j"), group("Now"))
        # Decide keeps Review's chord and icon: g l still opens the queue's page.
        self.assertIn(("Decide", "list-checks", "l"), group("Now"))

    def test_designs_sits_under_files_in_knowledge_and_left_fleet(self):
        # sd:11203: Designs moved from Fleet to Knowledge, with its icon and key. sd:15772 (operator 2026-12-24): Files is
        # an entry of Knowledge, and Designs, Documents, Learning and Studio are its sub-entries; Intake is Skills, there too.
        self.assertEqual(sorted(under("Knowledge")), ["Files", "Notes", "Skills", "Watches"])
        self.assertEqual(under("Knowledge", "Files"), ["Designs", "Documents", "Learning", "Studio"])
        self.assertEqual(len(group("Knowledge")), 8, "an entry of Knowledge sits under something other than Files")
        self.assertIn(("Designs", "palette", "x"), group("Knowledge"))
        self.assertIn(("Skills", "sparkles", "s"), group("Knowledge"))
        self.assertNotIn("Designs", [name for name, _, _ in group("Fleet")])
        self.assertNotIn("Intake", [name for name, _, _ in group("Fleet")])

    def test_fleet_holds_activity_jobs_machines_and_metrics(self):
        # sd:15772 (operator 2026-12-24): Settings and Help left Fleet for the group with no name, in that order.
        # sd:15977 (operator 2026-12-26): Reports and Brief Cadence are views of Jobs, and nothing sits under Activity.
        # Health and Management are views of Machines, and Operations is gone.
        self.assertEqual(sorted(under("Fleet")), ["Activity", "Jobs", "Machines", "Metrics"])
        self.assertEqual(under("Fleet", "Activity"), [])
        self.assertIn(("Jobs", "clipboard-list", "p"), group("Fleet"))
        self.assertIn(("Machines", "hard-drive", "g"), group("Fleet"))
        self.assertEqual(under(""), ["Settings", "Help"])

    def test_work_is_tasks_tickets_writing_and_research(self):
        # sd:15772: GitHub is a plugin, so its page and Contributions, a view of it now, left the core's rail: the plugin's
        # `area` puts its entry back (shell.js places block). The icon stays for it.
        self.assertEqual([name for name, _, _ in group("Work")], ["Tasks", "Tickets", "Writing", "Research"])
        self.assertEqual(under("Work"), ["Tasks", "Tickets", "Writing", "Research"])
        for gone in ("GitHub", "Contributions", "Issues"):
            self.assertNotIn(f"['{gone}',", GROUP_BLOCK)
        self.assertIn('<symbol id="i-git-branch"', js("icons.js"))

    def test_tickets_is_its_own_rail_entry_with_issues_key_and_icon(self):
        # pack sd:7682 (operator 2026-11-05): Your issues and Issue Intake left GitHub for a rail entry of their own.
        # sd:15772: the entry is Tickets (operator ruling: Issues is Tickets); g u and the icon stay.
        self.assertIn(("Tickets", "circle-dot", "u"), group("Work"))
        self.assertIn('<symbol id="i-circle-dot"', js("icons.js"))
        self.assertIn("Tickets: 'Jira tickets and GitHub issues assigned to you, filed by you or watched'", js("shell.js"))

    def test_no_page_is_named_review_issues_or_github_any_more(self):
        with_built_ins(self)
        sections = {page.section for page in registry().PAGES}
        self.assertLessEqual({"Decide", "Tickets"}, sections)
        for gone in ("Review", "Issues", "GitHub", "Contributions"):
            self.assertNotIn(gone, sections)
            self.assertNotIn(f"['{gone}',", GROUP_BLOCK)


class TheIssuesRegistration(Registers, unittest.TestCase):
    """sd:15772: the page is Tickets, at its old address; sd:16363: a built-in plugin, with its own read and writes alone.
    Settings hosts the GitHub reads and writes."""

    page, section, route = "issues", "Tickets", "/issues"
    api = ("/api/issues", "/api/issues/view", "/api/issues/categories")

    def setUp(self):
        with_built_ins(self)

    def test_no_module_of_the_pack_registers_a_github_or_contributions_page(self):
        names = {page.name for page in registry().PAGES}
        self.assertFalse({"github", "contributions"} & names)
        for gone in ("github.html", "contributions.html"):
            self.assertFalse((V2 / gone).exists(), gone)


class TheTabs(unittest.TestCase):
    def test_today_is_one_page_whose_sections_are_rail_views(self):
        # sd:5921 folded Now, Inbox, Status and Work into one page; pack sd:7090 made its sections the rail's views, each
        # a <section id="view-<id>"> panel, so the page still draws no tab row of its own. Pack sd:7218: what runs now
        # second; pack sd:7234: Queue holds it, with Queues and In motion folded in.
        self.assertEqual(views(js("today.js")), [("needs", "Needs you"), ("queue", "Queue"), ("digest", "Since yesterday"),
                                                 ("timeline", "Timeline")])
        self.assertEqual(panels("today.html"), [])
        page = (V2 / "today.html").read_text(encoding="utf-8")
        for id_ in ("needs", "queue", "digest", "timeline"):
            with self.subTest(view=id_):
                self.assertRegex(page, rf'<section [^>]*id="view-{id_}"')
        page = (V2 / "today.html").read_text(encoding="utf-8")
        for gone in ("/ui/decide/decisions.js", "/ui/today-github.js", "/ui/issues/issues.js", "/ui/decide/decisions.css"):
            with self.subTest(gone=gone):
                self.assertNotIn(gone, page)

    def test_decide_has_decisions_and_scoring(self):
        # sd:11216 added Ideas and Followups beside Scoring.
        with_built_ins(self)
        self.assertEqual(views(js("decide.js")), [("decisions", "Decisions"), ("scoring", "Scoring"), ("ideas", "Ideas"),
                                                  ("followups", "Followups")])
        self.assertEqual(panels("decide.html"), ["decisions", "scoring", "ideas", "followups"])
        [page] = [path.read_text(encoding="utf-8") for path in page_files("html") if path.name == "decide.html"]
        self.assertIn("<title>Decide · system</title>", page)
        self.assertIn('data-page="Decide"', page)
        scripts = re.findall(r'<script src="/ui/(?:decide/)?([\w-]+\.js)"></script>', page)
        self.assertLess(scripts.index("decide.js"), scripts.index("review.js"))
        self.assertLess(scripts.index("decisions.js"), scripts.index("shell.js"))
        found = {page.name: page for page in registry().PAGES}["decide"]
        self.assertEqual((found.section, found.routes, Path(found.html).name), ("Decide", ("/decide",), "decide.html"))

    def test_github_js_declares_the_github_pages_views_by_name_and_pull_requests_opens_first(self):
        # pack sd:7515 added Dependabot, pack sd:7525 Tracked (Operations > Trackers until then); pack sd:7682 moved
        # Your issues and Intake to the Issues page; sd:11202 moved Health > GitHub here as Protection.
        # sd:15772: the page (github.html) is the github plugin's; the script stays the pack's, since Tickets loads it.
        # Contributions is a view of it, the views read by name, and Pull requests is marked to open first.
        self.assertEqual(views(js("github.js")), [("open", "Contributions"), ("dependabot", "Dependabot"), ("protection", "Protection"),
                                                  ("pulls", "Pull requests"), ("tracked", "Tracked")])
        self.assertEqual(re.findall(r"\{ id: '([a-z]+)', label: '[^']+', first: true \}", js("github.js")), ["pulls"])
        # The Area pick narrows each list of both pages that load the script; Protection and Contributions carry no area.
        self.assertIn("window.PAGE_AREAS = ['pulls', 'dependabot', 'tracked', 'issues', 'intake'];", js("github.js"))

    def test_tickets_has_your_tickets_and_ticket_intake(self):
        # pack sd:7682: GitHub > Intake is Issue Intake, on the Issues page with Your issues; github.js reads
        # /api/issues and draws Sync from GitHub on both pages, and issues.js declares the views after it.
        # sd:15772 (operator ruling): Issues is Tickets, and its views Your tickets and Ticket Intake; the ids stay.
        self.assertEqual(views(js("issues.js")), [("issues", "Your tickets"), ("intake", "Ticket Intake")])
        self.assertEqual(panels("issues.html"), ["issues", "intake"])
        [page] = [path.read_text(encoding="utf-8") for path in page_files("html") if path.name == "issues.html"]
        self.assertIn("<title>Tickets · system</title>", page)
        self.assertIn('data-page="Tickets"', page)
        self.assertIn("<h1>Tickets</h1>", page)
        self.assertIn('<div id="view-issues" aria-label="Your tickets">', page)
        self.assertIn('<div id="view-intake" aria-label="Ticket Intake"', page)
        for old in ("<title>Issues", 'data-page="Issues"', "<h1>Issues</h1>", 'aria-label="Your issues"', 'aria-label="Issue Intake"'):
            with self.subTest(old=old):
                self.assertNotIn(old, page)
        for there in ('<tbody id="issues">', '<tbody id="intake">', 'id="issues-sync"', 'id="intake-sync"', 'id="details"'):
            with self.subTest(there=there):
                self.assertIn(there, page)
        scripts = re.findall(r'<script src="/ui/(?:issues/)?([\w-]+\.js)"></script>', page)
        self.assertLess(scripts.index("github.js"), scripts.index("issues.js"))
        self.assertLess(scripts.index("issues.js"), scripts.index("shell.js"))
        # The view keys stay: Your tickets takes y, so i is Ticket Intake's.
        self.assertIn("{ id: 'issues', label: 'Your tickets', key: 'y' }", js("issues.js"))

    def test_the_moved_scripts_name_no_today_hook(self):
        # todayPick and todayCount were today.js's; the moved views now count and select on their own page.
        for name in ("today-github.js", "issues.js", "decisions.js", "review.js"):
            with self.subTest(name=name):
                self.assertNotRegex(js(name), r"todayPick|todayCount|today:decisions")


class TheOldAddresses(unittest.TestCase):
    def test_todays_moved_views_open_their_new_page_with_the_query(self):
        today = js("today.js")
        # sd:16357: Decide is a plugin's page too, so without it the hash stays.
        self.assertEqual(moved(today, search="?row=7", hash="#view=decisions", pages={"Decide": "/decide"}),
                         [["replace", "/decide?row=7#view=decisions"]])
        self.assertEqual(moved(today, search="?row=7", hash="#view=decisions"), [])
        # sd:15785: the GitHub page is its plugin's; without the plugin nothing serves /github, so the hash stays here.
        self.assertEqual(moved(today, search="?row=gh%3Aexample%2Frepo%2312&gh=all", hash="#view=github", pages={"GitHub": "/github"}),
                         [["replace", "/github?row=gh%3Aexample%2Frepo%2312&gh=all#view=pulls"]])
        self.assertEqual(moved(today, search="?row=gh%3Aexample%2Frepo%2312&gh=all", hash="#view=github"), [])
        # sd:16363: Tickets is a plugin's page too.
        self.assertEqual(moved(today, hash="#view=issues", pages={"Tickets": "/issues"}), [["replace", "/issues#view=issues"]])
        self.assertEqual(moved(today, hash="#view=issues"), [])
        for old in ("now", "inbox", "status", "work"):
            with self.subTest(view=old):
                self.assertEqual(moved(today, search="?row=item%3A7", hash=f"#view={old}"),
                                 [["replaceState", "/today?row=item%3A7"]])
        for stays in ("#main", ""):
            with self.subTest(hash=stays):
                self.assertEqual(moved(today, hash=stays), [])


    def test_githubs_old_issue_views_open_the_issues_page_with_the_query(self):
        # pack sd:7682: a bookmark of /github#view=issues or #view=intake lands on the Issues page.
        github = js("github.js")
        on = {"Tickets": "/issues"}
        self.assertEqual(moved(github, path="/github", search="?row=iss%3Aexample&hidden=1", hash="#view=issues", pages=on),
                         [["replace", "/issues?row=iss%3Aexample&hidden=1#view=issues"]])
        self.assertEqual(moved(github, path="/github", hash="#view=intake", pages=on), [["replace", "/issues#view=intake"]])
        self.assertEqual(moved(github, path="/github", hash="#view=intake"), [], "sd:16363: with Tickets off nothing serves it")
        for stays in ("#view=pulls", "#view=tracked", ""):
            with self.subTest(hash=stays):
                self.assertEqual(moved(github, path="/github", hash=stays, pages=on), [])
        # The Issues page loads the same script: its own views stay where they are.
        self.assertEqual(moved(github, path="/issues", hash="#view=intake", pages=on), [])


class TheBadges(ScreenCase):
    def test_decides_badge_counts_the_decisions_and_the_questions_to_score(self):
        seed(self)
        scoring = review_screen.document(self.connection)["attention"]["n"]
        self.assertGreater(scoring, 0)
        asked = self.item("Plain work")
        self.note(asked, "Which?\nOption: A\nOption: B", kind="question")
        with_built_ins(self)
        found = {page.name: page for page in registry().PAGES}["decide"]
        self.assertEqual((found.count, found.live), ("/api/decide/decisions", True))
        _, route = v2.api(found.count)
        doc = route.read(Read(connection=self.connection, now=NOW, path=found.count))
        self.assertEqual(doc["attention"], {"state": "caution", "n": 1 + scoring, "what": "decisions waiting and questions open"})

    def test_todays_badge_no_longer_counts_decisions(self):
        asked = self.item("Plain work")
        self.note(asked, "Which?\nOption: A\nOption: B", kind="question")
        import tempfile

        with tempfile.TemporaryDirectory() as root:
            doc = now_screen.document(self.connection, now=NOW, jobs=JobsBackend(root), fleet=lambda area: fleet_document(area))
        self.assertEqual(doc["attention"], {"state": "ok", "n": 0, "what": "rows"})
        for gone in ("waiting", "issues", "intake"):
            with self.subTest(gone=gone):
                self.assertNotIn(gone, doc)


class TheRoutes(BrowserSession):
    def setUp(self):
        super().setUp()
        with_built_ins(self)

    def test_tickets_serves_its_page_and_the_issue_read_and_the_pack_serves_no_github_page(self):
        status, _, body = self.request("/issues")
        self.assertEqual(status, 200)
        self.assertIn("<title>Tickets · system</title>", body)
        # sd:15772: /github is the github plugin's page. The pack alone serves none, and an old address gets no
        # redirect (operator ruling), /contributions neither.
        for gone in ("/github", "/contributions"):
            self.assertEqual(self.request(gone)[0], 404, gone)
        # Sync from GitHub's job (sd:6175) is read from launchd; a fixture reads none.
        job = {"name": "shadow-sync-nightly", "error": "not installed here"}
        with mock.patch.object(repos, "mine_issues", create=True, return_value={}), \
                mock.patch.object(repos, "intake_issues", create=True, return_value={}), \
                mock.patch.object(issues, "sync_job", return_value=job):
            status, _, out = self.request("/api/issues", headers={"Cookie": self.cookie})
        self.assertEqual(status, 200)
        found = json.loads(out)
        # pack sd:6702: when GitHub was last read, the Pull requests read's collector; a fixture never synced.
        self.assertEqual(found.pop("synced")["state"], "never")
        self.assertEqual(found, {"issues": [], "issues_error": "", "github_error": "", "filed_error": "", "intake": [], "intake_error": "",
                                 "categories": [], "store": {"available": True, "reason": ""}, "sync": job})


if __name__ == "__main__":
    unittest.main()
