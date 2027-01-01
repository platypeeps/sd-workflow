"""A real SQLite claim with connector-shaped failures and native readback."""

import argparse
import contextlib
import importlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import sd_db
from sd_db import publication as pub
from sd_db import upsert_item
from sd_db.publication_render import md_to_html
from sd_db.testing.wire import hub_only
from sd_db.workflow import WorkflowError
from sd_db.writes import record_state, resolve_state
from sd_db.writing import change_stage, piece_state, update_piece_metadata

from .test_writing import WritingCase


class MarkdownFences(unittest.TestCase):
    def test_shorter_or_mismatched_fences_remain_literal_code(self):
        for opening, inner, closing in (
            ("````text", "```", "````"),
            ("~~~~", "~~~", "~~~~~"),
            ("```", "~~~", "````"),
            ("~~~", "~~~~ trailing text", "~~~"),
        ):
            with self.subTest(opening=opening, inner=inner):
                rendered = md_to_html(f"{opening}\nalpha\n{inner}\nbeta\n{closing}\nafter", ".")
                self.assertIn(f"<pre><code>alpha\n{inner}\nbeta</code></pre>", rendered)
                self.assertRegex(rendered, r'</pre>\s*<p[^>]*>after</p>')

    def test_fence_after_paragraph_keeps_code_out_of_prose(self):
        rendered = md_to_html("before\n```text\n<a>& b\n```\nafter", ".")
        self.assertRegex(rendered, r'<p[^>]*>before</p>\s*<pre><code>&lt;a&gt;&amp; b</code></pre>')
        self.assertRegex(rendered, r'</pre>\s*<p[^>]*>after</p>')

    def test_short_fence_cannot_close_unterminated_long_fence(self):
        with self.assertRaisesRegex(WorkflowError, "unclosed fenced code block"):
            md_to_html("````\nalpha\n```", ".")


