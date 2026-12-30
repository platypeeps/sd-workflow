"""Decide as a built-in plugin (sd:16357): what stays, and where its rows go, with it off.

What the page shows with it on is `test_v2_decisions`, `test_v2_review` and `test_v2_decide_queue`.
"""

from __future__ import annotations

import json
import re

from sd_dashboard import now_screen, pack_module, tasks_screen, v2
from sd_dashboard.v2 import plugins
from sd_db import create_item
from support import NOW, with_built_ins  # type: ignore[import-not-found]
from test_v2_shell_shared import TheRail  # type: ignore[import-not-found]
from test_workflow_actions import BrowserSession  # type: ignore[import-not-found]


class Off(BrowserSession):
    """Off, the page's addresses are gone, no core page links it, and Tasks lists what its queues held."""

    def setUp(self):
        super().setUp()
        with_built_ins(self)

    def off(self):
        """Decide alone turned off, and the dashboard started again."""
        pack = pack_module("sd_main_plugin")
        plugins.install([pack.describe(root) for prefix, root in pack.shipped().items() if prefix != "decide"])

    def test_off_each_address_the_page_declares_answers_404(self):
        [page] = [page for page in v2.registry.PAGES if page.section == "Decide"]
        assets = sorted(set(re.findall(r'"(/ui/(?:decide/)?(?:decide|decisions|review|decide-queue)\.(?:js|css))[?"]',
                                       self.request("/decide")[2])))
        reads = [*page.routes, *(entry.path for entry in page.api if entry.read and entry.path), *assets]
        [export] = [entry.example for entry in page.api if entry.example]
        writes = [entry.path for entry in page.api if entry.write]
        self.assertEqual((len(assets), len(reads)), (6, 10))

        def answers():
            return ({self.request(path, headers={"Cookie": self.cookie})[0] for path in reads},
                    {self.post(path, {})[0] for path in writes})

        self.assertEqual(answers(), ({200}, {400}))
        self.off()
        self.assertEqual(answers(), ({404}, {404}))
        # On, the export of no batch answers 404 too, in the words of the read.
        self.assertEqual(json.loads(self.request(export, headers={"Cookie": self.cookie})[2]), {"error": "Nothing at this address."})

    def test_off_the_rail_draws_no_decide_entry(self):
        def rail():
            _, nav = TheRail().rail(before=self.request("/ui/sections.js")[2])
            return re.findall(r'<a href="([^"]*)" data-section="(Decide)"', nav)

        self.assertEqual(rail(), [("/decide", "Decide")])
        self.off()
        self.assertEqual(rail(), [])

    def test_off_tasks_lists_and_counts_the_ideas_and_followups(self):
        """Else they are on no page: Tasks left them to Decide's tabs."""
        idea = create_item(self.connection, kind="idea", title="An idea", status="planning")
        mine = create_item(self.connection, kind="followup", title="Send the notes", status="planning")
        self.connection.commit()

        def read():
            doc = tasks_screen.document(self.connection, now=NOW)
            return sorted({row["id"] for row in doc["rows"]} & {idea, mine}), doc["decide"], doc["attention"]["n"]

        held, counts, waiting = read()
        self.assertEqual((held, counts), ([mine], {"ideas": 1, "followups": 1}))
        self.off()
        self.assertEqual(read(), ([idea, mine], {"ideas": 0, "followups": 0}, waiting))

    def test_off_today_links_no_decide_view_and_lists_a_late_followup_as_work(self):
        create_item(self.connection, kind="idea", title="An idea", status="planning")
        create_item(self.connection, kind="idea", title="A lead", status="ready", source="vault", external_id="lead:A lead",
                    path="lead/A lead.md", stage="inbox", fields={"kind": "lead"})
        late = create_item(self.connection, kind="followup", title="Send the notes", status="planning", due="2000-01-01")
        theirs = create_item(self.connection, kind="followup", title="Waiting on the quote", status="planning", due="2000-01-01",
                             fields={"owed_by": "others"})
        self.connection.commit()

        def read():
            rows = [*now_screen.triage_rows(self.connection), *now_screen.decide_rows(self.connection, NOW),
                    *now_screen.work_needs(now_screen.work_rows(self.connection, NOW), set(), NOW[:10])]
            members = [member for row in rows for member in row.get("members") or [row]]
            return ([link["href"] for row in rows for link in row.get("links") or [] if link["href"].startswith("/decide")],
                    [member["item"] for member in members if member.get("item") in (late, theirs)])

        self.assertEqual(read(), (["/decide?area=all#view=ideas"] * 2 + ["/decide?area=all#view=followups"], []))
        self.off()
        self.assertEqual(read(), ([], [late]))

    def test_off_a_brief_still_rules_its_recommendations(self):
        """Create tasks on an adversarial review's brief posts to the Briefs plugin's own address."""
        self.off()
        self.assertEqual(self.post("/api/briefs/rule", {})[0], 400)
