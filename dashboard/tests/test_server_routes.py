"""The server's route tables (sd:13600): every address the server dispatches itself sits in one screen's table.

A page's own reads and writes are the page registry's (`v2.pages`, `test_v2_registry`); these are the rest, which
several pages share or which need the server's own state. The list below is the map: a route added, moved or renamed
changes it, so the test names the table each one went to.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

from sd_dashboard import routes, server

#: (method, pattern, table) for every route in `routes.ROUTES`.
LISTED = {
    ("GET", r"/api/adversarial/([^/]+)", "shell"),
    ("GET", "/api/usage", "shell"),
    ("GET", "/api/usage/strip", "shell"),
    ("GET", "/api/capture-repos", "shell"),
    ("GET", r"/api/items/([1-9][0-9]{0,18})/capture-context", "shell"),
    ("GET", r"/api/feedback/([1-9][0-9]{0,18})", "shell"),
    ("POST", "/api/feedback", "shell"),
    ("POST", "/api/adversarial", "shell"),
    ("POST", "/api/chat", "shell"),
    ("POST", "/api/actions/run", "shell"),
    ("POST", "/api/snooze", "shell"),
    ("GET", "/api/now", "today"),
    ("POST", "/api/now/fix", "today"),
    ("GET", r"/api/issue-runs/([^/]+)", "tasks"),
    ("GET", "/api/palette", "tasks"),
    ("POST", r"/api/issue-runs/([A-Za-z0-9-]{1,80})/(confirm|check|discard)", "tasks"),
    ("POST", "/api/palette/prepare", "tasks"),
    ("POST", r"/api/palette/([1-9][0-9]{0,18})/(execute|reconcile)", "tasks"),
    ("POST", r"/api/skill-reviews/([1-9][0-9]*)/apply", "tasks"),
    ("GET", r"/api/executions/([1-9][0-9]{0,18})", "activity"),
    ("POST", r"/api/(jobs|builds)/([a-z0-9][a-z0-9_-]{0,99})/(retry|cancel)", "activity"),
    ("GET", "/api/contributions", "contributions"),
    ("POST", "/api/contributions/acknowledge", "contributions"),
    ("POST", "/api/research/intake", "research"),
    ("POST", "/api/providers/configure", "metrics"),
    ("POST", r"/api/bills/([^/]+)/cap", "metrics"),
    ("POST", r"/api/skills/(sd-[a-z0-9-]+)/(review|promote|demote)", "intake"),
    ("POST", r"/api/reports/([1-9][0-9]*)/(acknowledge|reopen)", "reports"),
    ("POST", r"/api/services/([A-Za-z0-9][A-Za-z0-9._-]{0,199})/(start|stop|restart)", "health"),
    ("POST", "/api/repos/refresh", "management"),
    ("POST", "/api/satellites/refresh", "management"),
    ("POST", "/api/shared-upload/regenerate", "management"),
    ("POST", r"/api/repos/(runner-merge|managed|lane-host|channels|dependabot|github-issues|issues-scope|jira-project)",
     "management"),
    ("POST", "/api/items", "items"),
    ("POST", r"/api/(items|notes)/([1-9][0-9]{0,18})(/status|/notes|/resolve|/answer|/cancel|/cancel-task|/stage|/park"
             r"|/revive|/fix|/draft-email|/file-issue|/experiment)?", "items"),
}


class TheRouteTables(unittest.TestCase):
    def test_each_route_is_listed_with_its_table(self):
        found = [(route.method, route.pattern, table) for table, held in routes.ROUTES.items() for route in held]
        self.assertEqual(len(found), len(set(found)), "a route is in two tables")
        self.assertEqual(set(found), LISTED)

    def test_each_example_reaches_its_own_route_and_no_other(self):
        for table, held in routes.ROUTES.items():
            for route in held:
                with self.subTest(table=table, route=route.pattern):
                    self.assertTrue(re.fullmatch(route.pattern, route.example), route.example)
                    found, _ = routes.route_for(route.method, route.example)
                    self.assertIs(found, route)

    def test_an_address_no_table_names_is_none(self):
        for method, path in (("GET", "/api/nowhere"), ("POST", "/api/now/fixed"), ("GET", "/api/now/fix"),
                             ("POST", "/api/items/0/status"), ("PUT", "/api/now")):
            with self.subTest(method=method, path=path):
                self.assertEqual(routes.route_for(method, path), (None, None))

    def test_the_server_dispatches_no_api_address_outside_the_tables(self):
        # A dispatch tests the request's path; the POST answer's 201 for `/api/items` reads the parsed URL's.
        source = "".join(Path(module.__file__).read_text(encoding="utf-8") for module in (server, routes))
        self.assertEqual(re.findall(r"""(?:(?<![.\w])path ==|path\.startswith\(|re\.fullmatch\(r?f?)\s*["']/api/[^"']+""",
                                    source), [])


if __name__ == "__main__":
    unittest.main()
