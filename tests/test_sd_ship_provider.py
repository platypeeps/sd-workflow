"""Scoped reviewer selection never changes automatic policy or grants a pass."""

from __future__ import annotations

import argparse
import copy
import importlib
import json
import pathlib
import subprocess
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from sd_db import connect, initialise, read_registry, record_cost, seed
from sd_db.testing.family import patch_family  # noqa: E402

from tests import test_sd_ship as fixture
from tests import test_sd_ship_no_item_publication as publication

ship = fixture.ship
# After the fixture import, which puts `bin/` on the path.
sd_ship_review = importlib.import_module("sd_ship_review")
CAP = fixture.CAP
HEAD, BASE = "a" * 40, "b" * 40


class WholeOptionNames(unittest.TestCase):
    """sd:2646: `prepare --pr 207` parsed as `--provider 207`, and every review asked for a provider named 207."""

    def test_a_prefix_of_an_option_is_refused(self):
        with patch("sys.stderr"), self.assertRaises(SystemExit) as refused:
            ship.parser().parse_args(["prepare", "--pr", "207", "--item", "2645", "--associate-only"])
        self.assertEqual(refused.exception.code, 2)

    def test_no_subcommand_matches_a_prefix(self):
        def walk(parser, name):
            yield name, parser.allow_abbrev
            for action in parser._actions:
                if isinstance(action, argparse._SubParsersAction):
                    for child_name, child in action.choices.items():
                        yield from walk(child, f"{name} {child_name}")
        self.assertEqual([name for name, abbreviates in walk(ship.parser(), "sd-ship") if abbreviates], [])


