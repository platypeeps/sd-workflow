"""sd:1475. A gate that fails before any reviewer is asked spends no pass.

Under parallel load `make check` outran sd-check's fixed 900-second limit,
sd-review reported `gate_failed` without asking a provider, and sd-ship kept
the reserved pass anyway: sd:1309 lost two of its five automatic passes that
way, and each loss also demanded `--retry-review` for a review nobody ran.
"""

from __future__ import annotations

import contextlib
import copy
import dataclasses
import importlib
import io
import json
import os
import pathlib
import runpy
import sys
import tempfile
import time
import unittest
import unittest.mock
from typing import Callable

from tests import test_sd_review as review_tests
from tests import test_sd_ship_provider as provider_tests
from tests.test_sd_review import FakeRunner, sd_review

ship = provider_tests.ship
# After the fixture import, which puts `bin/` on the path.
sd_ship_review = importlib.import_module("sd_ship_review")
sd_gate_fix = importlib.import_module("sd_gate_fix")
HEAD = provider_tests.HEAD

GATE_FAILED = {"status": "gate_failed", "check": {"status": "fail", "exit_code": 1, "detail": "timed out after 900s"},
               "completed_reviews": 0, "reviewed_by": [], "outcomes": [], "findings": []}


class GateFailureSpendsNoPass(unittest.TestCase):
    # Borrowed, not inherited: a subclass would run every selection test twice.
    context = provider_tests.ProviderSelection.context

    def test_a_gate_failure_before_any_reviewer_leaves_no_pass(self):
        review, process = self.context(report_changes=GATE_FAILED)
        with self.assertRaisesRegex(ship.Refusal, "no review pass was spent") as caught:
            review.review(HEAD)
        self.assertIn("timed out after 900s", str(caught.exception))
        self.assertEqual(review.state["passes"], [])
        self.assertIsNone(review.state.get("reviewed_head"))
        self.assertEqual(review.state["review_preflight_error"]["kind"], "gate_failed")
        self.assertEqual(process.call_count, 2)

    def test_the_refusal_names_each_failing_check_and_its_own_tail(self):
        """sd:2021. The refusal kept the last 500 characters of one stream, so a
        long traceback after the assertion dropped the line that said why."""
        rows = [{"name": "check", "status": "pass", "exit_code": 0, "stdout": "ok", "stderr": ""},
                {"name": "test", "status": "fail", "exit_code": 1, "reason": "",
                 "stdout": "", "stderr": "AssertionError: sd2021 marker\n" + "t" * 600 + "\nFAILED (failures=1)"},
                {"name": "lint", "status": "fail", "exit_code": 2, "reason": "", "stdout": "E501 line too long", "stderr": ""}]
        failed = {**GATE_FAILED, "check": {"status": "fail", "exit_code": 1, "detail": "", "checks": rows}}
        review, _process = self.context(report_changes=failed)
        with self.assertRaisesRegex(ship.Refusal, "no review pass was spent") as caught:
            review.review(HEAD)
        message = str(caught.exception)
        self.assertIn("test (exit 1): failing: AssertionError: sd2021 marker\nstderr: AssertionError: sd2021 marker", message)
        self.assertIn("lint (exit 2): stdout: E501 line too long", message)

    def test_the_refusal_names_the_failed_shards_and_the_whole_output(self):
        """sd:2558. A shard that failed early in a long run was in neither
        tail, so prepare refused without naming the test that failed."""
        shard = "shard tests.test_middle: 4s exit=1"
        rows = [{"name": "check", "status": "fail", "exit_code": 2, "reason": "",
                 "stdout": "shard tests.test_last: 1s exit=0\n" + "o" * 2000, "stderr": "make: *** [test] Error 1",
                 "output_path": "/tmp/fixture/.git/sd-check-output/run-check.log", "failed_shards": [shard]}]
        failed = {**GATE_FAILED, "check": {"status": "fail", "exit_code": 1, "detail": "", "checks": rows}}
        review, _process = self.context(report_changes=failed)
        with self.assertRaisesRegex(ship.Refusal, "no review pass was spent") as caught:
            review.review(HEAD)
        message = str(caught.exception)
        self.assertIn(f"check (exit 2): failed {shard}\nwhole output: /tmp/fixture/.git/sd-check-output/run-check.log",
                      message)
        kept = review.state["review_preflight_error"]["checks"][0]
        self.assertEqual((kept["failed_shards"], kept["output_path"]),
                         ([shard], "/tmp/fixture/.git/sd-check-output/run-check.log"))
        self.assertNotIn("check (exit 0)", message)

    def test_the_refusal_names_a_failed_step_outside_any_shard_and_its_failure(self):
        """sd:2608. A gate that failed in a make target, not a shard, was
        refused with `failed_shards: []` and only the tails, which held passing
        shards."""
        rows = [{"name": "check", "status": "fail", "exit_code": 2, "reason": "",
                 "stdout": "shard tests.test_last: 1s exit=0\n" + "o" * 2000, "stderr": "make: *** [docs-lint] Error 1",
                 "output_path": "/tmp/fixture/.git/sd-check-output/run-check.log", "failed_shards": [],
                 "failed_steps": ["make target docs-lint"],
                 "failure": "docs-lint: README.md cites a missing anchor\nmake: *** [docs-lint] Error 1"}]
        failed = {**GATE_FAILED, "check": {"status": "fail", "exit_code": 1, "detail": "", "checks": rows}}
        review, _process = self.context(report_changes=failed)
        with self.assertRaisesRegex(ship.Refusal, "no review pass was spent") as caught:
            review.review(HEAD)
        message = str(caught.exception)
        # The path and the two tails keep their sd:2066 order; the step and the failing lines follow.
        self.assertRegex(message, r"check \(exit 2\): whole output: /tmp/fixture/\.git/sd-check-output/run-check\.log\n"
                                  r"stderr: make: \*\*\* \[docs-lint\] Error 1\nstdout: \.\.\.o+\n"
                                  r"failed step: make target docs-lint\n"
                                  r"failure: docs-lint: README\.md cites a missing anchor")
        kept = review.state["review_preflight_error"]["checks"][0]
        self.assertEqual((kept["failed_steps"], kept["failure"]), (rows[0]["failed_steps"], rows[0]["failure"]))

    def test_the_refusal_leads_with_the_failing_suite_and_keeps_the_slot_wait_as_context(self):
        """sd:2687. sd:2671's refusal opened with the gate-slot wait line, and the
        lane, which keeps the refusal's head, recorded that as the failure."""
        wait = ("waiting for a gate slot: the last gate started 13s ago; starts are 45s apart under /tmp/slots; "
                "slot 1 held by sd-check tree (pid 31023) since 2026-10-05T07:28:35Z\n"
                "gate slot taken after 35s under /tmp/slots")
        summary = "sd-check fail (check fail: suite tools-3; make target check) whole output: /tmp/run-check.log"
        row = {"name": "check", "status": "fail", "exit_code": 2, "stdout": "", "stderr": "c" * 2000,
               "output_path": "/tmp/run-check.log", "failed_shards": [],
               "failed_steps": ["suite tools-3", "make target check"],
               "failure": "FAIL: test_sd2687_marker (tests.test_obsidian_review.DigestTest)\nFAILED (failures=1)"}
        cleared = {**GATE_FAILED, "outcomes": [{"backend": "automatic", "status": "clean"}],
                   "reviewed_by": ["automatic"], "completed_reviews": 1,
                   "check": {"status": "fail", "exit_code": 1, "detail": wait, "summary": summary, "checks": [row]}}
        review, _process = self.context(report_changes=cleared)
        with self.assertRaises(ship.Refusal) as caught:
            review.review(HEAD)
        message = str(caught.exception)
        self.assertIn(f"so the next prepare reviews again: {summary}\ncheck (exit 2): ", message)
        self.assertLess(message.index("FAIL: test_sd2687_marker"), message.index("waiting for a gate slot"))
        self.assertIn("gate output: waiting for a gate slot", message)

    def test_the_lanes_cut_of_the_refusal_names_the_failing_test_when_a_later_suite_passed(self):
        """sd:3476. A system `make check` ends with whichever suite finished last, so 8 of 9 lane
        reasons read `Ran 24 tests in 3.2s OK` and the failing test was only in the log."""
        failed = "FAIL: test_sd3476_marker (tests.test_obsidian_review.DigestTest)\nTraceback (most recent call last):\n" \
                 "AssertionError: 1 != 2\n"
        passing = "." * 3000 + "\nRan 24 tests in 3.2s\n\nOK\n"
        row = {"name": "check", "status": "fail", "exit_code": 2, "stdout": "o" * 3000, "stderr": failed + passing,
               "output_path": "/tmp/run-check.log", "failed_shards": [], "failed_steps": ["suite leg-shared"],
               "failure": failed + "...\n" + passing[-600:]}
        summary = "sd-check fail (check fail: suite leg-shared; make target check) whole output: /tmp/run-check.log"
        review, _process = self.context(report_changes={**CLEARED, "check": {"status": "fail", "exit_code": 1,
                                                                             "summary": summary, "checks": [row]}})
        with self.assertRaises(ship.Refusal) as caught:
            review.review(HEAD)
        kept = str(caught.exception)[:2000]  # sd_lane.REASON_CHARS, the cut a failed entry's reason keeps
        for line in ("FAIL: test_sd3476_marker (tests.test_obsidian_review.DigestTest)", "AssertionError: 1 != 2"):
            self.assertIn(f"failing: {line}", kept)

    def test_the_refusal_leaves_out_failing_lines_the_tails_already_hold(self):
        """sd:2608. A short run's failure lines are its tails; saying them twice only lengthens the refusal."""
        row = {"name": "check", "status": "fail", "exit_code": 2, "stdout": "sd2066-out",
               "stderr": "sd2066-err\nmake[1]: *** [check] Error 1", "failed_shards": [], "output_path": "",
               "failed_steps": ["make target check"], "failure": "sd2066-out\n\nmake[1]: *** [check] Error 1"}
        [named] = sd_ship_review.failing_check_tails([row])
        self.assertTrue(named.endswith("stdout: sd2066-out\nfailed step: make target check"), named)

    def test_the_next_prepare_reviews_without_a_retry_flag(self):
        failed, _process = self.context(report_changes=GATE_FAILED)
        with self.assertRaises(ship.Refusal):
            failed.review(HEAD)
        review, _process = self.context(state=failed.state)
        review.review(HEAD)
        self.assertEqual(len(review.state["passes"]), 1)
        self.assertEqual(review.state["passes"][0]["report"]["status"], "clean")
        self.assertIsNone(review.state["review_preflight_error"])

    def test_a_gate_failure_on_a_fix_verification_keeps_the_earlier_pass_only(self):
        reviewed, _process = self.context()
        reviewed.review(HEAD)
        original = copy.deepcopy(reviewed.state["passes"])
        fixed = "c" * 40
        failed, _process = self.context(state=reviewed.state, head=fixed, report_changes=GATE_FAILED)
        with unittest.mock.patch("sd_ship_review.is_ancestor", return_value=True), self.assertRaises(ship.Refusal):
            failed.review(fixed)
        self.assertEqual(failed.state["passes"], original)

    def test_a_released_re_review_restores_the_binding_it_superseded(self):
        """Local review finding on sd:1475: dispatch saves the new binding before the gate runs.

        Popping the pass alone left the new binding stored, so the next prepare
        no longer saw the policy change and refused with "this head was already
        reviewed" instead of re-reviewing under the new policy.
        """
        reviewed, _process = self.context()
        reviewed.review(HEAD)
        original = copy.deepcopy(reviewed.state)
        failed, _process = self.context(state=reviewed.state, report_changes=GATE_FAILED)
        failed.runtime = dataclasses.replace(failed.runtime, binding=lambda _root: "moved",
                                             manifest=lambda _root: {"schema": "moved"})
        with unittest.mock.patch("sd_ship_review.is_ancestor", return_value=True), \
                self.assertRaisesRegex(ship.Refusal, "no review pass was spent"):
            failed.review(HEAD)
        for key in ("passes", "binding", "binding_manifest", "head", "reviewed_head", "review_clearance"):
            self.assertEqual(failed.state.get(key), original.get(key), key)
        again, process = self.context(state=failed.state)
        again.runtime = dataclasses.replace(again.runtime, binding=lambda _root: "moved")
        with unittest.mock.patch("sd_ship_review.is_ancestor", return_value=True):
            again.review(HEAD)
        self.assertEqual(process.call_count, 2)
        self.assertEqual(len(again.state["passes"]), 2)
        self.assertIn("review_binding_change", again.state["passes"][1])

    def test_a_gate_failure_after_a_clean_review_releases_the_pass(self):
        """sd:2605. The gate runs after a review that cleared; when it fails the
        head cannot ship, and the next prepare reviews the fixed branch again."""
        cleared = {**GATE_FAILED, "outcomes": [{"backend": "automatic", "status": "clean"}],
                   "reviewed_by": ["automatic"], "completed_reviews": 1}
        review, _process = self.context(report_changes=cleared)
        with self.assertRaisesRegex(ship.Refusal, "after the review cleared; the review pass was released") as caught:
            review.review(HEAD)
        self.assertIn("timed out after 900s", str(caught.exception))
        self.assertEqual(review.state["passes"], [])
        self.assertIsNone(review.state.get("reviewed_head"))
        self.assertEqual(review.state["review_preflight_error"]["kind"], "gate_failed")

    def test_a_blocking_finding_beside_a_failed_gate_still_spends_its_pass(self):
        """Not a gate failure: the finding refuses the head on its own."""
        finding = {"path": "a.py", "line": 1, "severity": "high", "instances": ["src.py:1"], "summary": "s", "disposition": "blocking"}
        blocked = {**GATE_FAILED, "outcomes": [{"backend": "automatic", "status": "findings"}],
                   "reviewed_by": ["automatic"], "completed_reviews": 1, "findings": [finding]}
        review, _process = self.context(report_changes=blocked)
        with self.assertRaises(ship.Refusal) as caught:
            review.review(HEAD)
        self.assertNotIn("pass was released", str(caught.exception))
        self.assertEqual(len(review.state["passes"]), 1)


