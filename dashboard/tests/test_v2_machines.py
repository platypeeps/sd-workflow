"""The built-in Machines plugin (sd:16361): the page's own addresses, and what the core keeps and draws while it is off.

The page's documents and scripts are `test_v2_health`'s and `test_v2_management`'s; each link other pages draw to it is
tested with that page's script.
"""

from __future__ import annotations

import re
from unittest import mock

from sd_dashboard import health_screen, v2
from sd_dashboard.v2 import plugins
from support import built_ins_off, with_built_ins  # type: ignore[import-not-found]
from test_v2_shell_shared import TheRail  # type: ignore[import-not-found]
from test_workflow_actions import BrowserSession  # type: ignore[import-not-found]


class TheSwitch(BrowserSession):
    """Machines on, then off as Settings turns it off: from the next start its addresses and its entry are gone."""

    def setUp(self):
        super().setUp()
        with_built_ins(self)

    def off(self):
        built_ins_off()
        plugins.install()

    def get(self, path):
        return self.request(path, headers={"Cookie": self.cookie})[0]

    def test_off_each_address_the_page_declares_answers_404(self):
        [page] = [page for page in v2.registry.PAGES if page.section == "Machines"]
        served, writes = [*page.routes], list[str]()
        for api in page.api:
            (served if api.read else writes).append(api.path or api.example)
        self.assertTrue(all(path.startswith(("/machines", "/api/machines")) for path in served + writes), served + writes)

        def answers():
            return [self.get(path) for path in served], [self.post(path, {"unknown": 1})[0] for path in writes]

        with mock.patch("sd_dashboard.reports_screen.collect", return_value={"sections": []}), \
                mock.patch.object(health_screen, "document", return_value={}):
            self.assertEqual(answers(), ([200] * len(served), [400] * len(writes)))
            self.off()
            self.assertEqual(answers(), ([404] * len(served), [404] * len(writes)))

    def test_the_older_addresses_answer_404(self):
        """Design of sd:15816: an address moves to its plugin's prefix, and the old one is gone with no redirect."""
        for path in ("/api/health", "/api/health/toolbox", "/api/health/machine", "/api/health/status"):
            with self.subTest(path=path):
                self.assertEqual(self.get(path), 404)
        for path in ("/api/claude-sessions/end", "/api/satellites/refresh", "/api/shared-upload/regenerate"):
            with self.subTest(path=path):
                self.assertEqual(self.post(path, {})[0], 404)

    def test_off_the_reads_jobs_and_the_github_plugin_draw_still_answer(self):
        """Jobs' Schedules and the GitHub plugin's Repos and Checkouts read these, so they are the core's."""
        self.off()
        for path in ("/api/health/summary", "/api/health/jobs", "/api/health/checkouts", "/api/management"):
            with self.subTest(path=path):
                self.assertEqual(self.get(path), 200)
        for path in ("/api/health/cleanup", "/api/repos/land", "/api/repos/standard"):
            with self.subTest(path=path):
                self.assertEqual(self.post(path, {})[0], 400)

    def test_off_the_rail_draws_no_machines_entry(self):
        def rail():
            _, nav = TheRail().rail(before=self.request("/ui/sections.js")[2])
            return re.findall(r'<a href="([^"]*)" data-section="(Machines)"', nav)

        self.assertEqual(rail(), [("/machines", "Machines")])
        self.off()
        self.assertEqual(rail(), [])