class ProviderSelection(unittest.TestCase):
    def context(self, provider=None, *, state=None, head=HEAD, plan_changes=None, report_changes=None):
        chosen = provider or "automatic"
        plan = {"status": "explained", "requested_reviews": 1, "providers": [chosen], "fallback_candidates": [],
                "readiness": {"status": "ready", "blockers": [], "warnings": [], "runtime_approval": "not_observable"},
                "timing": {"phase_seconds": 60, "setup_seconds": 3600, "execution_seconds": 3720,
                           "candidates": [{"name": chosen, "recipient": chosen + "@local"}]}}
        report = {**copy.deepcopy(plan), "status": "clean", "subject": {"head": head, "base": BASE},
                  "scope": "branch", "authorship_base": BASE, "check": {"status": "pass"},
                  "completed_reviews": 1, "reviewed_by": [chosen], "findings": [],
                  "outcomes": [{"backend": chosen, "status": "clean"}]}
        plan.update(plan_changes or {})
        report.update(report_changes or {})

        def process(_root, argv, **_kwargs):
            if "--explain" in argv:
                return subprocess.CompletedProcess(argv, 0, json.dumps(plan), "")
            current = copy.deepcopy(report)
            for flag, key in (("--verify-report", "verification_report_digest"), ("--resume-report", "resume_report_digest")):
                if flag in argv:
                    current[key] = ship.digest(json.loads(pathlib.Path(argv[argv.index(flag) + 1]).read_text()))
            if "--base" in argv:
                current["subject"]["base"] = argv[argv.index("--base") + 1]
            return subprocess.CompletedProcess(argv, 1 if current["status"] != "clean" else 0, json.dumps(current), "")

        process_mock = Mock(side_effect=process)
        runtime = ship.ReviewRuntime(binding=lambda _root: "binding", process=process_mock, current_head=lambda _root: head,
                                     clock=lambda: "now", timing_plan=ship.timing_plan, bin_dir=fixture.ROOT / "bin",
                                     setup_seconds=3600, diagnostic_bytes=4096)
        args = SimpleNamespace(provider=provider, retry_review=False, reuse_check=False, additional_review_for=None,
                               request_reason=None, review_history_digest=None, path=[], message_file=None, author=None)
        # The store finds no row, as a fresh item has none; production always passes one that reads.
        store = SimpleNamespace(save=Mock(return_value=2), read=Mock(return_value=(None, None)))
        review = ship.SharedReview(pathlib.Path("."), None, pathlib.Path("unused"), args, store=store,
                                   repository="fixture/repo", branch="topic", head=head, key="key", revision=1,
                                   state=copy.deepcopy(state) if state is not None else {"passes": []},
                                   identity=ship.ItemIdentity(42), history=ship.ItemHistory(), runtime=runtime)
        return review, process_mock

    def test_parser_accepts_provider_only_on_dispatch_surfaces(self):
        for args in (["prepare", "--item", "42"], ["prepare", "--no-item", "--review-id", "record"],
                     ["review", "--no-item", "--review-id", "record"]):
            with self.subTest(args=args):
                self.assertIsNone(ship.parser().parse_args(args).provider)
                self.assertEqual(ship.parser().parse_args([*args, "--provider", "minimax"]).provider, "minimax")

    def test_explicit_selection_reaches_both_stages_and_is_recorded(self):
        review, process = self.context("minimax")
        review.review(HEAD)
        self.assertEqual(process.call_count, 2)
        for call in process.call_args_list:
            argv = call.args[1]
            self.assertEqual(argv[argv.index("--provider") + 1], "minimax")
        self.assertIn("--explain", process.call_args_list[0].args[1])
        self.assertIn("--expected-timing", process.call_args_list[1].args[1])
        self.assertEqual(review.state["passes"][0]["requested_provider"], "minimax")
        self.assertEqual(review.result("reviewed")["review_selection"],
                         {"requested_provider": "minimax", "reviewed_by": ["minimax"], "asked_reviews": None})

    def test_the_asked_depth_travels_with_who_reviewed(self):
        """sd:15852. A deep change asks two readers; when one answers, the report keeps the asked depth in
        `asked_reviews`, and the receipt a merge records named who reviewed alone. It rides beside `reviewed_by`."""
        review, _ = self.context(report_changes={"asked_reviews": 2})
        review.review(HEAD)
        self.assertEqual(review.result("reviewed")["review_selection"],
                         {"requested_provider": None, "reviewed_by": ["automatic"], "asked_reviews": 2})

    def test_omission_does_not_forward_or_inherit_a_named_provider(self):
        review, process = self.context()
        review.review(HEAD)
        self.assertTrue(all("--provider" not in call.args[1] for call in process.call_args_list))
        self.assertIsNone(review.state["passes"][0]["requested_provider"])

    def test_mismatched_or_fallback_plan_refuses_before_reservation(self):
        cases = ({"providers": ["other"]}, {"fallback_candidates": ["other"]}, {"providers": []},
                 {"requested_reviews": 2},
                 {"timing": {"phase_seconds": 60, "setup_seconds": 3600, "execution_seconds": 3720,
                             "candidates": [{"name": "other", "recipient": "other@local"}]}})
        for change in cases:
            with self.subTest(change=change):
                review, process = self.context("minimax", plan_changes=change)
                with self.assertRaises(ship.Refusal):
                    review.review(HEAD)
                self.assertEqual(process.call_count, 1)
                self.assertEqual(review.state["passes"], [])

    def test_conflicting_reuse_refuses_without_replacing_clean_or_blocking_evidence(self):
        reviewed, _process = self.context("minimax")
        reviewed.review(HEAD)
        for blocking in (False, True):
            state = copy.deepcopy(reviewed.state)
            if blocking:
                state["passes"][0]["report"]["status"] = "blocking"
                state["passes"][0]["exit_code"] = 1
                state["reviewed_head"] = None
            review, process = self.context("baseten", state=state)
            with self.subTest(blocking=blocking), self.assertRaisesRegex(ship.Refusal, "requested reviewer"):
                review.review(HEAD)
            process.assert_not_called()
            self.assertEqual(review.state, state)
            review.store.save.assert_not_called()

    def test_same_or_omitted_selection_reuses_receipt_and_reports_actual_reviewer(self):
        reviewed, _process = self.context("minimax")
        reviewed.review(HEAD)
        for choice in ("minimax", None):
            review, process = self.context(choice, state=reviewed.state)
            review.review(HEAD)
            process.assert_not_called()
            self.assertEqual(review.state, reviewed.state)
            self.assertEqual(review.result("reviewed")["review_selection"]["reviewed_by"], ["minimax"])

    def test_legacy_automatic_receipts_remain_usable_without_rewriting_history(self):
        reviewed, _process = self.context()
        reviewed.review(HEAD)
        reviewed.state["passes"][0].pop("requested_provider", None)
        for choice in (None, "automatic"):
            review, process = self.context(choice, state=reviewed.state)
            review.review(HEAD)
            process.assert_not_called()
            self.assertEqual(review.state, reviewed.state)

    def test_report_mismatch_retains_raw_evidence_but_never_clears_review(self):
        review, _process = self.context("minimax", report_changes={"reviewed_by": ["other"]})
        with self.assertRaisesRegex(ship.Refusal, "requested reviewer"):
            review.review(HEAD)
        self.assertEqual(len(review.state["passes"]), 1)
        self.assertEqual(review.state["passes"][0]["requested_provider"], "minimax")
        self.assertEqual(review.state["passes"][0]["report"]["reviewed_by"], ["other"])
        self.assertIsNone(review.state["reviewed_head"])
        with self.assertRaises(ship.Refusal):
            review.check_review(HEAD)

    def test_metadata_only_record_operations_refuse_ignored_selection(self):
        for flags in (["--create-record", "--assert-new-work"], ["--rebind-branch", "old"],
                      ["--close-record", "complete"], ["--reopen-record"],
                      ["--import-history", "prior.json", "--assert-history-complete"]):
            args = ship.parser().parse_args(["review", "--no-item", "--review-id", "record", "--provider", "minimax", *flags])
            with self.subTest(flags=flags), self.assertRaisesRegex(ship.Refusal, "provider.*record"):
                ship.validate_identity(args)

    def test_a_restart_past_the_cap_refuses_and_sets_nothing_aside(self):
        """sd:2600: passes a restart set aside still count, so the cap holds across it."""
        reviewed, _process = self.context("minimax")
        reviewed.review(HEAD)
        fixed_head = "c" * 40
        state = dict(reviewed.state, superseded_reviews=[
            {"reason": "earlier", "passes": [{"head": "d" * 40, "automatic_cap": sd_ship_review.AUTOMATIC_CODE_REVIEW_PASSES}]
             * (sd_ship_review.AUTOMATIC_CODE_REVIEW_PASSES - 1)}])
        self.assertEqual(ship.ItemHistory().spent(state), sd_ship_review.AUTOMATIC_CODE_REVIEW_PASSES)
        review, _process = self.context("minimax", state=state, head=fixed_head)
        review.args.restart_review = "privacy amend"
        orphaned = subprocess.CompletedProcess([], 1, "", "")
        with patch("sd_ship_remote.subprocess.run", return_value=orphaned), \
                self.assertRaisesRegex(ship.Refusal, "spent"):
            review.restart_review(fixed_head)
        review.store.save.assert_not_called()
        self.assertEqual(len(review.state["superseded_reviews"]), 1)
        self.assertEqual([entry["head"] for entry in review.state["passes"]], [HEAD])

    def test_a_restart_on_a_receipt_from_the_cap_of_15_still_runs(self):
        """Lead review of pack sd:13602: the cap went from 15 to 8, so an item mid-review with 8 to 14 passes
        lost `--restart-review`, the documented way out of a privacy amend. A receipt whose passes predate the
        new cap (no `automatic_cap`) keeps the cap it began under: the restart sets them aside, its pass is
        dispatched and records that cap. One that began under 8 still refuses at 8."""
        reviewed, _process = self.context("minimax")
        reviewed.review(HEAD)
        fixed_head = "c" * 40
        older = [{key: value for key, value in reviewed.state["passes"][0].items() if key != "automatic_cap"}
                 for _ in range(10)]
        review, _process = self.context("minimax", state=dict(reviewed.state, passes=older), head=fixed_head)
        review.args.restart_review = "privacy amend"
        orphaned = subprocess.CompletedProcess([], 1, "", "")
        with patch("sd_ship_remote.subprocess.run", return_value=orphaned):
            review.restart_review(fixed_head)
        self.assertEqual((review.state["passes"], review.history.spent(review.state)), ([], 10))
        self.assertEqual(review.history.cap(review.state), 15)
        review.validate_dispatch(fixed_head, {}, False, False)
        newer = [dict(entry, automatic_cap=8) for entry in older[:8]]
        review, _process = self.context("minimax", state=dict(reviewed.state, passes=newer), head=fixed_head)
        review.args.restart_review = "privacy amend"
        with patch("sd_ship_remote.subprocess.run", return_value=orphaned), \
                self.assertRaisesRegex(ship.Refusal, "all 8 automatic code review passes are spent"):
            review.restart_review(fixed_head)

    def test_a_pass_records_the_cap_its_receipt_runs_under(self):
        """The cap a pass records is its receipt's: a pass added to a receipt from the cap of 15 records 15, so
        its own unrequested place past 8 still validates (`unrequested_below`)."""
        fresh, _process = self.context("minimax")
        fresh.review(HEAD)
        self.assertEqual(fresh.state["passes"][-1]["automatic_cap"], 8)
        first = {key: value for key, value in fresh.state["passes"][0].items() if key != "automatic_cap"}
        self.assertEqual(ship.ItemHistory().cap({"passes": [first]}), 15)
        self.assertEqual(ship.ItemHistory().cap({"passes": [], "superseded_reviews": [{"passes": [first]}]}), 15)
        self.assertEqual(ship.ItemHistory().cap({"passes": [fresh.state["passes"][0]]}), 8)
        self.assertEqual(ship.ItemHistory().cap({}), 8)

    def test_a_restart_sets_aside_only_a_head_the_store_lacks_when_ancestry_cannot_answer(self):
        """sd:3167: after exit 128, only a commit absent from a full clone is orphaned; else the failure stands."""
        reviewed, _process = self.context("minimax")
        reviewed.review(HEAD)
        fixed_head = "c" * 40

        def git(merge_base, verify, shallow="false"):
            def run(argv, **_kwargs):
                code, out = {"merge-base": (merge_base, ""), "--verify": (verify, ""),
                             "--is-shallow-repository": (0, shallow + "\n")}[argv[2] if argv[1] == "rev-parse" else argv[1]]
                return subprocess.CompletedProcess(argv, code, out, "fatal: Not a valid commit name" if code > 1 else "")
            return run

        for name, answers, outcome in (("absent", git(128, 1), None),
                                       ("present", git(128, 0), "command_failed"),
                                       ("shallow", git(128, 1, "true"), "command_failed"),
                                       ("unanswered", git(128, 128), "command_failed")):
            with self.subTest(name):
                review, _process = self.context("minimax", state=copy.deepcopy(reviewed.state), head=fixed_head)
                review.args.restart_review = "privacy amend"
                with patch("sd_ship_remote.subprocess.run", side_effect=answers):
                    if outcome is None:
                        review.restart_review(fixed_head)
                        self.assertEqual(review.state["superseded_reviews"][0]["orphaned"], [HEAD])
                        continue
                    with self.assertRaises(ship.Refusal) as caught:
                        review.restart_review(fixed_head)
                self.assertEqual(caught.exception.workflow["blocker"]["code"], outcome)
                self.assertNotIn("superseded_reviews", review.state)

    def test_a_no_item_prepare_refuses_a_restart(self):
        """sd:2600: the restart is item-path only; a no-item record starts fresh with --create-record."""
        args = ship.parser().parse_args(["prepare", "--no-item", "--review-id", "record", "--restart-review", "amend"])
        with self.assertRaisesRegex(ship.Refusal, "restarts an item"):
            ship.validate_identity(args)

    def test_ancestry_check_reads_only_exit_one_as_an_orphaned_head(self):
        """sd:1348 review: exit 1 is the only "not an ancestor" answer.

        A git that cannot answer -- a bad object (128), a timeout, no binary --
        stays the retryable runtime refusal, never an orphaned-head verdict
        that recommends rewriting history.
        """
        reviewed, _process = self.context("minimax")
        reviewed.review(HEAD)
        fixed_head = "c" * 40
        review, _process = self.context("minimax", state=reviewed.state, head=fixed_head)
        prior = review.history.prior(review.state)

        def answer(outcome):
            def run(argv, **_kwargs):
                self.assertEqual(argv, ["git", "merge-base", "--is-ancestor", HEAD, fixed_head])
                if isinstance(outcome, BaseException):
                    raise outcome
                return subprocess.CompletedProcess(argv, outcome, "", "fatal: Not a valid commit name" if outcome > 1 else "")
            return run

        with patch("sd_ship_remote.subprocess.run", side_effect=answer(0)):
            review.validate_dispatch(fixed_head, prior, False, False)
        with patch("sd_ship_remote.subprocess.run", side_effect=answer(1)), self.assertRaises(ship.Refusal) as caught:
            review.validate_dispatch(fixed_head, prior, False, False)
        self.assertEqual(caught.exception.workflow["blocker"]["code"], "reviewed_head_orphaned")
        for outcome, code in ((128, "command_failed"),
                              (subprocess.TimeoutExpired(["git"], 60), "command_unavailable"),
                              (FileNotFoundError("git"), "command_unavailable")):
            with self.subTest(outcome=outcome), patch("sd_ship_remote.subprocess.run", side_effect=answer(outcome)), \
                    self.assertRaises(ship.Refusal) as caught:
                review.validate_dispatch(fixed_head, prior, False, False)
            self.assertEqual(caught.exception.workflow["blocker"]["code"], code)
            self.assertTrue(caught.exception.workflow["blocker"]["retryable"])
            self.assertNotIn("reviewed head", str(caught.exception))

    def test_fix_verification_retains_history_and_uses_only_the_current_selector(self):
        reviewed, _process = self.context("minimax")
        reviewed.review(HEAD)
        original = copy.deepcopy(reviewed.state["passes"])
        fixed_head = "c" * 40
        for choice in ("minimax", "baseten", None):
            with self.subTest(choice=choice), patch("sd_ship_review.is_ancestor", return_value=True):
                review, process = self.context(choice, state=reviewed.state, head=fixed_head)
                review.review(fixed_head)
                self.assertEqual(review.state["passes"][:-1], original)
                self.assertEqual(review.state["passes"][-1]["requested_provider"], choice)
                argv = process.call_args_list[-1].args[1]
                self.assertIn("--verify-report", argv)
                self.assertEqual(argv[argv.index("--base") + 1], HEAD)
                self.assertEqual("--provider" in argv, choice is not None)
                self.assertEqual(review.state["passes"][-1]["report"]["reviewed_by"], [choice or "automatic"])

    def test_failed_review_refusal_names_each_failed_reviewers_cause(self):
        """sd:1805: "0/1 completed" alone hid that kimi spent max_tokens reasoning."""
        cause = "kimi hit max_tokens (16384) and it sent no answer: 16384 completion tokens"
        failed = {"status": "unavailable", "completed_reviews": 0, "reviewed_by": [],
                  "outcomes": [{"backend": "kimi", "status": "unavailable", "detail": cause}]}
        review, _process = self.context("kimi", report_changes=failed)
        with self.assertRaises(ship.Refusal) as refused:
            review.review(HEAD)
        self.assertIn(f"0/1 completed ({cause}); see item ship receipt", str(refused.exception))

    def test_failed_outcome_details_skip_answered_reviewers_and_stay_bounded(self):
        report = {"outcomes": [{"backend": "codex", "status": "clean", "detail": "0 finding(s)"},
                               {"backend": "kimi", "status": "unavailable", "detail": "x" * 900},
                               "not a row"]}
        text = sd_ship_review.failed_outcomes(report)
        self.assertNotIn("finding(s)", text)
        self.assertEqual(len(text), len(" (") + 600 + len("...)"))
        self.assertEqual(sd_ship_review.failed_outcomes({"outcomes": []}), "")

    def test_failed_outcome_details_keep_every_failed_reviewer(self):
        """sd:1819: a long first detail used the whole budget and hid the second reviewer."""
        report = {"outcomes": [{"backend": "kimi", "status": "unavailable", "detail": "kimi " + "x" * 900},
                               {"backend": "minimax", "status": "refused", "detail": "review input exceeds 10 bytes"}]}
        text = sd_ship_review.failed_outcomes(report)
        self.assertIn("; minimax: review input exceeds 10 bytes)", text)
        self.assertIn("kimi xxx", text)
        self.assertLessEqual(len(text), len(" (") + 600 + len("...; )"))
        long = "r" * 300
        report = {"outcomes": [{"backend": f"{long}-one-padding", "status": "unavailable", "detail": "cause one"},
                               {"backend": f"{long}-two-padding", "status": "unavailable", "detail": "cause two"}]}
        text = sd_ship_review.failed_outcomes(report)
        self.assertIn("...: cause one;", text)
        self.assertIn("...: cause two)", text)

    def test_failed_retry_and_additional_request_preserve_selectors_and_budget(self):
        incomplete = {"status": "unavailable", "completed_reviews": 0, "reviewed_by": []}
        first, _process = self.context("minimax", report_changes=incomplete)
        with self.assertRaises(ship.Refusal):
            first.review(HEAD)
        # Retries spend the automatic allowance the table's cap grants, and
        # each one keeps the selector it was dispatched with.
        selectors, spent = ["minimax"], first
        for index in range(CAP - 1):
            choice = "baseten" if index % 2 == 0 else "minimax"
            spent, _process = self.context(choice, state=spent.state, report_changes=incomplete)
            spent.args.retry_review = True
            with patch("sd_ship_review.is_ancestor", return_value=True), self.assertRaises(ship.Refusal):
                spent.review(HEAD)
            selectors.append(choice)
        prefix = copy.deepcopy(spent.state["passes"])
        self.assertEqual(len(prefix), CAP)
        self.assertEqual(prefix[:1], first.state["passes"])
        self.assertEqual([entry["requested_provider"] for entry in prefix], selectors)
        refused, process = self.context("minimax", state=spent.state)
        refused.args.retry_review = True
        with self.assertRaisesRegex(ship.Refusal, "spent"):
            refused.review(HEAD)
        process.assert_not_called()
        self.assertEqual(refused.state["passes"], prefix)
        allowed, process = self.context("minimax", state=spent.state)
        allowed.args.additional_review_for, allowed.args.request_reason = HEAD, "Synthetic explicit additional request"
        with patch("sd_ship_review.is_ancestor", return_value=True):
            allowed.review(HEAD)
        self.assertEqual(allowed.state["passes"][:-1], prefix)
        self.assertEqual(allowed.state["passes"][-1]["additional_review_request"]["prior_history_digest"], ship.digest(prefix))
        self.assertIn("--resume-report", process.call_args_list[-1].args[1])

    def test_changed_tools_or_head_prevent_explicit_receipt_reuse(self):
        reviewed, _process = self.context("minimax")
        reviewed.review(HEAD)
        for head, binding in ((HEAD, "changed"), ("c" * 40, "binding")):
            review, process = self.context("minimax", state=reviewed.state)
            review.runtime = SimpleNamespace(binding=lambda _root, value=binding: value)
            with self.subTest(head=head, binding=binding), self.assertRaises(ship.Refusal):
                review.check_review(head)
            process.assert_not_called()

    def test_interrupted_explicit_dispatch_keeps_its_selection_for_retry_evidence(self):
        review, process = self.context("minimax")
        original_process = process.side_effect

        def interrupted(root, argv, **kwargs):
            if "--explain" in argv:
                return original_process(root, argv, **kwargs)
            raise ship.ReviewTimeout({"kind": "watchdog_expired", "allowed_seconds": 60})

        process.side_effect = interrupted
        with self.assertRaisesRegex(ship.Refusal, "reserved pass retained"):
            review.review(HEAD)
        original = copy.deepcopy(review.state["passes"])
        self.assertEqual(original[0]["requested_provider"], "minimax")
        self.assertEqual(original[0]["execution_error"]["stage"], "execution")
        retry, _process = self.context("baseten", state=review.state)
        retry.args.retry_review = True
        with patch("sd_ship_review.is_ancestor", return_value=True):
            retry.review(HEAD)
        self.assertEqual(retry.state["passes"][:-1], original)
        self.assertEqual(retry.state["passes"][-1]["requested_provider"], "baseten")