#: What sd-review reports when the review cleared and the gate then failed (sd:2721).
CLEARED = {**GATE_FAILED, "cleared_status": "clean", "outcomes": [{"backend": "automatic", "status": "clean"}],
           "reviewed_by": ["automatic"], "completed_reviews": 1}


class AClearedReviewOutlivesItsGate(unittest.TestCase):
    """sd:2721. A gate that fails after a cleared review keeps the review: sd:2671 ran three full reviews for load flakes."""

    context = provider_tests.ProviderSelection.context

    def kept(self) -> dict:
        review, _process = self.context(report_changes=CLEARED)
        with self.assertRaisesRegex(ship.Refusal, "after the review cleared; the review pass is kept") as caught:
            review.review(HEAD)
        self.assertEqual(caught.exception.workflow["blocker"]["code"], "gate_failed")
        self.assertIn("timed out after 900s", str(caught.exception))
        return review.state

    def gate(self, status: str):
        check = {"status": status, "exit_code": 0 if status == "pass" else 1, "detail": "gate-again", "checks": None,
                 "summary": f"sd-check {status}"}
        return unittest.mock.patch.object(sd_ship_review, "adjudicated_check", return_value=check)

    def test_the_failure_keeps_the_pass_and_names_no_reviewed_head(self):
        state = self.kept()
        self.assertEqual([entry["report"]["status"] for entry in state["passes"]], ["gate_failed"])
        self.assertIsNone(state.get("reviewed_head"))
        self.assertEqual(state["review_preflight_error"]["kind"], "gate_failed")

    def test_a_review_short_of_its_depth_is_released_as_before(self):
        review, _process = self.context(report_changes={**CLEARED, "completed_reviews": 0})
        with self.assertRaisesRegex(ship.Refusal, "the review pass was released"):
            review.review(HEAD)
        self.assertEqual(review.state["passes"], [])

    def test_the_next_prepare_at_that_head_runs_only_the_gate(self):
        review, process = self.context(state=self.kept())
        with self.gate("pass") as gate:
            review.review(HEAD)
        self.assertEqual((process.call_count, gate.call_args.args[1]), (0, HEAD))
        [entry] = review.state["passes"]
        self.assertEqual((entry["report"]["status"], entry["report"]["check"]["status"]), ("clean", "pass"))
        self.assertEqual(entry["report"]["failed_check"], GATE_FAILED["check"])
        self.assertEqual(review.state["reviewed_head"], HEAD)
        self.assertIsNone(review.state["review_preflight_error"])

    def test_a_gate_that_fails_again_keeps_the_pass_and_refuses(self):
        review, process = self.context(state=self.kept())
        with self.gate("fail"), self.assertRaisesRegex(ship.Refusal, "failed again at .*; its review pass stays kept"):
            review.review(HEAD)
        self.assertEqual(process.call_count, 0)
        self.assertEqual([entry["report"]["status"] for entry in review.state["passes"]], ["gate_failed"])
        self.assertIsNone(review.state.get("reviewed_head"))

    def caught_up(self, status: str):
        """The kept pass met at a clean catch-up merge of its head, as the lane's `--catch-up` prepare makes (sd:3474)."""
        head = "d" * 40
        review, process = self.context(state={**self.kept(), "base": "main"}, head=head)
        carried = {"from": HEAD, "to": head, "patch_id": "e" * 40, "merges": [head]}
        with self.gate(status) as gate, unittest.mock.patch.object(sd_ship_review, "carry_forward", return_value=carried), \
                unittest.mock.patch("sd_ship_review.is_ancestor", return_value=True):
            if status == "pass":
                review.review(head)
            else:
                with self.assertRaisesRegex(ship.Refusal, "failed again at .*; its review pass stays kept"):
                    review.review(head)
        self.assertEqual(process.call_count, 0, "a reviewer was asked")
        self.assertEqual(gate.call_args.args[1], head)
        return review, head

    def test_a_clean_catch_up_of_that_head_runs_only_the_gate(self):
        """sd:3474. The lane prepares with --catch-up, so a busy base moved the head
        before the retry: 26 of 32 kept passes paid a full review there."""
        review, head = self.caught_up("pass")
        [entry] = review.state["passes"]
        self.assertEqual((entry["head"], entry["report"]["status"], entry["report"]["check"]["status"]),
                         (HEAD, "clean", "pass"))
        self.assertEqual((review.state["reviewed_head"], review.state["review_carry_forward"]["from"]), (head, HEAD))
        self.assertIsNone(review.state["review_preflight_error"])

    def test_a_gate_that_fails_at_the_catch_up_keeps_the_pass_and_records_no_carry(self):
        review, _head = self.caught_up("fail")
        self.assertEqual([entry["report"]["status"] for entry in review.state["passes"]], ["gate_failed"])
        self.assertIsNone(review.state.get("reviewed_head"))
        self.assertNotIn("review_carry_forward", review.state)

    def test_a_hot_items_kept_pass_carries_by_the_hotfix_rule_and_says_so(self):
        """Failure table, clean-merge reuse: a hot item's retry at a clean merge of main reuses the lane's own
        cleared pass, `carry_forward` asked with `hot`, logs the reuse and runs only the gate."""
        head = "d" * 40
        review, process = self.context(state={**self.kept(), "base": "main"}, head=head)
        carried = {"from": HEAD, "to": head, "patch_id": None, "merges": [head], "hotfix": True}
        with self.gate("pass") as gate, \
                unittest.mock.patch.object(sd_ship_review, "carry_forward", return_value=carried) as carry, \
                unittest.mock.patch("sd_ship_review.is_ancestor", return_value=True), \
                unittest.mock.patch.object(type(review), "hot", return_value=True), \
                contextlib.redirect_stderr(io.StringIO()) as said:
            review.review(head)
        self.assertEqual(carry.call_args.kwargs, {"hot": True, "ruled": False})
        self.assertIn("sd-ship: lead review reused across a clean merge of main: ", said.getvalue())
        self.assertEqual((process.call_count, gate.call_args.args[1]), (0, head))
        self.assertEqual(review.state["review_carry_forward"]["hotfix"], True)

    def test_a_kept_pass_on_a_ruling_keeps_the_branch_file_fence(self):
        """sd:13395 review: a kept pass reruns the gate alone at the carry's head, no rebuttal test, so a
        ruling it rests on does not lift the base's nearness to the branch's files."""
        head = "d" * 40
        review, _process = self.context(state={**self.kept(), "base": "main"}, head=head)
        ruled = [{"path": "src.py", "line": 1, "summary": "x", "disposition": "blocking"}]
        with unittest.mock.patch.object(sd_ship_review, "carry_forward", return_value=None) as carry, \
                unittest.mock.patch.object(type(review), "ruled_rows", return_value=ruled), \
                unittest.mock.patch.object(type(review), "hot", return_value=False):
            self.assertFalse(review.carried_review(head))
        self.assertEqual(carry.call_args.kwargs, {"hot": False, "ruled": False})

    def test_a_kept_passs_hot_carry_after_off_reviews_the_head_and_does_not_refuse(self):
        """Review of sd:12719 round 2, save path `rerun_gate`: the gate rerun saved `reviewed_head` and a hotfix carry
        at the merge head; after Off, prepare at that head refused before dispatch on every retry. It now drops
        the lapsed carry and reviews the head."""
        head = "d" * 40
        review, _process = self.context(state={**self.kept(), "base": "main"}, head=head)
        carried = {"from": HEAD, "to": head, "patch_id": None, "merges": [head], "hotfix": True}
        with self.gate("pass"), unittest.mock.patch.object(sd_ship_review, "carry_forward", return_value=carried), \
                unittest.mock.patch("sd_ship_review.is_ancestor", return_value=True), \
                unittest.mock.patch.object(type(review), "hot", return_value=True), \
                contextlib.redirect_stderr(io.StringIO()):
            review.review(head)
        self.assertEqual((review.state["reviewed_head"], review.state["review_carry_forward"]["hotfix"]), (head, True))
        again, process = self.context(state=copy.deepcopy(review.state), head=head)
        with self.gate("pass"), unittest.mock.patch.object(sd_ship_review, "carry_forward", return_value=None), \
                unittest.mock.patch("sd_ship_review.is_ancestor", return_value=True), \
                unittest.mock.patch.object(type(again), "hot", return_value=False), \
                contextlib.redirect_stderr(io.StringIO()) as said:
            again.review(head)
        self.assertEqual(process.call_count, 2, "no reviewer was asked for the head the lapsed carry covered")
        self.assertIn("the item is no longer a hotfix", said.getvalue())
        self.assertNotIn("review_carry_forward", {k: v for k, v in again.state.items() if v})

    def test_a_cleared_blocking_pass_of_a_hot_item_asks_for_the_hotfix_carry(self):
        """sd:12869, replacing round 2 of sd:12719: a blocking pass cleared by rulings asked `carry_forward` with
        `hot` False, so a hot item's ruled pass was reviewed again at every clean merge of main. It now asks
        with `hot`; Off lapses such a carry as any other (`drop_lapsed_hotfix_carry`)."""
        head = "d" * 40
        state = copy.deepcopy({**self.kept(), "base": "main", "reviewed_head": HEAD,
                               "review_clearance": {"kind": "adjudicated"}})
        state["passes"][-1]["report"] = {**state["passes"][-1]["report"], "status": "blocking"}
        review, _process = self.context(state=state, head=head)
        with unittest.mock.patch.object(sd_ship_review, "carry_forward", return_value=None) as carry, \
                unittest.mock.patch.object(type(review), "hot", return_value=True), \
                unittest.mock.patch.object(type(review), "carriable", return_value=True):
            self.assertFalse(review.carried_review(head))
        self.assertEqual(carry.call_args.kwargs, {"hot": True, "ruled": False})

    def test_a_hotfix_mark_that_does_not_read_is_no_mark(self):
        """A failed or empty read of the item, or no item, is no hotfix: the narrow carry or a full review runs."""
        import sqlite3

        class Broken:
            def execute(self, *args):
                raise sqlite3.OperationalError("database is locked")

        class Row:
            def __init__(self, fields):
                self.fields = fields

            def execute(self, *args):
                return self

            def fetchone(self):
                return None if self.fields is None else {"fields": self.fields}

        self.assertFalse(sd_ship_review.hotfix_item(Broken(), 7))
        self.assertFalse(sd_ship_review.hotfix_item(Row(None), 7))
        self.assertFalse(sd_ship_review.hotfix_item(Row("{"), 7))
        self.assertFalse(sd_ship_review.hotfix_item(Row('{"hotfix": "hot"}'), None))
        self.assertFalse(sd_ship_review.hotfix_item(Row('{"hotfix": "hot"}'), True))
        self.assertTrue(sd_ship_review.hotfix_item(Row('{"hotfix": "hot"}'), 7))

    def test_a_catch_up_that_does_not_carry_is_reviewed(self):
        """A base change beside the branch's files, or a merge with content of its own: `carry_forward` says no."""
        head = "d" * 40
        review, process = self.context(state={**self.kept(), "base": "main"}, head=head)
        with self.gate("pass") as gate, unittest.mock.patch.object(sd_ship_review, "carry_forward", return_value=None), \
                unittest.mock.patch("sd_ship_review.is_ancestor", return_value=True):
            review.review(head)
        self.assertEqual((process.call_count, gate.call_count), (2, 0))
        self.assertEqual(len(review.state["passes"]), 2)

    def test_a_fix_after_it_is_verified_as_a_delta(self):
        fixed = "c" * 40
        review, process = self.context(state=self.kept(), head=fixed)
        with unittest.mock.patch("sd_ship_review.is_ancestor", return_value=True):
            review.review(fixed)
        argv = process.call_args_list[-1].args[1]
        self.assertEqual(argv[argv.index("--base") + 1], HEAD)
        self.assertIn("--verify-report", argv)
        # sd:3059: a killed `sd-ship` skips the folder's cleanup; its pid in the name lets the next gate start remove it.
        self.assertRegex(pathlib.Path(argv[argv.index("--verify-report") + 1]).parent.name, rf"sd-ship-verify-{os.getpid()}-")
        self.assertEqual(len(review.state["passes"]), 2)
        self.assertEqual(review.state["reviewed_head"], fixed)


NOT_RUN = {"status": "not_run", "exit_code": None, "reason": "the review is blocking; the gate runs on a head it does not block"}
FINDING = {"path": "a.py", "line": 1, "severity": "high", "instances": ["src.py:1"], "summary": "wrong", "family": "correctness",
           "disposition": "blocking", "backend": "automatic"}


class ABlockingReviewRunsNoGate(unittest.TestCase):
    """sd:2605. sd-review runs the gate only after a review that does not block."""

    context = provider_tests.ProviderSelection.context

    def blocked(self) -> dict:
        return {"status": "blocking", "check": dict(NOT_RUN), "findings": [dict(FINDING)],
                "outcomes": [{"backend": "automatic", "status": "findings"}]}

    def test_the_refusal_says_the_gate_did_not_run_and_carries_the_check(self):
        review, _process = self.context(report_changes=self.blocked())
        review.args.item = 42
        # The fake store reads nothing; no rebuttal carries here (sd:11974 adds the carry).
        with unittest.mock.patch("sd_ship_dispositions.carry_rejections", return_value=(False, frozenset())), \
                self.assertRaises(ship.Refusal) as caught:
            review.review(HEAD)
        self.assertEqual(caught.exception.workflow["blocker"]["code"], "review_blocking")
        self.assertIn("the gate did not run, so no test has passed at this head", str(caught.exception))
        self.assertEqual(caught.exception.details["check"], NOT_RUN)
        self.assertEqual(review.state["passes"][-1]["report"]["check"], NOT_RUN)

    def test_a_blocked_report_with_no_gate_is_complete(self):
        report = {**self.blocked(), "subject": {"head": HEAD}, "scope": "branch",
                  "requested_reviews": 1, "completed_reviews": 1}
        last = {"head": HEAD, "report": report, "exit_code": 1}
        self.assertIs(sd_ship_review.complete_report(last, HEAD, None), report)

    def test_a_clean_report_with_no_gate_is_not(self):
        report = {"status": "clean", "check": dict(NOT_RUN), "findings": [], "subject": {"head": HEAD},
                  "scope": "branch", "requested_reviews": 1, "completed_reviews": 1}
        last = {"head": HEAD, "report": report, "exit_code": 0}
        with self.assertRaisesRegex(ship.Refusal, "incomplete"):
            sd_ship_review.complete_report(last, HEAD, HEAD)


