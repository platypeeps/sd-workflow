"""One writing lifecycle, snapshot-bound reviews, and reversible cutover."""

import argparse
import hashlib
import importlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

from sd_db import connect, upsert_repo, writing
from sd_db.migrate import initialise
from sd_db.testing.wire import hub_only
from sd_db.workflow import StaleItem, WorkflowError
from sd_db.writes import create_item, now
from sd_db.writing import (
    adversarial_brief,
    change_stage,
    checkout,
    cutover_pieces,
    cutover_preview,
    import_piece,
    list_pieces,
    park_piece,
    piece_files,
    piece_for_key,
    piece_state,
    preflight,
    promote,
    readiness,
    reconcile_companion,
    record_adversarial,
    record_gate,
    recover_cutover,
    update_piece_metadata,
    verify_pieces,
)

from tests.clean_env import GIT_ISOLATION

from . import support


class WritingCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / "writing"
        self.piece = "2026/a-piece"
        self.folder = self.repo / "content" / self.piece
        self.folder.mkdir(parents=True)
        self.index = self.folder / "index.md"
        self.index.write_text('---\ntitle: "A piece"\nstatus: review\nupdated: 2026-09-08\npublished: null\n'
                              'published_urls:\n  gdrive: null\nreview_urls:\n  gdocs: null\n---\n\n## Draft\nA claim.\n')
        self.digest = hashlib.sha1("A claim.".encode()).hexdigest()[:12]
        (self.folder / "research.md").write_text(f"<!-- reconciled-with-draft: {self.digest} on 2026-09-08 -->\nSource.\n")
        (self.folder / "fact-check.md").write_text("Full claim ledger.\n")
        (self.folder / "adversarial.md").write_text("Full adversarial report.\n")
        self.path = self.root / "sd.db"
        initialise(self.path)
        self.db = connect(self.path)
        self.addCleanup(self.db.close)
        upsert_repo(self.db, str(self.repo))
        self.item = import_piece(self.db, str(self.repo), self.piece, who="operator")["item"]["id"]

    def gates(self):
        for artifact in ("fact-check", "adversarial"):
            record_gate(self.db, self.item, artifact, verdict="pass", findings=[], reason="Reviewed full report", reviewed_digest=self.digest, who="operator")

    def cutover(self):
        preview = cutover_preview(self.db, str(self.repo))
        return cutover_pieces(self.db, str(self.repo), expected_fingerprint=preview["fingerprint"], who="operator")


class Rewrite(unittest.TestCase):
    """sd:3485. `_rewrite` puts each field's own value on its line, as written."""

    def test_each_changed_field_keeps_its_own_value_and_backslashes_stay_literal(self):
        text = "---\ntitle: Old\nstatus: drafting\npublished_urls:\n  gdrive: null\ntip: none\n---\nBody\n"
        rewritten = writing._rewrite(text, {"title": r"A \1 B", "status": "review", "tip": r"\g<0>",
                                            "published_urls": {"gdrive": "https://example.test/a"}})
        self.assertEqual(rewritten, '---\ntitle: "A \\\\1 B"\nstatus: review\n'
                                    'published_urls:\n  gdrive: "https://example.test/a"\ntip: "\\\\g<0>"\n---\nBody\n')


