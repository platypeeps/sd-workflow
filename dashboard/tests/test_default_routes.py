"""The new design is the default (sd:2163).

What this slice promises: `/` and `/today` serve the new Today; every rail
section opens its page, from one map (`v2.SECTIONS`) that the shell reads as
`/ui/sections.js`; and every old address, `/v2/` ones included, is a 404 with
no redirect (sd:11307). Which sections are ported is the page registry's
(sd:2418); `test_v2_registry` holds those.
"""

from __future__ import annotations

import http.client
import json
import re
import tempfile
from pathlib import Path
from unittest.mock import patch

from sd_dashboard import server, v2
from sd_db import services, upsert_repo, writes
from support import page_files  # type: ignore[import-not-found]
from test_now_screen import JobsBackend, fleet_document, repo
from test_v2_registry import rail_map  # type: ignore[import-not-found]
from test_workflow_actions import BrowserSession

V2 = Path(v2.__file__).resolve().parent

#: Addresses sd:11307 removed: each answers 404 with no Location. The last row is sd:15772's: Intake is Skills now, and
#: the GitHub and Contributions pages left the core for a plugin; the operator ruled that an old address gets no redirect.
RETIRED = ("/operations", "/operations?area=ports", "/queue", "/queue?show=all", "/backlog", "/backlog?repo=x",
           "/v2/today", "/v2/static/shell.js", "/review", "/review?batch=1", "/classic/contributions", "/protection",
           "/intake", "/intake?view=skills", "/contributions", "/contributions?repo=x", "/github", "/github?view=settled")


def ports_fixture():
    return {"services": [], "listeners": {}, "complete": True}