class TheRealGateFailureIsRecognised(review_tests.ReviewFixture):
    """The predicate read against what sd-review emits, not a hand-built report."""

    # Imported as a module, so the loader does not collect its classes here.
    prepare = review_tests.PipelineTests.prepare
    run_review = review_tests.PipelineTests.run_review

    def test_a_failing_unittest_gate_keeps_its_output_in_the_receipt(self):
        """sd:1484. `check.detail` is sd-check's own stderr, empty when a test
        fails; the failure is in `checks[].stdout/stderr`. The release kept
        only `detail`, so the receipt said the gate failed and not why, and
        learning why meant running the gate again."""
        root = self.make_repo()
        (root / "test_gate.py").write_text(
            "import unittest\n\n\nclass Gate(unittest.TestCase):\n"
            "    def test_sd1484_marker(self):\n        self.assertEqual(1, 2)\n", encoding="utf-8")
        self.local_block(root, f"check: {sys.executable} -m unittest test_gate")
        check = sd_review.run_check(root, sd_review.subprocess_runner, self.environment(), 60)
        self.assertEqual(check["status"], "fail")
        review, _process = GateFailureSpendsNoPass.context(self, report_changes={**GATE_FAILED, "check": check})
        with self.assertRaisesRegex(ship.Refusal, "no review pass was spent") as caught:
            review.review(HEAD)
        receipt = review.state["review_preflight_error"]
        kept = receipt["checks"]
        self.assertEqual([(c["name"], c["status"], c["exit_code"]) for c in kept], [("check", "fail", 1), ("test", "absent", None), ("lint", "absent", None)])
        self.assertIn("FAIL: test_sd1484_marker", kept[0]["stderr"])
        self.assertIn("AssertionError: 1 != 2", str(caught.exception))

    def test_the_kept_output_is_bounded(self):
        noisy = {"name": "test", "status": "fail", "exit_code": 1, "reason": "",
                 "stdout": "o" * 10000 + "END-OUT", "stderr": "e" * 10000 + "END-ERR", "command": ["make", "test"]}
        report = {**GATE_FAILED, "check": {**GATE_FAILED["check"], "checks": [noisy] * 5}}
        review, _process = GateFailureSpendsNoPass.context(self, report_changes=report)
        with self.assertRaises(ship.Refusal):
            review.review(HEAD)
        kept = review.state["review_preflight_error"]["checks"]
        self.assertEqual(len(kept), len(sd_ship_review.sd_lib.CHECK_NAMES))
        for record in kept:
            self.assertEqual(len(record["stdout"]), 4096)
            self.assertTrue(record["stdout"].endswith("END-OUT"))
            self.assertTrue(record["stderr"].endswith("END-ERR"))

    def test_sd_review_s_gate_failure_is_the_shape_sd_ship_releases(self):
        root = self.make_repo()
        self.prepare(root)
        runner = FakeRunner({"sd-check": sd_review.Completed(1, "{}", "timed out after 900s")})
        result = self.run_review(root, runner)
        self.assertEqual(result["status"], "gate_failed")
        self.assertTrue(sd_ship_review.released_gate_failure(result, sd_review.EXIT_GATE))


class PrepareRunsTheLocalGate(unittest.TestCase):
    """sd:2041. Under `repo.ci = local`, prepare's check is the merge gate's, so its receipt serves the merge."""

    def argv(self, ci: str, state: dict) -> list[str]:
        review, process = provider_tests.ProviderSelection.context(self, state=state)
        with unittest.mock.patch.object(sd_ship_review.sd_lib, "repo_ci", lambda connection, root: ci):
            review.review(HEAD)
        return process.call_args_list[-1].args[1]

    def test_a_local_repository_asks_for_the_gate_check_against_its_base(self):
        argv = self.argv("local", {"passes": [], "base": "main"})
        self.assertEqual(argv[argv.index("--gate-check") + 1], "main")

    def test_a_github_repository_runs_the_check_as_before(self):
        self.assertNotIn("--gate-check", self.argv("github", {"passes": [], "base": "main"}))

    def test_a_docs_only_failure_keeps_its_docs_row(self):
        rows = [{"name": name, "status": "skipped"} for name in sd_ship_review.sd_lib.CHECK_NAMES]
        rows.append({"name": "docs", "status": "fail", "exit_code": 1, "stdout": "broken link"})
        kept = sd_ship_review.gate_diagnostics({"checks": rows}, 4096)
        self.assertEqual([record["name"] for record in kept], [*sd_ship_review.sd_lib.CHECK_NAMES, "docs"])
        self.assertEqual(kept[-1]["stdout"], "broken link")


class TimingPlanCarriesTheGatesBound(unittest.TestCase):
    """sd:2041. The watchdog counts the gate's own bound once, beside each reviewer's phase."""

    TIMING = {"setup_seconds": 3600, "phase_seconds": 1800, "check_seconds": 3600, "execution_seconds": 10800,
              "candidates": [{"name": "a", "recipient": "a@fixture"}, {"name": "b", "recipient": "b@fixture"}]}

    def plan(self, timing: dict) -> dict:
        report = {"status": "explained", "requested_reviews": 2, "timing": timing}
        return ship.timing_plan(ship.subprocess.CompletedProcess([], 0, ship.json.dumps(report), ""))

    def test_a_plan_with_a_gate_bound_is_accepted(self):
        self.assertEqual(self.plan(self.TIMING)["execution_seconds"], 10800)

    def test_a_total_that_does_not_count_the_gate_bound_is_refused(self):
        for change in ({"execution_seconds": 9000}, {"check_seconds": 0}, {"check_seconds": True},
                       {"check_seconds": 3600.0}):
            with self.subTest(change=change), self.assertRaises(ship.Refusal):
                self.plan({**self.TIMING, **change})


class TimingPlanCarriesTheSlotBound(TimingPlanCarriesTheGatesBound):
    """sd:2611. The gate-slot wait is its own phase; a plan from before it has none."""

    SLOT = {**TimingPlanCarriesTheGatesBound.TIMING, "slot_seconds": 14400, "execution_seconds": 10800 + 14400}

    def test_a_plan_that_counts_the_slot_bound_is_accepted(self):
        self.assertEqual(self.plan(self.SLOT)["execution_seconds"], 25200)

    def test_a_plan_without_a_slot_bound_is_accepted_as_before(self):
        self.assertNotIn("slot_seconds", self.TIMING)
        self.assertEqual(self.plan(self.TIMING)["execution_seconds"], 10800)

    def test_a_slot_bound_the_total_does_not_count_or_that_is_not_a_count_is_refused(self):
        for change in ({"execution_seconds": 10800}, {"slot_seconds": -1, "execution_seconds": 10799},
                       {"slot_seconds": True, "execution_seconds": 10801}, {"slot_seconds": 14400.0}):
            with self.subTest(change=change), self.assertRaises(ship.Refusal):
                self.plan({**self.SLOT, **change})


class ReviewTimeoutReachesTheGate(unittest.TestCase):
    def test_sd_review_hands_its_phase_budget_to_sd_check(self):
        """The phase budget sd-review plans for the gate is the limit sd-check uses."""
        runner = FakeRunner({})
        sd_review.run_check(provider_tests.fixture.ROOT, runner, {}, 2400)
        argv = runner.calls[0]["argv"]
        self.assertEqual(argv[argv.index("--timeout") + 1], "2400")

    def test_prepare_forwards_review_timeout_to_both_sd_review_stages(self):
        review, process = provider_tests.ProviderSelection.context(self)
        review.args.review_timeout = 3000
        review.review(HEAD)
        for call in process.call_args_list:
            argv = call.args[1]
            self.assertEqual(argv[argv.index("--timeout") + 1], "3000")

    def test_prepare_without_review_timeout_forwards_none(self):
        review, process = provider_tests.ProviderSelection.context(self)
        review.review(HEAD)
        self.assertTrue(all("--timeout" not in call.args[1] for call in process.call_args_list))

    def test_the_parser_takes_a_positive_review_timeout_on_every_dispatch_surface(self):
        for args in (["prepare", "--item", "42"], ["prepare", "--no-item", "--review-id", "record"],
                     ["review", "--no-item", "--review-id", "record"]):
            with self.subTest(args=args):
                self.assertIsNone(ship.parser().parse_args(args).review_timeout)
                self.assertEqual(ship.parser().parse_args([*args, "--review-timeout", "3000"]).review_timeout, 3000)
                with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                    ship.parser().parse_args([*args, "--review-timeout", "0"])


#: A gate whose slot wait ran out at the lane's bound after a cleared review: no check ran (pack sd:7412).
SLOT_RAN_OUT = {**CLEARED, "check": {**CLEARED["check"], "detail": "no gate slot came free within 600s",
                                     "slot_ran_out": True}}
SLOT_CHECK = {"status": "fail", "exit_code": 1, "detail": "no gate slot came free within 600s", "checks": None,
              "summary": "sd-check fail", "slot_ran_out": True}


class ASlotWaitThatRanOut(unittest.TestCase):
    """pack sd:7412. The lane bounds the gate's slot wait by its run budget; a wait that ran out ran no gate, so the
    lane puts the entry back rather than fail it, and the kept review serves its next prepare."""

    context = provider_tests.ProviderSelection.context

    def refused(self, review, head=HEAD):
        with self.assertRaises(ship.Refusal) as caught:
            review.review(head)
        blocker = caught.exception.workflow["blocker"]
        self.assertEqual((blocker["code"], blocker["retryable"]), ("gate_slot_wait", True))
        return str(caught.exception)

    def test_it_keeps_the_cleared_review_and_names_its_own_code(self):
        review, _process = self.context(report_changes=SLOT_RAN_OUT)
        self.assertIn("the review pass is kept", self.refused(review))
        self.assertEqual([entry["report"]["status"] for entry in review.state["passes"]], ["gate_failed"])

    def test_the_kept_reviews_gate_that_waits_again_names_it_too(self):
        review, process = self.context(state=AClearedReviewOutlivesItsGate.kept(self))
        with unittest.mock.patch.object(sd_ship_review, "adjudicated_check", return_value=SLOT_CHECK) as gate:
            self.assertIn("its review pass stays kept", self.refused(review))
        self.assertEqual(process.call_count, 0)
        self.assertEqual(gate.call_args.kwargs["slot_timeout"], ship.sd_lib.GATE_SLOT_SECONDS)

    def test_a_slot_wait_says_no_gate_ran_not_that_the_gate_failed(self):
        """sd:13239: 41 slot waits read 'the repository gate failed' though no check ran."""
        review, _process = self.context(report_changes=SLOT_RAN_OUT)
        said = self.refused(review)
        self.assertIn("no gate slot came free, so the repository gate did not run", said)
        self.assertNotIn("the repository gate failed", said)
        review, _process = self.context(state=AClearedReviewOutlivesItsGate.kept(self))
        with unittest.mock.patch.object(sd_ship_review, "adjudicated_check", return_value=SLOT_CHECK):
            said = self.refused(review)
        self.assertIn("no gate slot came free, so the repository gate did not run again", said)

    def test_gate_failed_words_names_each_kind_of_gate_refusal(self):
        self.assertEqual(sd_ship_review.gate_failed_words(SLOT_CHECK),
                         "no gate slot came free, so the repository gate did not run")
        for check in ({**SLOT_CHECK, "slot_ran_out": False}, {"status": "fail"}, {"slot_ran_out": "yes"}):
            self.assertEqual(sd_ship_review.gate_failed_words(check), "the repository gate failed")

    def test_a_gate_that_failed_its_checks_keeps_the_gate_failed_code(self):
        review, _process = self.context(state=AClearedReviewOutlivesItsGate.kept(self))
        failed = {**SLOT_CHECK, "slot_ran_out": False, "detail": "a test failed"}
        with unittest.mock.patch.object(sd_ship_review, "adjudicated_check", return_value=failed), \
                self.assertRaises(ship.Refusal) as caught:
            review.review(HEAD)
        self.assertEqual(caught.exception.workflow["blocker"]["code"], "gate_failed")

    def test_prepare_forwards_the_slot_bound_to_sd_review_and_its_own_gate(self):
        review, process = self.context(state=AClearedReviewOutlivesItsGate.kept(self))
        review.args.slot_timeout = 600
        with unittest.mock.patch.object(sd_ship_review, "adjudicated_check", return_value=SLOT_CHECK) as gate:
            self.refused(review)
        self.assertEqual(gate.call_args.kwargs["slot_timeout"], 600)
        review, process = self.context()
        review.args.slot_timeout = 600
        review.review(HEAD)
        for call in process.call_args_list:
            argv = call.args[1]
            self.assertEqual(argv[argv.index("--slot-timeout") + 1], "600")

    def test_the_parser_takes_a_slot_bound_up_to_the_gates_own(self):
        cap = ship.sd_lib.GATE_SLOT_SECONDS
        for args in (["prepare", "--item", "42"], ["prepare", "--no-item", "--review-id", "record"],
                     ["review", "--no-item", "--review-id", "record"]):
            with self.subTest(args=args):
                self.assertIsNone(ship.parser().parse_args(args).slot_timeout)
                self.assertEqual(ship.parser().parse_args([*args, "--slot-timeout", str(cap)]).slot_timeout, cap)
                for bad in ("0", "-1", str(cap + 1), "soon"):
                    with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                        ship.parser().parse_args([*args, "--slot-timeout", bad])

    def test_the_adjudicated_gate_queues_on_the_bound_and_says_when_it_ran_out(self):
        gate_run = importlib.import_module("sd_gate_run")
        ran_out = {"status": "failure", "exit_code": 1, "head": HEAD, "stderr": "",
                   "report": {"checks": [], "gate_slot": {"timed_out": True}}}
        with unittest.mock.patch.object(gate_run, "check_in_worktree", return_value=ran_out) as gate:
            check = sd_ship_review.adjudicated_check(pathlib.Path("."), HEAD, None, None, 60, slot_timeout=600)
        self.assertEqual((gate.call_args.kwargs["slot_timeout"], check["status"], check.get("slot_ran_out")),
                         (600, "fail", True))
        with unittest.mock.patch.object(gate_run, "check_in_worktree", return_value={**ran_out, "report": {}}):
            check = sd_ship_review.adjudicated_check(pathlib.Path("."), HEAD, None, None, 60)
        self.assertNotIn("slot_ran_out", check)