class MovedHeadReview(unittest.TestCase):
    """sd:3379: an amend landed while prepare started, and sd-review reviewed the amended head.

    The receipt kept that review under the head prepare had read, so every
    later prepare refused it as not naming the head, and no flag cleared it.
    """

    MOVED = "e" * 40
    context = ProviderSelection.context

    @staticmethod
    def ancestry():
        """Unrelated heads: each commit reaches only itself, as an amend leaves them."""
        return patch("sd_ship_review.is_ancestor", side_effect=lambda _root, previous, head: previous == head)

    def moved_review(self):
        review, process = self.context(report_changes={"subject": {"head": self.MOVED, "base": BASE}})
        with patch("sys.stderr"), self.assertRaises(ship.Refusal) as caught:
            review.review(HEAD)
        return review, process, caught.exception

    def legacy_state(self):
        """What a prepare before sd:3379 stored: the review of MOVED under the head it had read."""
        prepared, _process = self.context()
        prepared.review(HEAD)
        state = copy.deepcopy(prepared.state)
        state["passes"][0]["report"]["subject"]["head"] = self.MOVED
        return state

    def test_a_review_of_another_head_is_kept_under_the_head_it_covers(self):
        review, process, refusal = self.moved_review()
        self.assertEqual(refusal.workflow["blocker"]["code"], "review_head_moved")
        self.assertIn(f"from {HEAD[:12]} to {self.MOVED[:12]}", str(refusal))
        self.assertEqual(process.call_count, 2)
        stored = review.state["passes"][0]
        self.assertEqual((stored["head"], stored["reserved_head"]), (self.MOVED, HEAD))
        self.assertEqual(review.state["reviewed_head"], self.MOVED)

    def test_the_next_prepare_at_the_reviewed_head_reuses_it(self):
        moved, _process, _refusal = self.moved_review()
        review, process = self.context(state=moved.state, head=self.MOVED)
        with self.ancestry():
            review.review(self.MOVED)
        process.assert_not_called()
        self.assertIsNone(review.check_review(self.MOVED))

    def test_a_stored_review_of_another_head_is_rekeyed_and_names_the_restart(self):
        review, process = self.context(state=self.legacy_state())
        with self.ancestry(), patch("sys.stderr"), self.assertRaises(ship.Refusal) as caught:
            review.review(HEAD)
        self.assertEqual(caught.exception.workflow["blocker"]["code"], "reviewed_head_orphaned")
        self.assertIn("--restart-review", caught.exception.workflow["next_action"])
        process.assert_not_called()
        stored = review.state["passes"][0]
        self.assertEqual((stored["head"], stored["reserved_head"]), (self.MOVED, HEAD))
        self.assertEqual(review.state["reviewed_head"], self.MOVED)

    def test_a_restart_then_reviews_the_reserved_head(self):
        review, process = self.context(state=self.legacy_state())
        review.args.restart_review = "amend landed while prepare ran"
        with self.ancestry(), patch("sys.stderr"):
            review.review(HEAD)
        self.assertEqual(process.call_count, 2)
        self.assertEqual(review.state["superseded_reviews"][0]["orphaned"], [self.MOVED])
        self.assertEqual(review.state["reviewed_head"], HEAD)
        review.check_review(HEAD)

    def test_a_gate_failure_at_the_moved_head_keeps_the_pass_there_for_a_gate_rerun(self):
        cleared = {"status": "gate_failed", "cleared_status": "clean", "subject": {"head": self.MOVED, "base": BASE},
                   "check": {"status": "fail", "exit_code": 1, "detail": "timed out"}}
        review, _process = self.context(report_changes=cleared)
        with patch("sys.stderr") as stderr, self.assertRaisesRegex(ship.Refusal, "the review pass is kept"):
            review.review(HEAD)
        self.assertIn(f"HEAD moved from {HEAD[:12]} to {self.MOVED[:12]}",
                      "".join(call.args[0] for call in stderr.write.call_args_list))
        self.assertEqual(review.state["passes"][0]["head"], self.MOVED)
        rerun, process = self.context(state=review.state, head=self.MOVED)
        passed = {"status": "pass", "exit_code": 0, "detail": "", "checks": None, "summary": "sd-check pass"}
        with patch.object(sd_ship_review, "adjudicated_check", return_value=passed) as gate:
            rerun.review(self.MOVED)
        self.assertEqual((process.call_count, gate.call_args.args[1]), (0, self.MOVED))
        self.assertEqual(rerun.state["reviewed_head"], self.MOVED)

    def spent_state(self):
        """Every automatic pass spent on reviews that did not complete, so only a request reviews again."""
        spent, _process = self.context(report_changes={"status": "unavailable", "completed_reviews": 0, "reviewed_by": []})
        with patch("sys.stderr"), self.assertRaises(ship.Refusal):
            spent.review(HEAD)
        for _index in range(CAP - 1):
            spent, _process = self.context(state=spent.state,
                                            report_changes={"status": "unavailable", "completed_reviews": 0, "reviewed_by": []})
            spent.args.retry_review = True
            with patch("sd_ship_review.is_ancestor", return_value=True), self.assertRaises(ship.Refusal):
                spent.review(HEAD)
        return spent.state

    def test_a_requested_pass_that_reviewed_another_head_is_released(self):
        """The request binds its head, so the pass is released rather than moved (sd:3379 local review)."""
        state = self.spent_state()
        prefix = copy.deepcopy(state["passes"])
        moved, process = self.context(state=state, report_changes={"subject": {"head": self.MOVED, "base": BASE}})
        moved.args.additional_review_for, moved.args.request_reason = HEAD, "Synthetic explicit additional request"
        with patch("sd_ship_review.is_ancestor", return_value=True), self.assertRaises(ship.Refusal) as caught:
            moved.review(HEAD)
        self.assertEqual(caught.exception.workflow["blocker"]["code"], "review_head_moved")
        self.assertIn("the operator request was not consumed", str(caught.exception))
        self.assertEqual((process.call_count, moved.state["passes"]), (2, prefix))
        self.assertEqual(moved.state["review_preflight_error"]["reviewed_head"], self.MOVED)
        again, _process = self.context(state=moved.state)
        again.args.additional_review_for, again.args.request_reason = HEAD, "Synthetic explicit additional request"
        with patch("sd_ship_review.is_ancestor", return_value=True):
            again.review(HEAD)
        self.assertEqual(again.state["passes"][-1]["head"], HEAD)
        again.check_review(HEAD)

    def test_a_stored_requested_pass_is_not_moved(self):
        state = self.spent_state()
        reviewed, _process = self.context(state=state)
        reviewed.args.additional_review_for, reviewed.args.request_reason = HEAD, "Synthetic explicit additional request"
        with patch("sd_ship_review.is_ancestor", return_value=True):
            reviewed.review(HEAD)
        stored = copy.deepcopy(reviewed.state)
        stored["passes"][-1]["report"]["subject"]["head"] = self.MOVED
        review, process = self.context(state=stored)
        with self.assertRaisesRegex(ship.Refusal, f"its review covers {self.MOVED[:12]}, not {HEAD[:12]}"):
            review.review(HEAD)
        process.assert_not_called()
        self.assertEqual(review.state["passes"], stored["passes"])

    def test_the_refusal_says_which_part_of_the_receipt_is_missing(self):
        """sd:3379: the refusal named no cause, so the lane log could not say why the receipt failed."""
        reviewed, _process = self.context()
        reviewed.review(HEAD)
        last = reviewed.state["passes"][-1]
        cases = (({"check": None}, "its gate status is missing"),
                 ({"check": {"status": "fail"}}, "its gate status is fail"),
                 ({"subject": {"head": self.MOVED, "base": BASE}}, f"its review covers {self.MOVED[:12]}, not {HEAD[:12]}"),
                 ({"completed_reviews": 0}, "0/1 reviewers completed"))
        for change, said in cases:
            with self.subTest(said=said), self.assertRaises(ship.Refusal) as caught:
                sd_ship_review.complete_report(dict(last, report={**last["report"], **change}), HEAD, HEAD)
            self.assertIn(f"does not name this exact head: {said}", str(caught.exception))


