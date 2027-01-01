"""sd:16534: a reviewer's answer counts only when it returns the word its own input carried.

Every reader is a fake: `returns_word` off is one that never saw the end of its input.
"""

from __future__ import annotations

import json
import re
import unittest
from typing import Any

from tests.test_sd_review import (
    FakeClient,
    FakeRunner,
    ReviewFixture,
    chat_answer,
    namespace,
    sd_review,
)

HIGH = {"path": "src.py", "line": 1, "severity": "high", "summary": "On X, Y fails.", "family": "correctness", "instances": ["src.py:1"]}


class ReadProbeTests(ReviewFixture):
    reviewing_depth = 1

    def attempt(self, reader: str, body: dict[str, Any], returns_word: bool = False) -> tuple[Any, str]:
        """One attempt of `reader` that answers `body`: its outcome, and the input it was sent."""
        text = json.dumps(body)
        answer = {"codex-json": text,
                  "claude-json": json.dumps({"type": "result", "subtype": "success", "structured_output": body}),
                  "agy-json": json.dumps({"event": "result", "result": {"status": "SUCCESS", "structured_output": body}})}.get(reader, "")
        runner = FakeRunner(default=sd_review.Completed(0, answer, ""), returns_word=returns_word)
        client = FakeClient(default=chat_answer(text), returns_word=returns_word)
        entry = {"url": "https://reader.example.test/v1"} if reader == "url" else {"reader": reader, "start": "codex exec"}
        provider = sd_review.sd_registry.Provider(name="one", vendor="fixture", bill="fixture", **entry)
        outcome = sd_review.run_provider(provider, self.tmp, sd_review.Subject("worktree", "HEAD", "worktree", (), 0, ""), "review this",
                                         runner, self.environment(), 5, self.chatgpt_home(), client)
        return outcome, client.sent[0]["prompt"] if reader == "url" else runner.calls[0]["seen"]

    def test_an_answer_without_the_word_is_no_completed_review(self) -> None:
        for reader in (*sd_review.READERS, "url"):
            for said in ({}, {"read_word": ""}, {"read_word": "0" * 16}, {"read_word": None}, {"read_word": ["0"]}):
                with self.subTest(reader=reader, said=said):
                    outcome, _seen = self.attempt(reader, {"findings": [], **said})
                    self.assertEqual(outcome.status, sd_review.UNAVAILABLE)
                    self.assertIn("read probe", outcome.detail)

    def test_the_word_returned_completes_the_review(self) -> None:
        for reader in (*sd_review.READERS, "url"):
            with self.subTest(reader=reader):
                outcome, seen = self.attempt(reader, {"findings": []}, returns_word=True)
                self.assertEqual(outcome.status, sd_review.CLEAN, outcome.detail)
                again = self.attempt(reader, {"findings": []}, returns_word=True)[1]
                words = [re.findall(r"^Read probe: ([0-9a-f]{16})$", text, re.MULTILINE) for text in (seen, again)]
                self.assertEqual([len(found) for found in words], [1, 1])
                self.assertNotEqual(*words, "each attempt draws its own word")

    def test_a_blocker_beside_a_missing_word_is_kept(self) -> None:
        outcome, _seen = self.attempt("codex-json", {"findings": [HIGH]})
        self.assertEqual((outcome.status, [row["severity"] for row in outcome.findings]), (sd_review.UNAVAILABLE, ["high"]))

    def test_a_review_no_reader_proved_is_no_pass(self) -> None:
        """The whole run: neither reader returns the word, so nothing counts and the gate never starts."""
        root = self.make_repo()
        (root / "src.py").write_text("value = 1\n")
        runner = FakeRunner(returns_word=False)
        result = sd_review.review(root, namespace(), runner, self.environment(), self.chatgpt_home())
        self.assertEqual((result["status"], result["completed_reviews"], result["reviewed_by"]), ("unavailable", 0, []))
        self.assertEqual(len(result["outcomes"]), 2)

    def test_a_dry_run_shows_the_probe_line_a_run_sends(self) -> None:
        """sd:16658: the planned stdin is the sent one, with a placeholder where a run draws its word."""
        root = self.make_repo()
        (root / "src.py").write_text("value = 1\n")
        result = sd_review.review(root, namespace(dry_run=True), FakeRunner(), self.environment(), self.chatgpt_home())
        planned = [row["stdin"] for row in result["planned_invocations"] if row["backend"] == "codex"]
        runner = FakeRunner()
        sd_review.review(root, namespace(), runner, self.environment(), self.chatgpt_home())
        sent = next(call["stdin"] for call in runner.calls if call["stdin"])
        self.assertEqual(planned, [re.sub(r"(?<=\nRead probe: )[0-9a-f]{16}\n$", "<a new word each run>\n", sent)])

    def test_every_reader_is_asked_for_the_word(self) -> None:
        prompt = sd_review.build_prompt(sd_review.Subject("planning", "HEAD", "worktree", ("design.md",), 1, ""), False, "")
        for text in (prompt, sd_review.URL_OUTPUT_CONTRACT):
            self.assertIn("read_word", text)
        self.assertIn("read_word", sd_review.CODEX_OUTPUT_SCHEMA["required"])


if __name__ == "__main__":
    unittest.main()