#: A gate that failed in one test of one shard, as `sd-check` reports it (sd:9768).
FLAKY_TEST = "tests.test_example.Case.test_a"
SHARD = "shard tests.test_example: 4s exit=1"
#: The notes a flake and a failed rerun write.
FLAKE, RERUN_FAILED = "Gate flake: ", "Gate rerun failed: "
OUTPUT = ("test runner: workers=2 shards=2\nshard tests.test_other: start\nOK\nshard tests.test_other: 2s exit=0\n"
          f"shard tests.test_example: start\nFAIL: test_a ({FLAKY_TEST})\nAssertionError: git failed\n"
          f"Ran 3 tests\nFAILED (failures=1)\n{SHARD}\nmake: *** [test] Error 1\n")


class AFlakyGateTestIsRerunAlone(unittest.TestCase):
    """sd:9768. A gate that failed in tests that pass alone on one rerun records a flake and goes on."""

    context = provider_tests.ProviderSelection.context

    def setUp(self):
        import tempfile

        from sd_db import connect, create_item, initialise
        from sd_db.writes import upsert_repo

        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        root = pathlib.Path(scratch.name)
        initialise(root / "sd.db")
        self.db = connect(root / "sd.db")
        self.addCleanup(self.db.close)
        upsert_repo(self.db, str(root / "repo"))
        self.item = create_item(self.db, kind="task", title="Example entry", repo=str(root / "repo"))
        (root / "check.log").write_text(OUTPUT, encoding="utf-8")
        self.row = {"name": "check", "status": "fail", "exit_code": 2, "stdout": "", "stderr": "",
                    "output_path": str(root / "check.log"), "failed_shards": [SHARD],
                    "failed_steps": [SHARD, "make target test"], "failure": OUTPUT[-200:]}

    def prepared(self, rerun=(0, "OK", ""), state=None, check=None):
        """One prepare whose cleared review's gate failed in FLAKY_TEST, the rerun answering `rerun`."""
        failed = {"status": "fail", "exit_code": 1, "detail": "", "checks": [check or self.row]}
        review, _process = self.context(report_changes={**CLEARED, "check": failed}, state=state)
        review.connection, review.identity = self.db, ship.ItemIdentity(self.item)
        with unittest.mock.patch.object(sd_ship_review, "rerun_tests", return_value=rerun, create=True) as rerun_mock:
            try:
                review.review(HEAD)
            except ship.Refusal as refusal:
                return review, rerun_mock, refusal
        return review, rerun_mock, None

    def saved_with_the_review(self, review, run):
        """Every save that records the flake also clears the review, in one write: a stop between two writes
        must not leave the once-per-entry retry spent with no cleared review to reuse it."""
        saves = []
        real = review.save

        def save(**updates):
            saves.append(set(updates))
            real(**updates)

        with unittest.mock.patch.object(review, "save", side_effect=save):
            run()
        flaked = [keys for keys in saves if "gate_flake" in keys]
        self.assertTrue(flaked, saves)
        for keys in flaked:
            self.assertLessEqual({"gate_flake", "passes", "reviewed_head"}, keys, saves)

    def notes(self, prefix):
        return [body for (body,) in self.db.execute("SELECT body FROM note WHERE substr(body, 1, ?) = ?",
                                                    (len(prefix), prefix))]

    def test_a_flaky_test_passes_on_rerun_and_the_entry_proceeds_with_a_flake_record(self):
        review, rerun, refused = self.prepared()
        self.assertIsNone(refused)
        self.assertEqual(rerun.call_args.args[1:], (HEAD, [FLAKY_TEST]), "only the failing test, alone, at head")
        [entry] = review.state["passes"]
        self.assertEqual((entry["report"]["status"], entry["report"]["check"]["status"]), ("clean", "pass"))
        self.assertEqual(entry["report"]["failed_check"]["status"], "fail")
        self.assertEqual(review.state["reviewed_head"], HEAD)
        self.assertEqual((review.state["gate_flake"]["head"], review.state["gate_flake"]["tests"]), (HEAD, [FLAKY_TEST]))
        [note] = self.notes(FLAKE)
        self.assertIn(f"{FLAKY_TEST} failed the gate at {HEAD[:12]} and passed alone", note)
        listed = self.db.execute("SELECT id FROM item WHERE external_id = 'flake:tests.test_example'").fetchone()
        self.assertIsNotNone(listed, "the flake list holds the suite")
        self.assertEqual(len(self.notes(f"Gate flake in fixture/repo: {FLAKY_TEST}")), 1)

    def test_the_flake_is_saved_with_the_cleared_review(self):
        failed = {"status": "fail", "exit_code": 1, "detail": "", "checks": [self.row]}
        review, _process = self.context(report_changes={**CLEARED, "check": failed})
        review.connection, review.identity = self.db, ship.ItemIdentity(self.item)
        with unittest.mock.patch.object(sd_ship_review, "rerun_tests", return_value=(0, "OK", "")):
            self.saved_with_the_review(review, lambda: review.review(HEAD))
        state = AClearedReviewOutlivesItsGate.kept(self)
        review, _process = self.context(state=state)
        review.connection, review.identity = self.db, ship.ItemIdentity(self.item)
        with unittest.mock.patch.object(sd_ship_review, "adjudicated_check", return_value=failed), \
                unittest.mock.patch.object(sd_ship_review, "rerun_tests", return_value=(0, "OK", "")):
            self.saved_with_the_review(review, lambda: review.review(HEAD))

    def test_only_the_whole_output_can_show_that_only_tests_failed(self):
        """An excerpt can leave out a runner error or a skip summary: with no whole output, no flake."""
        excerpt = {**self.row, "output_path": None, "failure": OUTPUT}
        gone = {**self.row, "output_path": str(pathlib.Path(self.row["output_path"]).with_name("gone.log")),
                "failure": OUTPUT}
        for name, row in (("excerpt", excerpt), ("gone", gone)):
            with self.subTest(name):
                self.assertEqual(sd_ship_review.failed_tests({"checks": [row]}), [])
        _review, rerun, refused = self.prepared(check=excerpt)
        self.assertIsNotNone(refused)
        self.assertEqual(rerun.call_count, 0)

    def test_a_real_failure_still_fails_and_is_noted(self):
        review, rerun, refused = self.prepared(rerun=(1, f"FAIL: test_a ({FLAKY_TEST})\nFAILED", ""))
        self.assertIsNotNone(refused)
        self.assertIn("after the review cleared; the review pass is kept", str(refused))
        self.assertEqual(rerun.call_count, 1)
        self.assertIsNone(review.state.get("reviewed_head"))
        self.assertEqual(len(self.notes(f"{RERUN_FAILED}{FLAKY_TEST} at ")), 1)
        self.assertEqual(self.notes(FLAKE), [])

    def test_an_unfinished_rerun_names_its_reason_not_exit_none(self):
        """Lead triage of sd:9768: a rerun that did not finish says why, not 'exit None'."""
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            _review, _rerun, refused = self.prepared(rerun=(None, "", "no worktree of 0123456789ab: boom"))
        self.assertIsNotNone(refused)
        self.assertNotIn("exit None", stderr.getvalue())
        self.assertIn("no worktree of 0123456789ab: boom", stderr.getvalue())

    def test_a_rerun_failure_it_cannot_name_bars_every_rerun_test(self):
        """Review of sd:9768: a rerun that failed in a header the parser cannot read bars all it reran."""
        odd = "FAIL: test_e\u0301 (tests.test_example.Case.test_e\u0301)"
        _review, _rerun, refused = self.prepared(rerun=(1, f"{odd}\nFAILED (failures=1)", ""))
        self.assertIsNotNone(refused)
        self.assertEqual(len(self.notes(f"{RERUN_FAILED}{FLAKY_TEST} at ")), 1)

    def test_a_skipped_rerun_says_so_without_a_skip_summary(self):
        """Gate of sd:9768: the refusal echoed the rerun's `OK (skipped=1)`, and `make test`'s skip check read that
        line in the gate's own log as a skipped test. It names the reason in words instead."""
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            _review, _rerun, refused = self.prepared(rerun=(0, "", "Ran 1 test\n\nOK (skipped=1)"))
        self.assertIsNotNone(refused)
        self.assertNotRegex(stderr.getvalue(), r"skipped=[1-9]")
        self.assertIn("skipped a test or passed one unexpectedly", stderr.getvalue())

    def test_a_second_flake_on_the_same_entry_fails(self):
        _review, rerun, refused = self.prepared(state={"passes": [], "gate_flake": {"head": HEAD, "tests": []}})
        self.assertIsNotNone(refused)
        self.assertEqual(rerun.call_count, 0)

    def test_a_test_that_failed_its_rerun_this_week_is_not_rerun(self):
        from sd_db.writes import add_note

        add_note(self.db, self.item, "comment", f"{RERUN_FAILED}{FLAKY_TEST} at 0123456789ab: x")
        _review, rerun, refused = self.prepared()
        self.assertIsNotNone(refused)
        self.assertEqual(rerun.call_count, 0)

    def test_a_rerun_failure_of_a_longer_named_test_does_not_bar_this_one(self):
        """A name that extends FLAKY_TEST is another test: matched whole, never by prefix."""
        from sd_db.writes import add_note

        add_note(self.db, self.item, "comment", f"{RERUN_FAILED}{FLAKY_TEST}b at 0123456789ab")
        _review, rerun, refused = self.prepared()
        self.assertIsNone(refused)
        self.assertEqual(rerun.call_count, 1)

    def test_the_kept_reviews_gate_alone_takes_the_flake_retry_too(self):
        """The next prepare at the head runs only the gate (`rerun_gate`): a flake there goes on as well."""
        state = AClearedReviewOutlivesItsGate.kept(self)
        review, _process = self.context(state=state)
        review.connection, review.identity = self.db, ship.ItemIdentity(self.item)
        failed = {"status": "fail", "exit_code": 1, "detail": "", "checks": [self.row]}
        with unittest.mock.patch.object(sd_ship_review, "adjudicated_check", return_value=failed), \
                unittest.mock.patch.object(sd_ship_review, "rerun_tests", return_value=(0, "OK", ""), create=True):
            review.review(HEAD)
        self.assertEqual(review.state["reviewed_head"], HEAD)
        self.assertEqual(review.state["passes"][-1]["report"]["check"]["flake"]["tests"], [FLAKY_TEST])

    def test_only_a_finished_shard_with_unittests_failure_exit_is_a_flake(self):
        """Review of sd:9768: a shard killed after it printed a unittest failure (exit 137), one whose end line
        only starts like the listed step, or one that never wrote its end line, is no flake: only a complete
        `shard X: Ns exit=1` line counts, read from the whole output."""
        log = pathlib.Path(self.row["output_path"])
        killed = OUTPUT.replace(SHARD, "shard tests.test_example: 4s exit=137")
        cases = (("killed, listed as killed", killed, ["shard tests.test_example: 4s exit=137", "make target test"]),
                 ("killed, listed as exit=1", killed, [SHARD, "make target test"]),
                 ("no end line", OUTPUT.replace(SHARD, ""), ["make target test"]),
                 ("an unlisted failing shard", OUTPUT.replace("shard tests.test_other: 2s exit=0",
                                                               "shard tests.test_other: 2s exit=2"),
                  [SHARD, "make target test"]))
        for name, text, steps in cases:
            with self.subTest(name):
                log.write_text(text, encoding="utf-8")
                self.assertEqual(sd_ship_review.failed_tests({"checks": [{**self.row, "failed_steps": steps}]}), [])
        log.write_text(OUTPUT, encoding="utf-8")
        self.assertEqual(sd_ship_review.failed_tests({"checks": [self.row]}), [FLAKY_TEST])

    def test_a_failure_header_a_passing_shard_printed_is_not_rerun(self):
        """Review of sd:9770 (sd:9866): only a failing shard's FAIL lines name the tests to rerun; one a passing
        shard printed, such as a test that checks a runner's output, is not a failure."""
        log = pathlib.Path(self.row["output_path"])
        log.write_text(OUTPUT.replace("shard tests.test_other: start\nOK\n", "shard tests.test_other: start\n"
                                      "FAIL: test_b (tests.test_other.Case.test_b)\nOK\n"), encoding="utf-8")
        self.assertEqual(sd_ship_review.failed_tests({"checks": [self.row]}), [FLAKY_TEST])

    def test_an_early_end_line_inside_a_shard_hides_no_failure(self):
        """Lane review of sd:9866: a test that prints its own shard's end line mid-run must not hide a later
        failure. Since the class pass of sd:9862 a quoted marker makes the gate no flake at all, so the gate
        failure stands with both failures in it."""
        log = pathlib.Path(self.row["output_path"])
        other = "tests.test_example.Case.test_b"
        log.write_text(OUTPUT.replace("Ran 3 tests\nFAILED (failures=1)\n",
                                      "shard tests.test_example: 0s exit=0\n"
                                      f"FAIL: test_b ({other})\nRan 3 tests\nFAILED (failures=2)\n"),
                       encoding="utf-8")
        self.assertEqual(sd_ship_review.failed_tests({"checks": [self.row]}), [])
        _review, rerun, refused = self.prepared()
        self.assertIsNotNone(refused)
        self.assertEqual(rerun.call_count, 0)

    def test_a_multiline_assertion_that_prints_runner_lines_is_no_flake(self):
        """Lane review of sd:9862: a failing test's message spans lines, as one that quotes a runner's output
        does. A start line in it moved the validated block past the real header, so the rerun named the quoted
        test, which passed, and dropped the one that failed. A shard whose start line repeats is no flake, and a
        quoted header alone fails the count."""
        log = pathlib.Path(self.row["output_path"])
        quoted = "FAIL: test_b (tests.test_example.Case.test_b)\n"
        cases = (("a quoted start line and header", "shard tests.test_example: start\n" + quoted),
                 ("a quoted header", quoted),
                 ("a start line quoted by another shard", None))
        for name, message in cases:
            with self.subTest(name):
                if message is None:
                    text = OUTPUT.replace("shard tests.test_other: start\nOK\n",
                                          "shard tests.test_other: start\nshard tests.test_example: start\nOK\n")
                else:
                    text = OUTPUT.replace("AssertionError: git failed\n", f"AssertionError: git failed\n{message}")
                log.write_text(text, encoding="utf-8")
                self.assertEqual(sd_ship_review.failed_tests({"checks": [self.row]}), [])
        log.write_text(OUTPUT, encoding="utf-8")
        self.assertEqual(sd_ship_review.failed_tests({"checks": [self.row]}), [FLAKY_TEST])

    def test_no_quoted_runner_marker_makes_a_flake(self):
        """Class pass of the lane review of sd:9862: a test's output can quote any line the parser trusts, in the
        failing shard's block, in a shard logged before it or in one logged after it. Each marker each block
        relies on must appear once and in runner order, and the headers must add up to the one summary; any
        quote breaks that, so the gate is no flake. One row each of the failure table in the PR body."""
        log = pathlib.Path(self.row["output_path"])
        planned, ok = "test runner: workers=2 shards=3", "OK\n"
        before = "shard tests.test_other: start\n{quote}OK\nshard tests.test_other: 2s exit=0\n"
        failing = (f"shard tests.test_example: start\nFAIL: test_a ({FLAKY_TEST})\nAssertionError: git failed\n"
                   "{quote}Ran 3 tests\nFAILED (failures=1)\n" + SHARD + "\n")
        after = "shard tests.test_last: start\n{quote}" + ok + "shard tests.test_last: 1s exit=0\n"

        def output(place, quote):
            parts = {"before": before, "failing": failing, "after": after}
            return planned + "\n" + "".join(text.format(quote=quote if name == place else "")
                                            for name, text in parts.items()) + "make: *** [test] Error 1\n"

        log.write_text(output(None, ""), encoding="utf-8")
        self.assertEqual(sd_ship_review.failed_tests({"checks": [self.row]}), [FLAKY_TEST])
        header = "FAIL: test_b (tests.test_example.Case.test_b)\n"
        quotes = {
            "the failing shard's start line": "shard tests.test_example: start\n",
            "the failing shard's start line and a header": "shard tests.test_example: start\n" + header,
            "the failing shard's end line, passing": "shard tests.test_example: 4s exit=0\n",
            "the failing shard's end line": SHARD + "\n",
            "the failing shard's end line and a later header": f"{SHARD}\n{header}",
            "another shard's start line": "shard tests.test_other: start\n",
            "another shard's end line, failing": "shard tests.test_other: 2s exit=1\n",
            "a shard the runner never planned": "shard tests.test_fake: start\nshard tests.test_fake: 1s exit=0\n",
            "the planned line": planned + "\n",
            "a header": header,
            "a summary": "FAILED (failures=1)\n",
            "a header and a summary": header + "FAILED (failures=1)\n",
            "a skip summary": "OK (skipped=1)\n",
        }
        for marker, quote in quotes.items():
            for place in ("failing", "before", "after"):
                if place != "failing" and ("header" in marker or marker == "a summary"):
                    continue  # a passing shard's headers and summary are never read (sd:9866)
                with self.subTest(marker=marker, place=place):
                    log.write_text(output(place, quote), encoding="utf-8")
                    self.assertEqual(sd_ship_review.failed_tests({"checks": [self.row]}), [])
        # Two failing shards, the gate's step only `make target test`: a quoted passing end line of the first,
        # printed by the second, hid the first's failure, and a rerun of the second's test alone cleared both.
        first = "tests.test_other.Case.test_c"
        both = output(None, "").replace(
            "OK\nshard tests.test_other: 2s exit=0\n",
            f"FAIL: test_c ({first})\nRan 1 test\nFAILED (failures=1)\nshard tests.test_other: 2s exit=1\n")
        row = {**self.row, "failed_steps": ["make target test"]}
        log.write_text(both, encoding="utf-8")
        self.assertEqual(sd_ship_review.failed_tests({"checks": [row]}), [first, FLAKY_TEST])
        log.write_text(both.replace("AssertionError: git failed\n",
                                    "AssertionError: git failed\nshard tests.test_other: 2s exit=0\n"),
                       encoding="utf-8")
        with self.subTest(marker="an earlier failing shard's end line, passing", place="failing"):
            self.assertEqual(sd_ship_review.failed_tests({"checks": [row]}), [])

    def test_only_a_failure_of_tests_alone_is_rerun(self):
        lint = {**self.row, "failed_steps": [SHARD, "make target lint"]}
        crashed = {**self.row, "failed_steps": ["shard tests.test_crash: 1s exit=1", "make target test"]}
        hung = {**self.row, "failed_steps": ["shard tests.test_example: unfinished"]}
        many = {**self.row, "output_path": None, "failed_steps": ["make target test"],
                "failure": "".join(f"FAIL: test_{n} (tests.m.C.test_{n})\n" for n in range(6))}
        self.assertEqual(sd_ship_review.failed_tests({"checks": [self.row]}), [FLAKY_TEST])
        for name, row in (("lint", lint), ("crashed", crashed), ("hung", hung), ("many", many)):
            with self.subTest(name):
                self.assertEqual(sd_ship_review.failed_tests({"checks": [row]}), [])
        _review, rerun, refused = self.prepared(check=lint)
        self.assertIsNotNone(refused)
        self.assertEqual(rerun.call_count, 0)

    def test_a_timed_out_gate_is_not_taken_for_a_flake(self):
        """A row that timed out after a failing shard finished never ran its other shards: it is no flake."""
        timed_out = {**self.row, "exit_code": None, "reason": "timed out after 900s"}
        unstarted = {**self.row, "exit_code": None, "reason": "cannot run make: not found"}
        for name, row in (("timed out", timed_out), ("unstarted", unstarted)):
            with self.subTest(name):
                self.assertEqual(sd_ship_review.failed_tests({"checks": [row]}), [])
        _review, rerun, refused = self.prepared(check=timed_out)
        self.assertIsNotNone(refused)
        self.assertEqual(rerun.call_count, 0)

    def test_a_gate_whose_runner_also_failed_is_no_flake(self):
        """`run-tests.py` failing to publish its results gives the same shard and step lines as a failed test:
        the test passing alone must not clear that second fault."""
        log = pathlib.Path(self.row["output_path"])
        log.write_text(OUTPUT + "error: could not publish this run's results to example; the files there are "
                       "not this run's.\n", encoding="utf-8")
        self.assertEqual(sd_ship_review.failed_tests({"checks": [self.row]}), [])
        log.write_text(OUTPUT + "Tests skipped locally; install required tools or make the skip explicit.\n",
                       encoding="utf-8")
        self.assertEqual(sd_ship_review.failed_tests({"checks": [self.row]}), [])
        _review, rerun, refused = self.prepared()
        self.assertIsNotNone(refused)
        self.assertEqual(rerun.call_count, 0)

    def test_a_gate_that_also_skipped_a_test_is_no_flake(self):
        """A failing shard ends `make test` before its skip refusal prints: a skip in the original output would
        fail the gate on its own, so the test that passes alone must not clear it."""
        log = pathlib.Path(self.row["output_path"])
        log.write_text(OUTPUT.replace("FAILED (failures=1)", "FAILED (failures=1, skipped=1)"), encoding="utf-8")
        self.assertEqual(sd_ship_review.failed_tests({"checks": [self.row]}), [])
        log.write_text(OUTPUT.replace("OK\n", "OK (skipped=2)\n", 1), encoding="utf-8")
        self.assertEqual(sd_ship_review.failed_tests({"checks": [self.row]}), [], "a skip in another shard")
        _review, rerun, refused = self.prepared()
        self.assertIsNotNone(refused)
        self.assertEqual(rerun.call_count, 0)

    def test_a_gate_with_an_unexpected_success_is_no_flake(self):
        """Every unittest outcome that fails a run besides FAIL and ERROR: an unexpected success fails the gate
        by itself, so the test that passes alone must not clear it."""
        log = pathlib.Path(self.row["output_path"])
        for name, extra in (("header", "UNEXPECTED SUCCESS: test_b (tests.test_example.Case.test_b)\n"),
                            ("summary", "FAILED (failures=1, unexpected successes=1)\n")):
            with self.subTest(name):
                log.write_text(OUTPUT.replace("Ran 3 tests\n", f"{extra}Ran 3 tests\n"), encoding="utf-8")
                self.assertEqual(sd_ship_review.failed_tests({"checks": [self.row]}), [])
        _review, rerun, refused = self.prepared()
        self.assertIsNotNone(refused)
        self.assertEqual(rerun.call_count, 0)

    def test_a_rerun_with_an_unexpected_success_is_no_pass(self):
        review, _rerun, refused = self.prepared(rerun=(0, "", "Ran 1 test\n\nOK (unexpected successes=1)\n"))
        self.assertIsNotNone(refused)
        self.assertEqual((self.notes(FLAKE), self.notes(RERUN_FAILED)), ([], []))

    def test_a_rerun_that_skipped_is_no_pass(self):
        """`make test` refuses a skip; a rerun that skipped the test (a missing tool) proves nothing and bars
        nothing."""
        review, _rerun, refused = self.prepared(rerun=(0, "", "Ran 1 test in 0.001s\n\nOK (skipped=1)\n"))
        self.assertIsNotNone(refused)
        self.assertEqual((self.notes(FLAKE), self.notes(RERUN_FAILED)), ([], []))
        self.assertIsNone(review.state.get("gate_flake"))

    def test_a_rerun_that_never_ran_the_test_bars_nothing(self):
        """An import or environment fault in the rerun names no failed test: the gate failure stands, but no
        test goes on the seven-day list for it."""
        for name, rerun in (("import", (1, "", "ImportError: No module named 'example'\nFAILED (errors=1)")),
                            ("timeout", (None, "", "timed out"))):
            with self.subTest(name):
                _review, _rerun, refused = self.prepared(rerun=rerun)
                self.assertIsNotNone(refused)
                self.assertEqual(self.notes(RERUN_FAILED), [])