class ProviderPublication(unittest.TestCase):
    setUp = fixture.ShipCase.setUp
    args = fixture.ShipCase.args
    operation = fixture.ShipCase.operation
    prepare = fixture.ShipCase.prepare

    def test_item_prepare_selects_only_the_named_fixture_and_preserves_registry(self):
        registry = self.database.with_name("providers.yaml")
        before = registry.read_bytes()
        self.prepare("--provider", "reviewer2")
        state = self.operation().state
        self.assertEqual(state["passes"][0]["requested_provider"], "reviewer2")
        self.assertEqual(state["passes"][0]["report"]["reviewed_by"], ["reviewer2"])
        self.assertEqual(state["passes"][0]["report"]["fallback_candidates"], [])
        self.assertEqual(registry.read_bytes(), before)

    def test_an_unranked_explicit_reviewer_runs_without_automatic_fallback(self):
        import sd_registry
        registry = self.database.with_name("providers.yaml")
        provider = self.programs / "review-fixture"
        registry.write_text(registry.read_text().replace("roles:\n", f"  requested: {{ start: '{provider}', vendor: independent, "
                                                        "bill: fixture, roles: [reviewer], reader: claude-json }\nroles:\n"))
        selected = sd_registry.read_file(registry).providers["requested"]
        local = self.root / "CLAUDE.local.md"
        local.write_text(local.read_text().replace("reviewers: ", f"reviewers: {sd_registry.recipient(selected)}, "))
        before = registry.read_bytes(), list(self.connection.execute("SELECT * FROM provider"))
        self.prepare("--provider", "requested")
        report = self.operation().state["passes"][0]["report"]
        self.assertEqual(report["reviewed_by"], ["requested"])
        self.assertEqual(report["fallback_candidates"], [])
        self.assertTrue(report["chain"])
        self.assertNotIn("requested", [row["provider"] for row in report["chain"]])
        self.assertEqual((registry.read_bytes(), list(self.connection.execute("SELECT * FROM provider"))), before)

    def test_failed_named_reviewer_does_not_run_an_automatic_alternate(self):
        (self.programs / "review-fixture").write_text("#!/usr/bin/env python3\nprint('not a review')\n")
        with self.assertRaises(ship.Refusal):
            self.prepare("--provider", "reviewer2")
        report = self.operation().state["passes"][0]["report"]
        self.assertEqual([row["backend"] for row in report["outcomes"]], ["reviewer2"])
        self.assertEqual(report["fallback_candidates"], [])
        self.assertFalse(self.remote.pull_requests)


