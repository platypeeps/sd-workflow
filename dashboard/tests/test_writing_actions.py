"""Writing HTTP controls use the shared gates and never modify piece files."""

import json
from pathlib import Path
from unittest.mock import patch

from sd_dashboard import tasks_screen, v2
from sd_db import upsert_repo, writing
from sd_db.workflow import WorkflowError

from .test_v2_today import run_js
from .test_workflow_actions import BrowserSession

ITEM_VIEW = (Path(v2.__file__).resolve().parent / "static" / "item-view.js").read_text(encoding="utf-8")


class WritingActions(BrowserSession):
    def test_park_and_revive_preserve_files_stage_and_gate_evidence(self):
        folder, state = self.seed_piece(gates=True)
        item = state["item"]["id"]
        before_files = self.files(folder)
        revision = state["revision"]
        status, _, parked = self.post(f"/api/items/{item}/park", {"revision": revision})
        self.assertEqual(status, 200)
        self.assertTrue(parked["writing"]["parked"])
        self.assertEqual(parked["writing"]["stage"], state["writing"]["stage"])
        self.assertEqual(parked["writing"]["gates"], state["writing"]["gates"])
        self.assertEqual(self.post(f"/api/items/{item}/revive", {"revision": revision})[0], 409)
        status, _, revived = self.post(f"/api/items/{item}/revive", {"revision": parked["revision"]})
        self.assertEqual(status, 200)
        self.assertFalse(revived["writing"]["parked"])
        self.assertEqual(self.files(folder), before_files)

    def seed_piece(self, *, slug="fixture", stage="review", gates=False):
        root = Path(self.tmp.name) / "writing"
        folder = root / "content" / "2026" / slug
        folder.mkdir(parents=True, exist_ok=True)
        index = folder / "index.md"
        index.write_text(f"---\ntitle: {slug.capitalize()} piece\nstatus: {stage}\n---\n\n## Draft\n\nA carefully scoped fixture argument.\n")
        upsert_repo(self.connection, str(root))
        state = writing.import_piece(self.connection, str(root), f"2026/{slug}", who="operator")
        item = state["item"]["id"]
        digest = state["writing"]["gates"]["digest"]
        (folder / "research.md").write_text(f"Research fixture\n<!-- reconciled-with-draft: {digest} gen=0 -->\n")
        (folder / "fact-check.md").write_text(f"Fact-check fixture report\n<!-- reconciled-with-draft: {digest} gen=0 -->\n")
        (folder / "adversarial.md").write_text(f"Adversarial fixture report\n<!-- reconciled-with-draft: {digest} gen=0 -->\n")
        if gates:
            for artifact in ("fact-check", "adversarial"):
                writing.record_gate(self.connection, item, artifact, verdict="pass", findings=[], reason="Explicit fixture verdict", who="operator")
        return folder, writing.piece_state(self.connection, item)

    def details(self, item):
        status, _, body = self.request(f"/api/tasks/{item}", headers={"Cookie": self.cookie})
        self.assertEqual(status, 200, body)
        return json.loads(body)

    def files(self, folder):
        return {path.name: path.read_bytes() for path in folder.iterdir() if path.is_file()}

    def test_readiness_refusal_and_success_share_gates_and_preserve_files(self):
        folder, state = self.seed_piece()
        item = state["item"]["id"]
        before_files, before_rows = self.files(folder), self.snapshot()
        status, _, refused = self.post(f"/api/items/{item}/stage", {
            "revision": state["revision"], "stage": "ready"})
        self.assertEqual(status, 400)
        self.assertIn("gate", refused["error"])
        self.assertEqual(self.snapshot(), before_rows)
        self.assertEqual(self.files(folder), before_files)
        for artifact in ("fact-check", "adversarial"):
            state = writing.record_gate(self.connection, item, artifact, verdict="pass", findings=[], reason="Explicit fixture verdict", who="operator")
        status, _, state = self.post(f"/api/items/{item}/stage", {
            "revision": state["revision"], "stage": "ready"})
        self.assertEqual(status, 200)
        self.assertEqual(state["item"]["stage"], "ready")
        self.assertEqual(state["item"]["status"], writing.STAGE_STATUS["ready"])
        self.assertTrue(state["item"]["ready_digest"])
        self.assertEqual(self.files(folder), before_files)

    def test_correction_requires_reason_and_invalidates_readiness(self):
        folder, state = self.seed_piece(gates=True)
        item = state["item"]["id"]
        state = writing.change_stage(self.connection, item, "ready", who="operator")
        before_files, before_rows = self.files(folder), self.snapshot()
        self.assertEqual(self.post(f"/api/items/{item}/stage", {
            "revision": state["revision"], "stage": "drafting", "correct": True})[0], 400)
        self.assertEqual(self.snapshot(), before_rows)
        status, _, state = self.post(f"/api/items/{item}/stage", {
            "revision": state["revision"], "stage": "drafting", "correct": True,
            "reason": "Revisit the central claim"})
        self.assertEqual(status, 200)
        self.assertEqual(state["item"]["gate_generation"], 1)
        self.assertIsNone(state["item"]["ready_digest"])
        self.assertFalse(state["writing"]["gates"]["ok"])
        self.assertEqual(self.files(folder), before_files)

    def test_changed_report_stale_tab_and_generic_publish_are_refused(self):
        folder, state = self.seed_piece(gates=True)
        item = state["item"]["id"]
        (folder / "fact-check.md").write_text("Changed evidence")
        self.assertEqual(self.post(f"/api/items/{item}/stage", {
            "revision": state["revision"], "stage": "ready"})[0], 400)
        fresh = writing.change_stage(self.connection, item, "drafting", correct=True, reason="New evidence", who="operator")
        self.assertEqual(self.post(f"/api/items/{item}/stage", {
            "revision": state["revision"], "stage": "ready"})[0], 409)
        before = self.snapshot()
        self.assertEqual(self.post(f"/api/items/{item}/stage", {
            "revision": fresh["revision"], "stage": "published"})[0], 400)
        self.assertEqual(self.snapshot(), before)


    def test_details_carry_the_draft_and_its_review_checks(self):
        """sd:14818: the v1 item page showed a piece's current draft and its
        review checks, read from one snapshot; the v2 Details dropped both."""
        folder, state = self.seed_piece(gates=True)
        item = state["item"]["id"]
        passing = self.details(item)["writing"]
        self.assertTrue(passing["ok"])
        self.assertIn("A carefully scoped fixture argument.", passing["draft"])
        self.assertNotIn("status: review", passing["draft"])
        index = folder / "index.md"
        index.write_text(index.read_text() + "\nNew uncommitted paragraph <script>bad</script>.\n")
        stale = self.details(item)["writing"]
        self.assertIn("New uncommitted paragraph", stale["draft"])
        self.assertFalse(stale["ok"])
        self.assertTrue(any("stale against this draft" in problem for problem in stale["problems"]), stale["problems"])
        self.assertIsNone(self.details(self.item("A plain task"))["writing"])
        unread = {**stale, "draft": None}
        drawn = run_js(self, "window.shell = { itemHref: n => '/items/' + n };\n" + ITEM_VIEW + "\nJSON.stringify("
                       + json.dumps([stale, unread]) + ".map(w => window.itemView.article("
                       "{ item: { body: '{}' }, writing: w, notes: [], history: [] }).text))")
        self.assertIn("Review needs attention", drawn[0])
        self.assertIn("stale against this draft", drawn[0])
        self.assertIn("New uncommitted paragraph", drawn[0])
        self.assertNotIn("<script>bad", drawn[0])
        self.assertIn("The current draft could not be read", drawn[1])
        with patch.object(writing, "piece_state", side_effect=WorkflowError("the store is locked")):
            failed = tasks_screen.details(self.connection, item, now="2026-12-19T00:00:00Z")["writing"]
        self.assertEqual(failed, {"stage": "review", "ok": False, "problems": ["not read: the store is locked"],
                                  "draft": None})