class TheRerunRunsAtTheReviewedHead(unittest.TestCase):
    """sd:9768 review: the rerun runs in a clean worktree of the gate's head, never the caller's checkout."""

    def test_the_rerun_runs_in_a_clean_worktree_of_head(self):
        self.check_the_rerun(linked=False)

    def test_a_linked_temp_dir_names_the_interpreter_make_names(self):
        """sd:10530: with the RAM disk short the folder lies under the unresolved system temp dir
        (`/var` on macOS links to `/private/var`); make's `abspath` names the resolved path."""
        self.check_the_rerun(linked=True)

    def check_the_rerun(self, *, linked):
        import subprocess
        import tempfile

        import sd_gate_cache
        import sd_gate_run

        from tests.clean_env import clean_environment

        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        root = pathlib.Path(scratch.name) / "repo"
        root.mkdir()
        if linked:
            (pathlib.Path(scratch.name) / "place").mkdir()
            (pathlib.Path(scratch.name) / "link").symlink_to("place")
            place = unittest.mock.patch.object(sd_gate_cache, "worktree_place", return_value={
                "dir": str(pathlib.Path(scratch.name) / "link"), "prefix": "sd-gate-example-"})
            place.start()
            self.addCleanup(place.stop)

        def git(*args):
            return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True,
                                  text=True, env=clean_environment()).stdout.strip()

        git("init", "-q")
        # The gate's Makefile builds its environment first (`$(GATE_ENV)`), then names it relative to the tree.
        # In gate mode only, as the real one: the probe must see SD_LOCAL_GATE, the tests must not.
        (root / "Makefile").write_text(f"ifeq ($(SD_LOCAL_GATE),1)\nGATE_ENV := made\nendif\n"
                                       f"VENV_PYTHON = v/bin/python\nmade:\n"
                                       f"\t@mkdir -p v/bin && ln -sf {sys.executable} v/bin/python\n", encoding="utf-8")
        git("config", "user.email", "operator@example.test")
        git("config", "user.name", "operator")
        (root / "example.py").write_text("BROKEN = True\n", encoding="utf-8")
        (root / ".github/scripts").mkdir(parents=True)
        (root / ".github/scripts/run-tests.py").write_text(
            'RUNNER_GUARD = {"JEV_ENABLED": "0", "JEV_METER": "0", "JEV_CORPUS": "0"}\n', encoding="utf-8")
        git("add", "example.py", "Makefile", ".github/scripts/run-tests.py")
        git("commit", "-q", "-m", "head")
        head = git("rev-parse", "HEAD")
        (root / "example.py").write_text("BROKEN = False\n", encoding="utf-8")  # an uncommitted fix
        seen = {}

        def child(command, env, cwd, timeout):
            seen.update(cwd=pathlib.Path(cwd), command=command, env=env,
                        head=subprocess.run(["git", "-C", str(cwd), "rev-parse", "HEAD"], capture_output=True,
                                            text=True, env=clean_environment()).stdout.strip(),
                        text=(pathlib.Path(cwd) / "example.py").read_text(encoding="utf-8"))
            return 0, "OK", ""

        with unittest.mock.patch.object(sd_gate_run, "run_child", side_effect=child), \
                unittest.mock.patch.dict("os.environ", {"JEV_ENABLED": "1", "JEV_METER": "1"}):
            self.assertEqual(sd_ship_review.rerun_tests(root, head, [FLAKY_TEST]), (0, "OK", ""))
        self.assertEqual({key: seen["env"].get(key) for key in ("JEV_ENABLED", "JEV_METER", "JEV_CORPUS")},
                         {"JEV_ENABLED": "0", "JEV_METER": "0", "JEV_CORPUS": "0"},
                         "the runner's Jev guards at head: no live, metered call")
        # A boolean, never the mapping: a failure must not print the environment (it holds secrets).
        self.assertFalse("SD_LOCAL_GATE" in seen["env"], "the Makefile unexports it from its recipes")
        self.assertNotEqual(seen["cwd"].resolve(), root.resolve())
        self.assertEqual((seen["head"], seen["text"]), (head, "BROKEN = True\n"))
        self.assertEqual((seen["command"][0], seen["command"][-1]), (f"{seen['cwd']}/v/bin/python", FLAKY_TEST),
                         "the gate's interpreter, built and named by the Makefile at head")
        self.assertFalse(seen["cwd"].exists(), "the worktree is removed after the rerun")
        self.assertNotIn(str(seen["cwd"]), git("worktree", "list"))
        git("rm", "-q", "Makefile")
        git("commit", "-q", "-m", "no makefile")
        with unittest.mock.patch.object(sd_gate_run, "run_child", side_effect=child) as ran:
            code, _out, err = sd_ship_review.rerun_tests(root, git("rev-parse", "HEAD"), [FLAKY_TEST])
        self.assertEqual((code, ran.call_count), (None, 0), err)

    def test_each_test_reruns_in_its_shards_environment(self):
        """Review of sd:9768: a dashboard test imports `support` through `dashboard/tests`, as its gate shard
        runs it; every rerun gets the runner's `SD_REVIEW_SLOTS=0` and `SD_GATE_SLOTS=0`, so no gate test waits
        on a real slot. One child per test, so each gets its own shard's path."""
        import subprocess
        import tempfile

        import sd_gate_run

        from tests.clean_env import clean_environment

        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        root = pathlib.Path(scratch.name) / "repo"
        root.mkdir()

        def git(*args):
            return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True,
                                  text=True, env=clean_environment()).stdout.strip()

        git("init", "-q")
        git("config", "user.email", "operator@example.test")
        git("config", "user.name", "operator")
        (root / "Makefile").write_text(f"VENV_PYTHON = {sys.executable}\n", encoding="utf-8")
        git("add", "Makefile")
        git("commit", "-q", "-m", "head")
        runs = []

        def child(command, env, cwd, timeout):
            runs.append((command[3:], env.get("PYTHONPATH"), env.get("SD_REVIEW_SLOTS"), env.get("SD_GATE_SLOTS"),
                         env.get("SD_AI_COMMAND_PACK_PYTHON"), str(cwd)))
            return 0, "", "OK"

        dashboard, sd_db = "dashboard.tests.test_example.Case.test_a", "tests.sd_db.test_example.Case.test_a"
        # As the gate's environment: no PATH entry in the checkout the rerun came from (sd:9866).
        (root / "bin").mkdir()
        paths = []

        def child_path(command, env, cwd, timeout):
            paths.append(env.get("PATH", ""))
            return child(command, env, cwd, timeout)

        with unittest.mock.patch.object(sd_gate_run, "run_child", side_effect=child_path), \
                unittest.mock.patch.dict("os.environ", {"SD_REVIEW_SLOTS": "4", "PYTHONPATH": "/elsewhere",
                                                        "PATH": f"{root / 'bin'}{os.pathsep}{os.environ['PATH']}"}):
            code, _out, _err = sd_ship_review.rerun_tests(root, git("rev-parse", "HEAD"), [FLAKY_TEST, dashboard, sd_db])
        self.assertEqual(code, 0)
        self.assertEqual([run[0] for run in runs], [[FLAKY_TEST], [dashboard], [sd_db]])
        tree = runs[0][5]
        self.assertEqual([run[1] for run in runs],
                         [None, f"{tree}/dashboard:{tree}/lib:{tree}/dashboard/tests", None])
        self.assertEqual({run[2:5] for run in runs}, {("0", "0", sys.executable)})
        self.assertTrue(paths and not any(str((root / "bin").resolve()) in path.split(os.pathsep) for path in paths))

    def test_a_later_unfinished_rerun_keeps_an_earlier_failures_code(self):
        """Lead triage of sd:9768: a test that failed alone stays failed when a later one times out; the
        timeout's reason ends the error output."""
        import subprocess
        import tempfile

        import sd_gate_run

        from tests.clean_env import clean_environment

        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        root = pathlib.Path(scratch.name) / "repo"
        root.mkdir()

        def git(*args):
            return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True,
                                  text=True, env=clean_environment()).stdout.strip()

        git("init", "-q")
        git("config", "user.email", "operator@example.test")
        git("config", "user.name", "operator")
        (root / "Makefile").write_text(f"VENV_PYTHON = {sys.executable}\n", encoding="utf-8")
        git("add", "Makefile")
        git("commit", "-q", "-m", "head")
        answers = iter([(1, "", f"FAIL: test_a ({FLAKY_TEST})"), (None, "sd-check could not finish: timeout", "")])
        with unittest.mock.patch.object(sd_gate_run, "run_child", side_effect=lambda *_a: next(answers)):
            code, _out, err = sd_ship_review.rerun_tests(root, git("rev-parse", "HEAD"),
                                                         [FLAKY_TEST, f"{FLAKY_TEST}_other"])
        self.assertEqual(code, 1)
        self.assertTrue(err.endswith("sd-check could not finish: timeout"), err)

    def test_a_planned_shard_with_no_log_is_no_flake(self):
        """Review of sd:9768: the runner prints the planned shard count and appends only the logs that exist, so a
        shard `xargs` never launched leaves no start line; a gate with fewer finished shards than planned is no
        flake. A gate output with no planned count says nothing either way, so it is none too."""
        root = pathlib.Path(self.enterContext(__import__("tempfile").TemporaryDirectory()))
        for name, text, expected in (
                ("planned and finished", OUTPUT, [FLAKY_TEST]),
                ("one never launched", OUTPUT.replace("shards=2", "shards=3"), []),
                ("no planned count", OUTPUT.replace("test runner: workers=2 shards=2\n", ""), [])):
            with self.subTest(name):
                (root / "check.log").write_text(text, encoding="utf-8")
                row = {"name": "check", "status": "fail", "exit_code": 2, "output_path": str(root / "check.log"),
                       "failed_steps": [SHARD, "make target test"]}
                self.assertEqual(sd_ship_review.failed_tests({"checks": [row]}), expected)

    def test_a_failing_shard_with_a_header_it_cannot_parse_is_no_flake(self):
        """Review of sd:9768: a valid test name with a combining mark escapes the header pattern; a shard whose
        headers do not all parse, or do not add up to its FAILED count, is no flake."""
        root = pathlib.Path(self.enterContext(__import__("tempfile").TemporaryDirectory()))
        odd = "FAIL: test_e\u0301 (tests.test_example.Case.test_e\u0301)\nAssertionError\n"
        for name, text in (
                ("unparsed header", OUTPUT.replace("Ran 3 tests\nFAILED (failures=1)",
                                                   f"{odd}Ran 3 tests\nFAILED (failures=2)")),
                ("count above headers", OUTPUT.replace("FAILED (failures=1)", "FAILED (failures=1, errors=1)"))):
            with self.subTest(name):
                (root / "check.log").write_text(text, encoding="utf-8")
                row = {"name": "check", "status": "fail", "exit_code": 2, "output_path": str(root / "check.log"),
                       "failed_steps": [SHARD, "make target test"]}
                self.assertEqual(sd_ship_review.failed_tests({"checks": [row]}), [])
        (root / "check.log").write_text(OUTPUT.replace("FAILED (failures=1)", "FAILED (failures=1, expected failures=2)"),
                                        encoding="utf-8")
        row = {"name": "check", "status": "fail", "exit_code": 2, "output_path": str(root / "check.log"),
               "failed_steps": [SHARD, "make target test"]}
        self.assertEqual(sd_ship_review.failed_tests({"checks": [row]}), [FLAKY_TEST], "expected failures pass")

    def test_the_interpreter_probe_ends_its_whole_group_at_its_deadline(self):
        """Review of sd:9768: a provisioning child of the probe's `make` must not outlive the timeout and keep
        writing while the rerun removes its worktree."""
        import tempfile

        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        tree = pathlib.Path(scratch.name)
        (tree / "Makefile").write_text("GATE_ENV = slow\nVENV_PYTHON = /usr/bin/true\n"
                                       "slow:\n\tsleep 30 & echo $$! > pid; wait\n", encoding="utf-8")
        with unittest.mock.patch.object(sd_ship_review.sd_lib, "gate_check_seconds", return_value=2):
            self.assertIsNone(sd_ship_review.gate_python(tree, dict(os.environ)))
        pid = int((tree / "pid").read_text(encoding="utf-8"))
        alive = True
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            alive = False
        if alive:
            os.kill(pid, 9)
        self.assertFalse(alive, "the probe's provisioning child outlived its deadline")

    def test_the_shard_rules_still_match_the_runner(self):
        """The rerun copies the shard rules `run-tests.py` and `make test` give: this fails when either moves."""
        root = pathlib.Path(__file__).resolve().parents[1]
        script = root / ".github/scripts/run-tests.py"
        runner = runpy.run_path(str(script))
        self.assertEqual(sd_ship_review.SHARD_PATHS, runner["SHARD_PATHS"])
        self.assertEqual(sd_ship_review.runner_guards(root), runner["RUNNER_GUARD"])
        text = script.read_text(encoding="utf-8")
        self.assertIn('env["SD_GATE_SLOTS"] = "0"', text)
        self.assertIn('env["SD_AI_COMMAND_PACK_PYTHON"] =', text)
        self.assertIn("SD_REVIEW_SLOTS=0", (root / "Makefile").read_text(encoding="utf-8"))

    def test_the_runners_guards_are_read_and_never_run(self):
        """sd:13610: a tree's runner is parsed; a file that cannot be read as one keeps Jev off."""
        with tempfile.TemporaryDirectory() as scratch:
            tree = pathlib.Path(scratch)
            script = tree / ".github/scripts/run-tests.py"
            script.parent.mkdir(parents=True)
            self.assertEqual(sd_ship_review.runner_guards(tree), {"JEV_ENABLED": "0"})
            for text, guards in (
                    ("raise SystemExit(9)\nRUNNER_GUARD = {'JEV_METER': '0'}\n", {"JEV_METER": "0"}),
                    ("RUNNER_GUARD = {'JEV_ENABLED': 0, 'GIT_CONFIG_COUNT': 3}\n", {"GIT_CONFIG_COUNT": "3"}),
                    ("RUNNER_GUARD = dict(JEV_METER='0')\n", {}), ("RUNNER_GUARD = ['JEV_METER']\n", {}),
                    ("RUNNER_GUARD = {\n", {}), ("\0", {})):
                with self.subTest(text=text):
                    script.write_text(text, encoding="utf-8")
                    self.assertEqual(sd_ship_review.runner_guards(tree), {"JEV_ENABLED": "0", **guards})


