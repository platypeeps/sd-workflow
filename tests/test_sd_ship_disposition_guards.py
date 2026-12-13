"""Recorded dispositions still pass through the canonical publication and merge guards."""
from __future__ import annotations

import unittest
from unittest.mock import patch

from sd_db import create_build
from sd_db.repos import set_runner_merge
from sd_db.testing.family import patch_family  # noqa: E402
from sd_db.workflow import WorkflowError

from tests import test_sd_ship_dispositions as disposition_fixture

ship = disposition_fixture.ship


class DispositionGuardTests(unittest.TestCase):
    setUp = disposition_fixture.DispositionTests.setUp
    args = disposition_fixture.DispositionTests.args
    operation = disposition_fixture.DispositionTests.operation
    prepare = disposition_fixture.DispositionTests.prepare
    merge = disposition_fixture.DispositionTests.merge
    cli = disposition_fixture.DispositionTests.cli
    blocked = disposition_fixture.DispositionTests.blocked
    command = disposition_fixture.DispositionTests.command
    filled = disposition_fixture.DispositionTests.filled

    def accept_review(self):
        self.blocked()
        self.filled()
        recorded = self.command("--dispositions-file", str(self.proposal_file))
        self.assertEqual(recorded.returncode, 0, recorded.stdout + recorded.stderr)

    def prepare_accepted(self):
        self.accept_review()
        with patch_family(ship, "review_process", side_effect=AssertionError("unexpected review dispatch")):
            self.assertEqual(self.prepare()["phase"], "ready_to_send")

    def change_policy(self):
        local = self.root / "CLAUDE.local.md"
        local.write_text(local.read_text().replace("mode: full", "mode: guest"))

    def unchanged_reviews_and_no_merge(self):
        self.assertEqual(self.operation().state["passes"], self.raw)
        self.assertFalse(any(call.method == "PUT" for call in self.remote.calls))

    def assert_pre_push_revalidation(self, mutate, message):
        self.accept_review()
        original = ship.Ship.check_review
        checks = []

        def after_first_check(operation, head, **kwargs):
            checks.append(head)
            result = original(operation, head, **kwargs)
            if len(checks) == 1:
                mutate()
            return result

        with (patch.object(ship.Ship, "check_review", new=after_first_check),
              patch_family(ship, "review_process", side_effect=AssertionError("unexpected review dispatch")),
              patch_family(ship, "git", wraps=ship.git) as git_calls):
            with self.assertRaisesRegex(ship.Refusal, message):
                self.prepare()
        self.assertEqual(len(checks), 2)
        self.assertFalse(any(call.args[1:2] == ("push",) for call in git_calls.call_args_list))
        self.assertFalse(self.remote.pull_requests)
        self.unchanged_reviews_and_no_merge()

    def test_policy_change_after_review_clearance_refuses_before_push(self):
        self.assert_pre_push_revalidation(self.change_policy, "review tools or repository policy changed")

    def assert_final_merge_revalidation(self, mutate, message):
        self.prepare_accepted()
        operation = self.operation("merge", "--manual", "--expected-head", self.head)
        ready = operation.api.ready
        check_review = ship.Ship.check_review
        checks = []

        def after_ci(*args, **kwargs):
            ready(*args, **kwargs)
            mutate()

        def observed_check(current, head, **kwargs):
            checks.append(head)
            return check_review(current, head, **kwargs)

        with (patch.object(operation.api, "ready", side_effect=after_ci),
              patch.object(ship.Ship, "check_review", new=observed_check)):
            with self.assertRaisesRegex(ship.Refusal, message):
                operation.merge()
        self.assertEqual(len(checks), 2)
        self.assertEqual(self.operation().state["phase"], "ci_passed")
        self.unchanged_reviews_and_no_merge()

    def test_policy_change_during_ci_refuses_at_final_merge_gate(self):
        self.assert_final_merge_revalidation(self.change_policy, "review tools or repository policy changed")

    def test_protection_change_during_ci_refuses_at_final_merge_gate(self):
        """The merge reads branch protection twice and compares the reads.

        The field that changes keeps the document valid under every guard
        in `GitHub.protection`, so the second read passes them and the only
        thing left to refuse on is that it is not the first read. A change
        the guards would catch is their refusal, not this one (sd:929).
        """
        def raise_the_review_count():
            self.remote.protection["required_pull_request_reviews"]["required_approving_review_count"] = 2

        self.assert_final_merge_revalidation(raise_the_review_count, "ownership or branch protection changed before merge")

    def test_accepted_dispositions_preserve_exact_head_and_app_ci_requirements(self):
        self.prepare_accepted()
        pull = self.remote.pull(1)
        valid = dict(pull.checks[0])
        for changes, message in (
            ({"conclusion": "failure"}, "required CI is not passing"),
            ({"status": "queued"}, "required CI is not passing"),
            ({"head_sha": "0" * 40}, "required CI is not passing"),
            ({"app": {"id": 8}}, "required CI has no current result"),
        ):
            with self.subTest(changes=changes):
                pull.checks = [{**valid, **changes}]
                with self.assertRaisesRegex(ship.Refusal, message):
                    self.merge()
        pull.checks = []
        with self.assertRaisesRegex(ship.Refusal, "required CI has no current result"):
            self.merge()
        self.unchanged_reviews_and_no_merge()

    def test_accepted_dispositions_preserve_manual_ownership_protection_and_runner_guards(self):
        self.prepare_accepted()
        operation = self.operation("merge", "--expected-head", self.head)
        with self.assertRaisesRegex(ship.Refusal, "explicit --manual invocation"):
            operation.merge()
        # sd:12222: push stands in for admin only under a row of `auto`; a
        # `manual` row still needs admin, `--manual` or not.
        self.double.admin = False
        set_runner_merge(self.connection, str(self.operator), "manual")
        with self.assertRaisesRegex(ship.Refusal, "administer"):
            self.merge()
        set_runner_merge(self.connection, str(self.operator), "auto")
        self.double.admin = True
        self.remote.protection["enforce_admins"]["enabled"] = False
        with self.assertRaisesRegex(ship.Refusal, "administrators"):
            self.merge()
        self.remote.protection["enforce_admins"]["enabled"] = True
        create_build(self.connection, item=self.item, role="author", status="running")
        with self.assertRaisesRegex(WorkflowError, "manual merge authority"):
            self.merge()
        self.unchanged_reviews_and_no_merge()


if __name__ == "__main__":
    unittest.main()