class ProviderEligibility(unittest.TestCase):
    setUp = fixture.ShipCase.setUp
    args = fixture.ShipCase.args
    operation = fixture.ShipCase.operation

    def assert_not_dispatched(self, name):
        registry = self.database.with_name("providers.yaml")
        before = registry.read_bytes(), list(self.connection.execute("SELECT * FROM provider"))
        review = self.operation("prepare", "--provider", name)
        original_process = ship.review_process

        def explain_only(root, argv, **kwargs):
            self.assertIn("--explain", argv, "an ineligible selection must not reach execution")
            return original_process(root, argv, **kwargs)

        with patch_family(ship, "review_process", side_effect=explain_only) as process:
            with self.assertRaises(ship.Refusal):
                review.review(fixture._git(self.root, "rev-parse", "HEAD"))
        self.assertEqual(process.call_count, 1)
        self.assertIn("--explain", process.call_args.args[1])
        self.assertFalse(review.state.get("passes"))
        self.assertEqual((registry.read_bytes(), list(self.connection.execute("SELECT * FROM provider"))), before)

    def test_unknown_and_non_reviewer_names_never_reserve(self):
        for name in ("missing", "author"):
            with self.subTest(name=name):
                self.assert_not_dispatched(name)

    def test_disabled_and_unsupported_reader_choices_never_reserve(self):
        registry = self.database.with_name("providers.yaml")
        original = registry.read_text()
        for change in ("enabled: false, reason: disabled, reader: claude-json", "reader: unsupported-json"):
            registry.write_text(original.replace("vendor: thirdvendor, bill: fixture, roles: [reviewer], reader: claude-json",
                                                  "vendor: thirdvendor, bill: fixture, roles: [reviewer], " + change))
            with self.subTest(change=change):
                self.assert_not_dispatched("reviewer2")

    def test_absent_consent_and_missing_executable_never_reserve(self):
        local = self.root / "CLAUDE.local.md"
        original = local.read_text()
        local.write_text("<!-- SD-AI-COMMAND-PACK:LOCAL:START -->\nreviewers: none\n<!-- SD-AI-COMMAND-PACK:LOCAL:END -->\n")
        self.assert_not_dispatched("reviewer2")
        local.write_text(original)
        (self.programs / "review-fixture").unlink()
        self.assert_not_dispatched("reviewer2")

    def test_at_cap_named_provider_does_not_fall_back_or_change_provider_rows(self):
        registry = self.database.with_name("providers.yaml")
        registry.write_text("""bills:
  paid: { cost: company, cap_usd_month: 1 }
providers:
  paid: { url: 'https://paid.example.test/v1', model: fixture, vendor: paidvendor, bill: paid,
          roles: [reviewer], max_tokens: 100000, price: { in: 1.0, out: 2.0 }, env: [] }
roles:
  author: []
  reviewer: []
""")
        (self.root / "CLAUDE.local.md").write_text("<!-- SD-AI-COMMAND-PACK:LOCAL:START -->\n"
                                               "reviewers: paid@paid.example.test\n<!-- SD-AI-COMMAND-PACK:LOCAL:END -->\n")
        seed(self.connection, read_registry(registry))
        record_cost(self.connection, source="run", provider="paid", bill="paid", usd=1.0)
        self.assert_not_dispatched("paid")