class ReviewKindSwitch(unittest.TestCase):
    """Review of build/sd-3728 at dc9ec1cb2: a lane pass that switched review kind, plain to a lens or back, ran
    full with `--resume-report` but carried no full-branch marker, so the history read it as a fix verification
    and refused its clean report: the branch could never land. The pass is marked, and the history accepts it."""

    context = provider_tests.ProviderSelection.context

    def switched(self, before, after, history=None):
        first, _process = self.context(report_changes={"lens": before})
        first.history = history or first.history
        with unittest.mock.patch("sd_ship_kind.branch_lens", return_value=(True, before, "")):
            first.review(HEAD)
        fixed = "c" * 40
        second, process = self.context(state=first.state, head=fixed, report_changes={"lens": after})
        second.history = history or second.history
        with unittest.mock.patch("sd_ship_kind.branch_lens", return_value=(True, after, "")), \
                unittest.mock.patch("sd_ship_review.is_ancestor", return_value=True):
            second.review(fixed)
        argv = process.call_args_list[-1].args[1]
        return second, argv

    def test_a_pass_that_switches_to_the_lens_is_a_full_branch_review_the_history_accepts(self):
        review, argv = self.switched(None, "research-brief")
        self.assertIn("--resume-report", argv)
        self.assertNotIn("--base", argv)
        self.assertEqual(review.state["passes"][-1]["review_kind_switch"]["to"], "research-brief")
        self.assertEqual(review.state["passes"][-1]["report"]["status"], "clean")

    def test_a_pass_that_switches_back_to_the_plain_review_is_accepted_too(self):
        review, argv = self.switched("research-brief", None)
        self.assertIn("--resume-report", argv)
        self.assertEqual(review.state["passes"][-1]["review_kind_switch"]["from"], "research-brief")
        self.assertEqual(review.state["passes"][-1]["report"]["status"], "clean")

    def test_a_no_item_review_that_switches_kind_is_accepted_both_ways(self):
        no_item = importlib.import_module("sd_ship_no_item").NoItemHistory
        for before, after in ((None, "research-brief"), ("research-brief", None)):
            with self.subTest(before=before, after=after):
                review, argv = self.switched(before, after, no_item())
                self.assertIn("--resume-report", argv)
                self.assertIn("review_kind_switch", review.state["passes"][-1])
                self.assertEqual(review.state["passes"][-1]["report"]["status"], "clean")

    def test_no_carry_or_reuse_stands_for_a_head_that_asks_for_another_review_kind(self):
        """Review of build/sd-3728 at 25710d813: a lens pass of a prose branch, its blocker ruled, carried to a
        head that added src.py without touching the cited file: `reusable_review` reached `carried_review`
        before any kind check, and `review_inputs` took the carried lens report, so src.py cleared with no
        plain review. The kind check runs first, in reuse, carry and the merge's read alike."""
        reviewed, _process = self.context(report_changes={"lens": "research-brief"})
        with unittest.mock.patch("sd_ship_kind.branch_lens", return_value=(True, "research-brief", "")):
            reviewed.review(HEAD)
        fixed = "c" * 40
        later, _process = self.context(state=reviewed.state, head=fixed)
        carry = unittest.mock.Mock(return_value=True)
        with unittest.mock.patch("sd_ship_kind.branch_lens", return_value=(True, None, "")), \
                unittest.mock.patch.object(later, "carried_review", carry):
            self.assertFalse(later.reusable_review(fixed, later.history.prior(later.state), False, False))
            self.assertFalse(later.reusable_review(HEAD, later.history.prior(later.state), False, False))
        carry.assert_not_called()
        later.state["review_carry_forward"] = {"from": HEAD, "to": fixed}
        later.state["reviewed_head"] = fixed
        with unittest.mock.patch("sd_ship_kind.branch_lens", return_value=(True, None, "")), \
                self.assertRaisesRegex(sd_ship_review.Refusal, "review kind"):
            later.review_inputs(fixed)

    def test_one_kind_still_verifies_the_fix(self):
        review, argv = self.switched("research-brief", "research-brief")
        self.assertIn("--verify-report", argv)
        self.assertNotIn("review_kind_switch", review.state["passes"][-1])

    #: The ref a no-item record is measured against in these tests, as `sd_lib.branch_base` answers it.
    TRUNK = "origin/trunk"

    @contextlib.contextmanager
    def no_item_review(self, stored, live="c" * 40, base=TRUNK):
        """A no-item record review in a repository that declares the lens: its state names no base branch.
        `stored` is the merge base its allocation recorded, `live` the fork git answers now against `base`, the
        ref the reviewer measures a branch against (an exception: it does not read). Yields the review, its
        process and each git argv the kind read ran."""
        review, process = self.context(state={"passes": [], "allocation": {"merge_base": stored}},
                                       report_changes={"lens": "research-brief"})
        review.history = importlib.import_module("sd_ship_no_item").NoItemHistory()
        real, ran = sd_ship_review.sd_lib.git_output, []

        def git(argv, *more, **named):
            if argv[0] == "merge-base" and argv[-1] == self.TRUNK:
                ran.append(argv)
                return live
            if argv[:2] == ["diff", "--name-only"]:
                ran.append(argv)
                return "briefs/brief.md\0"
            return real(argv, *more, **named)
        with unittest.mock.patch.object(sd_ship_review.sd_lib, "repo_declaration",
                                        return_value={"docs_skip": [], "lens": "research-brief"}), \
                unittest.mock.patch.object(sd_ship_review.sd_lib, "branch_base", side_effect=[base] * 99
                                           if isinstance(base, str) else base), \
                unittest.mock.patch.object(sd_ship_review.sd_lib, "git_output", side_effect=git):
            yield review, process, ran

    def test_a_no_item_review_reads_its_branch_from_the_fork_git_answers_now(self):
        """Review of sd:13023, filed as sd:14037: a no-item record names no base branch, so the kind read found
        no fork, and `sd-ship review --no-item` of a declared lens repository prose never passed `--lens`.
        Lead review of build/sd-4289: the fork is the one the reviewer reads, now, never the allocation one."""
        stored, live = "b" * 40, "c" * 40
        with self.no_item_review(stored, live) as (review, process, ran):
            review.review(HEAD)
            argv = process.call_args_list[-1].args[1]
            self.assertEqual(argv[argv.index("--lens") + 1] if "--lens" in argv else None, "research-brief")
            self.assertEqual(review.asked_kind(), (True, "research-brief", ""))
            self.assertEqual(review.other_kind(HEAD), "")
        listed = [row for row in ran if row[0] == "diff"]
        self.assertTrue(listed and all(row[-2] == live for row in listed), ran)
        self.assertEqual([row for row in ran if stored in row], [])
        self.assertEqual(review.state["passes"][-1]["report"]["lens"], "research-brief")

    def test_the_kind_is_judged_at_the_head_the_pass_names(self):
        """Lead review of build/sd-4289, class: the kind is read over the change the pass is recorded for. The
        pass names `head`; the kind read listed `HEAD`, whatever the checkout held by then."""
        with self.no_item_review("b" * 40) as (review, _process, ran):
            review.known_lens(HEAD)
        self.assertEqual([row for row in ran if row[0] == "merge-base"], [["merge-base", HEAD, self.TRUNK]])
        self.assertEqual({row[-1] for row in ran if row[0] == "diff"}, {HEAD})

    def test_a_stored_fork_never_reaches_git_and_never_decides_the_kind(self):
        """sd:14037, then the lead review of build/sd-4289: the allocation merge base is a stored value,
        read once. Whatever it holds, the kind is read from the live fork and git is handed none of it."""
        for stored in ("--output=escaped", "main", "b" * 39, "B" * 40, "b" * 40 + "\n", "", None, 7, ["b" * 40]):
            with self.subTest(stored=stored), self.no_item_review(stored) as (review, process, ran):
                review.review(HEAD)
                self.assertEqual(review.asked_kind(), (True, "research-brief", ""))
                self.assertIn("--lens", process.call_args_list[-1].args[1])
                self.assertEqual([row for row in ran if stored in row or str(stored) in row], [])

    def test_a_no_item_kind_is_unknown_while_its_base_or_its_fork_does_not_read(self):
        """Lead review of build/sd-4289, class: no fork read now is no kind. A base that does not read (an
        unread policy, no default branch) and a fork git cannot find both refuse before a pass is reserved;
        neither falls back to the allocation merge base."""
        unread = sd_ship_review.sd_lib.ConfigError("cannot resolve a base branch")
        for live, base, why in ((None, self.TRUNK, "git could not list the branch"),
                                ("c" * 40, unread, "the base it is measured against did not read")):
            with self.subTest(why=why), self.no_item_review("b" * 40, live, base) as (review, process, ran):
                with self.assertRaisesRegex(sd_ship_review.Refusal, f"is unknown: {why}.*no review pass was spent"):
                    review.review(HEAD)
                process.assert_not_called()
                self.assertEqual(review.asked_kind()[:2], (False, None))
                self.assertEqual(([row for row in ran if row[0] == "diff"], review.state["passes"]), ([], []))

    def test_a_no_item_kind_is_judged_from_the_fork_the_reviewer_reads(self):
        """Lead review of build/sd-4289, in a real repository. The allocation recorded its merge base; then
        main changed src.py, the branch caught up and put src.py back as it was at that old fork, beside its
        prose. From the stored fork only the prose differs, so the lens read a branch that changes code. From
        the fork the reviewer reads (`merge-base HEAD <its base>`) src.py differs: the review is the plain one."""
        import subprocess
        import tempfile

        from tests.clean_env import clean_environment
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = pathlib.Path(temp.name).resolve()

        def git(*argv):
            return subprocess.run(["git", "-c", "user.name=operator", "-c", "user.email=operator@example.test",
                                   "-c", "commit.gpgsign=false", *argv], cwd=root, check=True, capture_output=True,
                                  text=True, env=clean_environment()).stdout.strip()

        def commit(message, **files):
            for name, text in files.items():
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_text(text, encoding="utf-8")
            git("add", "-A")
            git("commit", "-q", "-m", message)
            return git("rev-parse", "HEAD")

        git("init", "-q", "-b", "main")
        stored = commit("base", **{"src.py": "one\n", "briefs/brief.md": "one\n"})
        git("checkout", "-q", "-b", "topic")
        git("checkout", "-q", "main")
        moved = commit("main moves the code", **{"src.py": "two\n"})
        git("checkout", "-q", "topic")
        git("merge", "-q", "main")
        head = commit("the code as it was, and the brief", **{"src.py": "one\n", "briefs/brief.md": "two\n"})
        self.assertEqual(git("diff", "--name-only", stored, head), "briefs/brief.md")
        self.assertEqual(git("diff", "--name-only", moved, head).split(), ["briefs/brief.md", "src.py"])
        review, _process = self.context(state={"passes": [], "allocation": {"merge_base": stored}}, head=head)
        review.history, review.root = importlib.import_module("sd_ship_no_item").NoItemHistory(), root
        with unittest.mock.patch.object(sd_ship_review.sd_lib, "repo_declaration",
                                        return_value={"docs_skip": [], "lens": "research-brief"}), \
                unittest.mock.patch.object(sd_ship_review.sd_lib, "policy_base", return_value=None):
            self.assertEqual(review.asked_kind(head), (True, None, ""))
            self.assertIsNone(review.known_lens(head))
            # The prose alone, from the same fork, is still the lens: the rule moved no other way.
            git("checkout", "-q", "-b", "prose", moved)
            prose = commit("the brief alone", **{"briefs/brief.md": "three\n"})
            self.assertEqual(review.asked_kind(prose), (True, "research-brief", ""))