class TheDefault(BrowserSession):
    fleet_backend = staticmethod(lambda area: fleet_document(area, repos=[repo("pushy", ahead=1)]))

    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.backend = JobsBackend(root.name, jobs=[("nightly-sync", "failed", 7, None)])
        # No collector child runs in a test: the resources area reads a fixture.
        patcher = patch("sd_dashboard.reports_screen.collect", lambda area: {"sections": [], "rows": []})
        patcher.start()
        self.addCleanup(patcher.stop)
        super().setUp()
        self.listening.RequestHandlerClass.ports_backend = staticmethod(ports_fixture)
        empty = Path(root.name) / "launchd"
        empty.mkdir()
        # No service is installed, so no page makes a launchctl call.
        self.listening.RequestHandlerClass.services_backend = services.ServiceBackend(
            user_agents=empty, system_daemons=empty, runner=lambda argv: self.fail(f"launchctl {argv}"))

    def raw(self, path, method="GET", headers=None):
        """One request, redirects not followed."""
        host, port = self.listening.server_address[:2]
        connection = http.client.HTTPConnection(host, port, timeout=10)
        try:
            connection.request(method, path, headers=headers or {})
            answer = connection.getresponse()
            return answer.status, answer.headers, answer.read().decode("utf-8", "replace")
        finally:
            connection.close()

    def test_root_and_today_serve_the_new_today_under_the_shared_policy(self):
        for path in ("/", "/today"):
            status, headers, body = self.raw(path)
            self.assertEqual(status, 200, path)
            self.assertIn("<title>Today · system</title>", body, path)
            self.assertEqual(headers["Content-Security-Policy"], server.CSP, path)
            self.assertIn("sd_session=", headers["Set-Cookie"], path)
            self.assertNotRegex(body, r"""(?:src|href)="/v2/""", path)

    def test_a_v2_path_is_a_404_and_never_a_redirect(self):
        for path in ("/v2/today", "/v2/static/shell.js", "/v2/", "/v2/nowhere", "/v2//example.test/x", "/v2/static//example.test/x.js",
                     "/v2/static/nowhere.js", "/v2/static/../__init__.py", "/v2/static/%2e%2e/__init__.py",
                     "/v2/static/", "/v2/today.html", "/ui/nowhere.js", "/ui/../__init__.py", "/ui/"):
            status, headers, _ = self.raw(path)
            self.assertEqual(status, 404, path)
            self.assertNotIn("Location", headers, path)
            self.assertEqual(headers["Content-Security-Policy"], server.CSP, path)

    def test_no_page_or_script_names_a_retired_address_or_the_vault_copy(self):
        """sd:11236, sd:11255: what the page tells the operator to open still exists."""
        for file in [*page_files("html"), *page_files("js")]:
            self.assertFalse("/classic/contributions" in file.read_text(encoding="utf-8"), file.name)
        self.assertFalse("Obsidian" in next(page for page in page_files("html") if page.name == "briefs.html").read_text(encoding="utf-8"), "briefs.html")

    def test_every_retired_route_is_a_404_and_never_a_redirect(self):
        # sd:11307: a clean break; no old address redirects or draws a page.
        for path in RETIRED:
            status, headers, _ = self.raw(path)
            self.assertEqual(status, 404, path)
            self.assertNotIn("Location", headers, path)

    def test_a_brief_link_opens_its_items_page(self):
        # sd:11229 replaced the sd:11307 ruling: a brief opens on its formatted item page, /items/<n>, as every item
        # does, so no script links the old /item/<n> page; the brief links keep their own names.
        for script in page_files("js"):
            self.assertEqual(script.read_text(encoding="utf-8").count("/item/"), 0, script.name)
        shell = (V2 / "static" / "shell.js").read_text(encoding="utf-8")
        self.assertIn("const briefHref = itemHref;", shell)
        for name, needle in (("brief-details.js", "run: o => shell.openBrief(o.item)"),
                             ("commands.js", 'href="${S.briefHref(r.brief_item)}">brief sd:')):
            self.assertIn(needle, (V2 / "static" / name).read_text(encoding="utf-8"), name)
        for script in page_files("js"):
            text = script.read_text(encoding="utf-8").replace("const briefHref = itemHref;", "")
            self.assertIsNone(re.search(r"itemHref\([^)]*brief|openItem\([^)]*\).*brief|brief[^\n]*itemHref", text),
                              script.name)

    def test_every_rail_target_answers(self):
        for name, href in v2.SECTIONS.items():
            status, _, _ = self.raw(href)
            self.assertEqual(status, 200, (name, href))

    def test_the_rail_map_is_served_once(self):
        status, headers, body = self.raw("/ui/sections.js")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "text/javascript; charset=utf-8")
        declared = dict(re.findall(r"^window\.(SHELL_\w+) = (.*);$", body, re.M))
        # No session: the map alone, with no feedback address (sd:15865).
        self.assertEqual({key: json.loads(value) for key, value in declared.items()}, dict(rail_map(), SHELL_FEEDBACK={}))
        for script in page_files("js"):
            self.assertNotIn("SHELL_PAGES =", script.read_text(encoding="utf-8"), script.name)

    def test_a_session_gets_the_operators_rail_order_and_the_first_run_and_no_other_request_does(self):
        """sd:15772: the order is the operator's own row (dashboard.rail_order) and the first run says the store holds no
        repository, so both go only to a request with a session, as the realms do."""
        def served(headers=None):
            _, _, body = self.raw("/ui/sections.js", headers=headers)
            declared = dict(re.findall(r"^window\.(SHELL_\w+) = (.*);$", body, re.M))
            return json.loads(declared["SHELL_ORDER"]), json.loads(declared["SHELL_FIRST_RUN"])

        writes.set_setting(self.connection, "dashboard.rail_order", "order|Work|Tickets, Tasks\n")
        self.connection.commit()
        session = {"Cookie": self.cookie}
        self.assertEqual(served(session), ({"Work": ["Tickets", "Tasks"]}, True))
        self.assertEqual(served(), ({}, False))
        upsert_repo(self.connection, "/repos/example", remote="git@example.invalid:example.git")
        self.connection.commit()
        self.assertEqual(served(session), ({"Work": ["Tickets", "Tasks"]}, False), "a machine with a repository is past its first run")

    def test_a_session_gets_the_feedback_addresses_and_no_other_request_does(self):
        """sd:15865: SHELL_FEEDBACK is the new-issue address of the repository the core's code, and each plugin page's,
        comes from, its owner and name included. A page on another site can load this script and read the value, so a
        request without a session gets none; the shell then draws no Feedback link."""
        from sd_dashboard import forge

        def served(headers=None):
            _, _, body = self.raw("/ui/sections.js", headers=headers)
            return json.loads(dict(re.findall(r"^window\.(SHELL_\w+) = (.*);$", body, re.M))["SHELL_FEEDBACK"])

        address = "https://github.com/example/widgets/issues/new?body=__PAGE__"
        with patch.object(forge, "feedback_url", return_value=address):
            self.assertEqual(served({"Cookie": self.cookie}), {"core": address, "pages": {}})
            self.assertEqual(served(), {})

    def test_the_session_guard_holds_at_the_new_address(self):
        status, _, _ = self.raw("/api/now")
        self.assertEqual(status, 403)
        _, headers, _ = self.raw("/today")
        cookie = headers["Set-Cookie"].split(";", 1)[0]
        status, _, _ = self.raw("/api/now", headers={"Cookie": cookie})
        self.assertEqual(status, 200)