class PieceFiles(WritingCase):
    def row(self):
        return self.db.execute("SELECT * FROM item WHERE id = ?", (self.item,)).fetchone()

    def test_each_file_gives_its_size_and_an_absent_one_none(self):
        (self.folder / "fact-check.md").unlink()
        found = piece_files(self.row())
        self.assertEqual(sorted(found), ["adversarial.md", "fact-check.md", "index.md", "research.md"])
        self.assertIsNone(found["fact-check.md"])
        self.assertEqual(found["adversarial.md"]["bytes"], len("Full adversarial report.\n"))
        self.assertRegex(found["index.md"]["mtime"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")

    def test_a_report_linked_out_of_the_repository_is_not_listed(self):
        outside = self.root / "outside.md"
        outside.write_text("elsewhere\n")
        (self.folder / "research.md").unlink()
        (self.folder / "research.md").symlink_to(outside)
        self.assertIsNone(piece_files(self.row())["research.md"])


class SharedTransitions(WritingCase):
    def test_backfill_accepts_null_defaults_and_identical_metadata_has_no_churn(self):
        first = update_piece_metadata(self.db, self.item, {
            "published_urls": {"gdrive": None, "blog": None},
            "review_urls": {"gdocs_digest": None},
        }, who="operator")
        second = update_piece_metadata(self.db, self.item, {
            "published_urls": {"gdrive": None, "blog": None},
            "review_urls": {"gdocs_digest": None},
        }, who="operator")
        self.assertEqual(first, second)

    def title_notes(self):
        return [row[0] for row in self.db.execute(
            "SELECT body FROM note WHERE item = ? AND body LIKE 'Title changed%' ORDER BY id", (self.item,))]

    def test_a_title_change_reaches_the_row_the_file_and_the_history(self):
        """sd:2368: the title was not editable metadata. A file-owned piece
        carries it in the frontmatter, so the file and the row move together
        and verification still matches them; the note keeps the old title."""
        state = update_piece_metadata(self.db, self.item, {"title": "A # better: piece"}, who="operator")
        self.assertEqual(state["item"]["title"], "A # better: piece")
        self.assertEqual(state["writing"]["metadata"]["title"], "A # better: piece")
        self.assertIn('title: "A # better: piece"\n', self.index.read_text())
        self.assertTrue(verify_pieces(self.db, str(self.repo))["ok"])
        self.assertEqual(self.title_notes(), ["Title changed from 'A piece' to 'A # better: piece' by operator"])
        # The same title again is no change and writes no note.
        self.assertEqual(update_piece_metadata(self.db, self.item, {"title": "A # better: piece"}, who="operator"), state)
        self.assertEqual(len(self.title_notes()), 1)

    def test_the_piece_state_names_the_headline_hash_a_fact_check_stamps(self):
        """Lane review of build/sd-3065: a headline edit leaves index.md as it was, so a stale copied Refresh
        fact-check still matched the file and replaced the current report. The skill compares the stamp's
        `title=` with this hash before it writes, so it must follow the headline shown now."""
        before = piece_state(self.db, self.item)["writing"]["gates"]["title_sha256"]
        self.assertRegex(before, "^[0-9a-f]{64}$")
        update_piece_metadata(self.db, self.item, {"title": "Another headline"}, who="operator")
        self.assertNotEqual(piece_state(self.db, self.item)["writing"]["gates"]["title_sha256"], before)

    def test_a_blank_or_multiline_title_is_refused_and_writes_nothing(self):
        before, source = piece_state(self.db, self.item), self.index.read_bytes()
        for bad in ("", "   ", None, 7, "two\nlines", "tab\tinside"):
            with self.subTest(title=bad), self.assertRaises(WorkflowError):
                update_piece_metadata(self.db, self.item, {"title": bad}, who="operator")
        self.assertEqual(piece_state(self.db, self.item), before)
        self.assertEqual(self.index.read_bytes(), source)

    def test_an_unknown_url_destination_is_refused_and_writes_nothing(self):
        """sd:3485: the check inside the write names the allowed destinations."""
        before, source = piece_state(self.db, self.item), self.index.read_bytes()
        for key in ("published_urls", "review_urls"):
            with self.subTest(key=key), self.assertRaisesRegex(WorkflowError, f"unknown {key} destination elsewhere"):
                update_piece_metadata(self.db, self.item, {key: {"elsewhere": "https://example.test/a"}}, who="operator")
        self.assertEqual(piece_state(self.db, self.item), before)
        self.assertEqual(self.index.read_bytes(), source)

    def test_gate_recording_requires_the_actual_reviewed_digest_and_deduplicates(self):
        before = piece_state(self.db, self.item)
        with self.assertRaisesRegex(WorkflowError, "reviewed draft"):
            record_gate(self.db, self.item, "fact-check", verdict="pass", findings=[], reason="Reviewed", who="operator")
        self.assertEqual(piece_state(self.db, self.item), before)
        first = record_gate(self.db, self.item, "fact-check", verdict="pass", findings=[], reason="Reviewed", reviewed_digest=self.digest, who="operator")
        self.assertEqual(record_gate(self.db, self.item, "fact-check", verdict="pass", findings=[], reason="Reviewed", reviewed_digest=self.digest, who="operator"), first)
        (self.folder / "fact-check.md").write_text("<!-- reconciled-with-draft: 000000000000 on 2026-09-08 -->\nOld report")
        with self.assertRaisesRegex(WorkflowError, "stale"):
            record_gate(self.db, self.item, "fact-check", verdict="pass", findings=[], reason="Reviewed", reviewed_digest=self.digest, who="operator")

    def test_readiness_reports_problems_before_ready_and_document_matches_checked_draft(self):
        self.assertFalse(readiness(self.db, self.item)["ok"])
        self.index.write_text(self.index.read_text().replace("A claim.", "Current uncommitted prose."))
        state = piece_state(self.db, self.item)
        self.assertIn("Current uncommitted prose", state["writing"]["document"])
        self.assertFalse(state["writing"]["gates"]["ok"])

    def test_template_comments_quoted_hashes_and_quoted_commas_survive_import(self):
        source = self.index.read_text().replace('title: "A piece"', 'title: "A # piece"')
        source = source.replace("published_urls:", "published_urls: # actual targets")
        source = source.replace("published: null", "published: null # unknown date")
        source = source.replace("review_urls:", 'tip: null # not attached\ncustom: ["a,b", "c"]\nreview_urls:')
        self.index.write_text(source)
        state = import_piece(self.db, str(self.repo), self.piece, who="operator")
        metadata = state["writing"]["metadata"]
        self.assertEqual(metadata["title"], "A # piece")
        self.assertIsNone(metadata["tip"])
        self.assertEqual(metadata["custom"], ["a,b", "c"])
        self.assertTrue(verify_pieces(self.db, str(self.repo))["ok"])

    def test_dashboard_cannot_use_file_owner_as_a_write_bypass(self):
        before = self.index.read_bytes()
        with self.assertRaisesRegex(WorkflowError, "ownership"):
            change_stage(self.db, self.item, "drafting", correct=True, reason="Correction", require_row=True, who="operator")
        with self.assertRaisesRegex(WorkflowError, "ownership"):
            park_piece(self.db, self.item, require_row=True, who="operator")
        self.assertFalse(piece_state(self.db, self.item)["writing"]["parked"])
        self.assertEqual(self.index.read_bytes(), before)

    def test_import_is_idempotent_and_piece_identity_unique(self):
        again = import_piece(self.db, str(self.repo), self.piece, who="operator")
        self.assertEqual(again["item"]["id"], self.item)
        self.assertEqual(len(list_pieces(self.db, str(self.repo))), 1)
        self.assertEqual(piece_for_key(self.db, str(self.repo), self.piece)["id"], self.item)

    def test_ready_needs_current_explicit_gate_results(self):
        with self.assertRaisesRegex(WorkflowError, "gate|review"):
            change_stage(self.db, self.item, "ready", who="operator")
        self.gates()
        state = change_stage(self.db, self.item, "ready", who="operator")
        self.assertEqual((state["item"]["stage"], state["item"]["status"]), ("ready", "ready_to_send"))
        self.assertEqual(state["item"]["ready_digest"], self.digest)
        self.assertIn("status: ready", self.index.read_text())

    def index_hashes(self):
        gates = json.loads(piece_state(self.db, self.item)["item"]["fields"])["writing_gates"]
        return {name: gates[name].get("index_sha256") for name in ("fact-check", "adversarial")}

    def attest(self, data=None):
        """Stamp both reports with the draft digest and the index.md bytes their reviewer read."""
        seen = hashlib.sha256(self.index.read_bytes() if data is None else data).hexdigest()
        for name in ("fact-check", "adversarial"):
            (self.folder / f"{name}.md").write_text(
                f"<!-- reconciled-with-draft: {self.digest} on 2026-09-08 gen=0 index={seen} -->\nReport.\n")
        return seen

    def test_an_unattested_gate_certifies_no_index_bytes(self):
        """sd:10719. A report that names no index bytes leaves the gate without index_sha256."""
        self.index.write_text(self.index.read_text().replace("A claim.", "A\n\nclaim."))
        self.gates()
        self.assertEqual(self.index_hashes(), {"fact-check": None, "adversarial": None})

    def test_a_gate_refuses_a_layout_edit_after_the_attested_review(self):
        """sd:10719. The digest ignores whitespace; a stamp for other index.md bytes is refused."""
        self.attest()
        self.index.write_text(self.index.read_text().replace("A claim.", "A\n\nclaim."))
        self.assertEqual(piece_state(self.db, self.item)["writing"]["gates"]["digest"], self.digest)
        before = piece_state(self.db, self.item)
        with self.assertRaisesRegex(WorkflowError, "index.md bytes"):
            self.gates()
        self.assertEqual(piece_state(self.db, self.item), before)

    def test_a_layout_edit_after_the_gates_refuses_publication(self):
        """sd:10719. A gate bound to index bytes goes stale once they move, though the digest ignores whitespace."""
        self.attest()
        self.gates()
        change_stage(self.db, self.item, "ready", who="operator")
        self.assertTrue(readiness(self.db, self.item)["ok"])
        self.index.write_text(self.index.read_text().replace("A claim.", "A\n\nclaim."))
        with self.assertRaisesRegex(WorkflowError, "adversarial index.md changed after its gate record"):
            writing.preflight(self.db, self.item)

    def test_a_malformed_index_attestation_is_refused(self):
        (self.folder / "fact-check.md").write_text(
            f"<!-- reconciled-with-draft: {self.digest} on 2026-09-08 gen=0 index=abc -->\nReport.\n")
        with self.assertRaisesRegex(WorkflowError, "index"):
            record_gate(self.db, self.item, "fact-check", verdict="pass", findings=[], reason="Reviewed", who="operator")

    def test_an_attested_gate_binds_the_bytes_its_reviewer_read(self):
        seen = self.attest()
        self.gates()
        self.assertEqual(self.index_hashes(), {"fact-check": seen, "adversarial": seen})

    def test_a_gate_refuses_a_report_stamped_for_an_earlier_generation(self):
        """sd:12140 review: a stage correction starts a new gate generation. A report whose stamp names an earlier
        one reviewed the draft before that correction, so recording it would satisfy the new generation."""
        self.attest()
        self.gates()
        change_stage(self.db, self.item, "ready", who="operator")
        change_stage(self.db, self.item, "drafting", correct=True, reason="Research changed", who="operator")
        change_stage(self.db, self.item, "review", who="operator")
        self.attest()  # the current index.md bytes, still stamped gen=0
        for artifact in ("fact-check", "adversarial"):
            before = piece_state(self.db, self.item)
            with self.assertRaisesRegex(WorkflowError, "generation 0, the piece is at 1"):
                record_gate(self.db, self.item, artifact, verdict="pass", findings=[], reason="Reviewed",
                            reviewed_digest=self.digest, who="operator")
            self.assertEqual(piece_state(self.db, self.item), before)
        # Restamped at the current generation, the same report records.
        seen = hashlib.sha256(self.index.read_bytes()).hexdigest()
        for name in ("fact-check", "adversarial"):
            (self.folder / f"{name}.md").write_text(
                f"<!-- reconciled-with-draft: {self.digest} on 2026-09-08 gen=1 index={seen} -->\nReport.\n")
        self.gates()

    def test_a_gate_refuses_an_unreadable_generation_stamp(self):
        """A `gen=` of no digits, or past 18 of them, names no generation; it is refused, never read as current."""
        for value in ("x", "9" * 5000):
            (self.folder / "fact-check.md").write_text(
                f"<!-- reconciled-with-draft: {self.digest} on 2026-09-08 gen={value} -->\nReport.\n")
            with self.assertRaisesRegex(WorkflowError, "generation"):
                record_gate(self.db, self.item, "fact-check", verdict="pass", findings=[], reason="Reviewed",
                            reviewed_digest=self.digest, who="operator")

    def test_the_packs_own_frontmatter_rewrites_carry_the_index_hash(self):
        """sd:10719. A file-owned ready or metadata rewrite moves index.md bytes; the gate hash follows."""
        self.attest()
        self.gates()
        change_stage(self.db, self.item, "ready", who="operator")
        self.assertEqual(set(self.index_hashes().values()), {hashlib.sha256(self.index.read_bytes()).hexdigest()})
        update_piece_metadata(self.db, self.item, {"review_urls": {"gdocs": "https://example.test/d"}}, who="operator")
        self.assertEqual(set(self.index_hashes().values()), {hashlib.sha256(self.index.read_bytes()).hexdigest()})

    def test_a_headline_edit_stales_the_gate_whoever_owns_the_piece(self):
        """sd:10719. After cutover a title lives in the row, so no index.md byte moves: the gate must still go stale."""
        for owner in ("file", "file-unattested", "row"):
            with self.subTest(owner=owner):
                if owner != "file-unattested":
                    self.attest()
                if owner == "row":
                    self.cutover()
                    self.attest()
                self.gates()
                self.assertEqual(readiness(self.db, self.item)["problems"], [])
                before = self.index.read_bytes()
                update_piece_metadata(self.db, self.item, {"title": f"Renamed under {owner}"}, who="operator")
                if owner == "row":
                    self.assertEqual(self.index.read_bytes(), before)
                problems = readiness(self.db, self.item)["problems"]
                for name in ("fact-check", "adversarial"):
                    self.assertIn(f"{name} headline changed after its gate record; review it as shown", problems)
                with self.assertRaisesRegex(WorkflowError, "headline changed"):
                    change_stage(self.db, self.item, "ready", who="operator")
                # The next owner starts from reports with no attestation.
                (self.folder / "fact-check.md").write_text("Full claim ledger.\n")
                (self.folder / "adversarial.md").write_text("Full adversarial report.\n")

    def test_a_tip_keeps_its_own_approval_and_leaves_the_gate_current(self):
        """sd:10719. A tip is a row with its own approval, attached to a ready piece: the piece's gates stand."""
        for owner in ("file", "row"):
            with self.subTest(owner=owner):
                self.attest()
                if owner == "row":
                    self.cutover()
                    self.attest()
                self.gates()
                update_piece_metadata(self.db, self.item, {"tip": f"A tip under {owner}"}, who="operator")
                self.assertEqual(readiness(self.db, self.item)["problems"], [])

    def test_a_gate_recorded_before_the_headline_hash_still_passes(self):
        self.gates()
        fields = json.loads(piece_state(self.db, self.item)["item"]["fields"])
        for gate in fields["writing_gates"].values():
            del gate["title_sha256"]
        writing.set_item_fields(self.db, self.item, fields=fields)
        update_piece_metadata(self.db, self.item, {"title": "A renamed piece"}, who="operator")
        self.assertEqual(readiness(self.db, self.item)["problems"], [])

    def test_after_cutover_a_gate_without_the_headline_hash_cannot_authorize(self):
        """sd:10719. After cutover no index.md byte holds the headline: a legacy gate cannot say which it reviewed."""
        self.gates()
        self.cutover()
        fields = json.loads(piece_state(self.db, self.item)["item"]["fields"])
        for gate in fields["writing_gates"].values():
            gate.pop("title_sha256")
            gate.pop("index_sha256", None)
        writing.set_item_fields(self.db, self.item, fields=fields)
        update_piece_metadata(self.db, self.item, {"title": "A renamed piece"}, who="operator")
        problems = readiness(self.db, self.item)["problems"]
        for name in ("fact-check", "adversarial"):
            self.assertIn(f"{name} gate names no headline; record it again for the piece as shown", problems)
        with self.assertRaisesRegex(WorkflowError, "names no headline"):
            change_stage(self.db, self.item, "ready", who="operator")
        self.gates()
        self.assertEqual(readiness(self.db, self.item)["problems"], [])

    def test_an_unchanged_report_cannot_certify_a_headline_it_never_reviewed(self):
        """sd:10719. Re-recording the same report after a rename would bind the new headline to the old review."""
        for owner in ("file", "row"):
            with self.subTest(owner=owner):
                if owner == "row":
                    self.cutover()
                self.gates()
                update_piece_metadata(self.db, self.item, {"title": f"Renamed under {owner}"}, who="operator")
                with self.assertRaisesRegex(WorkflowError, "reviewed another headline"):
                    self.gates()
                self.assertIn("fact-check headline changed after its gate record; review it as shown",
                              readiness(self.db, self.item)["problems"])
                for name in ("fact-check", "adversarial"):
                    (self.folder / f"{name}.md").write_text(f"Report reviewed as {owner}.\n")
                self.gates()
                self.assertEqual(readiness(self.db, self.item)["problems"], [])

    def test_cutover_keeps_a_passing_gate_current(self):
        """sd:10719. Cutover drops status and published from index.md; the gate hash follows the pack's rewrite."""
        self.attest()
        self.gates()
        self.assertTrue(readiness(self.db, self.item)["ok"])
        self.cutover()
        self.assertNotIn("status:", self.index.read_text())
        self.assertEqual(set(self.index_hashes().values()), {hashlib.sha256(self.index.read_bytes()).hexdigest()})
        self.assertEqual(readiness(self.db, self.item)["problems"], [])

    def test_a_gate_after_the_packs_rewrite_asks_for_a_fresh_review(self):
        """sd:10719. A stamp names the bytes before a title rewrite: the gate refuses, never certifies, the new ones."""
        self.attest()
        update_piece_metadata(self.db, self.item, {"title": "A renamed piece"}, who="operator")
        with self.assertRaisesRegex(WorkflowError, "index.md bytes changed after the review"):
            self.gates()
        self.attest()
        self.gates()
        self.assertEqual(set(self.index_hashes().values()), {hashlib.sha256(self.index.read_bytes()).hexdigest()})

    def test_a_rewrite_leaves_a_hash_for_other_bytes_alone(self):
        """sd:10719. A gate hash for bytes edited by hand after the gate stays stale through a rewrite."""
        self.attest()
        self.gates()
        self.index.write_text(self.index.read_text().replace("A claim.", "A\nclaim."))
        stale = self.index_hashes()
        update_piece_metadata(self.db, self.item, {"title": "A renamed piece"}, who="operator")
        self.assertEqual(self.index_hashes(), stale)

    def test_ready_refuses_failed_or_unresolved_reviews(self):
        self.gates()
        record_gate(self.db, self.item, "adversarial", verdict="pass",
                    findings=[{"id": "A1", "confidence": "CERTAIN", "disposition": "open"}], reason="Unresolved issue", reviewed_digest=self.digest, who="operator")
        with self.assertRaisesRegex(WorkflowError, "A1"):
            change_stage(self.db, self.item, "ready", who="operator")
        record_gate(self.db, self.item, "adversarial", verdict="pass",
                    findings=[{"id": "A1", "confidence": "CERTAIN", "disposition": "rebutted", "evidence": "Source explains it"}], reason="Verified source", reviewed_digest=self.digest, who="operator")
        record_gate(self.db, self.item, "fact-check", verdict="fail", findings=[], reason="NO verdict", reviewed_digest=self.digest, who="operator")
        with self.assertRaisesRegex(WorkflowError, "fact-check"):
            change_stage(self.db, self.item, "ready", who="operator")

    def test_report_or_draft_edits_invalidate_gate_results(self):
        self.gates()
        (self.folder / "fact-check.md").write_text("New findings")
        with self.assertRaisesRegex(WorkflowError, "changed|stale"):
            change_stage(self.db, self.item, "ready", who="operator")
        self.gates()
        self.index.write_text(self.index.read_text().replace("A claim.", "A revised claim."))
        with self.assertRaises(WorkflowError):
            change_stage(self.db, self.item, "ready", who="operator")

    def test_correction_is_human_owned_and_invalidates_prior_generation(self):
        self.gates()
        change_stage(self.db, self.item, "ready", who="operator")
        with self.assertRaises(WorkflowError):
            change_stage(self.db, self.item, "drafting", actor="session", correct=True, reason="Correction", who="operator")
        with self.assertRaises(WorkflowError):
            change_stage(self.db, self.item, "drafting", correct=True, who="operator")
        state = change_stage(self.db, self.item, "drafting", correct=True, reason="Research changed", who="operator")
        self.assertEqual(state["item"]["gate_generation"], 1)
        self.assertIsNone(state["item"]["ready_digest"])
        change_stage(self.db, self.item, "review", who="operator")
        with self.assertRaises(WorkflowError):
            change_stage(self.db, self.item, "ready", who="operator")

    def test_publication_requires_ready_digest_confirmation_and_actual_url(self):
        self.gates()
        change_stage(self.db, self.item, "ready", who="operator")
        with self.assertRaises(WorkflowError):
            change_stage(self.db, self.item, "published", who="operator")
        with self.assertRaises(WorkflowError):
            change_stage(self.db, self.item, "published", confirmed=True, who="operator")
        update_piece_metadata(self.db, self.item, {"published_urls": {"gdrive": "https://docs.google.com/document/d/actual"}}, who="operator")
        with self.assertRaisesRegex(WorkflowError, "verified claim"):
            change_stage(self.db, self.item, "published", confirmed=True, who="operator")
        self.assertEqual(piece_state(self.db, self.item)["writing"]["metadata"]["publication_url_provenance"]["gdrive"]["kind"], "manual-unverified")
        update_piece_metadata(self.db, self.item, {"published_urls": {"blog": "https://blog.example.com/actual"}}, who="operator")
        state = change_stage(self.db, self.item, "published", confirmed=True, who="operator")
        self.assertEqual(state["writing"]["metadata"]["publication_confirmation"]["kind"], "manual-acknowledgement")
        self.assertEqual(state["item"]["status"], "done")
        self.assertTrue(state["item"]["shipped_at"])

    def test_preflight_rechecks_after_ready(self):
        self.gates()
        change_stage(self.db, self.item, "ready", who="operator")
        self.assertTrue(preflight(self.db, self.item)["writing"]["gates"]["ok"])
        self.index.write_text(self.index.read_text().replace("A claim.", "Changed."))
        with self.assertRaises(WorkflowError):
            preflight(self.db, self.item)


class Cutover(WritingCase):
    @hub_only
    def test_registration_after_cutover_retires_new_template_bookkeeping_once(self):
        self.cutover()
        new = self.repo / "content/2026/new/index.md"
        new.parent.mkdir(parents=True)
        original = b'---\ntitle: New piece\nstatus: idea\npublished: null\n---\n\n## Draft\nFuture prose.\n'
        new.write_bytes(original)
        result = import_piece(self.db, str(self.repo), "2026/new", who="operator")
        self.assertEqual(result["item"]["stage"], "accepted")
        self.assertNotIn(b"status:", new.read_bytes())
        self.assertIn(b"Future prose", new.read_bytes())
        self.assertTrue(verify_pieces(self.db, str(self.repo))["ok"])
        self.assertEqual(json.loads(result["item"]["body"])["source"].encode(), original)

    def test_duplicate_piece_keys_are_enforced_by_the_database(self):
        import sqlite3
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute("INSERT INTO item(kind,repo,piece,title,status,created_at,updated_at) VALUES('idea',?,?,?,'planning','','')",
                            (str(self.repo), self.piece, "Duplicate"))

    def test_verification_reports_metadata_and_body_loss_with_actual_row_count(self):
        self.db.execute("UPDATE item SET fields = '{}', body = '{}' WHERE id = ?", (self.item,))
        report = verify_pieces(self.db, str(self.repo))
        self.assertFalse(report["ok"])
        self.assertEqual(report["rows"], 1)
        self.assertTrue(any("metadata" in difference for difference in report["differences"]))
        self.assertTrue(any("body" in difference for difference in report["differences"]))

    @hub_only
    def test_killed_cutover_restores_from_durable_journal(self):
        before = self.index.read_bytes()
        script = """import os, sys
from sd_db import connect
from sd_db import writing
c = connect(sys.argv[1])
p = writing.cutover_preview(c, sys.argv[2])
writing._write_marker = lambda repo: os._exit(86)
writing.cutover_pieces(c, sys.argv[2], expected_fingerprint=p['fingerprint'], who='operator')
"""
        package = support.LIB
        result = subprocess.run([sys.executable, "-c", script, str(self.path), str(self.repo)],
                                env={**os.environ, "PYTHONPATH": str(package)}, capture_output=True, text=True)
        self.assertEqual(result.returncode, 86, result.stderr)
        self.assertNotEqual(self.index.read_bytes(), before)
        with self.assertRaisesRegex(WorkflowError, "unfinished"):
            cutover_preview(self.db, str(self.repo))
        recovered = recover_cutover(self.db, str(self.repo), who="operator")
        self.assertEqual(recovered["recovered"], "rolled_back")
        self.assertEqual(self.index.read_bytes(), before)
        self.assertEqual(piece_state(self.db, self.item)["writing"]["owner"], "file")

    @hub_only
    def test_failed_cutover_preserves_concurrent_edit_and_names_recovery_backup(self):
        preview = cutover_preview(self.db, str(self.repo))
        changed = b"Concurrent user edit\n"

        def concurrent_change(repo):
            self.index.write_bytes(changed)
            raise OSError("stop")

        with patch("sd_db.writing._write_marker", side_effect=concurrent_change):
            with self.assertRaisesRegex(WorkflowError, "preserved concurrent edits.*backup"):
                cutover_pieces(self.db, str(self.repo), expected_fingerprint=preview["fingerprint"], who="operator")
        self.assertEqual(self.index.read_bytes(), changed)

    @hub_only
    def test_cutover_records_verified_authority_receipt(self):
        self.cutover()
        receipt = self.db.execute("SELECT * FROM state WHERE kind='verified' AND key=?", (f"{self.repo}:pieces_source",)).fetchone()
        self.assertIsNotNone(receipt)
        self.assertTrue(receipt["resolved_at"])
        self.assertEqual(json.loads(receipt["body"])["rows"], 1)

    @hub_only
    def test_retired_status_and_metadata_edits_leave_all_source_bytes_unchanged(self):
        self.gates()
        change_stage(self.db, self.item, "ready", who="operator")
        self.cutover()
        before = {path.relative_to(self.repo): path.read_bytes() for path in self.repo.rglob("*") if path.is_file()}
        update_piece_metadata(self.db, self.item, {"tip": "Approved tip", "review_urls": {"gdocs": "https://docs.google.com/document/d/review"},
                                                 "published_urls": {"blog": "https://blog.example.com/live"}}, who="operator")
        renamed = update_piece_metadata(self.db, self.item, {"title": "Row-owned title"}, who="operator")
        self.assertEqual(renamed["item"]["title"], "Row-owned title")
        # sd:10719. The gates answered for the old headline: publishing the new one needs them recorded again.
        with self.assertRaisesRegex(WorkflowError, "headline changed after its gate record"):
            change_stage(self.db, self.item, "published", confirmed=True, who="operator")
        # The same reports cannot answer for the new headline: a fresh review writes new ones.
        with self.assertRaisesRegex(WorkflowError, "reviewed another headline"):
            self.gates()
        for name in ("fact-check", "adversarial"):
            report = self.folder / f"{name}.md"
            report.write_text("Report on the row-owned title.\n")
            before[report.relative_to(self.repo)] = report.read_bytes()
        self.gates()
        change_stage(self.db, self.item, "published", confirmed=True, who="operator")
        after = {path.relative_to(self.repo): path.read_bytes() for path in self.repo.rglob("*") if path.is_file()}
        self.assertEqual(after, before)
        self.assertTrue(verify_pieces(self.db, str(self.repo))["ok"])

    @hub_only
    def test_preview_writes_nothing_and_cutover_status_writes_only_database(self):
        before = self.index.read_bytes()
        state = piece_state(self.db, self.item)
        preview = cutover_preview(self.db, str(self.repo))
        self.assertEqual(self.index.read_bytes(), before)
        self.assertEqual(piece_state(self.db, self.item), state)
        result = cutover_pieces(self.db, str(self.repo), expected_fingerprint=preview["fingerprint"], who="operator")
        self.assertTrue(result["ok"])
        retired = self.index.read_bytes()
        self.assertNotIn(b"status:", retired)
        self.assertIn(b"A claim.", retired)
        change_stage(self.db, self.item, "drafting", correct=True, reason="Rework", who="operator")
        self.assertEqual(self.index.read_bytes(), retired)
        self.assertTrue(verify_pieces(self.db, str(self.repo))["ok"])

    @hub_only
    def test_cutover_refuses_changed_files_without_changing_row_owner(self):
        preview = cutover_preview(self.db, str(self.repo))
        self.index.write_text(self.index.read_text() + "Changed after preview\n")
        with self.assertRaises(StaleItem):
            cutover_pieces(self.db, str(self.repo), expected_fingerprint=preview["fingerprint"], who="operator")
        self.assertEqual(piece_state(self.db, self.item)["writing"]["owner"], "file")

    @hub_only
    def test_cutover_failure_restores_exact_files_and_database(self):
        before = self.index.read_bytes()
        preview = cutover_preview(self.db, str(self.repo))
        with patch("sd_db.writing._write_marker", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                cutover_pieces(self.db, str(self.repo), expected_fingerprint=preview["fingerprint"], who="operator")
        self.assertEqual(self.index.read_bytes(), before)
        self.assertEqual(piece_state(self.db, self.item)["writing"]["owner"], "file")

    @hub_only
    def test_row_owner_import_never_overwrites_current_database_stage(self):
        self.cutover()
        change_stage(self.db, self.item, "drafting", correct=True, reason="Rework", who="operator")
        with self.assertRaises(WorkflowError):
            import_piece(self.db, str(self.repo), self.piece, who="operator")
        self.assertEqual(piece_state(self.db, self.item)["item"]["stage"], "drafting")

    @hub_only
    def test_parked_pieces_are_preserved_and_excluded_from_default_list(self):
        parked = self.repo / "content-parked/2026/parked/index.md"
        parked.parent.mkdir(parents=True)
        parked.write_bytes(self.index.read_bytes())
        import_piece(self.db, str(self.repo), "2026/parked", path="content-parked/2026/parked/index.md", who="operator")
        self.assertEqual(len(list_pieces(self.db, str(self.repo))), 1)
        self.assertEqual(len(list_pieces(self.db, str(self.repo), include_parked=True)), 2)
        self.cutover()
        self.assertTrue(parked.exists())

    def test_an_import_of_a_parked_piece_to_published_keeps_it_done_and_set_aside(self):
        """Lead review round 2 of build/sd-3003: a done item does not park, so a parked piece its file moves to
        published becomes done with its park mark, and one moved back off published parks again."""
        parked = self.repo / "content-parked/2026/parked/index.md"
        parked.parent.mkdir(parents=True)
        parked.write_bytes(self.index.read_bytes())
        relative = "content-parked/2026/parked/index.md"
        item = import_piece(self.db, str(self.repo), "2026/parked", path=relative, who="operator")["item"]["id"]

        def row():
            return self.db.execute("SELECT * FROM item WHERE id = ?", (item,)).fetchone()

        self.assertEqual(row()["status"], "parked")
        parked.write_text(parked.read_text().replace("status: review", "status: published"))
        import_piece(self.db, str(self.repo), "2026/parked", path=relative, who="operator")
        self.assertEqual((row()["status"], writing.piece_parked(row())), ("done", True))
        parked.write_text(parked.read_text().replace("status: published", "status: review"))
        import_piece(self.db, str(self.repo), "2026/parked", path=relative, who="operator")
        self.assertEqual((row()["status"], writing.piece_parked(row()), "piece_park" in (row()["fields"] or "")),
                         ("parked", True, False))
        self.assertEqual(json.loads(row()["fields"])["park"]["from"], "in_progress")


TEMPLATE = ('---\ntitle: ""\ntype: blog        # blog | research | article\nstatus: idea       # idea | drafting\n'
            'created: YYYY-MM-DD\nupdated: YYYY-MM-DD\npublished: null\npublished_urls:      # filled on publish\n'
            '  gdrive: null\ntags: []\n---\n\n## Notes / angle\n\n## Draft\n')


class Promote(WritingCase):
    """An idea row becomes a piece in place, scaffolded from the repository's template (sd:1994)."""

    def setUp(self):
        super().setUp()
        (self.repo / "templates").mkdir()
        (self.repo / "templates/piece-template.md").write_text(TEMPLATE)
        self.idea = create_item(self.db, kind="idea", title="An idea: Über café!", source="drafts",
                                external_id="Blog Ideas/an-idea.md", body={"text": "The angle."})
        self.year = now()[:4]

    def file(self, slug="an-idea-uber-cafe", root=None):
        return (root or self.repo) / "content" / self.year / slug / "index.md"

    def test_the_idea_row_becomes_the_piece_scaffolded_from_the_template(self):
        state = promote(self.db, self.idea, who="operator")
        row = state["item"]
        self.assertEqual(row["id"], self.idea)
        self.assertEqual(row["piece"], f"{self.year}/an-idea-uber-cafe")
        self.assertEqual((row["stage"], row["status"], row["source"]), ("accepted", "ready", "writing-piece"))
        text = self.file().read_text()
        self.assertIn('title: "An idea: Über café!"\n', text)
        self.assertIn(f"created: {now()[:10]}\n", text)
        self.assertIn("type: blog        # blog | research | article\n", text)
        self.assertIn("---\n\nThe angle.\n\n## Notes / angle\n\n## Draft\n", text)
        origin = json.loads(row["fields"])["promoted_from"]
        self.assertEqual((origin["source"], origin["external_id"], origin["row"]["title"]),
                         ("drafts", "Blog Ideas/an-idea.md", "An idea: Über café!"))
        self.assertTrue(verify_pieces(self.db, str(self.repo))["ok"])

    def test_a_slug_override_names_the_piece(self):
        self.assertEqual(promote(self.db, self.idea, slug="short", who="operator")["item"]["piece"], f"{self.year}/short")
        self.assertTrue(self.file("short").is_file())

    def test_refusals_change_neither_the_row_nor_the_files(self):
        promote(self.db, create_item(self.db, kind="idea", title="Taken"), who="operator")
        taken = self.file("taken").read_bytes()
        parked = self.repo / "content-parked" / self.year / "parked" / "index.md"
        parked.parent.mkdir(parents=True)
        parked.write_text("held\n")
        before = piece_state(self.db, self.item)
        task = create_item(self.db, kind="task", title="Not an idea")
        declined = create_item(self.db, kind="idea", title="Declined", status="done")
        for item, slug, message in ((self.idea, "../escape", "YEAR/SLUG"), (self.idea, "taken", "already"),
                                    (self.idea, "parked", "already"), (task, None, "not an idea"),
                                    (self.item, None, "already"), (declined, None, "done")):
            with self.subTest(slug=slug, message=message), self.assertRaisesRegex(WorkflowError, message):
                promote(self.db, item, slug=slug, who="operator")
        self.assertIsNone(self.db.execute("SELECT piece FROM item WHERE id = ?", (self.idea,)).fetchone()[0])
        self.assertEqual(self.file("taken").read_bytes(), taken)
        self.assertEqual(parked.read_text(), "held\n")
        self.assertEqual(piece_state(self.db, self.item), before)

    def test_a_title_with_no_slug_text_needs_an_explicit_slug(self):
        idea = create_item(self.db, kind="idea", title="???")
        with self.assertRaisesRegex(WorkflowError, "slug"):
            promote(self.db, idea, who="operator")

    def test_a_missing_template_is_refused_by_name(self):
        (self.repo / "templates/piece-template.md").unlink()
        with self.assertRaisesRegex(WorkflowError, "templates/piece-template.md"):
            promote(self.db, self.idea, who="operator")
        self.assertFalse(self.file().parent.exists())

    def test_a_content_folder_linked_out_of_the_repository_is_refused(self):
        outside = self.root / "outside"
        outside.mkdir()
        (self.repo / "content" / self.year).mkdir(exist_ok=True)
        (self.repo / "content" / self.year).rename(outside / self.year)
        (self.repo / "content" / self.year).symlink_to(outside / self.year)
        with self.assertRaisesRegex(WorkflowError, "escapes"):
            promote(self.db, self.idea, who="operator")
        self.assertFalse((outside / self.year / "an-idea-uber-cafe").exists())
        self.assertIsNone(self.db.execute("SELECT piece FROM item WHERE id = ?", (self.idea,)).fetchone()[0])

    def orphan(self, extra=""):
        """The untouched scaffold a promote stopped before its commit leaves, dated another day."""
        text = TEMPLATE.replace('title: ""', 'title: "An idea: Über café!"').replace("YYYY-MM-DD", "2026-01-02").replace(
            "---\n\n", "---\n\nThe angle.\n\n") + extra
        self.file().parent.mkdir(parents=True, exist_ok=True)
        self.file().write_text(text)
        return text

    def test_a_retry_adopts_the_untouched_scaffold_a_stopped_promote_left(self):
        text = self.orphan()
        state = promote(self.db, self.idea, who="operator")
        self.assertEqual(self.file().read_text(), text)
        self.assertEqual(state["writing"]["metadata"]["created"], "2026-01-02")
        self.assertTrue(verify_pieces(self.db, str(self.repo))["ok"])

    def test_an_edited_scaffold_is_not_adopted(self):
        text = self.orphan("Prose someone wrote.\n")
        with self.assertRaisesRegex(WorkflowError, "already exists"):
            promote(self.db, self.idea, who="operator")
        self.assertEqual(self.file().read_text(), text)

    def test_an_untouched_scaffold_with_a_parked_twin_is_not_adopted(self):
        self.orphan()
        parked = self.repo / "content-parked" / self.year / "an-idea-uber-cafe" / "index.md"
        parked.parent.mkdir(parents=True)
        parked.write_text("held\n")
        with self.assertRaisesRegex(WorkflowError, "already exists"):
            promote(self.db, self.idea, who="operator")
        self.assertIsNone(self.db.execute("SELECT piece FROM item WHERE id = ?", (self.idea,)).fetchone()[0])

    def test_an_orphan_index_linked_out_of_the_repository_is_refused(self):
        outside = self.root / "outside.md"
        outside.write_text(TEMPLATE.replace('title: ""', 'title: "An idea: Über café!"').replace("YYYY-MM-DD", "2026-01-02"))
        self.file().parent.mkdir(parents=True)
        self.file().symlink_to(outside)
        with self.assertRaisesRegex(WorkflowError, "already exists"):
            promote(self.db, self.idea, who="operator")
        self.assertIsNone(self.db.execute("SELECT piece FROM item WHERE id = ?", (self.idea,)).fetchone()[0])

    def test_the_idea_prose_survives_a_later_import(self):
        piece = promote(self.db, self.idea, who="operator")["item"]["piece"]
        state = import_piece(self.db, str(self.repo), piece, who="operator")
        self.assertIn("The angle.", state["writing"]["document"])
        self.assertIn("The angle.", json.loads(state["item"]["body"])["source"])

    # sd:2926: every key present, a value of the wrong type.
    def test_an_open_outer_transaction_is_refused(self):
        self.db.execute("BEGIN")
        try:
            with self.assertRaisesRegex(WorkflowError, "own transaction"):
                promote(self.db, self.idea, who="operator")
        finally:
            self.db.execute("ROLLBACK")
        self.assertFalse(self.file().parent.exists())

    def test_a_failure_after_the_scaffold_removes_it_and_keeps_the_row(self):
        with patch("sd_db.writing.piece_state", side_effect=RuntimeError("late")), self.assertRaises(RuntimeError):
            promote(self.db, self.idea, who="operator")
        self.assertFalse(self.file().parent.exists())
        row = self.db.execute("SELECT piece, source FROM item WHERE id = ?", (self.idea,)).fetchone()
        self.assertEqual(tuple(row), (None, "drafts"))

    def test_a_failure_keeps_a_scaffold_another_writer_changed(self):
        def edit_then_fail(*_):
            self.file().write_text(self.file().read_text() + "Prose written meanwhile.\n")
            raise RuntimeError("late")
        with patch("sd_db.writing.piece_state", side_effect=edit_then_fail), self.assertRaises(RuntimeError) as caught:
            promote(self.db, self.idea, who="operator")
        self.assertIn("Prose written meanwhile.", self.file().read_text())
        self.assertIn("changed after the scaffold", caught.exception.__notes__[0])
        self.assertIsNone(self.db.execute("SELECT piece FROM item WHERE id = ?", (self.idea,)).fetchone()[0])

    def test_a_write_that_fails_partway_leaves_no_index_and_a_retry_succeeds(self):
        def partial(path, data, *args, **kwargs):
            with open(path, "w", encoding="utf-8") as stream:
                stream.write(data[:10])
            raise OSError("disk full")
        with patch("pathlib.Path.write_text", partial), \
                patch("sd_db.writing.os.fsync", side_effect=OSError("disk full")), self.assertRaises(OSError):
            promote(self.db, self.idea, who="operator")
        self.assertFalse(self.file().parent.exists())
        self.assertEqual(promote(self.db, self.idea, who="operator")["item"]["piece"], f"{self.year}/an-idea-uber-cafe")
        self.assertIn("The angle.", self.file().read_text())
        umask = os.umask(0)
        os.umask(umask)
        self.assertEqual(self.file().stat().st_mode & 0o777, 0o666 & ~umask)

    def test_the_target_is_the_one_repository_that_registers_pieces(self):
        other = self.root / "other"
        (other / "templates").mkdir(parents=True)
        (other / "templates/piece-template.md").write_text(TEMPLATE)
        upsert_repo(self.db, str(other), pieces_source="row")
        with self.assertRaisesRegex(WorkflowError, "several"):
            promote(self.db, self.idea, who="operator")
        promote(self.db, self.idea, repo=str(other), who="operator")
        self.assertTrue(self.file(root=other).is_file())
        self.assertFalse(self.file().exists())

    def test_no_repository_that_registers_pieces_is_refused(self):
        self.db.execute("UPDATE item SET piece = NULL WHERE id = ?", (self.item,))
        with self.assertRaisesRegex(WorkflowError, "no repository"):
            promote(self.db, self.idea, who="operator")

    @hub_only
    def test_a_row_owned_repository_gets_no_status_bookkeeping(self):
        self.cutover()
        promote(self.db, self.idea, who="operator")
        text = self.file().read_text()
        self.assertNotIn("status:", text)
        self.assertNotIn("published:", text)
        self.assertTrue(verify_pieces(self.db, str(self.repo))["ok"])


SENTENCES = [f"Sentence {n} states one sourced claim about the fixture." for n in range(20)]
REPORT = "# Review\n\n1. A finding. CERTAIN\n2. Another. LIKELY\n\nDoes the central argument survive hostile reading: YES\n"


class ReviewCompanions(WritingCase):
    """The adversarial run, its stamp and the reconcile, moved from the writing pack (sd:3301)."""

    def write_draft(self, sentences, root=None):
        index = (root or self.repo) / "content" / self.piece / "index.md"
        head = index.read_text().split("## Draft", 1)[0]
        index.write_text(head + "## Draft\n\n### The article\n\n" + " ".join(sentences) + "\n")

    def run_review(self, report=REPORT):
        brief = adversarial_brief(self.db, self.item)
        return brief, record_adversarial(self.db, self.item, report, digest=brief["digest"],
                                         record=brief["record"], generation=brief["generation"],
                                         index_sha256=brief["index_sha256"],
                                         title_sha256=brief["title_sha256"])

    def reconcile(self, artifact="adversarial"):
        return reconcile_companion(self.db, self.item, artifact, note="Each finding was checked against the revision.")

    def companions(self):
        return {name: state["state"] for name, state in readiness(self.db, self.item)["companions"].items()}

    def test_the_brief_names_the_draft_research_digest_generation_and_run_record(self):
        self.write_draft(SENTENCES)
        brief = adversarial_brief(self.db, self.item)
        self.assertEqual((brief["draft"], brief["research"], brief["research_exists"]),
                         (f"content/{self.piece}/index.md", f"content/{self.piece}/research.md", True))
        self.assertEqual(brief["root"], str(self.repo.resolve()))
        self.assertEqual(brief["digest"], readiness(self.db, self.item)["digest"])
        self.assertEqual(brief["generation"], 0)
        self.assertRegex(brief["record"], r"^<!-- adversarial-reviewed: words=183 sentences=([0-9a-f]{8},){19}[0-9a-f]{8} -->$")

    def test_the_brief_refuses_a_short_or_missing_draft(self):
        with self.assertRaisesRegex(WorkflowError, "only 2 words under '## Draft'"):
            adversarial_brief(self.db, self.item)
        self.index.write_text(self.index.read_text().split("## Draft", 1)[0])
        with self.assertRaisesRegex(WorkflowError, "no '## Draft' section"):
            adversarial_brief(self.db, self.item)

    def test_a_run_writes_stamp_record_provenance_then_the_report(self):
        self.write_draft(SENTENCES)
        brief, result = self.run_review()
        text = (self.folder / "adversarial.md").read_text()
        lines = text.split("\n\n")
        self.assertRegex(lines[0], rf"^<!-- reconciled-with-draft: {brief['digest']} on \d{{4}}-\d\d-\d\d gen=0 "
                                   rf"index={brief['index_sha256']} title={brief['title_sha256']} -->$")
        self.assertEqual(lines[1], brief["record"])
        self.assertIn("Findings are HYPOTHESES", lines[2])
        self.assertTrue(text.endswith(REPORT))
        self.assertEqual(result["confidence"], {"CERTAIN": 1, "LIKELY": 1, "SPECULATIVE": 0})
        self.assertEqual(result["verdict"], "Does the central argument survive hostile reading: YES")
        self.assertTrue(result["current"])
        self.assertEqual(result["path"], f"content/{self.piece}/adversarial.md")
        self.assertEqual(self.companions()["adversarial"], "current")

    def stamp_line(self):
        return (self.folder / "adversarial.md").read_text().split("\n", 1)[0]

    def attested_run(self, between=lambda: None):
        brief = adversarial_brief(self.db, self.item)
        between()
        return brief, record_adversarial(self.db, self.item, REPORT, digest=brief["digest"], record=brief["record"],
                                         generation=brief["generation"], index_sha256=brief["index_sha256"],
                                         title_sha256=brief["title_sha256"])

    def test_a_run_attests_its_brief_index_bytes(self):
        self.write_draft(SENTENCES)
        brief, result = self.attested_run()
        self.assertEqual(result["index_sha256"], hashlib.sha256(self.index.read_bytes()).hexdigest())
        self.assertRegex(self.stamp_line(), rf" gen=0 index={brief['index_sha256']} title={brief['title_sha256']} -->$")

    def test_a_run_refuses_a_missing_or_malformed_index_hash(self):
        self.write_draft(SENTENCES)
        brief = adversarial_brief(self.db, self.item)
        good = {"index_sha256": brief["index_sha256"], "title_sha256": brief["title_sha256"]}
        for key in good:
            for bad in (None, "abc", 5, good[key].upper()):
                with self.subTest(key=key, bad=bad), self.assertRaisesRegex(WorkflowError, "brief"):
                    record_adversarial(self.db, self.item, REPORT, digest=brief["digest"], record=brief["record"],
                                       generation=brief["generation"], **{**good, key: bad})

    def cli_run(self, during):
        """Run `sd writing adversarial` with codex stubbed; `during(read)` edits disk, and `read()` is the reviewer
        reading the draft path it was handed."""
        with patch.object(sys, "path", [str(Path(__file__).resolve().parents[2] / "bin"), *sys.path]):
            cli = importlib.import_module("sd_writing")
        handed: dict = {}
        read: dict[str, bytes] = {}

        def render(brief):
            handed.update(brief)
            return "prompt"

        def codex(root, prompt, **_):
            self.prompt = prompt
            during(lambda: read.setdefault("bytes", (Path(root) / handed["draft"]).read_bytes()))
            return REPORT
        args = argparse.Namespace(model=None, timeout=60, effort=None)
        with patch.object(cli, "_render", render), patch.object(cli, "_codex", codex), \
                redirect_stderr(io.StringIO()):
            result = cli.adversarial(writing, self.db, self.item, args)
        return result, read["bytes"]

    def adversarial_gate(self, digest):
        return record_gate(self.db, self.item, "adversarial", verdict="pass", findings=[], who="operator",
                           reason="Reviewed full report", reviewed_digest=digest)

    def test_a_run_attests_the_index_bytes_its_reviewer_read(self):
        """sd:10719. A backup restored mid-review must not certify bytes the reviewer never read."""
        self.write_draft(SENTENCES)
        original, stat = self.index.read_bytes(), self.index.stat()

        def relay_then_restore(read):
            self.index.write_text(self.index.read_text().replace(SENTENCES[0] + " ", SENTENCES[0] + "\n\n"))
            read()
            self.index.write_bytes(original)
            os.utime(self.index, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        result, seen = self.cli_run(relay_then_restore)
        self.assertEqual(result["index_sha256"], hashlib.sha256(seen).hexdigest())
        self.adversarial_gate(result["digest"])
        gate = json.loads(piece_state(self.db, self.item)["item"]["fields"])["writing_gates"]["adversarial"]
        self.assertEqual(gate["index_sha256"], hashlib.sha256(seen).hexdigest())

    def test_a_review_cannot_certify_a_headline_its_reviewer_never_saw(self):
        """sd:10719. After cutover the headline is a row, not index.md bytes: the run shows it and attests it."""
        self.write_draft(SENTENCES)
        self.cutover()
        update_piece_metadata(self.db, self.item, {"title": "Row headline: Über café"}, who="operator")
        result, _ = self.cli_run(lambda read: (read(), update_piece_metadata(
            self.db, self.item, {"title": "Renamed mid-review"}, who="operator")))
        self.assertIn('"Row headline: Über café"', self.prompt)
        self.assertFalse(result["current"])
        with self.assertRaisesRegex(WorkflowError, "headline changed after the review"):
            self.adversarial_gate(result["digest"])
        result, _ = self.cli_run(lambda read: read())
        self.assertIn('"Renamed mid-review"', self.prompt)
        self.adversarial_gate(result["digest"])

    def test_a_gate_refuses_a_run_report_that_names_no_headline(self):
        """sd:10719. A run report that lost its `title=` would certify whatever headline the row holds."""
        self.write_draft(SENTENCES)
        brief, _ = self.run_review()
        report = self.folder / "adversarial.md"
        report.write_text(re.sub(r" title=\S+", "", report.read_text(), count=1))
        with self.assertRaisesRegex(WorkflowError, "names no headline"):
            self.adversarial_gate(brief["digest"])

    def test_certify_refuses_index_bytes_other_than_the_reviewer_read(self):
        """sd:10719. A layout edit mid-review leaves disk bytes the reviewer did not read: certify refuses."""
        self.write_draft(SENTENCES)
        def read_then_relay(read):
            read()
            self.index.write_text(self.index.read_text().replace(SENTENCES[0] + " ", SENTENCES[0] + "\n\n"))
        result, seen = self.cli_run(read_then_relay)
        # The prose is the one reviewed, the layout is not: neither the run nor the companion reads as current.
        self.assertFalse(result["current"])
        self.assertEqual(self.companions()["adversarial"], "stale")
        self.assertNotEqual(hashlib.sha256(seen).hexdigest(), hashlib.sha256(self.index.read_bytes()).hexdigest())
        with self.assertRaisesRegex(WorkflowError, "index.md bytes changed after the review"):
            self.adversarial_gate(result["digest"])

    def test_a_reconcile_keeps_an_attestation_for_the_bytes_still_on_disk(self):
        """sd:10719. Reconciling an unchanged file rewrites the stamp; the layout attestation survives."""
        self.write_draft(SENTENCES)
        brief, _ = self.attested_run()
        self.reconcile()
        self.assertRegex(self.stamp_line(), rf" gen=0 index={brief['index_sha256']} title={brief['title_sha256']} -->$")
        self.assertEqual(self.companions()["adversarial"], "current")

    def test_a_reconcile_after_a_layout_edit_cannot_clear_the_gate(self):
        """sd:10719. A reconcile answers for prose: it keeps the run's attestation, so the gate still refuses."""
        self.write_draft(SENTENCES)
        brief, _ = self.attested_run()
        self.index.write_text(self.index.read_text().replace(SENTENCES[0] + " ", SENTENCES[0] + "\n\n"))
        self.reconcile()
        self.assertRegex(self.stamp_line(), rf" index={brief['index_sha256']} title={brief['title_sha256']} -->$")
        with self.assertRaisesRegex(WorkflowError, "index.md bytes changed after the review"):
            record_gate(self.db, self.item, "adversarial", verdict="pass", findings=[], who="operator",
                        reason="Reviewed full report", reviewed_digest=brief["digest"])

    def restamp(self, change):
        report = self.folder / "adversarial.md"
        first, rest = report.read_text().split("\n", 1)
        report.write_text(change(first) + "\n" + rest)

    def test_a_reconcile_refuses_an_attestation_it_cannot_read(self):
        """sd:10719. A malformed or repeated `index=` is refused, never dropped: a drop clears the gate."""
        self.write_draft(SENTENCES)
        brief, _ = self.attested_run()
        seen = brief["index_sha256"]
        bare = f"<!-- reconciled-with-draft: {brief['digest']} on 2026-09-08 gen=0 -->"
        for name, change in (("malformed", lambda line: line.replace(seen, seen[:-1])),
                             ("upper", lambda line: line.replace(seen, seen.upper())),
                             ("repeated", lambda line: line.replace(" -->", f" index={'0' * 64} -->")),
                             ("two lines", lambda line: f"{line}\n{line}")):
            with self.subTest(name):
                self.attested_run()
                self.restamp(change)
                before = (self.folder / "adversarial.md").read_bytes()
                with self.assertRaisesRegex(WorkflowError, "index stamp"):
                    self.reconcile()
                self.assertEqual((self.folder / "adversarial.md").read_bytes(), before)
        # An attestation on a second stamp line is kept, not lost behind a first line that has none.
        self.attested_run()
        self.restamp(lambda line: f"{bare}\n{line}")
        self.reconcile()
        self.assertRegex(self.stamp_line(), rf" index={seen} title=[0-9a-f]{{64}} -->$")

    def test_a_gate_refuses_a_run_report_that_names_no_index_bytes(self):
        """sd:10719. A report the pack's run wrote always attests; one that lost its `index=` certifies nothing."""
        self.write_draft(SENTENCES)
        brief, _ = self.attested_run()
        self.restamp(lambda line: line.replace(f" index={brief['index_sha256']}", ""))
        before = piece_state(self.db, self.item)
        with self.assertRaisesRegex(WorkflowError, "names no index.md bytes"):
            self.adversarial_gate(brief["digest"])
        self.assertEqual(piece_state(self.db, self.item), before)

    def test_a_companion_reads_the_attestation_as_the_gate_does(self):
        """sd:10719. Each report the gate refuses for its layout attestation reads as stale, never current."""
        self.write_draft(SENTENCES)
        brief, _ = self.attested_run()
        self.assertEqual(self.companions()["adversarial"], "current")
        original = (self.folder / "adversarial.md").read_text()
        cases = {"lost": lambda line: line.replace(f" index={brief['index_sha256']}", ""),
                 "other bytes": lambda line: line.replace(brief["index_sha256"], "0" * 64),
                 "two": lambda line: line.replace(" -->", f" index={brief['index_sha256']} -->"),
                 "malformed": lambda line: line.replace(brief["index_sha256"], "abc"),
                 "empty": lambda line: line.replace(brief["index_sha256"], "")}
        for name, edit in cases.items():
            with self.subTest(name):
                (self.folder / "adversarial.md").write_text(original)
                self.restamp(edit)
                with self.assertRaises(WorkflowError):
                    self.adversarial_gate(brief["digest"])
                self.assertEqual(self.companions()["adversarial"], "stale")

    def test_a_gate_refuses_a_stamp_with_two_index_hashes(self):
        self.write_draft(SENTENCES)
        brief, _ = self.attested_run()
        self.restamp(lambda line: line.replace(" -->", f" index={'0' * 64} -->"))
        with self.assertRaisesRegex(WorkflowError, "index stamp"):
            self.adversarial_gate(brief["digest"])

    def test_a_reconcile_after_the_gate_leaves_the_gate_stale(self):
        """sd:10719. The gate binds the report's bytes, so no reconcile changes what a recorded gate attests."""
        self.write_draft(SENTENCES)
        brief, _ = self.attested_run()
        self.adversarial_gate(brief["digest"])
        self.reconcile()
        self.assertIn("adversarial evidence or research changed after its gate record",
                      readiness(self.db, self.item)["problems"])

    def test_a_fresh_run_after_an_applied_fix_keeps_the_ledger(self):
        """sd:10719. A one-sentence fix needs a fresh run for its layout; the run kept no earlier decision."""
        self.write_draft(SENTENCES)
        self.run_review()
        revised = list(SENTENCES)
        revised[0] = "Sentence 0 now hedges its claim about the fixture."
        self.write_draft(revised)
        reconcile_companion(self.db, self.item, "adversarial", note="Finding 1 resolved: sentence 0 hedged.")
        brief, _ = self.run_review("# Second review\n\nDoes the central argument survive hostile reading: YES\n")
        text = (self.folder / "adversarial.md").read_text()
        self.assertIn("## Resolution ledger", text)
        self.assertIn("Finding 1 resolved: sentence 0 hedged.", text)
        self.assertIn("# Second review", text)
        self.assertNotIn("1. A finding. CERTAIN", text)
        self.assertEqual(self.companions()["adversarial"], "current")
        self.adversarial_gate(brief["digest"])
        self.assertNotIn("adversarial evidence or research changed after its gate record",
                         readiness(self.db, self.item)["problems"])
        # A second fresh run keeps the ledger once, not twice.
        self.run_review("# Third review\n")
        self.assertEqual((self.folder / "adversarial.md").read_text().count("Finding 1 resolved"), 1)

    def test_a_draft_changed_during_the_run_leaves_a_stale_report(self):
        self.write_draft(SENTENCES)
        brief = adversarial_brief(self.db, self.item)
        self.write_draft(SENTENCES[:-1])
        result = record_adversarial(self.db, self.item, REPORT, digest=brief["digest"], record=brief["record"],
                                    generation=brief["generation"], index_sha256=brief["index_sha256"],
                                         title_sha256=brief["title_sha256"])
        self.assertFalse(result["current"])
        self.assertEqual(self.companions()["adversarial"], "stale")

    def test_an_empty_report_writes_nothing(self):
        self.write_draft(SENTENCES)
        before = (self.folder / "adversarial.md").read_bytes()
        brief = adversarial_brief(self.db, self.item)
        with self.assertRaisesRegex(WorkflowError, "no report"):
            record_adversarial(self.db, self.item, "  \n", digest=brief["digest"], record=brief["record"],
                               generation=brief["generation"], index_sha256=brief["index_sha256"],
                                         title_sha256=brief["title_sha256"])
        self.assertEqual((self.folder / "adversarial.md").read_bytes(), before)

    def test_companion_states_are_missing_unstamped_current_or_stale(self):
        self.assertEqual(self.companions(), {"adversarial": "unstamped", "research": "current"})
        (self.folder / "adversarial.md").unlink()
        self.write_draft(SENTENCES)
        self.assertEqual(self.companions(), {"adversarial": "missing", "research": "stale"})

    def test_reconcile_refuses_a_rewrite_the_run_never_read(self):
        """sd:2025: a reconcile stamped a large rewrite reviewed, and the gate then accepted it."""
        self.write_draft(SENTENCES)
        self.run_review()
        self.write_draft([s.replace("sourced", "rewritten") if n % 2 else s for n, s in enumerate(SENTENCES)])
        before = (self.folder / "adversarial.md").read_bytes()
        # 183 words read (the heading joins sentence 0); 10 sentences of 9 words are new.
        with self.assertRaisesRegex(WorkflowError, "49% of the draft is prose the last run did not read"):
            self.reconcile()
        self.assertEqual((self.folder / "adversarial.md").read_bytes(), before)

    def test_reconcile_allows_a_small_revision_and_counts_cumulatively(self):
        self.write_draft(SENTENCES)
        self.run_review()
        revised = list(SENTENCES)
        revised[0] = "Sentence 0 now hedges its claim about the fixture."
        self.write_draft(revised)
        result = self.reconcile()
        self.assertEqual((result["was"]["state"], result["digest"]), ("stale", readiness(self.db, self.item)["digest"]))
        text = (self.folder / "adversarial.md").read_text()
        self.assertIn("<!-- adversarial-reviewed: words=", text)
        self.assertIn("## Resolution ledger", text)
        self.assertTrue(text.endswith("Each finding was checked against the revision.\n"))
        # The run attested other index.md bytes, and a reconcile keeps that attestation, so the report reads as
        # stale, as the gate on it refuses: only a fresh run answers the edited file (sd:10719).
        self.assertEqual(self.companions()["adversarial"], "stale")
        # 36 more words against the reconcile, 20%, but 48 against the run: 26% of 183.
        revised[1:5] = [s.replace("sourced", "revised") for s in revised[1:5]]
        self.write_draft(revised)
        with self.assertRaisesRegex(WorkflowError, "26% of the draft"):
            self.reconcile()

    def test_reconcile_counts_reordered_sentences_as_unread(self):
        self.write_draft(SENTENCES)
        self.run_review()
        self.write_draft(list(reversed(SENTENCES)))
        with self.assertRaisesRegex(WorkflowError, "of the draft is prose the last run did not read"):
            self.reconcile()

    def test_reconcile_without_a_run_record_reads_the_committed_draft(self):
        env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
               "GIT_COMMITTER_EMAIL": "t@t", **GIT_ISOLATION}

        def commit(message):
            for args in (["add", "-A"], ["commit", "-q", "-m", message]):
                subprocess.run(["git", *args], cwd=self.repo, env=env, check=True, capture_output=True)

        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=self.repo, env=env, check=True, capture_output=True)
        self.write_draft(SENTENCES)
        digest = readiness(self.db, self.item)["digest"]
        report = self.folder / "adversarial.md"
        report.write_text(f"<!-- reconciled-with-draft: {digest} on 2026-09-08 -->\n\n# Old review\n")
        revised = list(SENTENCES)
        revised[0] = "Sentence 0 now hedges its claim about the fixture."
        self.write_draft(revised)
        with self.assertRaisesRegex(WorkflowError, "cannot tell how much of the draft the last run read"):
            self.reconcile()
        self.write_draft(SENTENCES)
        commit("reviewed draft")
        self.write_draft(revised)
        self.reconcile()
        # The reconcile keeps the recovered record, so the next one still measures against
        # the reviewed draft, not against the committed draft the new stamp names.
        self.assertIn("<!-- adversarial-reviewed: words=", report.read_text())
        commit("reconciled draft")
        revised[1:5] = [s.replace("sourced", "revised") for s in revised[1:5]]
        self.write_draft(revised)
        with self.assertRaisesRegex(WorkflowError, "26% of the draft"):
            self.reconcile()

    def test_a_research_generation_past_the_int_digit_limit_is_an_earlier_generation(self):
        """pack sd:7242 review: int() refuses a digit string past 4,300 digits with ValueError. A research stamp is
        file text, and piece_state reads it for every piece on /api/writing, so such a stamp is an old generation."""
        stamp = f"<!-- reconciled-with-draft: {self.digest} on 2026-09-08 gen={'9' * 5000} -->"
        (self.folder / "research.md").write_text(f"{stamp}\nSource.\n")
        self.assertIn("research.md belongs to an earlier gate generation", readiness(self.db, self.item)["problems"])

    def set_fields(self, **extra):
        held = json.loads(self.db.execute("SELECT fields FROM item WHERE id = ?", (self.item,)).fetchone()[0])
        # json.dumps refuses an int past 4,300 digits too, so the stored text is spliced by hand.
        text = json.dumps({**held, **{key: 0 for key in extra}})
        for key, raw in extra.items():
            text = text.replace(f'"{key}": 0', f'"{key}": {raw}')
        self.db.execute("UPDATE item SET fields = ? WHERE id = ?", (text, self.item))
        self.db.commit()

    def test_item_fields_with_an_int_past_the_digit_limit_leave_piece_state_readable(self):
        """pack sd:7329, same class as sd:7242: json.loads refuses an integer literal past 4,300 digits with
        ValueError, and the item fields are JSON that SQLite's json_valid accepts. piece_state runs for every
        piece on /api/writing, so such a number reads as unset and the rest of the piece still reads."""
        big = "9" * 5000
        gate = ('{"verdict": "pass", "generation": %s, "draft_digest": "%s", "findings": '
                '[{"id": %s, "disposition": "open", "confidence": "CERTAIN"}]}' % (big, self.digest, big))
        self.set_fields(writing_gates='{"fact-check": %s}' % gate, weight=big)
        state = piece_state(self.db, self.item)["writing"]
        json.dumps(state, allow_nan=False)  # an int past 4,300 digits would raise ValueError here too
        self.assertIn("fact-check gate is stale against this draft or generation", state["gates"]["problems"])
        self.assertEqual(state["metadata"]["title"], "A piece")

    def test_a_claim_state_with_an_int_past_the_digit_limit_reads_it_as_unset(self):
        """pack sd:7329: a claim's state is JSON text; one number past 4,300 digits raised out of piece_state."""
        big = "9" * 5000
        claim = ("INSERT INTO publication_claim (id, item, payload, state, created_at, updated_at) "
                 "VALUES (?, ?, '{}', ?, ?, ?)")
        self.db.execute(claim, ("c0aim0000000", self.item, '{"phase": "published", "document_id": %s, "url": %s,'
                                ' "reconcile_required": [%s]}' % (big, big, big), now(), now()))
        self.db.commit()
        claims = piece_state(self.db, self.item)["writing"]["publications"]
        json.dumps(claims, allow_nan=False)
        self.assertEqual([(c["phase"], c["document_id"], c["url"]) for c in claims], [("published", None, None)])

    def test_reconcile_refuses_a_run_record_past_the_int_digit_limit(self):
        """pack sd:7242 review, same class: a run record's word count is file text, so one past 4,300 digits is no
        run record; the reconcile then cannot tell what the run read and refuses as a WorkflowError."""
        self.write_draft(SENTENCES)
        digest = readiness(self.db, self.item)["digest"]
        record = f"<!-- adversarial-reviewed: words={'9' * 5000} sentences=0000aaaa -->"
        (self.folder / "adversarial.md").write_text(f"<!-- reconciled-with-draft: 000000000000 on 2026-09-08 -->\n\n{record}\n\n# Old review\n")
        self.assertNotEqual(digest, "000000000000")
        with self.assertRaisesRegex(WorkflowError, "cannot tell how much of the draft the last run read"):
            self.reconcile()

    def test_research_reconcile_stamps_the_draft_and_generation(self):
        self.write_draft(SENTENCES)
        self.assertIn("research.md is missing, unstamped or stale against this draft", readiness(self.db, self.item)["problems"])
        self.reconcile("research")
        text = (self.folder / "research.md").read_text()
        self.assertRegex(text.splitlines()[0], r"^<!-- reconciled-with-draft: [0-9a-f]{12} on \S+ gen=0 -->$")
        self.assertIn("## Reconciled with the draft", text)
        self.assertNotIn("research.md is missing, unstamped or stale against this draft",
                         readiness(self.db, self.item)["problems"])

    def test_a_reconcile_bound_to_a_digest_refuses_a_draft_that_moved(self):
        """Review of build/sd-2906: a reconcile stamps the draft on disk when it runs. Bound to the digest its caller
        read, it stamps that draft or nothing: check and stamp read the file once."""
        self.write_draft(SENTENCES)
        read = writing.piece_state(self.db, self.item)["writing"]["gates"]["digest"]
        self.write_draft(SENTENCES + ["A claim nobody researched."])
        before = (self.folder / "research.md").read_bytes()
        with self.assertRaisesRegex(WorkflowError, f"read draft {read}.*nothing was stamped"):
            writing.reconcile_companion(self.db, self.item, "research", note="Sourced.", reviewed_digest=read)
        self.assertEqual((self.folder / "research.md").read_bytes(), before)
        now = writing.piece_state(self.db, self.item)["writing"]["gates"]["digest"]
        self.assertEqual(writing.reconcile_companion(self.db, self.item, "research", note="Sourced.",
                                                     reviewed_digest=now)["digest"], now)
        for bad in ("", "  ", "zz"):
            with self.subTest(bad=bad), self.assertRaisesRegex(WorkflowError, "nothing was stamped"):
                writing.reconcile_companion(self.db, self.item, "research", note="Sourced.", reviewed_digest=bad)

    def test_a_reconcile_refuses_a_piece_a_publication_claim_owns(self):
        """Review of build/sd-2906: a reconcile rewrites research.md or adversarial.md, the evidence a publication
        claim stands on, so it refuses while one owns the piece, as `record_gate` does."""
        self.write_draft(SENTENCES)
        self.db.execute("INSERT INTO publication_claim (id, item, active_item, payload, state, created_at, updated_at) "
                        "VALUES ('claim-1', ?, ?, '{}', '{\"phase\": \"publishing\"}', ?, ?)",
                        (self.item, self.item, now(), now()))
        self.db.commit()
        for artifact in ("research", "adversarial"):
            with self.subTest(artifact=artifact):
                name = {"research": "research.md", "adversarial": "adversarial.md"}[artifact]
                before = (self.folder / name).read_bytes()
                with self.assertRaisesRegex(WorkflowError, "publication claim claim-1 owns this piece"):
                    writing.reconcile_companion(self.db, self.item, artifact, note="Sourced.")
                self.assertEqual((self.folder / name).read_bytes(), before)

    def test_reconcile_refuses_a_missing_companion_or_draft(self):
        (self.folder / "adversarial.md").unlink()
        with self.assertRaisesRegex(WorkflowError, "no adversarial.md"):
            self.reconcile()
        self.index.write_text(self.index.read_text().split("## Draft", 1)[0])
        with self.assertRaisesRegex(WorkflowError, "no '## Draft' section to reconcile against"):
            self.reconcile("research")


class RefreshedReports(WritingCase):
    """Review of build/sd-2906, round 3, class: acceptance checked apart from the write it guards. A refresh session
    leaves its new report as `.<report>.refresh`; the recording verb checks it against the piece as it is inside its
    own transaction (publication claim, draft digest, index.md bytes) and installs it there, or changes nothing."""

    def headline(self):
        row = self.db.execute("SELECT * FROM item WHERE id=?", (self.item,)).fetchone()
        return writing._headline(row, writing._fields(row["fields"]))

    def candidate(self, name, body="A new report.\n", stamp=True, digest=None, title=True):
        index = hashlib.sha256(self.index.read_bytes()).hexdigest()
        shown = f" title={self.headline()}" if title else ""
        line = f"<!-- reconciled-with-draft: {digest or self.digest} on 2026-12-04 gen=0 index={index}{shown} -->\n\n"
        path = self.folder / f".{name}.refresh"
        report = self.folder / name
        # The report the run saved at launch: the verb refuses to install over a later edit (lane review, round 11).
        self.held = hashlib.sha256(report.read_bytes()).hexdigest() if report.exists() else ""
        path.write_text((line if stamp else "") + body)
        self.read = index  # the index.md bytes the run read at launch
        return path

    def claim(self):
        self.db.execute("INSERT INTO publication_claim (id, item, active_item, payload, state, created_at, updated_at) "
                        "VALUES ('claim-1', ?, ?, '{}', '{\"phase\": \"publishing\"}', ?, ?)",
                        (self.item, self.item, now(), now()))
        self.db.commit()

    def record(self, name, digest=None, exact=True):
        """The refresh brief's command: the digest and the index.md bytes read at launch; `exact` False, an
        ordinary command, which names the digest alone."""
        digest = self.digest if digest is None else digest
        if exact:
            report = self.folder / name
            held = getattr(self, "held", None)
            if held is None:
                held = hashlib.sha256(report.read_bytes()).hexdigest() if report.exists() else ""
            digest = f"{digest}:{self.read}:{held}"
        if name == "fact-check.md":
            return record_gate(self.db, self.item, "fact-check", verdict="pass", findings=[], reason="Reviewed",
                               reviewed_digest=digest, who="operator")
        return reconcile_companion(self.db, self.item, "research", note="Sourced.", reviewed_digest=digest)

    def test_the_recording_verb_installs_the_candidate_it_checked(self):
        for name in ("research.md", "fact-check.md"):
            with self.subTest(name=name):
                candidate = self.candidate(name)
                self.record(name)
                self.assertFalse(candidate.exists())
                self.assertIn("A new report.", (self.folder / name).read_text())
                self.assertIn(f"index={hashlib.sha256(self.index.read_bytes()).hexdigest()}", (self.folder / name).read_text())
        problems = readiness(self.db, self.item)["problems"]
        self.assertNotIn("research.md is missing, unstamped or stale against this draft", problems)
        self.assertNotIn("fact-check has no explicit current gate record; record its verdict and findings", problems)
        gate = json.loads(self.db.execute("SELECT fields FROM item WHERE id=?", (self.item,)).fetchone()["fields"])
        self.assertEqual(gate["writing_gates"]["fact-check"]["evidence_sha256"],
                         hashlib.sha256((self.folder / "fact-check.md").read_bytes()).hexdigest())

    def refused(self, name, pattern, digest=None):
        """The verb refuses, and the report and its candidate are as they were."""
        report, candidate = self.folder / name, self.folder / f".{name}.refresh"
        before = (report.read_bytes(), candidate.read_bytes() if candidate.is_file() and not candidate.is_symlink() else None)
        with self.assertRaisesRegex(WorkflowError, pattern):
            self.record(name, digest)
        self.assertEqual(report.read_bytes(), before[0])
        if before[1] is not None:
            self.assertEqual(candidate.read_bytes(), before[1])

    def test_an_edit_that_keeps_the_digest_is_refused(self):
        """The digest ignores whitespace and the text above the draft; the candidate names the bytes it read."""
        for name in ("research.md", "fact-check.md"):
            for edit in (lambda text: text.replace("A claim.", "A\nclaim."), lambda text: text.replace("A piece", "Another")):
                with self.subTest(name=name):
                    original = self.index.read_text()
                    self.candidate(name)
                    self.index.write_text(edit(original))
                    self.assertEqual(readiness(self.db, self.item)["digest"], self.digest)
                    self.refused(name, "index.md bytes changed")
                    self.index.write_text(original)

    def test_a_draft_that_moved_is_refused(self):
        for name in ("research.md", "fact-check.md"):
            with self.subTest(name=name):
                original = self.index.read_text()
                self.candidate(name)
                self.index.write_text(original.replace("A claim.", "Another claim."))
                self.refused(name, "index.md bytes changed")
                self.index.write_text(original)

    def test_a_publication_claim_taken_during_the_run_is_refused(self):
        for name in ("research.md", "fact-check.md"):
            self.candidate(name)
        self.claim()
        for name in ("research.md", "fact-check.md"):
            with self.subTest(name=name):
                self.refused(name, "publication claim claim-1 owns this piece")

    def test_a_candidate_that_names_no_bytes_or_another_draft_is_refused(self):
        for name in ("research.md", "fact-check.md"):
            with self.subTest(name=name, case="unstamped"):
                self.candidate(name, stamp=False)
                self.refused(name, "names no index.md bytes")
            with self.subTest(name=name, case="another draft"):
                self.candidate(name, digest="0" * 12)
                self.refused(name, "stamp is stale|read draft 000000000000")
            with self.subTest(name=name, case="symlink"):
                outside = self.root / "elsewhere.md"
                outside.write_text("Not this repository's\n")
                (self.folder / f".{name}.refresh").unlink()
                (self.folder / f".{name}.refresh").symlink_to(outside)
                self.refused(name, "is not a plain file")
                (self.folder / f".{name}.refresh").unlink()

    def test_a_candidate_with_no_report_body_is_refused(self):
        """Lane review of build/sd-3113: a candidate empty once its stamp and any reconcile note are stripped was
        installed as research, and a stamp-only fact-check ledger recorded a passing gate. Each is refused before
        the verdict or the report moves."""
        drafted = self.index.read_text()
        gates = lambda: json.loads(self.db.execute(  # noqa: E731
            "SELECT fields FROM item WHERE id=?", (self.item,)).fetchone()["fields"]).get("writing_gates")
        for case, name, body, stamp, digest in (
                ("(a) empty undrafted research", "research.md", "", False, ""),
                ("(a) whitespace undrafted research", "research.md", "\n  \n", False, ""),
                ("(b) stamp-only drafted research", "research.md", "", True, None),
                ("(b) stamp and reconcile note only", "research.md",
                 "## Reconciled with the draft — 2026-12-04\n\nSourced.\n", True, None),
                ("(c) stamp-only fact-check", "fact-check.md", "\n", True, None)):
            with self.subTest(case=case):
                self.index.write_text(drafted if digest is None else drafted.split("## Draft", 1)[0] + "Notes only.\n")
                before = gates()
                self.candidate(name, body, stamp=stamp)
                self.refused(name, "holds no report", digest=digest)
                self.assertEqual(gates(), before)
                (self.folder / f".{name}.refresh").unlink()
        self.index.write_text(drafted)

    def test_research_with_no_draft_installs_unstamped_and_only_while_no_claim_owns_the_piece(self):
        drafted = self.index.read_text()
        self.index.write_text(drafted.split("## Draft", 1)[0] + "Notes only.\n")
        candidate = self.candidate("research.md", stamp=False)
        self.claim()
        self.refused("research.md", "publication claim claim-1 owns this piece", digest="")
        self.db.execute("DELETE FROM publication_claim")
        self.db.commit()
        # A session that read a draft which is gone installs nothing.
        self.refused("research.md", "nothing was stamped", digest=self.digest)
        self.record("research.md", digest="")
        self.assertFalse(candidate.exists())
        self.assertEqual((self.folder / "research.md").read_text(), "A new report.\n")
        # A draft written during a no-draft run: the session read none, so nothing is installed.
        self.index.write_text(drafted)
        self.candidate("research.md", "Another report.\n", stamp=False)
        self.refused("research.md", "nothing was stamped", digest="")
        # With no candidate, no draft still has nothing to reconcile.
        (self.folder / ".research.md.refresh").unlink()
        self.index.write_text(drafted.split("## Draft", 1)[0] + "Notes only.\n")
        with self.assertRaisesRegex(WorkflowError, "no '## Draft' section to reconcile against"):
            reconcile_companion(self.db, self.item, "research", note="Sourced.")

    def test_an_operator_edit_saved_between_the_check_and_the_install_is_kept(self):
        """Lead review of build/sd-3113: the verb compared the report with the launch hash, then replaced it later
        without a second look, so an operator correction saved in between was lost; the launch copy does not hold
        it. Every install re-reads the report just before its rename: a change keeps it and the candidate."""
        drafted = self.index.read_text()
        for case, name, digest in (("research, drafted", "research.md", None), ("research, no draft", "research.md", ""),
                                   ("fact-check", "fact-check.md", None)):
            with self.subTest(case):
                self.index.write_text(drafted if digest is None else drafted.split("## Draft", 1)[0] + "Notes only.\n")
                report = self.folder / name
                report.write_text("The launch report.\n")
                candidate = self.candidate(name, stamp=digest is None)
                real = os.fsync

                def correct(descriptor, report=report, real=real):
                    # The operator saves while the verb writes its new bytes, after every earlier check.
                    if report.read_text() != "An operator correction.\n":
                        report.write_text("An operator correction.\n")
                    return real(descriptor)

                with patch.object(writing.os, "fsync", side_effect=correct):
                    with self.assertRaisesRegex(WorkflowError, f"{name} changed while it was recorded"):
                        self.record(name, digest)
                self.assertEqual(report.read_text(), "An operator correction.\n")
                self.assertTrue(candidate.exists(), "the run's report stays for a merge by hand")
                candidate.unlink()

    def test_research_with_no_draft_is_refused_once_the_outline_was_replaced(self):
        """Review of build/sd-2906, round 4: every outline has the empty digest, so the command names the bytes."""
        outline = self.index.read_text().split("## Draft", 1)[0]
        self.index.write_text(outline + "An outline on one topic.\n")
        self.candidate("research.md", stamp=False)
        self.index.write_text(outline + "An outline on another topic.\n")
        self.refused("research.md", "index.md bytes changed", digest="")

    def test_what_a_gate_binds_beyond_the_draft_moved_during_the_run(self):
        """Review of build/sd-3113, class: a refresh candidate binds less than the gate records. The gate binds the
        headline shown and the gate generation too; a candidate that names neither, or other ones, records nothing."""
        for name in ("research.md", "fact-check.md"):
            with self.subTest(name=name, case="no headline named"):
                self.candidate(name, title=False)
                self.refused(name, "names no headline")
            with self.subTest(name=name, case="headline renamed"):
                self.candidate(name)
                self.db.execute("UPDATE item SET fields=json_set(fields, '$.writing.title', 'Another headline') "
                                "WHERE id=?", (self.item,))
                self.db.commit()
                self.refused(name, "headline changed after the run read it")
                self.db.execute("UPDATE item SET fields=json_set(fields, '$.writing.title', 'A piece') WHERE id=?",
                                (self.item,))
                self.db.commit()
            with self.subTest(name=name, case="stage corrected"):
                self.candidate(name)
                self.db.execute("UPDATE item SET gate_generation=gate_generation+1 WHERE id=?", (self.item,))
                self.db.commit()
                self.refused(name, "gate generation moved")
                self.db.execute("UPDATE item SET gate_generation=gate_generation-1 WHERE id=?", (self.item,))
                self.db.commit()

    def test_a_correction_saved_after_launch_is_never_overwritten(self):
        """Lane review of sd:11506, round 11: the operator corrects the report while the run works. The run names
        the report it saved at launch; the verb refuses to install over any other, and keeps both files."""
        for name in ("research.md", "fact-check.md"):
            with self.subTest(name=name):
                self.candidate(name)
                (self.folder / name).write_text("An operator correction saved during the run.\n")
                self.refused(name, f"{name} changed after the run saved it")
                self.assertIn("operator correction", (self.folder / name).read_text())
                del self.held

    def test_the_old_two_part_refresh_digest_is_refused(self):
        """A refresh command names the launch report too; one that does not is not a refresh run's."""
        self.candidate("fact-check.md")
        with self.assertRaisesRegex(WorkflowError, "not a draft digest"):
            record_gate(self.db, self.item, "fact-check", verdict="pass", findings=[], reason="Reviewed",
                        reviewed_digest=f"{self.digest}:{self.read}", who="operator")

    def test_a_failure_after_the_record_never_leaves_an_unrecorded_report(self):
        """Lane review of sd:11506, round 11: the report went in before the record committed, so a failure in
        between left a new report under the old gate. Now the record commits first; the report is the
        recorded one, or the old one with the candidate kept, and the same command again installs it."""
        name = "fact-check.md"
        before = (self.folder / name).read_bytes()
        candidate = self.candidate(name)
        with patch.object(writing, "_install", side_effect=OSError("stopped")), self.assertRaises(OSError):
            self.record(name)
        self.assertEqual((self.folder / name).read_bytes(), before)
        self.assertTrue(candidate.exists())
        gate = json.loads(self.db.execute("SELECT fields FROM item WHERE id=?", (self.item,)).fetchone()["fields"])
        self.assertNotEqual(gate["writing_gates"]["fact-check"]["evidence_sha256"], hashlib.sha256(before).hexdigest())
        self.assertIn("fact-check evidence or research changed after its gate record",
                      readiness(self.db, self.item)["problems"])
        self.record(name)  # the recovery: the same command again
        self.assertFalse(candidate.exists())
        installed = (self.folder / name).read_bytes()
        gate = json.loads(self.db.execute("SELECT fields FROM item WHERE id=?", (self.item,)).fetchone()["fields"])
        self.assertEqual(gate["writing_gates"]["fact-check"]["evidence_sha256"], hashlib.sha256(installed).hexdigest())

    def test_a_failure_while_reading_back_keeps_report_and_record_together(self):
        name = "fact-check.md"
        self.candidate(name)
        with patch.object(writing, "piece_state", side_effect=OSError("stopped")), self.assertRaises(OSError):
            self.record(name)
        installed = (self.folder / name).read_bytes()
        gate = json.loads(self.db.execute("SELECT fields FROM item WHERE id=?", (self.item,)).fetchone()["fields"])
        self.assertEqual(gate["writing_gates"]["fact-check"]["evidence_sha256"], hashlib.sha256(installed).hexdigest())

    def test_an_ordinary_command_reads_the_installed_report_never_an_abandoned_candidate(self):
        """Review of build/sd-2906, round 4: a refresh that stopped leaves its candidate behind. A command that
        names no index.md bytes is no refresh run's: it records the installed report, as before this change."""
        for name in ("research.md", "fact-check.md"):
            with self.subTest(name=name):
                candidate = self.candidate(name, "An abandoned failing ledger.\n")
                installed = (self.folder / name).read_bytes()
                self.record(name, exact=False)
                self.assertEqual(candidate.read_text().splitlines()[-1], "An abandoned failing ledger.")
                self.assertNotIn("abandoned", (self.folder / name).read_text())
                if name == "fact-check.md":
                    self.assertEqual((self.folder / name).read_bytes(), installed)
                    gate = json.loads(self.db.execute("SELECT fields FROM item WHERE id=?", (self.item,)).fetchone()["fields"])
                    self.assertEqual(gate["writing_gates"]["fact-check"]["evidence_sha256"],
                                     hashlib.sha256(installed).hexdigest())

    def test_a_refresh_command_with_no_candidate_or_other_bytes_records_nothing(self):
        """Round 4: a run that reaches its command without its candidate must not fall back to the installed
        report, and the bytes it names are checked whether or not a report attests any."""
        for name in ("research.md", "fact-check.md"):
            with self.subTest(name=name, case="no candidate"):
                self.read = hashlib.sha256(self.index.read_bytes()).hexdigest()
                self.refused(name, "no .* to record")
            with self.subTest(name=name, case="code span"):
                original = self.index.read_text()
                self.index.write_text(original.replace("A claim.", "A claim with `a  b`."))
                digest = readiness(self.db, self.item)["digest"]
                self.read = hashlib.sha256(self.index.read_bytes()).hexdigest()
                self.index.write_text(original.replace("A claim.", "A claim with `a b`."))
                self.assertEqual(readiness(self.db, self.item)["digest"], digest)
                self.refused(name, "index.md bytes changed", digest=digest)
                self.index.write_text(original)
            with self.subTest(name=name, case="malformed"):
                self.read = "zz"
                self.refused(name, "not a draft digest")


class WorktreeCheckout(WritingCase):
    """A writer in a linked worktree reads its own files under the registered row (sd:2024)."""

    def setUp(self):
        super().setUp()
        env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
               "GIT_COMMITTER_EMAIL": "t@t", **GIT_ISOLATION}
        def git(*args, cwd=self.repo):
            subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True)
        git("init", "-q", "-b", "main")
        git("add", "-A")
        git("commit", "-q", "-m", "seed")
        self.worktree = self.root / "worktree"
        git("worktree", "add", "-q", "-b", "gate", str(self.worktree))
        self.linked = self.worktree / "content" / self.piece / "index.md"

    def test_state_reads_the_worktree_prose_under_the_registered_row(self):
        self.linked.write_text(self.linked.read_text().replace("A claim.", "Worktree prose."))
        with checkout(str(self.repo), self.worktree):
            state = piece_state(self.db, self.item)
        self.assertIn("Worktree prose", state["writing"]["document"])
        self.assertNotIn("Worktree prose", piece_state(self.db, self.item)["writing"]["document"])

    def test_gate_hashes_the_worktree_report_not_the_main_checkout(self):
        (self.worktree / "content" / self.piece / "fact-check.md").write_text("Worktree ledger.\n")
        with checkout(str(self.repo), self.worktree):
            record_gate(self.db, self.item, "fact-check", verdict="pass", findings=[], reason="Reviewed",
                        reviewed_digest=self.digest, who="operator")
            fresh = piece_state(self.db, self.item)["writing"]["gates"]
        stale = piece_state(self.db, self.item)["writing"]["gates"]
        self.assertNotEqual(fresh, stale)

    def test_a_path_outside_the_repository_is_refused(self):
        stranger = self.root / "stranger"
        stranger.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=stranger, check=True)
        for path in (stranger, self.root):
            with self.assertRaisesRegex(WorkflowError, "not a worktree"):
                with checkout(str(self.repo), path):
                    pass

    @hub_only
    def test_cutover_and_recovery_refuse_a_worktree(self):
        with checkout(str(self.repo), self.worktree):
            with self.assertRaisesRegex(WorkflowError, "registered checkout"):
                cutover_pieces(self.db, str(self.repo), expected_fingerprint="x", who="operator")
            with self.assertRaisesRegex(WorkflowError, "registered checkout"):
                recover_cutover(self.db, str(self.repo), who="operator")
            with self.assertRaisesRegex(WorkflowError, "registered checkout"):
                import_piece(self.db, str(self.repo), self.piece, who="operator")

    def test_another_repository_keeps_its_own_files_inside_a_checkout(self):
        other = self.root / "other"
        folder = other / "content" / self.piece
        folder.mkdir(parents=True)
        (folder / "index.md").write_text(self.index.read_text().replace("A claim.", "Other repository prose."))
        upsert_repo(self.db, str(other))
        item = import_piece(self.db, str(other), self.piece, who="operator")["item"]["id"]
        self.linked.write_text(self.linked.read_text().replace("A claim.", "Worktree prose."))
        with checkout(str(self.repo), self.worktree):
            document = piece_state(self.db, item)["writing"]["document"]
        self.assertIn("Other repository prose", document)
        self.assertNotIn("Worktree prose", document)

    @hub_only
    def test_registration_refuses_a_worktree_and_leaves_its_file_alone(self):
        self.cutover()
        new = self.worktree / "content/2026/new/index.md"
        new.parent.mkdir(parents=True)
        original = b'---\ntitle: New piece\nstatus: idea\npublished: null\n---\n\n## Draft\nFuture prose.\n'
        new.write_bytes(original)
        with checkout(str(self.repo), self.worktree):
            with self.assertRaisesRegex(WorkflowError, "registered checkout"):
                import_piece(self.db, str(self.repo), "2026/new", who="operator")
        self.assertEqual(new.read_bytes(), original)
        self.assertIsNone(piece_for_key(self.db, str(self.repo), "2026/new"))

    def test_promote_scaffolds_in_the_checkout_under_the_registered_row(self):
        template = self.worktree / "templates/piece-template.md"
        template.parent.mkdir()
        template.write_text(TEMPLATE)
        idea = create_item(self.db, kind="idea", title="Worktree idea")
        with checkout(str(self.repo), self.worktree):
            state = promote(self.db, idea, who="operator")
        self.assertEqual(state["item"]["repo"], str(self.repo))
        relative = f"content/{state['item']['piece']}/index.md"
        self.assertTrue((self.worktree / relative).is_file())
        self.assertFalse((self.repo / relative).exists())

    def test_an_adversarial_run_reviews_and_writes_the_worktree_draft(self):
        """A writer in its own worktree reviews the prose it changed there (sd:3301)."""
        index = self.worktree / "content" / self.piece / "index.md"
        index.write_text(index.read_text().split("## Draft", 1)[0] + "## Draft\n\n" + " ".join(SENTENCES) + "\n")
        before = (self.folder / "adversarial.md").read_bytes()
        with checkout(str(self.repo), self.worktree):
            brief = adversarial_brief(self.db, self.item)
            record_adversarial(self.db, self.item, REPORT, digest=brief["digest"], record=brief["record"],
                               generation=brief["generation"], index_sha256=brief["index_sha256"],
                                         title_sha256=brief["title_sha256"])
        self.assertEqual(brief["root"], str(self.worktree.resolve()))
        self.assertIn(brief["record"], (self.worktree / "content" / self.piece / "adversarial.md").read_text())
        self.assertEqual((self.folder / "adversarial.md").read_bytes(), before)

    def test_the_registered_checkout_is_its_own_checkout(self):
        with checkout(str(self.repo), self.repo):
            self.assertIn("A claim", piece_state(self.db, self.item)["writing"]["document"])


if __name__ == "__main__":
    unittest.main()