from tests import test_sd_local_gate as local_gate_tests  # noqa: E402 -- after the fixtures put lib on the path

#: The failed gate's output: shard tests.test_other passed, tests.test_example failed in one test (sd:14153).
FIX_BASE = "refs/remotes/origin/main"
#: The failed run's whole output once `run-tests.py` assembled its log, as a real failed gate leaves it.
ASSEMBLED_OUTPUT = OUTPUT.replace("make: ***", "\nslowest shards:\n  shard tests.test_example: 4s exit=1\n\nmake: ***")
#: Every guard `run-tests.py` and `make test` write outside a shard when they fail the run (sd:14153 round 3).
RUNNER_GUARDS = {
    "PYTHON_BIN": "error: PYTHON_BIN must resolve to an executable (got 'x')",
    "TEST_WORKERS": "error: TEST_WORKERS must be a positive integer (got 'x')",
    "temporary directory": "error: cannot create a temporary directory for test shards",
    "no modules": "error: no test modules found under tests/",
    "split-module fixture": "error: tests.test_x is in SPLIT_MODULES, but a split by test id would run these once",
    "interrupted": "error: test run interrupted; shard processes terminated.",
    "launcher exited": "error: the process that started this test run exited; terminating the run and its shards.",
    "SD_GATE_SLOTS": "error: SD_GATE_SLOTS must be a non-negative integer (got 'x')",
    "slot helper": "error: the gate slot helper failed (exit 3)",
    "log assembly": "error: could not assemble this run's log under /tmp/x; nothing was published.",
    "publish": "error: could not publish this run's results to /tmp/x; the files there are not this run's.",
    "gh guard": "real gh calls: each test below must put its own gh stub first on PATH\n  gh api (from tests.t)",
    "skip gate": "Tests skipped locally; install required tools or make the skip explicit.",
    "scoped nightly": "Lane gate: the nightly full run stopped passing during this scoped run, so it answers nothing",
    "fast path": "Changed-files fast path: coverage combine and the installer gate were not run.",
}
#: What `make test`'s post-test checks read (coverage combine, the installer gate) and what the selector runs in
#: full for, each changed anywhere in the branch before the failed head.
FULL_INPUTS = {"bin/sd_install.py": "I = 1\n", ".coveragerc": "[run]\n",
               ".github/scripts/check-installer-coverage.py": "X = 1\n",
               ".github/scripts/check-coverage-include.py": "X = 1\n", "tests/test_sd_install_more.py": "I = 1\n",
               "Makefile": "check:\n\t@true\ntest:\n\t@true\n# moved\n"}


