"""Authenticated finite commands against a disposable database and local fixture."""

import json
from pathlib import Path
from unittest.mock import patch

from sd_db import runner_exec, workflow
from sd_db.writes import upsert_repo

from .support import with_built_ins
from .test_workflow_actions import BrowserSession


class PaletteActions(BrowserSession):
    def setUp(self):
        super().setUp()
        with_built_ins(self)
        root = Path(self.tmp.name).resolve()
        self.checkout = root / "checkout"
        self.checkout.mkdir()
        upsert_repo(self.connection, str(self.checkout), remote="https://example.invalid/repo.git")
        self.identity = self.item("Command fixture", kind="task", repo=str(self.checkout), branch="task/fixture", status="ready")
        program = root / "fixture-command"
        program.write_text("#!/usr/bin/python3\nprint('<script>fixture output</script>')\n")
        program.chmod(0o755)
        self.file = root / "commands.yaml"
        self.file.write_text("version: 1\ncommands:\n  inspect: " + json.dumps({"argv": [str(program)], "screens": ["item"], "mutates": False, "scope": "worktree"}) + "\n")
        original = runner_exec.catalog
        replacement = patch.object(runner_exec, "catalog", side_effect=lambda **options: original(**{**options, "path": options.get("path") or self.file}))
        replacement.start()
        self.addCleanup(replacement.stop)

    def payload(self):
        return {"item": self.identity, "command": "inspect", "values": {}, "screen": "item",
                "revision": workflow.item_state(self.connection, self.identity)["revision"],
                "catalog": runner_exec.catalog()["sha256"]}

    def get(self, path):
        return self.request(path, headers={"Cookie": self.cookie})

    def test_auth_and_invalid_command_refuse_without_notes_or_process(self):
        before = self.snapshot()
        for endpoint in ("/api/palette/prepare", "/api/palette/1/execute", "/api/palette/1/reconcile"):
            self.assertEqual(self.post(endpoint, {}, **{"X-SD-CSRF": "0" * 64})[0], 403)
        self.assertEqual(self.request("/api/palette?screen=item")[0], 403)
        self.assertEqual(self.request("/api/activity/executions/1")[0], 403)
        with patch("subprocess.Popen", side_effect=AssertionError("unexpected process")):
            for changes in ({"command": "unknown"}, {"argv": ["/bin/sh"]}, {"values": {"free_text": "bad"}}, {"item": True}):
                self.assertEqual(self.post("/api/palette/prepare", {**self.payload(), **changes})[0], 400)
        self.assertEqual(self.snapshot(), before)

    def test_real_readonly_command_output_and_replay_refusal(self):
        status, _, prepared = self.post("/api/palette/prepare", self.payload())
        self.assertEqual(status, 200)
        note = prepared["execution"]["note"]
        self.assertEqual(prepared["builds"], [])
        self.assertEqual(self.post(f"/api/palette/{note}/execute", {})[0], 200)
        status, _, body = self.get(f"/api/activity/executions/{note}")
        self.assertEqual(status, 200)
        output = json.loads(body)
        self.assertEqual(output["exit_code"], 0)
        self.assertIn("<script>fixture output</script>", output["output"])
        self.assertEqual(self.post(f"/api/palette/{note}/execute", {})[0], 400)
        self.assertEqual(list(self.checkout.iterdir()), [])
        # Activity lists the execution, as the retired Commands area did (sd:3402), and never its output.
        self.assertNotIn("<script>fixture output</script>", self.get("/api/activity")[2])

    def test_catalog_and_history_are_read_only_and_stale_revision_refuses(self):
        payload = self.payload()
        before = self.snapshot()
        with patch("subprocess.Popen", side_effect=AssertionError("read started a process")):
            status, _, body = self.get(f"/api/palette?screen=item&item={self.identity}")
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["entries"][0]["name"], "inspect")
        # Activity, which holds the history now (sd:3402), reads launchd's jobs, so it is read outside the patch.
        self.assertEqual(self.get("/api/activity")[0], 200)
        self.assertEqual(before, self.snapshot())
        self.assertEqual(self.post("/api/palette/prepare", {**payload, "revision": "0" * 64})[0], 409)
        self.assertEqual(before, self.snapshot())

    def test_an_unused_request_can_close(self):
        result = self.post("/api/palette/prepare", self.payload())[2]
        note = result["execution"]["note"]
        status, _, result = self.post(f"/api/palette/{note}/reconcile", {})
        self.assertEqual(status, 200)
        self.assertEqual(result["exit_code"], 125)
        self.assertEqual(self.post(f"/api/palette/{note}/execute", {})[0], 400)

    def test_an_execution_keeps_its_note_and_activity_lists_it(self):
        prepared = self.post("/api/palette/prepare", self.payload())[2]
        note = prepared["execution"]["note"]
        recorded = self.connection.execute("SELECT body FROM note WHERE id=?", (note,)).fetchone()[0]
        self.assertEqual(self.post(f"/api/palette/{note}/execute", {})[0], 200)
        self.assertEqual(self.connection.execute("SELECT body FROM note WHERE id=?", (note,)).fetchone()[0], recorded)
        history = [event for event in json.loads(self.get("/api/activity")[2])["events"] if event["k"] == "command"]
        self.assertEqual([event["note"] for event in history], [note])

    def test_details_runs_a_registered_command_as_the_old_palette_did(self):
        """sd:13654 review: the palette dialog went with the item page. Details' Run registered command reads the same
        inventory, prepares under its revisions and executes; this is that sequence over HTTP."""
        status, _, body = self.get(f"/api/palette?screen=item&item={self.identity}")
        self.assertEqual(status, 200)
        inventory = json.loads(body)
        entry = inventory["entries"][0]
        status, _, prepared = self.post("/api/palette/prepare", {
            "item": inventory["item"], "command": entry["name"], "values": {}, "revision": inventory["revision"],
            "catalog": inventory["sha256"], "screen": "item", "target": None})
        self.assertEqual(status, 200, prepared)
        status, _, ran = self.post(f"/api/palette/{prepared['execution']['note']}/execute", {})
        self.assertEqual((status, ran["exit_code"]), (200, 0))
        js = (Path(__file__).resolve().parents[1] / "sd_dashboard/v2/static/task-details.js").read_text(encoding="utf-8")
        self.assertIn("id: 'item.registered'", js)
        for needle in ("/api/palette?screen=item&item=", "'/api/palette/prepare'", "`/api/palette/${n}/execute`"):
            self.assertIn(needle, js)
