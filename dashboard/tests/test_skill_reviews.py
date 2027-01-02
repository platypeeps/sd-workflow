"""A skill review's proposals in Details and the apply route, which the Skills plugin answers (sd:16812).

The catalog ships with that plugin. The stored reviews stay core rows, so Details reads them with no plugin.
"""
import json
import sys
import types
from pathlib import Path
from unittest.mock import patch

from sd_dashboard import server

from .test_workflow_actions import BrowserSession

PROPOSAL = {"path": "contrib/sd-fixture/SKILL.md", "line_start": 5, "line_end": 6, "body": "line\nmore ü"}


class SkillReviews(BrowserSession):
    def review(self, fields):
        item = self.item("Review sd-fixture", kind="task")
        self.connection.execute("UPDATE item SET source='skill-request', external_id=id, fields=? WHERE id=?", (fields, item))
        for body in (json.dumps(PROPOSAL), "{not json", "[]", '{"path": "x"}'):
            self.note(item, body, kind="proposal")
        self.connection.commit()
        return item

    def details(self, item):
        status, _, body = self.request(f"/api/tasks/{item}", headers={"Cookie": self.cookie})
        self.assertEqual(status, 200, body)
        return json.loads(body)

    def test_details_list_a_reviews_proposals_with_no_plugin(self):
        listed = self.details(self.review('{"skill_review": {"action": "review"}}'))["proposals"]
        self.assertEqual([(one["path"], one["lines"], one["body"]) for one in listed], [(PROPOSAL["path"], "5–6", PROPOSAL["body"])])

    def test_details_list_none_for_a_promotion_or_fields_of_another_shape(self):
        for fields in ('{"skill_review": {"action": "promote"}}', '{"skill_review": "review"}', "[]", "{not json", "", None):
            with self.subTest(fields=fields):
                self.assertEqual(self.details(self.review(fields))["proposals"], [])

    def test_apply_refuses_and_names_the_plugin_without_it(self):
        item = self.review('{"skill_review": {"action": "review"}}')
        before = self.snapshot()
        with patch.dict("os.environ", {"XDG_CONFIG_HOME": self.tmp.name}):
            status, _, body = self.post(f"/api/skill-reviews/{item}/apply", {"revision": "0" * 64, "notes": [1]})
        self.assertEqual(status, 400, body)
        self.assertIn("ships with the skills plugin", body["error"])
        self.assertEqual(self.snapshot(), before)

    def test_apply_is_the_plugins_with_it(self):
        asked = []

        def apply_proposals(connection, item, notes, *, expected_revision, who):
            asked.append((item, notes, expected_revision, who))
            return {"builds": []}

        # A loaded module answers with no look at the registry, as on a running server.
        sys.modules["sd_skills_catalog"] = module = types.ModuleType("sd_skills_catalog")
        self.addCleanup(sys.modules.pop, "sd_skills_catalog")
        module.apply_proposals = apply_proposals
        status, _, body = self.post("/api/skill-reviews/7/apply", {"revision": "0" * 64, "notes": [1, 2]})
        self.assertEqual((status, body), (200, {"builds": []}))
        self.assertEqual(asked, [(7, [1, 2], "0" * 64, "dashboard")])

    def test_the_skills_page_names_its_plugin_without_it(self):
        for path in ("/skills", "/skills?view=usage"):
            with self.subTest(path=path):
                status, _, body = self.request(path, headers={"Cookie": self.cookie})
                self.assertEqual(status, 404)
                self.assertIn("ships with the skills plugin", body)
                self.assertIn("sd plugin add", body)
        self.assertIn("Nothing at /skillsets.", self.request("/skillsets", headers={"Cookie": self.cookie})[2])

    def test_details_offers_apply_proposals_through_the_route(self):
        js = (Path(server.__file__).parent / "v2" / "static" / "task-details.js").read_text(encoding="utf-8")
        for text in ("id: 'item.apply'", "`/api/skill-reviews/${t.id}/apply`", "sd skill apply"):
            self.assertIn(text, js)