class ProviderItemless(unittest.TestCase):
    invoke = publication.NoItemPublication.invoke

    def setUp(self):
        fixture.ShipCase.setUp(self)
        self.database = self.database.with_name("no-items.db")
        initialise(self.database)
        self.connection = connect(self.database)
        self.addCleanup(self.connection.close)
        self.review_id = self.invoke("review", "--create-record", "--assert-new-work")["review_id"]

    def assert_selected_dispatch(self, command):
        args = ship.parser().parse_args([command, "--no-item", "--review-id", self.review_id,
                                         "--provider", "reviewer2", "--database", str(self.database)])
        with patch_family(ship, "review_process", wraps=ship.review_process) as process:
            result = ship.dispatch(self.root, self.connection, self.database, args, fixture.receipts, False)
        self.assertEqual(process.call_count, 2)
        self.assertEqual(result["review_selection"],  # the depth `sd-review` itself reports rides too (sd:15852)
                         {"requested_provider": "reviewer2", "reviewed_by": ["reviewer2"], "asked_reviews": 1})
        self.assertEqual(self.connection.execute("SELECT COUNT(*) FROM item").fetchone()[0], 0)

    def test_no_item_prepare_forwards_the_explicit_choice(self):
        self.assert_selected_dispatch("prepare")

    def test_no_item_review_forwards_the_explicit_choice(self):
        self.assert_selected_dispatch("review")


class ProviderAdjudicated(unittest.TestCase):
    setUp = publication.NoItemPublication.setUp
    invoke = publication.NoItemPublication.invoke
    accepted_blocker = publication.NoItemPublication.accepted_blocker

    def test_conflicting_selection_cannot_replace_durably_accepted_review(self):
        self.accepted_blocker()
        before = list(self.connection.iterdump())
        args = ship.parser().parse_args(["prepare", "--no-item", "--review-id", self.review_id, "--provider", "other"])
        review = publication.no_item.open_review(self.root, self.connection, self.database, args,
                                                 fixture.receipts, ship.review_runtime())
        with patch_family(ship, "review_process", side_effect=AssertionError("no dispatch")):
            with self.assertRaisesRegex(ship.Refusal, "requested reviewer"):
                review.review(self.head)
        self.assertEqual(list(self.connection.iterdump()), before)
        self.assertFalse(self.remote.pull_requests)


if __name__ == "__main__":
    unittest.main()