@hub_only
class Publication(WritingCase):
    def setUp(self):
        super().setUp()
        self.gates()
        change_stage(self.db, self.item, "ready", who="operator")
        self.context = {"profile": {"email": "writer@example.test"},
                        "drafts": {"id": "drafts", "title": "Drafts", "mime_type": pub.FOLDER},
                        "published": {"id": "published", "title": "Published", "mime_type": pub.FOLDER},
                        "expected": {"account": "writer@example.test", "drafts": "drafts", "published": "published"}}
        self.payload = pub.render_payload(self.db, self.item)

    def claim(self):
        return pub.create_claim(self.db, self.item, self.payload, self.context, who="operator")["claim"]

    def dispatch(self, claim):
        return pub.dispatch(self.db, self.item, claim, self.context, confirmed=True, who="operator")

    def imported(self, claim):
        operation = self.dispatch(claim)
        return pub.receipt(self.db, self.item, claim, operation["operation"],
                           {"success": True, "converted": True, "mimeType": pub.NATIVE, "fileId": "doc-1"})

    def evidence(self, claim, published=False):
        state = pub.claim_state(self.db, self.item, claim, include_payload=True)
        return {"metadata": {"id": "doc-1", "mime_type": pub.NATIVE,
                             "title": "A piece" if published else state["payload"]["staging_title"],
                             "parent_ids": ["published" if published else "root-id"],
                             "url": "https://docs.google.com/document/d/doc-1/edit"},
                "document": {"documentId": "doc-1", "tabs": [{"tabId": "t.0", "body": {"content": [
                    {"paragraph": {"elements": [{"textRun": {"content": "A piece\n"}}]}},
                    {"paragraph": {"elements": [{"textRun": {"content": "A claim.\n"}}]}}]}}]}}

    def verify(self, claim, published=False):
        return pub.reconcile(self.db, self.item, claim, self.context, self.evidence(claim, published), who="operator")

    def test_complete_publish_requires_readback_after_move(self):
        claim = self.claim()
        self.imported(claim)
        self.verify(claim)
        move = self.dispatch(claim)
        self.assertEqual(move["action"]["arguments"]["removeParents"], "root-id")
        pub.receipt(self.db, self.item, claim, move["operation"], {"success": True, "id": "doc-1"})
        self.assertEqual(piece_state(self.db, self.item)["item"]["stage"], "ready")
        result = self.verify(claim, published=True)
        self.assertEqual(result["phase"], "published")
        self.assertEqual(piece_state(self.db, self.item)["item"]["stage"], "published")
        self.assertFalse(result["active"])
        self.assertEqual(self.verify(claim, published=True), result)

    def test_a_claim_made_before_off_finishes_after_on(self):
        """sd:16364: Publishing turned off between a claim's write and its receipt. Each `sd writing publication-*` verb
        refuses with exit 2 and the claim stays as it was. On again, the write is not sent twice and the claim finishes."""
        lib = str(Path(sd_db.__file__).resolve().parents[1] / "sd_pack")
        self.enterContext(patch.object(sys, "path", [lib, *sys.path]))
        cli, base = importlib.import_module("sd_writing"), importlib.import_module("sd_main_base")
        config = self.root / "config/sd-ai-command-pack/config.json"
        config.parent.mkdir(parents=True)
        parser = argparse.ArgumentParser()
        cli.register(parser.add_subparsers(required=True))
        open_ = Mock(side_effect=lambda library, write=False: sd_db.connect(self.path))
        for patcher in (patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.root / "config")}),
                        patch.object(cli.sd_handoff_rows, "library", return_value=sd_db),
                        patch.object(cli.sd_handoff_rows, "connect", open_),
                        patch.object(cli.sd_lib, "repo_root", return_value=self.repo),
                        patch.object(cli.sd_lib, "main_worktree_root", return_value=self.repo.resolve()),
                        patch.object(cli.sd_lib, "stored_repo", return_value=str(self.repo))):
            self.enterContext(patcher)

        def off(*prefixes):
            config.write_text(json.dumps({"plugins_off": list(prefixes)}), encoding="utf-8")

        def held(name, value):
            (self.root / name).write_text(json.dumps(value), encoding="utf-8")
            return str(self.root / name)

        def verb(name, *argv):
            args = parser.parse_args(["writing", f"publication-{name}", "--piece", self.piece, *argv, "--json"])
            with contextlib.redirect_stdout(io.StringIO()) as said, contextlib.redirect_stderr(io.StringIO()):
                args.handler(args)
            return json.loads(said.getvalue())

        context = held("context.json", self.context)
        claim = verb("claim", "--payload-file", held("payload.json", self.payload), "--context-file", context)["claim"]
        sent = verb("dispatch", "--claim", claim, "--context-file", context, "--confirmed")
        self.assertTrue(sent["execute"])
        receipt = ("receipt", "--claim", claim, "--operation", sent["operation"], "--receipt-file", held("receipt.json", {
            "success": True, "converted": True, "mimeType": pub.NATIVE, "fileId": "doc-1"}))
        dispatch = ("dispatch", "--claim", claim, "--context-file", context, "--confirmed")
        reconcile = ("reconcile", "--claim", claim, "--context-file", context, "--evidence-file")
        before = "\n".join(self.db.iterdump())
        off("publish")
        open_.reset_mock()
        for argv in (receipt, dispatch, (*reconcile, held("evidence.json", self.evidence(claim))), ("status", "--claim", claim),
                     ("render",), ("recover",), ("abandon", "--claim", claim, "--reason", "off"),
                     ("claim", "--payload-file", str(self.root / "payload.json"), "--context-file", context)):
            with self.subTest(verb=argv[0]), self.assertRaisesRegex(base.UsageError, "^Publishing is off on this machine, so nothing"):
                verb(*argv)
        open_.assert_not_called()
        self.assertEqual("\n".join(self.db.iterdump()), before)
        off()
        self.assertFalse(verb(*dispatch)["execute"], "the write sent before off is not sent again")
        verb(*receipt)
        verb(*reconcile, held("evidence.json", self.evidence(claim)))
        move = verb(*dispatch)
        verb("receipt", "--claim", claim, "--operation", move["operation"], "--receipt-file",
             held("moved.json", {"success": True, "id": "doc-1"}))
        done = verb(*reconcile, held("evidence.json", self.evidence(claim, published=True)))
        self.assertEqual((done["phase"], done["active"]), ("published", False))

    def test_lost_import_never_automatically_creates_again(self):
        claim = self.claim()
        self.assertTrue(self.dispatch(claim)["execute"])
        repeat = self.dispatch(claim)
        self.assertFalse(repeat["execute"])
        with self.assertRaisesRegex(WorkflowError, "uncertain"):
            pub.reconcile(self.db, self.item, claim, self.context, {"search_pages": [{"results": [], "next_page_token": None}]}, who="operator")
        self.assertFalse(self.dispatch(claim)["execute"])
        title = pub.claim_state(self.db, self.item, claim, include_payload=True)["payload"]["staging_title"]
        pub.reconcile(self.db, self.item, claim, self.context, {"search_pages": [{"results": [{"id": "doc-1", "title": title, "mime_type": pub.NATIVE}]}]}, who="operator")
        self.verify(claim)
        self.assertEqual(self.dispatch(claim)["action"]["tool"], "google_drive_update_file")

    def test_lost_move_is_resolved_by_parent_and_content_readback(self):
        claim = self.claim()
        self.imported(claim)
        self.verify(claim)
        self.dispatch(claim)
        self.assertFalse(self.dispatch(claim)["execute"])
        with self.assertRaisesRegex(WorkflowError, "move remains uncertain"):
            self.verify(claim)
        self.assertEqual(self.verify(claim, published=True)["phase"], "published")

    def test_forged_html_cannot_borrow_the_current_source_hashes(self):
        self.payload["html"] = '<h1>A piece</h1><p>A claim.</p><img src="data:image/png;base64,YQ==" width="10" height="10"><a href="https://example.test">Source</a>'
        with self.assertRaisesRegex(WorkflowError, "canonical"):
            self.claim()

    def test_truncated_native_text_cannot_verify_or_publish(self):
        claim = self.claim()
        self.imported(claim)
        evidence = self.evidence(claim)
        evidence["document"]["tabs"][0]["body"]["content"].pop()
        with self.assertRaisesRegex(WorkflowError, "text"):
            pub.reconcile(self.db, self.item, claim, self.context, evidence, who="operator")
        self.assertEqual(pub.claim_state(self.db, self.item, claim)["phase"], "created")
        self.assertEqual(piece_state(self.db, self.item)["item"]["stage"], "ready")

    def test_source_changes_before_dispatch_and_move_are_refused(self):
        claim = self.claim()
        self.imported(claim)
        self.verify(claim)
        self.index.write_text(self.index.read_text() + "Edited.\n")
        with self.assertRaises(WorkflowError):
            self.dispatch(claim)
        self.assertEqual(pub.claim_state(self.db, self.item, claim)["phase"], "verified")

    def test_change_after_move_never_fabricates_current_published_state(self):
        claim = self.claim()
        self.imported(claim)
        self.verify(claim)
        self.dispatch(claim)
        self.index.write_text(self.index.read_text() + "Edited.\n")
        result = self.verify(claim, published=True)
        self.assertEqual(result["phase"], "published")
        self.assertFalse(result["current_draft_published"])
        self.assertEqual(piece_state(self.db, self.item)["item"]["stage"], "review")

    def tip(self, stage, used_by=None):
        """A tip row as the `db` driver keeps it; no vault note."""
        (self.repo / "sd-plugin.json").write_text(json.dumps({"prefix": "sdw", "interface": 2, "store": {"driver": "db"}}))
        self.tip_row(stage, used_by)
        update_piece_metadata(self.db, self.item, {"tip": "A tip"}, who="operator")

    def tip_row(self, stage, used_by=None, text="Use the flag."):
        upsert_item(self.db, source="vault", external_id="tip:Tips/A tip.md", kind="idea", title="A tip",
                    status="planning", who="test", path="Tips/A tip.md", stage=stage,
                    fields={"kind": "tip", "used-by": used_by}, body={"markdown": f"# A tip\n\n## Tip\n\n{text}\n"})

    def test_an_attached_tip_renders_from_its_row_with_no_vault_note(self):
        """pack sd:5133: the vault holds no base notes, so the tip is read from its row."""
        self.tip("approved")
        self.assertFalse(Path(os.environ["OBSIDIAN_VAULT"]).exists())
        payload = pub.render_payload(self.db, self.item)
        self.assertIn("Use the flag.", payload["html"])
        self.assertEqual(sorted(payload["tip_source"]), ["item", "sha256"])
        self.payload = payload
        self.imported(self.claim())

    def test_an_attached_tip_whose_row_is_not_approved_or_is_used_refuses(self):
        for stage, used_by in (("accepted", None), ("approved", "2026/other")):
            with self.subTest(stage=stage, used_by=used_by):
                self.tip(stage, used_by)
                with self.assertRaisesRegex(WorkflowError, "attached tip must still be approved and unused"):
                    pub.render_payload(self.db, self.item)

    def held_by_another_piece(self, tip_source, phase="creating"):
        """Another piece's claim on the tip, inserted as an older version left it."""
        other = self.db.execute("SELECT id FROM item WHERE title='A tip'").fetchone()[0]
        self.db.execute("INSERT INTO publication_claim VALUES (?,?,?,?,?,?,?)",
                        ("other-claim", other, None, json.dumps({"tip": "A tip", "tip_source": tip_source}),
                         json.dumps({"phase": phase}), "2026-10-01T00:00:00Z", "2026-10-01T00:00:00Z"))
        self.db.commit()

    def legacy(self, payload):
        """A payload as the code before pack sd:5133 wrote it: the tip named by its vault note."""
        return {**payload, "tip_source": {"path": "/vault.example.test/Tips/A tip.md", "sha256": "0" * 64}}

    def test_a_claim_from_before_the_row_read_still_reserves_its_tip(self):
        """pack sd:5133: a legacy {path, sha256} tip_source names the tip by its note's title."""
        self.tip("approved")
        self.held_by_another_piece(self.legacy({})["tip_source"])
        self.payload = pub.render_payload(self.db, self.item)
        with self.assertRaisesRegex(WorkflowError, "already reserved or published by another piece"):
            self.claim()

    def test_a_tip_edited_after_another_claim_stays_reserved(self):
        """The reservation names the tip, not its content hash."""
        self.tip("approved")
        self.payload = pub.render_payload(self.db, self.item)
        self.held_by_another_piece({**self.payload["tip_source"], "sha256": "0" * 64})
        with self.assertRaisesRegex(WorkflowError, "already reserved or published by another piece"):
            self.claim()

    def test_an_abandoned_claim_on_the_tip_reserves_nothing(self):
        self.tip("approved")
        self.held_by_another_piece(self.legacy({})["tip_source"], "abandoned")
        self.payload = pub.render_payload(self.db, self.item)
        self.claim()

    def test_an_unchanged_claim_from_before_the_row_read_stays_current(self):
        """pack sd:5133: an older claim hashed a vault note that is gone; it must still dispatch."""
        self.tip("approved")
        self.payload = pub.render_payload(self.db, self.item)
        claim = self.claim()
        payload = pub.claim_state(self.db, self.item, claim, include_payload=True)["payload"]
        pub._current(self.db, self.item, self.legacy(payload))

    def test_a_claim_from_before_the_row_read_refuses_a_changed_or_used_tip(self):
        self.tip("approved")
        self.payload = pub.render_payload(self.db, self.item)
        claim = self.claim()
        payload = self.legacy(pub.claim_state(self.db, self.item, claim, include_payload=True)["payload"])
        self.tip_row("approved", text="Use the other flag.")
        with self.assertRaisesRegex(WorkflowError, "attached tip changed after the claim"):
            pub._current(self.db, self.item, payload)
        self.tip_row("approved", "2026/other")
        with self.assertRaisesRegex(WorkflowError, "approved and unused"):
            pub._current(self.db, self.item, payload)

    def test_a_legacy_tip_payload_cannot_open_a_claim(self):
        """A payload rendered by the older code differs from the current render, so no claim opens."""
        self.tip("approved")
        self.payload = self.legacy(pub.render_payload(self.db, self.item))
        with self.assertRaisesRegex(WorkflowError, "canonical"):
            self.claim()

    def test_active_claim_blocks_writers_and_database_enforces_uniqueness(self):
        claim = self.claim()
        with self.assertRaisesRegex(WorkflowError, "owns"):
            update_piece_metadata(self.db, self.item, {"tip": "new tip"}, who="operator")
        with self.assertRaisesRegex(WorkflowError, "owns"):
            self.claim()
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute("INSERT INTO publication_claim SELECT 'duplicate',item,active_item,payload,state,created_at,updated_at FROM publication_claim WHERE id=?", (claim,))
        with self.assertRaisesRegex(sqlite3.IntegrityError, "immutable"):
            self.db.execute("UPDATE publication_claim SET payload='{}' WHERE id=?", (claim,))

    def test_restore_blocks_old_claim(self):
        claim = self.claim()
        record_state(self.db, "restore", body={"from": "older backup"})
        with self.assertRaisesRegex(WorkflowError, "restore"):
            self.dispatch(claim)

    def test_a_drive_account_other_than_the_configured_one_is_refused(self):
        # pack sd:7243 lead review class: the claim takes its account from the connector's profile, checked against the
        # explicit configuration, never from the realm list; another signed-in account is refused, nothing claimed.
        self.context["profile"]["email"] = "other@example.test"
        with self.assertRaisesRegex(WorkflowError, "explicit machine configuration"):
            self.claim()

    def test_claim_context_and_payload_must_be_exact(self):
        self.context["published"]["title"] = "Drafts"
        with self.assertRaisesRegex(WorkflowError, "Published"):
            self.claim()
        self.context["published"]["title"] = "Published"
        self.payload["source_hashes"] = {}
        with self.assertRaisesRegex(WorkflowError, "canonical"):
            self.claim()

    def test_concrete_confirmation_and_receipt_identity(self):
        claim = self.claim()
        with self.assertRaisesRegex(WorkflowError, "confirm"):
            pub.dispatch(self.db, self.item, claim, self.context, who="operator")
        dispatch = self.dispatch(claim)
        with self.assertRaisesRegex(WorkflowError, "pending"):
            pub.receipt(self.db, self.item, claim, "wrong", {"success": True})
        response = {"success": True, "converted": True, "mimeType": pub.NATIVE, "fileId": "doc-1"}
        first = pub.receipt(self.db, self.item, claim, dispatch["operation"], response)
        self.assertEqual(pub.receipt(self.db, self.item, claim, dispatch["operation"], response)["phase"], first["phase"])
        with self.assertRaisesRegex(WorkflowError, "different receipt"):
            pub.receipt(self.db, self.item, claim, dispatch["operation"], {**response, "fileId": "other"})

    def test_abandon_before_dispatch_releases_and_uncertain_leave_retains_barrier(self):
        claim = self.claim()
        pub.abandon(self.db, self.item, claim, reason="Revise before sending", who="operator")
        next_claim = self.claim()
        self.dispatch(next_claim)
        with self.assertRaisesRegex(WorkflowError, "leave"):
            pub.abandon(self.db, self.item, next_claim, reason="Interrupted", who="operator")
        pub.abandon(self.db, self.item, next_claim, reason="Leave document for operator", leave=True, who="operator")
        with self.assertRaisesRegex(WorkflowError, "uncertain"):
            self.claim()

    def test_journal_survives_database_restore_and_recovers_known_publication(self):
        old = sqlite3.connect(":memory:")
        self.addCleanup(old.close)
        self.db.backup(old)
        claim = self.claim()
        self.imported(claim)
        self.verify(claim)
        self.dispatch(claim)
        self.verify(claim, published=True)
        # Restored into the file, as `restore` does, and not into the
        # library's connection: a remote connection cannot be a backup target.
        restoring = sqlite3.connect(self.path, isolation_level=None)
        old.backup(restoring)
        restoring.close()
        restored = record_state(self.db, "restore", body={"snapshot": "before-publication"})
        resolve_state(self.db, restored)
        with self.assertRaisesRegex(WorkflowError, "newer evidence"):
            self.claim()
        self.assertEqual(pub.recover_journal(self.db, self.item, who="operator")["recovered"], [claim])
        self.assertFalse(self.dispatch(claim)["execute"])
        self.assertEqual(self.verify(claim, published=True)["phase"], "published")

    def test_write_ahead_journal_recovers_database_commit_failure_without_reimport(self):
        claim = self.claim()
        with patch.object(pub, "_save", side_effect=lambda conn, cid, state, **kw: (
                pub.journal.append(conn, cid, state), (_ for _ in ()).throw(RuntimeError("crash")))), self.assertRaisesRegex(RuntimeError, "crash"):
            self.dispatch(claim)
        with self.assertRaisesRegex(WorkflowError, "ahead"):
            self.dispatch(claim)
        pub.recover_journal(self.db, self.item, who="operator")
        self.assertFalse(self.dispatch(claim)["execute"])

    def test_missing_or_corrupt_journal_cannot_clear_with_confirmation(self):
        claim = self.claim()
        path = pub.journal.root(self.db) / claim / "00000001.json"
        path.write_text("broken")
        with self.assertRaisesRegex(WorkflowError, "corrupt"):
            self.dispatch(claim)

    def test_missing_journal_after_restore_refuses_new_claim(self):
        restored = record_state(self.db, "restore", body={})
        resolve_state(self.db, restored)
        with self.assertRaisesRegex(WorkflowError, "journal is missing"):
            self.claim()

    def test_native_flattened_tab_readback_preserves_image_order_and_captions(self):
        html = '<h1>Title</h1><p>Evidence.</p><p><img src="data:image/png;base64,YQ==" width="20" height="10"><br><em>Caption.</em></p>'
        native = {"documentId": "doc", "tabs": [{"tabId": "t.0", "body": {"content": [
            {"paragraph": {"elements": [{"textRun": {"content": "Title\n"}}]}},
            {"paragraph": {"elements": [{"textRun": {"content": "Evidence.\n"}}]}},
            {"paragraph": {"elements": [{"inlineObjectElement": {"inlineObjectId": "image1"}},
                                         {"textRun": {"content": "\nCaption.\n"}}]}}]},
            "inlineObjects": {"image1": {"inlineObjectProperties": {"embeddedObject": {
                "imageProperties": {"contentUri": "https://lh3.googleusercontent.com/fixture"},
                "size": {"width": {"magnitude": 15, "unit": "PT"}, "height": {"magnitude": 7.5, "unit": "PT"}}}}}}}]}
        expected = pub.html_inventory(html)
        actual = pub._document_inventory(native)
        self.assertEqual(actual["text"], "Title Evidence. Caption.")
        for key in ("text", "images", "image_positions", "image_aspects", "links"):
            self.assertEqual(actual[key], expected[key])
        native["tabs"][0]["inlineObjects"] = {}
        with self.assertRaisesRegex(WorkflowError, "missing or unrendered"):
            pub._document_inventory(native)

    def test_malformed_table_line_renders_with_bounded_runtime(self):
        result = subprocess.run([sys.executable, "-c", "from sd_db.publication_render import md_to_html; print(md_to_html('| ordinary prose', '/tmp'))"],
                                capture_output=True, text=True, timeout=3, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("| ordinary prose", result.stdout)

    def test_interrupted_journal_initialization_or_claim_creation_has_explicit_repair(self):
        original = pub.journal._write_new
        for fail_after in (1, 2, 3, 4):
            with self.subTest(fail_after=fail_after):
                # Each case uses a separate DB and its own journal directory.
                folder = self.root / ("fault-" + str(fail_after))
                folder.mkdir()
                database = folder / "sd.db"
                other = sqlite3.connect(database, isolation_level=None)
                other.row_factory = sqlite3.Row
                self.db.backup(other)
                count = 0

                def fail(path, data, stop=fail_after):
                    nonlocal count
                    original(path, data)
                    count += 1
                    if count == stop:
                        raise RuntimeError("killed after durable write")

                with patch.object(pub.journal, "_write_new", side_effect=fail), self.assertRaisesRegex(RuntimeError, "killed"):
                    pub.create_claim(other, self.item, self.payload, self.context, who="operator")
                result = pub.recover_journal(other, self.item, repair_incomplete=True, who="operator")
                self.assertTrue(result["archived"] or fail_after == 2)
                for preserved in result["archived"]:
                    self.assertTrue(Path(preserved).exists())
                pub.create_claim(other, self.item, self.payload, self.context, who="operator")
                other.close()

    def test_incomplete_dispatched_journal_remains_held(self):
        claim = self.claim()
        self.dispatch(claim)
        (pub.journal.root(self.db) / claim / "00000002.json").write_text("partial event")
        with self.assertRaisesRegex(WorkflowError, "corrupt"):
            pub.recover_journal(self.db, self.item, repair_incomplete=True, who="operator")

    def test_partial_catalog_create_repairs_without_erasing_evidence(self):
        original = pub.journal._write_new

        def interrupted(path, data):
            original(path, data)
            if path.name == "00000001.json":
                (path.parent.parent / "claims.jsonl").write_bytes(b'{"claim":')
                raise RuntimeError("catalog write interrupted")

        with patch.object(pub.journal, "_write_new", side_effect=interrupted), self.assertRaisesRegex(RuntimeError, "interrupted"):
            self.claim()
        result = pub.recover_journal(self.db, self.item, repair_incomplete=True, who="operator")
        self.assertEqual(len(result["archived"]), 2)
        preserved_catalog = next(Path(path) for path in result["archived"] if path.endswith("claims.jsonl"))
        self.assertEqual(preserved_catalog.read_bytes(), b'{"claim":')
        self.assertEqual(pub.journal.validate_path(pub.journal.root(self.db)), {})
        self.claim()

    def test_restore_merge_intent_blocks_dispatch_and_incomplete_prefix_repair(self):
        claim = self.claim()
        intent = pub.journal.root(self.db).parent / "publication-restore-intent.json"
        intent.write_text('{"snapshot": "must-resume-this-restore"}')
        with self.assertRaisesRegex(WorkflowError, "restore is incomplete"):
            self.dispatch(claim)
        with self.assertRaisesRegex(WorkflowError, "restore is incomplete"):
            pub.recover_journal(self.db, self.item, repair_incomplete=True, who="operator")
        self.assertTrue(intent.exists())
        self.assertEqual(pub.claim_state(self.db, self.item, claim)["phase"], "claimed")

    def test_malformed_journal_shapes_are_integrity_refusals(self):
        claim = self.claim()
        base = pub.journal.root(self.db)
        targets = {base / "claims.jsonl": b'[]\n',
                   base / claim / "manifest.json": b'[]',
                   base / claim / "00000001.json": b'[]'}
        for target, malformed in targets.items():
            with self.subTest(target=target.name):
                original = target.read_bytes()
                target.write_bytes(malformed)
                with self.assertRaises(WorkflowError):
                    pub.journal.validate_path(base)
                target.write_bytes(original)


if __name__ == "__main__":
    unittest.main()
