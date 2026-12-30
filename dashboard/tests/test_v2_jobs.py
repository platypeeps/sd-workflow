"""Jobs as a built-in plugin (sd:16360): what stays, and what goes, with it off.

What the page shows with it on is `test_v2_reports`, `test_v2_health`, `test_v2_job_facets` and `test_v2_briefs` (Cadence).
"""

from __future__ import annotations

import json
import re
import tempfile
from unittest import mock

from sd_dashboard import pack_module, reports_screen, v2
from sd_dashboard.v2 import plugins
from sd_db import credentials, reporting, workflow
from sd_db.writes import record_state
from support import with_built_ins  # type: ignore[import-not-found]
from test_now_screen import JobsBackend  # type: ignore[import-not-found]
from test_v2_health import Collectors  # type: ignore[import-not-found]
from test_v2_shell_shared import TheRail  # type: ignore[import-not-found]
from test_workflow_actions import BrowserSession  # type: ignore[import-not-found]


class Off(Collectors, BrowserSession):
    """Off, the page's addresses are gone, and the reports and jobs other pages show keep their commands."""

    def setUp(self):
        self.backend = JobsBackend(self.enterContext(tempfile.TemporaryDirectory()), jobs=[("nightly-sync", "failed", 7, None)])
        super().setUp()
        with_built_ins(self)
        self.enterContext(mock.patch.object(reports_screen, "_html_folders", lambda: 0))

    def off(self):
        """Jobs alone turned off, and the dashboard started again."""
        pack = pack_module("sd_main_plugin")
        plugins.install([pack.describe(root) for prefix, root in pack.shipped().items() if prefix != "jobs"])

    def status(self, path):
        return self.request(path, headers={"Cookie": self.cookie})[0]

    def test_off_each_address_the_page_declares_answers_404(self):
        [page] = [page for page in v2.registry.PAGES if page.section == "Jobs"]
        assets = sorted(set(re.findall(r'"(/ui/(?:jobs/)?(?:reports|job-facets|cadence)\.(?:js|css))[?"]', self.request("/jobs")[2])))
        reads = [*page.routes, *(entry.path for entry in page.api), *assets]
        self.assertEqual(len(assets), 6)
        self.assertEqual({path: self.status(path) for path in reads}, dict.fromkeys(reads, 200))
        self.off()
        self.assertEqual({path: self.status(path) for path in reads}, dict.fromkeys(reads, 404))

    def test_the_older_read_addresses_answer_404(self):
        self.assertEqual({path: self.status(path) for path in ("/api/reports", "/api/health/jobs")}, {"/api/reports": 404, "/api/health/jobs": 404})
        self.assertEqual((self.status("/api/health/checkouts"), self.status("/api/health/summary")), (200, 200))

    def test_the_schedules_read_carries_the_credentials_area_and_the_jobs_and_takes_no_query(self):
        status, _, body = self.request("/api/jobs/schedules", headers={"Cookie": self.cookie})
        doc = json.loads(body)
        self.assertEqual((status, doc["view"], [area["id"] for area in doc["areas"]], [job["name"] for job in doc["schedules"]["jobs"]]),
                         (200, "jobs", ["cred"], ["nightly-sync"]))
        self.assertEqual(self.request("/api/jobs/schedules")[0], 403)
        self.assertEqual(self.status("/api/jobs/schedules?host=sat-a"), 400)

    def test_off_the_rail_draws_no_jobs_entry(self):
        def rail():
            _, nav = TheRail().rail(before=self.request("/ui/sections.js")[2])
            return re.findall(r'<a href="([^"]*)" data-section="(Jobs)"', nav)

        self.assertEqual(rail(), [("/jobs", "Jobs")])
        self.off()
        self.assertEqual(rail(), [])

    def test_off_the_machines_badge_counts_no_credential(self):
        """The credentials show on Jobs alone, so a count of them would lead nowhere (lane review of build/sd-5296)."""
        record_state(self.connection, "heartbeat", key=credentials.HEARTBEAT_KEY, timestamp="2026-09-06T03:10:00Z",
                     body={"probes": [{"id": "gh", "name": "gh CLI sign-in", "signed_in": False}]})
        self.connection.commit()

        def badge():
            return json.loads(self.request("/api/machines/summary", headers={"Cookie": self.cookie})[2])["attention"]

        shown = badge()
        self.off()
        hidden = badge()
        self.assertEqual((shown["state"], shown["n"] - (hidden["n"] if hidden["state"] == "warning" else 0)), ("warning", 1))

    def test_off_a_report_is_still_acknowledged_and_a_job_still_retried(self):
        """Today and an area page show both, so each write is the core's."""
        self.off()
        item = reporting.ingest(self.connection, job="nightly-sync", run_id="r1", started="2026-09-06T08:00:00Z", ended="2026-09-06T08:01:00Z",
                                exit_code=1, text="FAILED", source_path="logs/nightly-sync.log", attention=True, attention_basis="job exited 1")["item"]["id"]
        self.connection.commit()
        revision = workflow.item_state(self.connection, item)["revision"]
        self.assertEqual(self.post(f"/api/reports/{item}/acknowledge", {"revision": revision})[0], 200)
        # A wrong revision is the retry's own refusal: the route is there and read the job.
        self.assertEqual(self.post("/api/jobs/nightly-sync/retry", {"revision": "old"})[0], 409)