class ATestOnlyFixRerunsOnlyItsShards(local_gate_tests.ReceiptFixture):
    """sd:14153. A gate that failed in tests alone, then a fix that touches only test files: the next gate runs the
    precheck, then `make test` on the failed and touched files through the runner's own selection, reuses the rest,
    and says so in its receipt. Anything else runs the full gate."""

    FILES = {"Makefile": "check:\n\t@true\ntest:\n\t@true\n", "lib/x.py": "X = 1\n", "tests/__init__.py": "",
             "tests/test_example.py": "A = 1\n", "tests/test_other.py": "import tests.test_third\n",
             "tests/test_third.py": "C = 1\n", "tests/test_far.py": "from tests import test_other\n",
             "tests/test_near.py": "D = 1\n", "tests/test_sd_install.py": "I = 1\n",
             "tests/test_always.py": "# select-tests: always-run\n",
             "tests/test_f0.py": "# lib/x.py\n", **{f"tests/test_f{n}.py": f"F = {n}\n" for n in range(1, 8)}}

    def setUp(self) -> None:
        super().setUp()
        self.log = self.root.parent / "check.log"
        self.log.write_text(ASSEMBLED_OUTPUT, encoding="utf-8")
        self.full, self.tests, self.nightly = 0, [], True
        self.answer = (0, json.dumps({"status": "pass", "checks": [{"name": "test", "status": "pass"}]}), "")
        selector = pathlib.Path(__file__).resolve().parents[1] / ".github/scripts/select-tests.py"
        self.write({**self.FILES, ".github/scripts/select-tests.py": selector.read_text(encoding="utf-8")})
        local_gate_tests.git(self.root, "update-ref", FIX_BASE, "HEAD")
        self.failed = self.write({"lib/x.py": "X = 2\n"})
        self.assertEqual(self.gate_at(self.failed)["status"], "failure")
        self.full = 0

    def write(self, files: dict, deleted: tuple = ()) -> str:
        for name, text in files.items():
            (self.root / name).parent.mkdir(parents=True, exist_ok=True)
            (self.root / name).write_text(text, encoding="utf-8")
        for name in deleted:
            (self.root / name).unlink()
        local_gate_tests.git(self.root, "add", "-A")
        local_gate_tests.git(self.root, "commit", "-q", "-m", "c")
        return local_gate_tests.git(self.root, "rev-parse", "HEAD")

    def checker(self, argv, env, tree, timeout):  # type: ignore[no-untyped-def]
        """The `sd-check` child: a precheck passes; `--only test` answers `self.answer`; a full run fails at the
        failed head and passes after."""
        only = argv[argv.index("--only") + 1] if "--only" in argv else None
        if only == "precheck":
            return 0, json.dumps({"status": "pass", "checks": []}), ""
        if only == "test":
            self.tests.append((local_gate_tests.git(tree, "rev-parse", "HEAD"), env.get("MAKEFLAGS")))
            return self.answer
        self.full += 1
        if local_gate_tests.git(tree, "rev-parse", "HEAD") == getattr(self, "failed", None) or not hasattr(self, "failed"):
            row = {"name": "check", "status": "fail", "exit_code": 2, "output_path": str(self.log),
                   "failed_shards": [SHARD], "failed_steps": [SHARD, "make target test"]}
            return 1, json.dumps({"status": "fail", "checks": [row]}), ""
        return 0, json.dumps({"status": "pass", "checks": []}), ""

    def gate_at(self, head: str) -> dict:
        with unittest.mock.patch.object(sd_gate_fix.sd_gate_receipts, "nightly_pass", return_value=self.nightly):
            return self.gate(head, base=FIX_BASE, run=self.checker)

    def scoped(self, head: str) -> dict:
        result = self.gate_at(head)
        self.assertEqual((result["status"], self.full), ("success", 0), result.get("summary"))
        return result["report"]["scoped_fix"]

    def test_a_test_only_fix_runs_the_failed_and_touched_files_and_reuses_the_rest(self) -> None:
        fixed = self.write({"tests/test_example.py": "A = 2\n", "tests/test_near.py": "D = 2\n"})
        scoped = self.scoped(fixed)
        self.assertEqual((scoped["from"], scoped["reused"]), (self.failed, ["tests.test_other"]))
        self.assertEqual(scoped["rerun"], ["tests.test_always", "tests.test_example", "tests.test_near"])
        again = self.gate_at(fixed)
        self.assertEqual((again["status"], again["report"]["scoped_fix"]["reused"]), ("success", ["tests.test_other"]),
                         "the receipt the merge gate reuses names the reused shards")
        self.assertIn("scoped fix gate", again["summary"])
        self.assertEqual((self.full, len(self.tests)), (0, 1))

    def test_the_scoped_tests_run_through_make_test_and_its_selection(self) -> None:
        """Lead review of sd:14153 (3): `sd-check --only test`, so `run-tests.py` runs them with its split-module
        fixture checks and skip gate, `CHANGED` and `GATE_SCOPED=1` as make's command line."""
        fixed = self.write({"tests/test_near.py": "D = 2\n"})
        self.scoped(fixed)
        self.assertEqual(self.tests, [(fixed, "CHANGED=tests/test_example.py\\ tests/test_near.py GATE_SCOPED=1")])

    def test_a_fix_reruns_every_test_module_that_imports_it_transitively(self) -> None:
        """Lead review of sd:14153 (2): test_far imports test_other, which imports the fixed test_third."""
        scoped = self.scoped(self.write({"tests/test_third.py": "C = 2\n"}))
        self.assertLessEqual({"tests.test_third", "tests.test_other", "tests.test_far"}, set(scoped["rerun"]))

    def test_a_failing_scoped_run_keeps_sd_checks_own_rows_and_leaves_no_receipt(self) -> None:
        """Lead review of sd:14153 (1): the failure is sd-check's row, which its reporter renders."""
        from importlib.machinery import SourceFileLoader
        from importlib.util import module_from_spec, spec_from_loader

        path = str(pathlib.Path(__file__).resolve().parents[1] / "bin/sd-check")
        spec = spec_from_loader("sd_check_render", SourceFileLoader("sd_check_render", path))
        assert spec is not None and spec.loader is not None
        sd_check = module_from_spec(spec)
        spec.loader.exec_module(sd_check)
        row = {"name": "test", "status": "fail", "exit_code": 2, "stdout": "", "stderr": "FAILED (failures=1)",
               "output_path": str(self.log), "failed_shards": [SHARD], "failed_steps": [SHARD], "failure": "FAIL"}
        self.answer = (1, json.dumps({"status": "fail", "checks": [row]}), "")
        fixed = self.write({"tests/test_example.py": "A = 2\n"})
        result = self.gate_at(fixed)
        self.assertEqual((result["status"], self.full), ("failure", 0))
        failing = [entry for entry in result["report"]["checks"] if entry.get("status") == "fail"]
        self.assertEqual(failing, [row])
        for entry in failing:
            sd_check.render_failure(entry, io.StringIO())
        self.answer = (0, json.dumps({"status": "pass", "checks": []}), "")
        self.assertEqual(self.gate_at(fixed)["status"], "success", "a second scoped run, no stored pass")
        self.assertEqual((self.full, len(self.tests)), (0, 2))

    def assert_full(self, head: str) -> None:
        result = self.gate_at(head)
        self.assertEqual((result["status"], self.full, self.tests), ("success", 1, []), result.get("summary"))
        self.assertNotIn("scoped_fix", result["report"])

    def test_a_fix_that_touches_the_installer_test_runs_the_full_gate(self) -> None:
        """Lead review of sd:14153 (4): only the full suite meets the installer coverage gate."""
        self.assert_full(self.write({"tests/test_example.py": "A = 2\n", "tests/test_sd_install.py": "I = 2\n"}))

    def test_a_binding_without_a_passing_nightly_run_runs_the_full_gate(self) -> None:
        """Lead review of sd:14153 (4): the nightly full run answers for what a scoped run skips."""
        self.nightly = False
        self.assertEqual(self.gate_at(self.failed)["status"], "failure", "the failed gate, recorded without a night")
        self.full = 0
        self.assert_full(self.write({"tests/test_example.py": "A = 2\n"}))

    def test_a_fix_that_also_touches_lib_runs_the_full_gate(self) -> None:
        self.assert_full(self.write({"tests/test_example.py": "A = 2\n", "lib/x.py": "X = 3\n"}))

    def test_a_fix_that_touches_a_test_helper_runs_the_full_gate(self) -> None:
        self.assert_full(self.write({"tests/test_example.py": "A = 2\n", "tests/support.py": "S = 1\n"}))

    def test_a_main_move_with_code_merged_in_runs_the_full_gate(self) -> None:
        git = local_gate_tests.git
        git(self.root, "checkout", "-q", "-b", "upstream", FIX_BASE)
        moved = self.write({"lib/y.py": "Y = 1\n"})
        git(self.root, "update-ref", FIX_BASE, moved)
        git(self.root, "checkout", "-q", "main")
        git(self.root, "merge", "-q", "--no-ff", "-m", "merge main", "upstream")
        self.assert_full(self.write({"tests/test_example.py": "A = 2\n"}))

    def test_no_failed_gate_record_runs_the_full_gate(self) -> None:
        local_gate_tests.git(self.root, "checkout", "-q", "-b", "other", FIX_BASE)
        self.assert_full(self.write({"tests/test_example.py": "A = 2\n"}))

    def test_a_stale_failed_gate_record_runs_the_full_gate(self) -> None:
        fixed = self.write({"tests/test_example.py": "A = 2\n"})
        later = time.time() + sd_gate_fix.FAILURE_WINDOW_SECONDS + 60
        with unittest.mock.patch.object(sd_gate_fix.time, "time", return_value=later):
            self.assert_full(fixed)

    def test_a_failed_gate_whose_whole_output_is_gone_runs_the_full_gate(self) -> None:
        self.log.unlink()
        self.assert_full(self.write({"tests/test_example.py": "A = 2\n"}))

    def test_a_fix_that_deletes_a_test_file_runs_the_full_gate(self) -> None:
        self.assert_full(self.write({"tests/test_example.py": "A = 2\n"}, deleted=("tests/test_near.py",)))

    def test_a_failed_run_with_any_runner_guard_takes_the_full_gate(self) -> None:
        """Lead review of sd:14153 round 3 (a): a guard outside the shards failed the run too, so its tests alone
        passing proves nothing. One case per guard `run-tests.py` and `make test` write."""
        for name, line in {**RUNNER_GUARDS, "skipped test": None, "unassembled log": ""}.items():
            with self.subTest(name):
                if line is None:
                    text = ASSEMBLED_OUTPUT.replace("Ran 3 tests\nFAILED (failures=1)", "Ran 3 tests\nFAILED (failures=1, skipped=1)")
                elif line == "":
                    text = OUTPUT
                else:
                    text = ASSEMBLED_OUTPUT.replace("make: ***", f"{line}\nmake: ***")
                self.log.write_text(text, encoding="utf-8")
                self.full = 0
                self.assert_full(self.write({"tests/test_example.py": f"A = {name!r}\n"}))

    def test_a_branch_that_touches_a_post_test_input_takes_the_full_gate(self) -> None:
        """Lead review of sd:14153 round 3 (b): coverage combine and the installer gate never ran in the failed run
        and do not run in a scoped one, so a branch that changed what they read, before the failed head, runs the
        full gate."""
        for path, text in FULL_INPUTS.items():
            with self.subTest(path):
                local_gate_tests.git(self.root, "checkout", "-q", "-B", f"b{abs(hash(path))}", FIX_BASE)
                self.write({path: text})
                self.failed = self.write({"lib/x.py": "X = 2\n"})
                self.assertEqual(self.gate_at(self.failed)["status"], "failure")
                self.full = 0
                self.assert_full(self.write({"tests/test_example.py": "A = 2\n"}))

    def test_a_moved_binding_runs_the_full_gate(self) -> None:
        fixed = self.write({"tests/test_example.py": "A = 2\n"})
        with unittest.mock.patch.dict(os.environ, {"SD_EXAMPLE_KNOB": "1"}):
            self.assert_full(fixed)

    FEATURE = "refs/heads/feature"

    def failed_against(self, base: str) -> None:
        """Main, then `feature` with a production change and a failing head on it, gated against `base`."""
        git = local_gate_tests.git
        git(self.root, "checkout", "-q", "-B", "wide", FIX_BASE)
        git(self.root, "update-ref", self.FEATURE, self.write({"lib/x.py": "X = 5\n"}))
        self.failed = self.write({"tests/test_near.py": "D = 5\n"})
        with unittest.mock.patch.object(sd_gate_fix.sd_gate_receipts, "nightly_pass", return_value=True):
            self.assertEqual(self.gate(self.failed, base=base, run=self.checker)["status"], "failure")
        self.full = 0

    def test_a_failure_against_a_narrower_base_clears_no_wider_branch(self) -> None:
        """Lane review of sd:14153 (round 4): the failed run against `feature` selected feature's descendants
        only, so lib/x.py's tests never ran; a fix gated against main runs the full gate."""
        self.failed_against(self.FEATURE)
        self.assert_full(self.write({"tests/test_example.py": "A = 2\n"}))

    def test_a_failure_against_a_wider_base_covers_a_narrower_one(self) -> None:
        """The failed run against main selected lib/x.py's tests too, so a fix gated against feature is scoped."""
        self.failed_against(FIX_BASE)
        fixed = self.write({"tests/test_example.py": "A = 2\n"})
        with unittest.mock.patch.object(sd_gate_fix.sd_gate_receipts, "nightly_pass", return_value=True):
            result = self.gate(fixed, base=self.FEATURE, run=self.checker)
        self.assertEqual((result["status"], self.full), ("success", 0), result.get("summary"))
        self.assertEqual(result["report"]["scoped_fix"]["from"], self.failed)

    def edit_record(self, change: Callable[[dict], None]) -> None:
        from sd_db import ship as ship_store  # noqa: PLC0415

        key = sd_gate_fix.failure_key(self.root, self.failed)
        with contextlib.closing(sd_gate_fix.sd_gate_receipts._connect(self.database, write=True)) as connection:
            revision, row = ship_store.read(connection, key)
            change(row)
            ship_store.save(connection, key, revision, row)

    def test_a_record_without_its_fork_runs_the_full_gate(self) -> None:
        """A record the previous version left names no fork, so its selection is unknown."""
        self.edit_record(lambda row: row.pop("fork", None))
        self.assert_full(self.write({"tests/test_example.py": "A = 2\n"}))

    def test_a_record_whose_fork_git_cannot_read_runs_the_full_gate(self) -> None:
        self.edit_record(lambda row: row.update(fork="0" * 40))
        self.assert_full(self.write({"tests/test_example.py": "A = 2\n"}))

    def test_a_record_whose_scope_mode_or_command_differs_runs_the_full_gate(self) -> None:
        """The binding's scope, its fork aside, must be the one this gate runs under."""
        kept: dict = {}
        self.edit_record(lambda row: kept.update(row["binding"]["scope"]))
        for field, value in {"mode": "docs-only", "command": ["make", "docs"]}.items():
            with self.subTest(field):
                scope = {**kept, field: value}
                self.edit_record(lambda row, scope=scope: row["binding"].update(scope=scope))
                self.full = 0
                self.assert_full(self.write({"tests/test_example.py": f"A = {field!r}\n"}))


if __name__ == "__main__":
    unittest.main()
