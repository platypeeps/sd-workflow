"""Recorded rebuttals clear blockers at once and keep raw external reviews intact."""

from __future__ import annotations

import contextlib
import importlib
import io
import json
import os
import pathlib
import re
import shlex
import subprocess
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from tests import test_sd_ship as fixture

ship = fixture.ship
# `fixture` puts bin/ on sys.path, so this import has to follow it.
sd_ship_dispositions = importlib.import_module("sd_ship_dispositions")


class DispositionTests(unittest.TestCase):
    setUp = fixture.ShipCase.setUp
    args = fixture.ShipCase.args
    operation = fixture.ShipCase.operation
    prepare = fixture.ShipCase.prepare
    merge = fixture.ShipCase.merge
    cli = fixture.ShipCase.cli

    def blocked(self, path="src.py", line=1):
        provider = self.programs / "review-fixture"
        payload = {
            "type": "result",
            "subtype": "success",
            "structured_output": {
                "findings": [
                    {
                        "path": path,
                        "line": line,
                        "severity": "high", "instances": [f"{path}:{line}"],
                        "family": "correctness",
                        "summary": "fixture disputed finding",
                        "evidence": "python3 src.py: Traceback",
                    }
                ]
            },
        }
        provider.write_text(
            "#!/usr/bin/env python3\nprint(" + repr(json.dumps(payload)) + ")\n"
        )
        with self.assertRaises(ship.Refusal):
            self.prepare()
        self.head = fixture._git(self.root, "rev-parse", "HEAD")
        self.raw = json.loads(json.dumps(self.operation().state["passes"]))
        self.proposal_file = self.directory / "dispositions.json"

    def command(self, *extra):
        return self.cli("adjudicate", "--expected-head", self.head, *extra)

    def filled(self):
        result = self.command()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        proposal = json.loads(result.stdout)["proposal"]
        for row in proposal["findings"]:
            row.update(
                response_disposition="rebutted",
                reason="src.py:1 reads the value the finding says is missing",
            )
        self.proposal_file.write_text(json.dumps(proposal))
        return proposal

    def accepted(self, proposal=None):
        """One command records the filled template; there is no digest step."""
        proposal = self.filled() if proposal is None else proposal
        self.proposal_file.write_text(json.dumps(proposal))
        result = self.command("--dispositions-file", str(self.proposal_file))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout)["phase"], "disposition_recorded")
        return proposal

    def rejected_proposal(self, proposal):
        self.proposal_file.write_text(json.dumps(proposal))
        before = list(self.connection.execute("SELECT * FROM state"))
        result = self.command("--dispositions-file", str(self.proposal_file))
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertEqual(list(self.connection.execute("SELECT * FROM state")), before)

    def test_a_lead_review_finding_takes_a_rebuttal_with_no_ship_review(self):
        """sd:10926: the lead rejected a blocker of its own `sd-review --scope branch`, and adjudicate refused
        it ('no completed local review receipt for this head'), so the lane raised it again. With no ship
        pass of the head, adjudicate answers the lead's blocking review there, in the store `sd-review` reads."""
        from sd_db.writes import record_state
        operation = self.operation()
        self.head = fixture._git(self.root, "rev-parse", "HEAD")
        self.proposal_file = self.directory / "dispositions.json"
        blocker = {"path": "src.py", "line": 1, "severity": "high", "summary": "fixture lead finding",
                   "family": "correctness", "evidence": "python3 src.py: Traceback", "disposition": "blocking"}
        record = {"repository": operation.repository, "branch": operation.branch, "head": self.head,
                  "status": "blocking", "findings": [blocker, dict(blocker, disposition="advisory", line=2)]}
        lead_key = ship.sd_lib.lead_review_key(operation.repository, operation.branch)
        record_state(self.connection, "checkpoint", key=lead_key, body=dict(record, head="0" * 40))
        self.assertIn("no completed local review receipt", self.command().stdout, "a lead review of another head")
        record_state(self.connection, "checkpoint", key=lead_key, body=record)
        proposal = self.filled()
        self.assertEqual([row["raw_finding"] for row in proposal["findings"]], [blocker])
        self.assertEqual(proposal["bindings"]["source"], "lead-review")
        self.accepted(proposal)
        [(key, body)] = self.connection.execute(
            "SELECT key, body FROM state WHERE key LIKE 'ship-adjudication:%'").fetchall()
        self.assertTrue(key.startswith("ship-adjudication:lead:"), key)
        bindings = json.loads(body)["proposal"]["bindings"]
        self.assertEqual((bindings["repository"], bindings["branch"], bindings["head"]),
                         (operation.repository, operation.branch, self.head))
        forged = dict(proposal, findings=[dict(proposal["findings"][0], lead=True)])
        self.rejected_proposal(forged)

    def test_a_lead_review_is_answered_past_an_incomplete_ship_pass_and_parked(self):
        """sd:10926 ruling round. A prepare that failed with no valid receipt keeps its reserved pass at the
        head: it is no review, so the lead's still answers. sd:12825: a park records there too, by template
        or `--park`, and the lead review reads as ruled (`lead_ruled`), as a rebuttal's does."""
        from sd_db.writes import record_state
        sd_ship_review = importlib.import_module("sd_ship_review")
        operation = self.operation()
        self.head = fixture._git(self.root, "rev-parse", "HEAD")
        self.proposal_file = self.directory / "dispositions.json"
        blocker = {"path": "src.py", "line": 1, "severity": "high", "summary": "fixture lead finding",
                   "family": "correctness", "evidence": "python3 src.py: Traceback", "disposition": "blocking"}
        record = {"repository": operation.repository, "branch": operation.branch, "head": self.head,
                  "status": "blocking", "findings": [blocker]}
        record_state(self.connection, "checkpoint", key=ship.sd_lib.lead_review_key(operation.repository, operation.branch),
                     body=record)
        operation.save(passes=[{"head": self.head, "execution_error": {"code": "invalid_receipt"}, "exit_code": 1}])
        result = self.command()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        template = json.loads(result.stdout)["proposal"]
        self.assertEqual([row["response_disposition"] for row in template["findings"]], ["rebutted|parked"])
        self.assertFalse(sd_ship_review.lead_ruled(self.connection, record))
        result = self.command("--park", template["findings"][0]["finding_digest"][:12], "a risk the lead accepts")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout)["phase"], "disposition_recorded")
        self.assertTrue(sd_ship_review.lead_ruled(self.connection, record))
        template["findings"][0].update(response_disposition="parked", reason="a risk the lead accepts, by file")
        self.accepted(template)
        self.assertTrue(sd_ship_review.lead_ruled(self.connection, record))
        self.assertEqual(sd_ship_review.unruled_lead_blockers(self.operation(), self.head), [])

    def test_a_lead_review_is_answered_past_a_ship_pass_one_reviewer_timed_out(self):
        """sd:10926 lead ruling. Two reviewers ran at the head and one timed out: the ship pass holds a
        report, but at 1/2 depth the review loader refuses it, so the lead's complete review answers."""
        from sd_db.writes import record_state
        operation = self.operation()
        self.head = fixture._git(self.root, "rev-parse", "HEAD")
        blocker = {"path": "src.py", "line": 1, "severity": "high", "summary": "fixture lead finding",
                   "family": "correctness", "evidence": "python3 src.py: Traceback", "disposition": "blocking"}
        record_state(self.connection, "checkpoint", key=ship.sd_lib.lead_review_key(operation.repository, operation.branch),
                     body={"repository": operation.repository, "branch": operation.branch, "head": self.head,
                           "status": "blocking", "findings": [blocker]})
        report = {"status": "blocking", "scope": "branch", "subject": {"head": self.head}, "findings": [blocker],
                  "check": {"status": "not_run", "exit_code": None}, "requested_reviews": 2, "completed_reviews": 1,
                  "outcomes": [{"backend": "first", "status": "findings"}, {"backend": "second", "status": "timeout"}],
                  "reviewed_by": ["first"]}
        operation.save(passes=[{"head": self.head, "report": report, "exit_code": 1}])
        result = self.command()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        proposal = json.loads(result.stdout)["proposal"]
        self.assertEqual(proposal["bindings"]["source"], ship.sd_lib.LEAD_REVIEW_SOURCE)
        self.assertEqual([row["raw_finding"]["summary"] for row in proposal["findings"]], ["fixture lead finding"])

    def test_a_blocking_refusal_names_the_head_its_review_saw(self):
        """sd:9966 review: prepare's catch-up moves the head past the queued one, and adjudicate takes only the
        reviewed head, so the answer names it for Reject and enqueue."""
        self.blocked()
        with self.assertRaises(ship.Refusal) as caught:
            self.prepare()
        self.assertEqual(caught.exception.details["reviewed_head"], self.head)

    def refused_template(self):
        result = self.command()
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def test_a_checkout_behind_the_reviewed_head_is_told_to_fast_forward(self):
        """sd:10391. The lane reviewed a catch-up head the lead checkout had not
        reached, and the refusal named no way there: it names the fast-forward."""
        self.blocked()
        fixture._git(self.root, "commit", "--allow-empty", "-m", "catch-up\n\nAuthored-with: human")
        self.head = fixture._git(self.root, "rev-parse", "HEAD")
        with self.assertRaises(ship.Refusal) as caught:
            self.prepare()
        self.assertIn(f"git merge --ff-only {self.head}", caught.exception.workflow["next_action"])
        fixture._git(self.root, "reset", "--hard", "HEAD~1")
        answer = self.refused_template()
        self.assertIn(f"git merge --ff-only {self.head}", answer["error"])
        self.assertIn(f"git merge --ff-only {self.head}", answer["workflow"]["next_action"])
        fixture._git(self.root, "merge", "--ff-only", self.head)
        self.filled()

    def test_a_checkout_without_the_reviewed_head_is_told_where_to_adjudicate(self):
        """sd:10391. A reviewed head this checkout does not hold has no fast-forward."""
        self.blocked()
        self.head = "0" * 40
        answer = self.refused_template()
        self.assertNotIn("--ff-only", answer["error"])
        self.assertIn("checkout the review ran in", answer["workflow"]["next_action"])

    def test_a_lane_catch_up_merge_past_the_reviewed_head_still_takes_a_ruling(self):
        """sd:11223. The lane failed a review, then merged a moved origin/main past the reviewed head."""
        self.blocked()
        self.remote.commit_on("main", "main moved\n\nAuthored-with: human", files={"other.txt": "main\n"})
        fixture._git(self.root, "fetch", "-q", "origin", "main:refs/remotes/origin/main")
        fixture._git(self.root, "merge", "-q", "--no-ff", "-m", "Merge origin/main into topic\n\nAuthored-with: human",
                     "origin/main")
        self.accepted()

    def test_a_merge_of_work_outside_the_base_past_the_reviewed_head_is_refused(self):
        """sd:11223. Only a merge of the base passes: a side branch's commits were never reviewed."""
        self.blocked()
        fixture._git(self.root, "switch", "-q", "-c", "side", "HEAD~1")
        fixture._git(self.root, "commit", "-q", "--allow-empty", "-m", "unreviewed\n\nAuthored-with: human")
        fixture._git(self.root, "switch", "-q", "-")
        fixture._git(self.root, "merge", "-q", "--no-ff", "-m", "Merge side\n\nAuthored-with: human", "side")
        answer = self.refused_template()
        self.assertIn("does not lead to the reviewed head", answer["error"])

    def test_a_dirty_checkout_is_told_to_clean_up_first(self):
        """sd:10391. The refusal says which half failed: here the checkout is dirty."""
        self.blocked()
        (self.root / "stray.txt").write_text("x\n")
        answer = self.refused_template()
        self.assertIn("uncommitted", answer["error"])
        self.assertNotIn("--ff-only", answer["error"])

    def test_a_blocking_refusal_names_the_digest_of_each_finding_adjudicate_binds(self):
        """sd:9966 review round 2: Reject binds the review the page showed; adjudicate's rows carry the same digests."""
        self.blocked()
        with self.assertRaises(ship.Refusal) as caught:
            self.prepare()
        template = json.loads(self.command().stdout)["proposal"]["findings"]
        self.assertEqual(caught.exception.details["finding_digests"], [row["finding_digest"] for row in template])
        self.assertTrue(template)

    def test_the_template_names_the_dispositions_this_review_already_holds(self):
        """sd:9966 class pass: a filled template replaces every recorded disposition, so the template says
        whether this review holds some; Reject and enqueue refuses rather than replace them."""
        self.blocked()
        self.assertIsNone(json.loads(self.command().stdout)["recorded_revision"])
        self.accepted()
        self.assertIsNotNone(json.loads(self.command().stdout)["recorded_revision"])

    def test_the_command_a_blocking_refusal_names_prints_each_finding_whole(self):
        """sd:2102. `next_action` is only useful if the command it names runs and shows the findings."""
        self.blocked()
        with self.assertRaises(ship.Refusal) as caught:
            self.prepare()
        named = re.search(r"`sd-ship (adjudicate [^`]+)`", caught.exception.workflow["next_action"]).group(1)
        result = subprocess.run([sys.executable, str(fixture.ROOT / "bin/sd-ship"), *shlex.split(named)],
                                cwd=self.root, env=self.environment, text=True, capture_output=True,
                                timeout=fixture.CLI_TIMEOUT)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        rows = json.loads(result.stdout)["proposal"]["findings"]
        self.assertEqual([row["raw_finding"]["summary"] for row in rows], ["fixture disputed finding"])

    def test_the_findings_print_after_a_landing_that_keeps_the_request(self):
        """pack sd:7576. A verdict file moved but `--explain` asks the same, so the
        receipt is rebound. The template opens the database read-only: the rebind
        stays in memory there, and the findings print instead of "attempt to write
        a readonly database". The filled template then records as before."""
        self.blocked()
        operation = self.operation()
        operation.state["binding"] = "a review tool file landed on the default branch"
        operation.state["binding_manifest"]["verdict"]["sd_route.py"] = "ast:before"
        operation.save()
        before = list(self.connection.execute("SELECT * FROM state"))
        result = self.command()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        rows = json.loads(result.stdout)["proposal"]["findings"]
        self.assertEqual([row["raw_finding"]["summary"] for row in rows], ["fixture disputed finding"])
        self.assertEqual(list(self.connection.execute("SELECT * FROM state")), before, "a read wrote the receipt")
        self.accepted()
        state = self.operation().state
        self.assertEqual(state["binding"], ship.binding(self.root))
        self.assertEqual(state["review_binding_kept"][0]["changed"], [["sd_route.py", "verdict"]])

    def test_a_blocking_refusal_bounds_its_message_and_names_a_no_item_record(self):
        """sd:2102. Five findings are named, a line-less one by path, and `findings` carries every one."""
        rows = [{"disposition": "blocking", "severity": "high", "instances": ["src.py:1"], "path": f"f{n}.py", "line": n, "summary": "x " * 200}
                for n in range(7)] + [{"disposition": "advisory", "severity": "low", "path": "a.py", "line": 1,
                                       "summary": "advice"}]
        rows[0]["line"] = None
        review = SimpleNamespace(args=SimpleNamespace(no_item=True, review_id="r-1", item=None))
        refusal = sd_ship_dispositions.blocking_refusal(review, "abc123", {"findings": rows}, "local review blocking")
        message = str(refusal)
        self.assertIn("high f0.py x x", message)
        self.assertIn("f4.py:4", message)
        self.assertNotIn("f5.py", message)
        self.assertIn("; and 2 more", message)
        self.assertIn("sd-ship adjudicate --no-item --review-id r-1 --expected-head abc123 --json",
                      refusal.workflow["next_action"])
        findings = ship.failure("prepare", refusal)["findings"]
        self.assertEqual([row["path"] for row in findings], [f"f{n}.py" for n in range(7)])
        self.assertTrue(all(len(row["summary"]) == sd_ship_dispositions.SUMMARY_CHARS for row in findings))

    def test_a_blocking_refusal_keeps_the_full_finding_text_in_its_record(self):
        """pack sd:7133. The refusal's `summary` is cut; `text` keeps the whole finding for the prepare log."""
        long = "Dating the answer from arrival assumes fresh observations. " * 8
        row = {"disposition": "blocking", "severity": "high", "instances": ["src.py:1"], "path": "a.py", "line": 3, "summary": long}
        review = SimpleNamespace(args=SimpleNamespace(no_item=False, review_id=None, item=7))
        refusal = sd_ship_dispositions.blocking_refusal(review, "abc123", {"findings": [row]}, "local review blocking")
        [finding] = ship.failure("prepare", refusal)["findings"]
        self.assertEqual(finding["text"], long.strip())
        self.assertTrue(finding["summary"].endswith("..."))
        self.assertLess(len(finding["summary"]), len(long))

    def test_a_blocking_refusal_keeps_each_findings_evidence_and_instances(self):
        """sd:11053: the prepare log gave only `bin/sd:1705 ... an open raw block`, and the lead probed by hand for
        the input the reviewer used. Each finding keeps its evidence and instances; a value of the wrong shape
        from the reviewer is dropped, not written."""
        row = {"disposition": "blocking", "severity": "high", "path": "a.py", "line": 3, "summary": "open block",
               "evidence": "repro: printf '`x' | a.py", "instances": ["a.py:3", "b.py:9", 7]}
        odd = {**row, "path": "b.py", "evidence": {"not": "text"}, "instances": "a.py:3"}
        review = SimpleNamespace(args=SimpleNamespace(no_item=False, review_id=None, item=7))
        refusal = sd_ship_dispositions.blocking_refusal(review, "abc123", {"findings": [row, odd]}, "blocking")
        first, second = ship.failure("prepare", refusal)["findings"]
        self.assertEqual((first["evidence"], first["instances"]), ("repro: printf '`x' | a.py", ["a.py:3", "b.py:9"]))
        self.assertNotIn("evidence", second)
        self.assertNotIn("instances", second)

    def recorded(self):
        rows = self.connection.execute(
            "SELECT body FROM state WHERE key LIKE 'ship-adjudication:%' ORDER BY id").fetchall()
        return json.loads(rows[-1][0])["proposal"]

    def test_one_reject_records_the_rows_the_file_records(self):
        """sd:11281. `--reject N REASON` at the checkout's head records what a filled file records."""
        self.blocked()
        expected = self.filled()
        finding = expected["findings"][0]["finding_digest"][:12]
        result = self.cli("adjudicate", "--reject", finding,
                          "src.py:1 reads the value the finding says is missing")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout)["phase"], "disposition_recorded")
        self.assertEqual(self.recorded(), expected)
        result = self.cli("adjudicate", "--park", finding, "revisit when the parser changes")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.recorded()["findings"][0]["response_disposition"], "parked")

    def test_a_one_line_adjudication_refuses_a_bad_finding_list(self):
        self.blocked()
        finding = json.loads(self.command().stdout)["proposal"]["findings"][0]["finding_digest"][:12]
        before = list(self.connection.execute("SELECT * FROM state"))
        cases = (
            (("--reject", "1", "why"), f"valid: {finding} (finding 1)"),
            (("--reject", "0" * 12, "why"), f"valid: {finding} (finding 1)"),
            (("--reject", finding, "why", "--park", finding, "later"), "more than once"),
            (("--reject", finding, " "), "reason"),
            (("--reject", finding, "why", "--dispositions-file", str(self.proposal_file)), "not both"),
        )
        for args, said in cases:
            with self.subTest(args=args):
                result = self.cli("adjudicate", *args)
                self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
                self.assertIn(said, result.stdout)
                self.assertEqual(list(self.connection.execute("SELECT * FROM state")), before)

    def test_blank_template_and_retired_flags_refuse_without_writing(self):
        self.blocked()
        blank = json.loads(self.command().stdout)["proposal"]
        self.rejected_proposal(blank)
        self.filled()
        before = list(self.connection.execute("SELECT * FROM state"))
        for args in (
            ("--accept-dispositions", "0" * 64),
            ("--dispositions-file", str(self.proposal_file), "--prepare-evidence"),
            ("--additional-review-for", self.head),
        ):
            with self.subTest(args=args):
                result = self.command(*args)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(
                    list(self.connection.execute("SELECT * FROM state")), before
                )
        with (
            self.assertRaises(ship.Refusal),
            patch.object(
                ship,
                "review_process",
                side_effect=AssertionError("unaccepted dispatch"),
            ),
        ):
            self.prepare()

    def test_only_a_rebuttal_or_parked_risk_with_a_reason_is_recorded(self):
        self.blocked()
        proposal = self.filled()
        for value in ("addressed", "unresolved", "", "accepted"):
            trial = json.loads(json.dumps(proposal))
            trial["findings"][0]["response_disposition"] = value
            self.rejected_proposal(trial)
        for row in proposal["findings"]:
            row.update(response_disposition="parked", reason="revisit when the parser changes")
        trial = json.loads(json.dumps(proposal))
        trial["findings"][0]["reason"] = " "
        self.rejected_proposal(trial)
        # The retired fields are refused, not ignored, so an old proposal says so.
        for field in ("owner", "trigger", "evidence"):
            trial = json.loads(json.dumps(proposal))
            trial["findings"][0][field] = "x"
            self.rejected_proposal(trial)
        trial = json.loads(json.dumps(proposal))
        trial.update(operator="fixture", authority_context="fixture")
        self.rejected_proposal(trial)
        self.accepted(proposal)
        with patch.object(
            ship,
            "review_process",
            side_effect=AssertionError("risk acceptance dispatched"),
        ):
            self.prepare()

    def with_test(self, argv):
        proposal = self.filled()
        for row in proposal["findings"]:
            row["test"] = argv
        return proposal

    def test_a_rebuttal_whose_test_passes_clears_and_one_whose_test_fails_keeps_the_blocker(self):
        """sd:10893. A high blocks only while a failing test reproduces it: the builder's attempted test
        passes, so the rebuttal records and prepare clears; a failing one refuses and nothing is written."""
        self.blocked()
        for argv in ([sys.executable, "-c", "raise SystemExit(1)"], ["tests/example_missing_test"]):
            with self.subTest(argv=argv):
                self.rejected_proposal(self.with_test(argv))
        self.accepted(self.with_test([sys.executable, "-c", "pass"]))
        with patch.object(ship, "review_process", side_effect=AssertionError("dispatched")):
            self.prepare()

    def test_prepare_reruns_the_test_and_a_failing_one_reopens_the_blocker(self):
        """sd:10893. The lane counts a blocker open while its test fails, read at prepare, not only at record."""
        self.blocked()
        flag = self.directory / "reproduced"
        script = f"import pathlib, sys; sys.exit(pathlib.Path({str(flag)!r}).exists())"
        self.accepted(self.with_test([sys.executable, "-c", script]))
        flag.write_text("x")
        with self.assertRaisesRegex(ship.Refusal, "reproduces the finding"):
            self.prepare()

    def test_a_test_that_fails_on_a_rerun_revokes_the_recorded_clearance(self):
        """sd:10893 class pass: a rerun that runs the test and fails, at prepare or at a new recording, drops
        the clearance a passing prepare saved, so a later read (merge, `verify-review`) cannot reuse it."""
        self.blocked()
        flag = self.directory / "reproduced"
        script = f"import pathlib, sys; sys.exit(pathlib.Path({str(flag)!r}).exists())"
        for rerun in ("prepare", "recording"):
            with self.subTest(rerun=rerun):
                flag.unlink(missing_ok=True)
                self.accepted(self.with_test([sys.executable, "-c", script]))
                self.prepare()
                self.operation().check_review(self.head)
                flag.write_text("x")
                if rerun == "prepare":
                    with self.assertRaisesRegex(ship.Refusal, "reproduces the finding"):
                        self.prepare()
                else:
                    self.proposal_file.write_text(json.dumps(self.with_test([sys.executable, "-c", script])))
                    result = self.command("--dispositions-file", str(self.proposal_file))
                    self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
                self.assertIsNone(self.operation().state.get("review_clearance"))
                with self.assertRaisesRegex(ship.Refusal, "prepare again"):
                    self.operation().check_review(self.head)

    def test_a_test_that_skips_or_expects_its_failure_is_no_pass(self):
        """sd:10893 class pass: exit 0 is no pass when the run skipped, or a failure was expected, so the
        finding was never tried. One check in `reproduces`, which recording and prepare both reach."""
        root = self.root.resolve()
        head = fixture._git(root, "rev-parse", "HEAD")
        said = {"unittest skip": "OK (skipped=1)", "pytest skip": "1 passed, 2 skipped in 0.01s",
                "unittest expected failure": "OK (expected failures=1)", "pytest xfail": "1 xfailed in 0.01s"}
        for name, line in said.items():
            with self.subTest(outcome=name), self.assertRaisesRegex(ship.Refusal, "never tried"):
                sd_ship_dispositions.reproduces(root, head, 1, [sys.executable, "-c", f"print({line!r})"])
        sd_ship_dispositions.reproduces(root, head, 1, [sys.executable, "-c", "print('OK')"])
        self.blocked()
        script = ("import unittest\nclass T(unittest.TestCase):\n    @unittest.skip('x')\n"
                  "    def test_x(self): pass\nunittest.main(argv=['t'])")
        self.rejected_proposal(self.with_test([sys.executable, "-c", script]))

    def test_a_skip_is_read_from_the_runners_report_not_its_flags(self):
        """sd:10893 class pass: the skip check read text the runner's own flags reshape. pytest now writes a
        JUnit report (`PYTEST_ADDOPTS`) outside the tree, read whatever the terminal showed: `-qq` leaves
        `s [100%]`, `-p no:terminal` nothing, forced colour splits the count. A stand-in plays pytest here."""
        root = self.root.resolve()
        head = fixture._git(root, "rev-parse", "HEAD")
        runner = ("import os, pathlib, shlex, sys\n"
                  "path = [o.split('=', 1)[1] for o in shlex.split(os.environ['PYTEST_ADDOPTS'])"
                  " if o.startswith('--junit-xml=')][-1]\n"
                  "pathlib.Path(path).write_text(sys.argv[1])\nprint(sys.argv[2])")
        suite = '<testsuites><testsuite name="pytest" tests="1" skipped="{}"/></testsuites>'
        shapes = {"-qq": (suite.format(1), "s [100%]"), "no terminal": (suite.format(1), ""),
                  "xfail": (suite.format(2), "x [100%]"), "unreadable report": ("<testsuites", ""),
                  "no count": ('<testsuite skipped="x"/>', "")}
        for name, (report, shown) in shapes.items():
            with self.subTest(shape=name), patch.dict("os.environ", {"PYTEST_ADDOPTS": "-p example"}), \
                    self.assertRaisesRegex(ship.Refusal, "never tried"):
                sd_ship_dispositions.reproduces(root, head, 1, [sys.executable, "-c", runner, report, shown])
        with self.assertRaisesRegex(ship.Refusal, "never tried"):  # forced colour, a runner with no report
            sd_ship_dispositions.reproduces(
                root, head, 1, [sys.executable, "-c", "print('\\x1b[33m1 skipped\\x1b[0m in 0.01s')"])
        seen = self.directory / "example-addopts-seen"
        keeps = f"import os, pathlib; pathlib.Path({str(seen)!r}).write_text(os.environ['PYTEST_ADDOPTS'])"
        with patch.dict("os.environ", {"PYTEST_ADDOPTS": "-p example"}):
            sd_ship_dispositions.reproduces(root, head, 1, [sys.executable, "-c", keeps])
            sd_ship_dispositions.reproduces(root, head, 1, [sys.executable, "-c", runner, suite.format(0), "."])
        self.assertRegex(seen.read_text(), r"^-p example --junit-xml=\S+$")
        self.assertNotIn(str(root), seen.read_text())
        self.assertFalse(pathlib.Path(seen.read_text().split("=", 1)[1]).parent.exists())

    def test_a_test_runs_with_the_gates_jev_guard(self):
        """sd:10893 class pass: a rebuttal test gets the guards the gate's rerun gives its shards
        (`runner_guards`), so no rebuttal test sends a live, metered Jev call (sd:2136)."""
        root = self.root.resolve()
        head = fixture._git(root, "rev-parse", "HEAD")
        seen = self.directory / "example-jev-seen"
        script = f"import os, pathlib; pathlib.Path({str(seen)!r}).write_text(os.environ.get('JEV_ENABLED', ''))"
        with patch.dict("os.environ", {"JEV_ENABLED": "1"}):
            sd_ship_dispositions.reproduces(root, head, 1, [sys.executable, "-c", script])
        self.assertEqual(seen.read_text(), "0")

    def test_a_test_reaches_no_code_in_the_live_checkout(self):
        """sd:10893 class pass: the test runs the head's code alone. An environment entry or an argv path
        naming the live checkout would load its uncommitted files and clear the finding against them."""
        root = self.root.resolve()
        with (root / ".git/info/exclude").open("a") as stream:
            stream.write("example_probe.py\n")
        (root / "example_probe.py").write_text("")
        head = fixture._git(root, "rev-parse", "HEAD")
        environments = {"PYTHONPATH": str(root), "EXAMPLE_SOURCE": str(root)}
        script = "import os, sys; sys.path[:0] = [os.environ['EXAMPLE_SOURCE']]; import example_probe"
        for argv in ([sys.executable, "-c", "import example_probe"], [sys.executable, "-c", script],
                     [sys.executable, str(root / "example_probe.py")]):
            with self.subTest(argv=argv), patch.dict("os.environ", environments):
                with self.assertRaises(ship.Refusal):
                    sd_ship_dispositions.reproduces(root, head, 1, argv)

    def test_any_end_of_a_test_run_but_a_pass_leaves_no_clearance(self):
        """sd:10893 class pass: the clearance is voided before the first test runs, so no way a run ends
        without a pass keeps it: output that does not decode, an error that is no refusal, an interruption."""
        self.blocked()
        flag = self.directory / "reproduced"
        script = (f"import pathlib, sys\nif pathlib.Path({str(flag)!r}).exists():\n"
                  "    sys.stdout.buffer.write(b'\\xff\\xfe'); sys.exit(1)")
        endings = {"undecodable": None, "error": RuntimeError("example"), "interrupted": KeyboardInterrupt()}
        for name, raised in endings.items():
            with self.subTest(ending=name):
                flag.unlink(missing_ok=True)
                self.accepted(self.with_test([sys.executable, "-c", script]))
                self.prepare()
                self.assertIsNotNone(self.operation().state.get("review_clearance"))
                flag.write_text("x")
                if raised is None:
                    with self.assertRaisesRegex(ship.Refusal, "reproduces the finding"):
                        self.prepare()
                else:
                    with patch.object(sd_ship_dispositions, "reproduces", side_effect=raised), \
                            self.assertRaises(type(raised)):
                        self.prepare()
                self.assertIsNone(self.operation().state.get("review_clearance"))

    def test_a_path_into_the_live_checkout_is_named_in_any_spelling(self):
        """sd:10893 class pass: the matcher refuses every spelling of the checkout, not one boundary shape:
        quoted in an inline script, under `~` or `$HOME`, in another letter case, as given or resolved."""
        home = pathlib.Path.home()
        root = home / "example-area" / "Clone"
        for value in (f"sys.path.insert(0, '{root}')", f'"{root}"', "~/example-area/Clone/x.py",
                      "$HOME/example-area/Clone", "${HOME}/example-area/Clone", str(root).upper(),
                      f"--source={root}", f"a{chr(10)}{root}{chr(10)}b"):
            with self.subTest(value=value):
                self.assertTrue(sd_ship_dispositions.names_root(root, value))
        for value in ("tests/test_example.py", str(home / "example-area"), "-c", "import example"):
            with self.subTest(value=value):
                self.assertFalse(sd_ship_dispositions.names_root(root, value))
        live = self.root.resolve()
        head = fixture._git(live, "rev-parse", "HEAD")
        inline = f"import sys; sys.path.insert(0, {str(live)!r})"
        with self.assertRaisesRegex(ship.Refusal, "names a path in the live checkout"):
            sd_ship_dispositions.reproduces(live, head, 1, [sys.executable, "-c", inline])
        sibling = f"{live}-tools/bin"
        with patch.dict("os.environ", {"PATH": os.pathsep.join([sibling, os.environ["PATH"]]),
                                       "EXAMPLE_QUOTED": f"'{live}'"}):
            environment = sd_ship_dispositions.rebuttal_environment(live)
        self.assertNotIn("EXAMPLE_QUOTED", environment)
        self.assertNotIn(sibling, environment["PATH"].split(os.pathsep))
        self.assertTrue(environment["PATH"])

    def test_only_recording_and_prepare_run_the_test_never_a_read(self):
        """sd:10893 review: merge, publication and `verify-review` read the record and run nothing; a test
        is code, so a read-only command executing it in the live checkout is not read-only."""
        self.blocked()
        runs = self.directory / "runs"
        script = f"open({str(runs)!r}, 'a').write('x')"
        self.accepted(self.with_test([sys.executable, "-c", script]))
        self.assertEqual(runs.read_text(), "x")
        self.prepare()
        self.assertEqual(runs.read_text(), "xx")
        self.operation().check_review(self.head)
        self.operation().check_review(self.head, refresh_adjudication=True)
        self.assertEqual(runs.read_text(), "xx")

    def test_a_rebuttal_test_runs_in_a_disposable_worktree_at_the_head(self):
        """sd:10893 class fix: the test runs in a throwaway worktree of the exact head, as the gate's rerun
        does, so no test writes the live checkout, tracked or ignored, and git cannot restore an ignored file."""
        self.blocked()
        with (self.root / ".git/info/exclude").open("a") as stream:
            stream.write("example-ignored.txt\n")
        ignored = self.root / "example-ignored.txt"
        ignored.write_text("operator data")
        tracked = fixture._git(self.root, "ls-files", "--deduplicate").split()[0]
        before = (self.root / tracked).read_bytes()
        script = ("import os, subprocess; open('example-ignored.txt', 'w').write('clobbered'); "
                  f"open({tracked!r}, 'w').write('clobbered'); subprocess.run(['git', 'checkout', '--', '.']); "
                  f"assert subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip() == {self.head!r}")
        self.accepted(self.with_test([sys.executable, "-c", script]))
        self.assertEqual(ignored.read_text(), "operator data")
        self.assertEqual((self.root / tracked).read_bytes(), before)
        self.assertEqual(fixture._git(self.root, "status", "--porcelain"), "")
        listed = fixture._git(self.root, "worktree", "list", "--porcelain")
        self.assertEqual(listed.count("worktree "), 1, listed)

    def test_a_test_that_dirties_the_checkout_or_is_malformed_refuses(self):
        """sd:10893. The record binds the clean exact head; `test` is an argv list, not a shell string."""
        self.blocked()
        dirty = [sys.executable, "-c", "open('example-left-behind.txt', 'w').close()"]
        self.rejected_proposal(self.with_test(dirty))
        self.assertFalse((self.root / "example-left-behind.txt").exists())
        for value in ("python3 -c pass", [""], [1], {"argv": []}, ["a\0b"]):
            with self.subTest(value=value):
                self.rejected_proposal(self.with_test(value))

    def test_the_template_offers_an_empty_test(self):
        """sd:10893. The template names the field; [] and an absent `test` both record as before."""
        self.blocked()
        template = json.loads(self.command().stdout)["proposal"]
        self.assertEqual([row["test"] for row in template["findings"]], [[]])
        self.accepted(self.with_test([]))

    def test_the_template_and_the_refusal_name_the_allowed_values(self):
        """sd:9881: a blank template and `rebut` left the values unnamed."""
        self.blocked()
        template = json.loads(self.command().stdout)["proposal"]
        row = template["findings"][0]
        self.assertEqual(row["response_disposition"], "rebutted|parked")
        row["reason"] = "the operator ruled on this finding"
        for value in ("rebut", "rebutted|parked"):
            with self.subTest(value=value):
                row["response_disposition"] = value
                self.proposal_file.write_text(json.dumps(template))
                result = self.command("--dispositions-file", str(self.proposal_file))
                self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
                self.assertIn("'rebutted' or 'parked'", result.stdout + result.stderr)
                self.assertIn(repr(value), result.stdout + result.stderr)

    def test_duplicate_occurrences_need_distinct_indices_and_unchanged_raw_findings(
        self,
    ):
        self.blocked()
        op = self.operation()
        first = op.state["passes"][-1]["report"]["findings"][0]
        op.state["passes"][-1]["report"]["findings"] = [first, dict(first)]
        op.save()
        proposal = self.filled()
        self.assertEqual([row["index"] for row in proposal["findings"]], [1, 2])
        self.assertEqual(
            proposal["findings"][0]["finding_digest"],
            proposal["findings"][1]["finding_digest"],
        )
        for kind in ("missing", "duplicate", "boolean", "raw", "digest"):
            trial = json.loads(json.dumps(proposal))
            if kind == "missing":
                trial["findings"].pop()
            elif kind == "duplicate":
                trial["findings"][1] = trial["findings"][0]
            elif kind == "boolean":
                trial["findings"][0]["index"] = True
            elif kind == "raw":
                trial["findings"][0]["raw_finding"]["summary"] = "rewritten"
            else:
                trial["findings"][0]["finding_digest"] = "0" * 64
            with self.subTest(kind=kind):
                self.rejected_proposal(trial)

    def test_incomplete_transport_counts_status_and_check_cannot_be_waived(self):
        self.blocked()
        original = self.operation().state
        for kind in (
            "depth",
            "false_count",
            "duplicate_backend",
            "reviewed_by",
            "check",
            "check_exit",
            "transport",
            "timeout",
            "status",
            "scope",
        ):
            state = json.loads(json.dumps(original))
            last = state["passes"][-1]
            report = last["report"]
            if kind == "depth":
                report["completed_reviews"] = 0
            elif kind == "false_count":
                report["outcomes"].pop()
            elif kind == "duplicate_backend":
                report["outcomes"].append(dict(report["outcomes"][0]))
                report["reviewed_by"].append(report["reviewed_by"][0])
                report["completed_reviews"] = len(report["outcomes"])
            elif kind == "reviewed_by":
                report["reviewed_by"] = ["invented"]
            elif kind == "check":
                report["check"]["status"] = "fail"
            elif kind == "check_exit":
                report["check"]["exit_code"] = 1
            elif kind == "transport":
                last["exit_code"] = 3
            elif kind == "timeout":
                last["execution_error"] = {"kind": "watchdog_expired"}
            elif kind == "status":
                report["status"] = "unavailable"
            else:
                report["scope"] = "worktree"
            self.operation().save(**state)
            with self.subTest(kind=kind):
                self.assertEqual(self.command().returncode, 3)
        self.operation().save(**original)

    def test_failed_primary_with_real_completed_fallback_still_qualifies(self):
        self.blocked()
        op = self.operation()
        op.state["passes"][-1]["report"]["outcomes"].insert(
            0, {"backend": "primary", "status": "rate_limited"}
        )
        op.save()
        self.accepted()
        with patch.object(
            ship, "review_process", side_effect=AssertionError("fallback dispatched")
        ):
            self.prepare()

    def test_changed_head_and_dirty_tracked_source_refuse(self):
        self.blocked()
        self.accepted()
        (self.root / "src.py").write_text("changed after acceptance")
        with self.assertRaises(ship.Refusal):
            self.operation().check_review(self.head)
        fixture._git(self.root, "restore", "src.py")
        fixture._git(
            self.root,
            "commit",
            "--allow-empty",
            "-m",
            "changed head\n\nAuthored-with: human",
        )
        self.assertEqual(self.command().returncode, 3)

    def test_later_reportless_pass_and_changed_report_invalidate_acceptance(self):
        self.blocked()
        self.accepted()
        self.prepare()
        original = self.operation().state
        for kind in ("report", "history", "reportless"):
            changed = json.loads(json.dumps(original))
            if kind == "report":
                changed["passes"][-1]["report"]["findings"][0]["summary"] = (
                    "new finding"
                )
            elif kind == "history":
                changed["passes"][0]["started_at"] = "changed history"
            else:
                changed["passes"].append(
                    {"head": self.head, "started_at": "later", "base": None}
                )
            self.operation().save(**changed)
            with self.subTest(kind=kind), self.assertRaises(ship.Refusal):
                self.operation().check_review(self.head)
        self.operation().save(**original)

    def test_acceptance_is_separate_append_only_and_does_not_confuse_for_item(self):
        self.blocked()
        original = list(
            self.connection.execute(
                "SELECT id,body FROM state WHERE kind='checkpoint' ORDER BY id"
            )
        )
        self.accepted()
        current = list(
            self.connection.execute(
                "SELECT id,body FROM state WHERE kind='checkpoint' ORDER BY id"
            )
        )
        self.assertEqual(current[: len(original)], original)
        self.assertEqual(len(current), len(original) + 1)
        resolved = fixture.receipts.for_item(
            self.connection, self.remote.slug, self.item, "topic"
        )
        self.assertEqual(resolved[2]["passes"], self.raw)
        self.assertEqual(self.operation().state["passes"], self.raw)

    def test_a_forged_no_item_receipt_under_the_item_key_cannot_clear(self):
        """A no-item acceptance copied to the item key cannot authorize publication.

        The reverse of the no-item contract of the same name. Both readers own
        this, because either one accepting the other's receipt would let one
        mode's approval clear work it never reviewed.
        """

        self.blocked()
        self.accepted()
        key = ship.sd_ship_dispositions.key(self.operation())
        revision, receipt = fixture.receipts.read(self.connection, key)
        forged = json.loads(json.dumps(receipt))
        bindings = forged["proposal"]["bindings"]
        bindings.pop("item")
        bindings.update(identity_mode="no-item", review_id="0" * 32,
                        identity_revision=1, schema_version=1)
        forged["proposal_digest"] = ship.sd_ship_dispositions.digest(forged["proposal"])
        fixture.receipts.save(self.connection, key, revision, forged)
        with self.assertRaisesRegex(ship.Refusal, "bind|identity|item"):
            self.prepare()

    def test_reacceptance_requires_prepare_refresh_before_merge(self):
        self.blocked()
        proposal = self.accepted()
        self.prepare()
        previous = self.operation().state["review_clearance"]
        proposal["findings"][0]["reason"] = "a new fixture rebuttal"
        self.accepted(proposal)
        with self.assertRaisesRegex(ship.Refusal, "prepare again"):
            self.merge()
        with patch.object(
            ship, "review_process", side_effect=AssertionError("refresh dispatched")
        ):
            self.prepare()
        self.assertNotEqual(self.operation().state["review_clearance"], previous)
        self.assertEqual(self.merge()["phase"], "merged")

    def test_preview_uses_readonly_connection_without_lock_or_write_transaction(self):
        from sd_db import database

        self.blocked()
        args = [
            "adjudicate",
            "--item",
            str(self.item),
            "--expected-head",
            self.head,
            "--database",
            str(self.database),
            "--json",
        ]
        with (
            patch.object(database, "connect", wraps=database.connect) as connect,
            patch.object(ship.sd_lib, "repo_root", return_value=self.root),
            patch.object(
                fixture.receipts,
                "repository_lock",
                side_effect=AssertionError("readonly lock"),
            ),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(ship.main(args), 0)
        self.assertIs(connect.call_args.kwargs["write"], False)

    def test_recording_checks_source_cas_inside_the_write_transaction(self):
        self.blocked()
        self.filled()
        op = self.operation(
            "adjudicate",
            "--expected-head",
            self.head,
            "--dispositions-file",
            str(self.proposal_file),
        )
        original_read = fixture.receipts.read
        observations = []

        def watched(connection, key):
            if key == op.key:
                observations.append(connection.in_transaction)
            return original_read(connection, key)

        with patch.object(fixture.receipts, "read", side_effect=watched):
            op.adjudicate()
        self.assertEqual(observations, [True])
        stale = self.operation(
            "adjudicate",
            "--expected-head",
            self.head,
            "--dispositions-file",
            str(self.proposal_file),
        )
        self.operation().save(warnings=["concurrent phase update"])
        before = list(self.connection.execute("SELECT * FROM state"))
        with self.assertRaisesRegex(ship.Refusal, "changed before"):
            stale.adjudicate()
        self.assertEqual(list(self.connection.execute("SELECT * FROM state")), before)

    def test_a_rebuttal_survives_a_review_tool_change(self):
        """Operator 2026-11-27: a tool change alone keeps a recorded rebuttal; it does not void it."""
        self.blocked()
        self.accepted()
        self.prepare()
        original_read = pathlib.Path.read_bytes
        for name in ("sd-review", "sd_registry.py", "SKILL.md", "sd_ship_dispositions.py"):

            def changed(path, name=name):
                value = original_read(path)
                return value + b"changed" if path.name == name else value

            with self.subTest(name=name), patch.object(pathlib.Path, "read_bytes", changed):
                self.operation().check_review(self.head)

    @patch.object(importlib.import_module("sd_lib"), "tool_changes_keep_reviews", lambda *_: False)
    def test_review_tool_adjudicator_tool_and_policy_changes_refuse(self):
        self.blocked()
        self.accepted()
        self.prepare()
        with patch.object(ship, "binding", return_value="different review tools"):
            with self.assertRaises(ship.Refusal):
                self.operation().check_review(self.head)
        original_read = pathlib.Path.read_bytes
        # sd:1834: tool files bind by class. Verdict code and the written
        # acceptance rules refuse; gate code runs live and does not.
        for name in (
            "sd-review",
            "sd_lib.py",
            "sd_registry.py",
            "SKILL.md",
            "sd-planning-adversarial-review.md",
        ):

            def changed(path, name=name):
                value = original_read(path)
                return value + b"changed" if path.name == name else value

            with (
                self.subTest(name=name),
                patch.object(pathlib.Path, "read_bytes", changed),
                self.assertRaises(ship.Refusal),
            ):
                self.operation().check_review(self.head)
        for name in ("sd-ship", "sd_ship_dispositions.py", "sd_ship_remote.py", "sd-check"):

            def changed(path, name=name):
                value = original_read(path)
                return value + b"changed" if path.name == name else value

            with self.subTest(gate=name), patch.object(pathlib.Path, "read_bytes", changed):
                self.operation().check_review(self.head)

    def test_typed_json_identity_changes_refuse(self):
        self.blocked()
        proposal = self.filled()
        for field, value in (
            ("line", True),
            ("line", 1.0),
            ("item", float(self.item)),
            ("item", True),
        ):
            trial = json.loads(json.dumps(proposal))
            if field == "line":
                trial["findings"][0]["raw_finding"][field] = value
            else:
                trial["bindings"][field] = value
            with self.subTest(field=field, value=value):
                self.rejected_proposal(trial)

    def test_every_spent_pass_can_reuse_exact_complete_report_without_another_review(
        self,
    ):
        self.blocked()
        for index in range(fixture.CAP - 1):
            fixture._git(
                self.root,
                "commit",
                "--allow-empty",
                "-m",
                f"fixture fix attempt {index + 1}\n\nAuthored-with: human",
            )
            self.head = fixture._git(self.root, "rev-parse", "HEAD")
            with self.assertRaises(ship.Refusal):
                self.prepare()
        for renewal in (False, True):
            arguments = [
                "--additional-review-for",
                self.head,
                "--request-reason",
                "fixture explicit review",
            ]
            if renewal:
                arguments += [
                    "--review-history-digest",
                    ship.digest(self.operation().state["passes"]),
                ]
            with self.assertRaises(ship.Refusal):
                self.prepare(*arguments)
        previous = json.loads(json.dumps(self.operation().state["passes"]))
        self.assertEqual(len(previous), fixture.CAP + 2)
        self.assertIsNone(self.operation().state["reviewed_head"])
        self.accepted()
        with patch.object(
            ship,
            "review_process",
            side_effect=AssertionError("a further review dispatched"),
        ):
            self.prepare()
        self.assertEqual(self.operation().state["passes"], previous)

    def test_unreadable_and_oversized_file_reads_refuse(self):
        path = self.directory / "read-dispositions.json"
        path.write_text("{}")
        read = ship.sd_ship_dispositions.read_file
        with self.assertRaisesRegex(ship.Refusal, "bounded input"):
            read(path, 1)
        with self.assertRaisesRegex(ship.Refusal, "cannot be read"):
            read(self.directory / "missing.json", 1024)

    def test_duplicate_json_keys_and_oversized_proposals_refuse(self):
        self.blocked()
        proposal = self.filled()
        duplicate = json.dumps(proposal).replace(
            '"schema_version": 1', '"schema_version": 2, "schema_version": 1'
        )
        for data in (
            duplicate,
            "x" * (ship.sd_ship_dispositions.MAX_PROPOSAL_BYTES + 1),
        ):
            self.proposal_file.write_text(data)
            before = list(self.connection.execute("SELECT * FROM state"))
            result = self.command("--dispositions-file", str(self.proposal_file))
            self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
            self.assertEqual(
                list(self.connection.execute("SELECT * FROM state")), before
            )

    def test_the_template_writes_no_receipt(self):
        self.blocked()
        before = list(self.connection.execute("SELECT * FROM state"))
        self.filled()
        self.assertEqual(list(self.connection.execute("SELECT * FROM state")), before)

    def test_a_recorded_rebuttal_reuses_blocking_review_without_provider_dispatch(self):
        self.blocked()
        self.filled()
        result = self.command("--dispositions-file", str(self.proposal_file))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertRegex(json.loads(result.stdout)["proposal_digest"], r"^[0-9a-f]{64}$")
        with patch.object(
            ship,
            "review_process",
            side_effect=AssertionError("provider dispatch after adjudication"),
        ):
            self.assertEqual(self.prepare()["phase"], "ready_to_send")
        self.assertEqual(self.operation().state["passes"], self.raw)
        self.assertEqual(
            self.operation().state["review_clearance"]["kind"], "adjudicated"
        )
        self.assertEqual(self.merge()["phase"], "merged")


    def rebutted_outside_the_branch(self, test=None, cited=None, line=1):
        """A blocker citing `cited`'s file, `lib/cited.txt` by default, a file main brought, rebutted and
        cleared at its head."""
        cited = cited or {"lib/cited.txt": "a\nb\n"}
        self.remote.commit_on("main", "cited\n\nAuthored-with: human", files=cited)
        fixture._git(self.root, "fetch", "-q", "origin", "main:refs/remotes/origin/main")
        fixture._git(self.root, "merge", "-q", "--no-ff", "-m", "Merge origin/main into topic\n\nAuthored-with: human",
                     "origin/main")
        self.blocked(next(iter(cited)), line)
        self.accepted(self.with_test(test) if test else None)
        self.assertEqual(self.prepare()["phase"], "ready_to_send")

    def test_a_rebutted_blocker_carries_across_a_clean_catch_up(self):
        """pack sd:10999: a blocking pass cleared by a rebuttal stayed bound to its head, so the lane's catch-up
        merge of main re-raised it (MWS sd:10359), one extra lane round per main move. A clean merge-in that
        leaves the cited file alone carries the pass and its rebuttal; no provider is called."""
        self.rebutted_outside_the_branch()
        self.remote.commit_on("main", "unrelated\n\nAuthored-with: human", files={"lib/other.txt": "main\n"})
        with patch.object(ship, "review_process", side_effect=AssertionError("re-reviewed after the rebuttal")):
            result = self.prepare("--catch-up")
        self.assertEqual(result["phase"], "ready_to_send")
        head, state = fixture._git(self.root, "rev-parse", "HEAD"), self.operation().state
        self.assertNotEqual(head, self.head)
        self.assertEqual([entry["head"] for entry in state["passes"]], [self.head], "no pass is spent")
        self.assertEqual((state["reviewed_head"], state["review_carry_forward"]["from"]), (head, self.head))
        self.assertEqual(state["review_clearance"]["kind"], "adjudicated")
        # sd:12765: the carry covers the review only; the gate ran at the merge head itself.
        check = state["review_carry_forward"].get("check") or {}
        self.assertEqual((check.get("head"), check.get("status")), (head, "pass"),
                         "a rebuttal carry published a head with the old head's gate receipt")
        pull = self.remote.pull(result["pull_request"]["number"])
        pull.checks = [{**row, "head_sha": head} for row in pull.checks]
        self.assertEqual(self.merge()["phase"], "merged")

    def test_a_catch_up_that_edits_a_rebutted_blockers_file_reviews_again(self):
        """pack sd:10999: main's merge edits the cited file, so the rebuttal answers lines that changed: no carry."""
        self.rebutted_outside_the_branch()
        self.remote.commit_on("main", "edit cited\n\nAuthored-with: human", files={"lib/cited.txt": "A\nb\n"})
        with self.assertRaises(ship.Refusal):
            self.prepare("--catch-up")
        state = self.operation().state
        self.assertNotIn("review_carry_forward", state)
        self.assertEqual(len(state["passes"]), 2, "the catch-up head is reviewed again")

    def test_a_carried_rebuttal_whose_test_main_broke_is_reviewed_again(self):
        """sd:10999 lead finding at sd_ship_review.py:643: the carry was saved before its rebuttal test ran, so
        a test main broke left the carry recorded and each later prepare reran the test, never a review."""
        script = "import pathlib, sys; sys.exit(pathlib.Path('lib/other.txt').exists())"
        self.rebutted_outside_the_branch([sys.executable, "-c", script])
        self.remote.commit_on("main", "unrelated\n\nAuthored-with: human", files={"lib/other.txt": "main\n"})
        with contextlib.suppress(ship.Refusal):  # the fresh review's verdict is the fixture's, not this test's
            self.prepare("--catch-up")
        state = self.operation().state
        self.assertIsNone(state.get("review_carry_forward"), "the failed rebuttal's carry is dropped")
        self.assertEqual(len(state["passes"]), 2, "the catch-up head is reviewed again")

    def test_a_recorded_carry_whose_rebuttal_then_fails_is_reviewed_again(self):
        """The second instance of the :643 class: a carry recorded by an earlier prepare, read by the next one,
        whose rebuttal test now fails there. The carry is dropped and the head reviewed again. sd:12765: the
        carry is recorded by the real path, with its own gate at the head (held check, failing rebuttal)."""
        flag, test = self.failing_rebuttal()
        self.saved_carry(test, gated=True)
        flag.write_text("x")
        with contextlib.suppress(ship.Refusal):  # the fresh review's verdict is the fixture's, not this test's
            self.prepare()
        state = self.operation().state
        self.assertIsNone(state.get("review_carry_forward"), "the failed rebuttal's carry is dropped")
        self.assertEqual(len(state["passes"]), 2, "the carried head is reviewed again")

    #: A gate that ran and failed, as `adjudicated_check` reports one.
    FAILED_GATE = {"status": "fail", "exit_code": 1, "detail": "a test failed", "checks": None,
                   "summary": "sd-check fail"}

    def saved_carry(self, test=None, *, gated: bool) -> str:
        """A rebuttal carry a finished prepare saved, at the head it reached. `gated` False drops its gate check:
        the record a prepare before sd:12765 left, which names no gate of that head."""
        self.rebutted_outside_the_branch(test)
        self.remote.commit_on("main", "unrelated\n\nAuthored-with: human", files={"lib/other.txt": "main\n"})
        with patch.object(ship, "review_process", side_effect=AssertionError("re-reviewed after the rebuttal")):
            self.assertEqual(self.prepare("--catch-up")["phase"], "ready_to_send")
        head, operation = fixture._git(self.root, "rev-parse", "HEAD"), self.operation()
        check = operation.state["review_carry_forward"]["check"]
        self.assertEqual((check["head"], check["status"]), (head, "pass"))
        if not gated:
            del operation.state["review_carry_forward"]["check"]
            operation.save()
        return head

    def gate_spy(self, **mock):
        """A patch of the one gate run a carry makes: passed through, or answered as `mock` says."""
        return patch.object(sd_ship_review, "adjudicated_check",
                            **(mock or {"wraps": sd_ship_review.adjudicated_check}))

    def failing_rebuttal(self):
        """A rebuttal test that fails once the returned flag file exists."""
        flag = self.directory / "reproduced"
        script = f"import pathlib, sys; sys.exit(pathlib.Path({str(flag)!r}).exists())"
        return flag, [sys.executable, "-c", script]

    # sd:12765, the saved-carry matrix: gate check of the head (held, missing) by rebuttal (holds, fails), and
    # the gate the missing check runs (passes, fails). `recorded_carry_whose_rebuttal_then_fails` above is the
    # held check with a failing rebuttal.

    def test_a_saved_gated_carry_whose_rebuttal_holds_runs_no_gate_and_no_review(self):
        """Held check, rebuttal holds: the next prepare reuses the carry; the gate at this head already passed."""
        head = self.saved_carry(gated=True)
        with patch.object(ship, "review_process", side_effect=AssertionError("re-reviewed the recorded carry")), \
                self.gate_spy() as gate:
            self.assertEqual(self.prepare()["phase"], "ready_to_send")
        self.assertEqual(gate.call_count, 0, "a carry that holds its head's gate ran it again")
        self.assertEqual(self.operation().state["review_carry_forward"]["check"]["head"], head)

    def test_a_rebuttal_carry_recorded_without_a_gate_runs_it_on_the_next_prepare(self):
        """Missing check, gate passes, rebuttal holds: the next prepare runs the gate at the head and keeps the
        carry, rather than drop it and spend a review pass."""
        head = self.saved_carry(gated=False)
        with patch.object(ship, "review_process", side_effect=AssertionError("re-reviewed the recorded carry")), \
                self.gate_spy() as gate:
            self.assertEqual(self.prepare()["phase"], "ready_to_send")
        self.assertEqual([call.args[1] for call in gate.call_args_list], [head])
        state = self.operation().state
        self.assertEqual([entry["head"] for entry in state["passes"]], [self.head], "no pass is spent")
        self.assertEqual(state["review_carry_forward"]["check"]["head"], head)
        self.assertEqual(state["review_clearance"]["kind"], "adjudicated")

    def test_a_saved_carry_with_no_gate_and_a_failing_rebuttal_is_gated_then_reviewed_again(self):
        """Missing check, gate passes, rebuttal fails (review of sd:12765, round 2): the gate runs at the head
        first, then the failed rebuttal drops the carry and the head is reviewed again. No carry stays recorded,
        gated or not."""
        flag, test = self.failing_rebuttal()
        head = self.saved_carry(test, gated=False)
        flag.write_text("x")
        with self.gate_spy() as gate, contextlib.suppress(ship.Refusal):  # the fresh review's verdict is the fixture's
            self.prepare()
        self.assertEqual(gate.call_args_list[0].args[1], head, "the saved carry's head was never gated")
        state = self.operation().state
        self.assertIsNone(state.get("review_carry_forward"), "the failed rebuttal's carry is dropped")
        self.assertEqual(len(state["passes"]), 2, "the carried head is reviewed again")

    def test_a_saved_carry_whose_missing_gate_fails_refuses_and_clears_nothing(self):
        """Missing check, gate fails, rebuttal holds or fails: prepare refuses on the gate before the rebuttal is
        read. The carry stays as it was, no pass is spent, and merge refuses it. Once the gate passes, the
        rebuttal decides: one that fails drops the carry."""
        flag, test = self.failing_rebuttal()
        head = self.saved_carry(test, gated=False)
        before = self.operation().state
        for rebuttal_fails in (False, True):
            if rebuttal_fails:
                flag.write_text("x")
            with self.subTest(rebuttal_fails=rebuttal_fails):
                with self.gate_spy(return_value=self.FAILED_GATE) as gate, \
                        patch.object(ship, "review_process", side_effect=AssertionError("a failed gate spent a pass")), \
                        self.assertRaisesRegex(ship.Refusal, "gate failed at .* the carry's head") as caught:
                    self.prepare()
                self.assertEqual(caught.exception.workflow["blocker"]["code"], "gate_failed")
                self.assertEqual([call.args[1] for call in gate.call_args_list], [head])
                state = self.operation().state
                self.assertEqual((state["passes"], state["reviewed_head"], state["review_carry_forward"]),
                                 (before["passes"], head, before["review_carry_forward"]))
                with self.assertRaisesRegex(ship.Refusal, "no gate passed at"):
                    self.merge()
        with contextlib.suppress(ship.Refusal):
            self.prepare()
        state = self.operation().state
        self.assertIsNone(state.get("review_carry_forward"), "the failed rebuttal's carry is dropped")
        self.assertEqual(len(state["passes"]), 2, "the carried head is reviewed again")

    def test_a_rebuttal_carry_cut_short_recovers_on_the_next_prepare(self):
        """A prepare stopped while the carry's rebuttal is read saves no carry; the next prepare carries again."""
        self.rebutted_outside_the_branch()
        self.remote.commit_on("main", "unrelated\n\nAuthored-with: human", files={"lib/other.txt": "main\n"})
        with patch.object(sd_ship_review.sd_ship_dispositions, "accepted", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            self.prepare("--catch-up")
        state = self.operation().state
        self.assertIsNone(state.get("review_carry_forward"))
        self.assertEqual(state["reviewed_head"], self.head)
        with self.assertRaises(ship.Refusal):  # the new head is neither reviewed nor carried
            self.merge()
        with patch.object(ship, "review_process", side_effect=AssertionError("re-reviewed after the rebuttal")):
            self.assertEqual(self.prepare()["phase"], "ready_to_send")
        self.assertEqual(self.operation().state["review_clearance"]["kind"], "adjudicated")

    def rebutted_and_cleared(self):
        """A blocker on src.py rebutted and cleared at its head."""
        self.blocked()
        self.accepted()
        self.assertEqual(self.prepare()["phase"], "ready_to_send")

    def moved_past_a_rebuttal(self, files):
        """The rebutted head, then a branch commit writing `files`: the branch's own diff changes."""
        self.rebutted_and_cleared()
        for name, text in files.items():
            (self.root / name).write_text(text)
        fixture._git(self.root, "add", *files)
        fixture._git(self.root, "commit", "-q", "-m", "fix elsewhere\n\nAuthored-with: human")

    def carried_proposal(self):
        _, value = self.operation().store.read(self.connection, sd_ship_review.sd_ship_dispositions.key(self.operation()))
        return value["proposal"]

    def test_a_rejection_carries_across_a_main_merge_far_from_the_branch(self):
        """sd:11974: the lead rejected a finding and enqueued; the lane's prepare merged main before any
        clearance at the old head, reviewed the new head, and blocked on the same finding with a new
        digest, one lane round per main move. Main's commits stay out of the branch's and the cited
        file's directories, and the branch's own diff is unchanged, so the rebuttal carries."""
        self.blocked()
        self.accepted()
        self.remote.commit_on("main", "far\n\nAuthored-with: human", files={"far/away.txt": "main\n"})
        result = self.prepare("--catch-up")
        self.assertEqual(result["phase"], "ready_to_send")
        state = self.operation().state
        self.assertEqual(len(state["passes"]), 2, "the merged head is reviewed")
        self.assertEqual(state["review_clearance"]["kind"], "adjudicated")
        [row] = self.carried_proposal()["findings"]
        self.assertEqual(row["response_disposition"], "rebutted")
        self.assertTrue(row["reason"].startswith(f"Carried from the review of {self.head[:12]}"), row["reason"])
        self.assertIn("src.py:1 reads the value", row["reason"])

    def test_a_carried_rejection_whose_test_fails_at_the_new_head_records_no_ruling(self):
        """sd:12738: carry_rejections recorded an accepted proposal bound to the merge head before its
        rebuttal test ran there; the test then failed, but the lane's `ruled` read that record as the
        review ruled and let the blocked head through. The test runs before the record: none is kept."""
        import sd_lane  # noqa: PLC0415 -- `fixture` puts bin/ on sys.path
        self.blocked()
        script = "import pathlib, sys; sys.exit(pathlib.Path('far/away.txt').exists())"
        self.accepted(self.with_test([sys.executable, "-c", script]))
        provider = self.programs / "review-fixture"  # reworded, so sd-review blocks and the carry decides
        provider.write_text(provider.read_text().replace("fixture disputed finding", "Fixture  disputed finding."))
        self.remote.commit_on("main", "far\n\nAuthored-with: human", files={"far/away.txt": "main\n"})
        with self.assertRaises(ship.Refusal):
            self.prepare("--catch-up")
        head = fixture._git(self.root, "rev-parse", "HEAD")
        self.assertNotEqual(head, self.head)
        self.assertEqual(sd_lane.ruled(self.connection, self.remote.slug, self.item, "topic", head),
                         (head, False), "a rebuttal whose test fails at the head rules its review")
        self.assertEqual(self.carried_proposal()["bindings"]["head"], self.head)

    def repeat_after_a_far_merge(self, *changes):
        """The fixture's finding, each `(old, new)` text change applied, reviewed again after main moves far."""
        self.blocked()
        self.accepted()
        provider = self.programs / "review-fixture"
        text = provider.read_text()
        for before, after in changes:
            self.assertIn(before, text)
            text = text.replace(before, after)
        provider.write_text(text)
        self.remote.commit_on("main", "far\n\nAuthored-with: human", files={"far/away.txt": "main\n"})

    def findings_reviewed(self, *summaries, verdicts=(), instances=("src.py:1",), path="src.py"):
        """The fixture reviewer reports the fixture's blocker on `path` once per summary, and `verdicts`."""
        one = {"path": path, "line": 1, "severity": "high", "instances": list(instances),
               "family": "correctness", "evidence": "python3 src.py: Traceback"}
        found = {"type": "result", "subtype": "success",
                 "structured_output": {"findings": [{**one, "summary": text} for text in summaries],
                                       "verdicts": list(verdicts)}}
        (self.programs / "review-fixture").write_text(
            "#!/usr/bin/env python3\nprint(" + repr(json.dumps(found)) + ")\n")

    def test_matched_rebuttals_carry_and_only_the_new_finding_blocks(self):
        """sd:12740: one new blocker beside two rebutted repeats failed the whole carry, so the lead ruled
        each repeat again. The repeats carry; the refusal names the new finding alone, and a rebuttal
        of it records the whole proposal, the two carried rows filled in."""
        self.findings_reviewed("fixture repeat one", "fixture repeat two")
        with self.assertRaises(ship.Refusal):
            self.prepare()
        self.head = fixture._git(self.root, "rev-parse", "HEAD")
        self.proposal_file = self.directory / "dispositions.json"
        self.accepted()
        self.findings_reviewed("fixture repeat one", "fixture new finding", "fixture repeat two")
        self.remote.commit_on("main", "far\n\nAuthored-with: human", files={"far/away.txt": "main\n"})
        with self.assertRaises(ship.Refusal) as caught:
            self.prepare("--catch-up")
        self.head = fixture._git(self.root, "rev-parse", "HEAD")
        message, details = str(caught.exception), caught.exception.details
        self.assertIn("fixture new finding", message)
        self.assertNotIn("fixture repeat", message)
        self.assertIn("2 carried", message)
        # Review of sd:12740: the dashboard binds Reject and enqueue to the refusal's digests and rows,
        # which must be the template's, every blocking row, or it reads the review as run again.
        template = json.loads(self.command().stdout)["proposal"]["findings"]
        self.assertEqual(details["finding_digests"], [row["finding_digest"] for row in template])
        self.assertEqual(len(details["findings"]), len(template))
        self.assertEqual([row["response_disposition"] for row in template][::2], ["rebutted", "rebutted"])
        result = self.command("--reject", details["finding_digests"][1], "the new one is wrong")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        rows = self.carried_proposal()["findings"]
        self.assertEqual([row["response_disposition"] for row in rows], ["rebutted"] * 3)
        self.assertEqual([row["reason"].startswith("Carried from the review of") for row in rows],
                         [True, False, True])
        self.assertEqual(self.prepare()["phase"], "ready_to_send")

    def test_a_rebuttal_carries_past_a_pass_whose_own_blocker_was_fixed(self):
        """sd:12741: pass 2 blocked on a new finding beside the rebutted repeat and was fixed, not ruled, so
        no proposal answered it; pass 3 repeats the rebutted finding alone. The newest accepted proposal,
        bound to pass 1, still answers it, so the rebuttal carries and no ruling is asked."""
        self.findings_reviewed("fixture repeat one")
        with self.assertRaises(ship.Refusal):
            self.prepare()
        self.head = fixture._git(self.root, "rev-parse", "HEAD")
        self.proposal_file = self.directory / "dispositions.json"
        self.accepted()
        self.findings_reviewed("fixture repeat one", "fixture new finding")
        self.remote.commit_on("main", "far\n\nAuthored-with: human", files={"far/away.txt": "main\n"})
        with self.assertRaises(ship.Refusal):
            self.prepare("--catch-up")
        self.findings_reviewed("fixture repeat one", verdicts=[
            {"id": "B2", "verdict": "fixed", "evidence": "src.py:1 now guards it"}])
        self.remote.commit_on("main", "far again\n\nAuthored-with: human", files={"far/again.txt": "main\n"})
        self.assertEqual(self.prepare("--catch-up")["phase"], "ready_to_send")
        self.assertEqual(len(self.operation().state["passes"]), 3)
        [row] = self.carried_proposal()["findings"]
        self.assertTrue(row["reason"].startswith(f"Carried from the review of {self.head[:12]}"), row["reason"])

    def test_a_rejection_carries_to_a_rewording_at_the_same_path_and_summary(self):
        """sd:12836: a reader rewords its evidence each pass, so a match on the whole finding never held
        and each rejection came back at the same line (sd:12012 x15, sd:11216 x15). The same path, line
        and summary, case and spacing aside, on an unchanged file is the ruled finding: it carries."""
        self.repeat_after_a_far_merge(("python3 src.py: Traceback", "src.py raises on start"),
                                      ("fixture disputed finding", "Fixture  disputed finding."))
        self.assertEqual(self.prepare("--catch-up")["phase"], "ready_to_send")
        [row] = self.carried_proposal()["findings"]
        self.assertTrue(row["reason"].startswith(f"Carried from the review of {self.head[:12]}"), row["reason"])

    def test_a_rejection_does_not_carry_to_a_finding_at_another_line(self):
        """sd:12739 review round 3, kept by sd:12836's review: the cited file is unchanged, so another
        line is another place in the same code; the rebuttal answered the first. Nothing carries."""
        self.repeat_after_a_far_merge(('"line": 1,', '"line": 2,'))
        with self.assertRaises(ship.Refusal) as caught:
            self.prepare("--catch-up")
        self.assertIn("findings", caught.exception.details)
        self.assertEqual(self.carried_proposal()["bindings"]["head"], self.head, "nothing new is recorded")

    def test_a_rejection_does_not_carry_once_a_file_only_the_ruled_finding_cited_changes(self):
        """sd:12836 review: the match no longer compares `instances`, so the fresh review can drop a file
        the ruled finding cited. The rebuttal rested on that file too: main changing it carries nothing."""
        self.findings_reviewed("fixture repeat one", instances=("src.py:1", "far/away.txt:1"))
        with self.assertRaises(ship.Refusal):
            self.prepare()
        self.head = fixture._git(self.root, "rev-parse", "HEAD")
        self.proposal_file = self.directory / "dispositions.json"
        self.accepted()
        self.findings_reviewed("fixture repeat one", verdicts=[  # the old row leaves the history as fixed
            {"id": "B1", "verdict": "fixed", "evidence": "far/away.txt:1 is no part of it"}])
        self.remote.commit_on("main", "far\n\nAuthored-with: human", files={"far/away.txt": "main\n"})
        with self.assertRaises(ship.Refusal) as caught:
            self.prepare("--catch-up")
        self.assertIn("findings", caught.exception.details)
        self.assertEqual(self.carried_proposal()["bindings"]["head"], self.head, "nothing new is recorded")

    def test_a_carried_rejection_keeps_the_file_only_the_ruled_finding_cited(self):
        """sd:13044: a carry recorded the fresh finding alone, so the next carry lost a file only the
        ruled finding cited. After one carry, main changing that file carries nothing."""
        self.findings_reviewed("fixture repeat one", instances=("src.py:1", "far/away.txt:1"))
        with self.assertRaises(ship.Refusal):
            self.prepare()
        self.head = fixture._git(self.root, "rev-parse", "HEAD")
        self.proposal_file = self.directory / "dispositions.json"
        self.accepted()
        self.findings_reviewed("fixture repeat one", verdicts=[
            {"id": "B1", "verdict": "fixed", "evidence": "far/away.txt:1 is no part of it"}])
        self.remote.commit_on("main", "other\n\nAuthored-with: human", files={"other/one.txt": "main\n"})
        self.assertEqual(self.prepare("--catch-up")["phase"], "ready_to_send")
        carried = self.carried_proposal()["bindings"]["head"]
        self.assertNotEqual(carried, self.head, "the first merge carries")
        self.remote.commit_on("main", "far\n\nAuthored-with: human", files={"far/away.txt": "main\n"})
        with self.assertRaises(ship.Refusal) as caught:
            self.prepare("--catch-up")
        self.assertIn("findings", caught.exception.details)
        self.assertEqual(self.carried_proposal()["bindings"]["head"], carried, "nothing new is recorded")

    def test_a_rejection_does_not_carry_to_a_finding_with_another_summary(self):
        """sd:11974 kept by sd:12739: another summary at the same place is another finding."""
        self.repeat_after_a_far_merge(("fixture disputed finding", "fixture other finding"))
        with self.assertRaises(ship.Refusal) as caught:
            self.prepare("--catch-up")
        self.assertIn("findings", caught.exception.details)
        self.assertEqual(self.carried_proposal()["bindings"]["head"], self.head, "nothing new is recorded")

    def test_a_rejection_does_not_carry_once_main_changes_a_file_beside_the_cited_one(self):
        """sd:11974 review, round 3: main can bring a caller of the cited code while the cited file and the
        branch's diff stay the same. Main's commits beside the cited file, or beside a file the branch
        changes, carry nothing: the finding is judged again."""
        self.blocked()
        self.accepted()
        self.remote.commit_on("main", "caller\n\nAuthored-with: human", files={"caller.py": "import src\n"})
        with self.assertRaises(ship.Refusal) as caught:
            self.prepare("--catch-up")
        self.assertIn("findings", caught.exception.details)
        self.assertEqual(self.carried_proposal()["bindings"]["head"], self.head, "nothing new is recorded")

    def test_a_cleared_rejection_does_not_carry_once_main_adds_a_caller_beside_the_cited_file(self):
        """sd:12629: a sibling file no longer stops the carry of a cleared pass, so a caller main brings
        beside the cited file is read by name, as `context_unchanged` reads one (sd:11974 review)."""
        self.rebutted_and_cleared()
        self.remote.commit_on("main", "caller\n\nAuthored-with: human", files={"caller.py": "import src\n"})
        with self.assertRaises(ship.Refusal) as caught:
            self.prepare("--catch-up")
        self.assertIn("findings", caught.exception.details)
        self.assertIsNone(self.operation().state.get("review_carry_forward"))

    def test_a_cleared_rejection_carries_past_a_file_main_adds_beside_the_branch(self):
        """sd:13159: the operator reversed sd:1485's directory fence for a ruling. beside.py names no cited
        file, so the cleared pass carries across the merge; a caller is still read by name."""
        self.rebutted_and_cleared()
        self.remote.commit_on("main", "beside\n\nAuthored-with: human", files={"beside.py": "value = 1\n"})
        with patch.object(ship, "review_process", side_effect=AssertionError("re-reviewed a merge beside")):
            self.assertEqual(self.prepare("--catch-up")["phase"], "ready_to_send")
        self.assertEqual(len(self.operation().state["passes"]), 1, "the catch-up head is not reviewed again")

    def test_a_cleared_rejection_does_not_carry_once_main_adds_a_caller_in_another_directory(self):
        """sd:12672: the rulings' directory fence stops a caller beside the branch alone; main's caller
        of the cited file in another directory carried the cleared pass unread. It is read by name."""
        self.rebutted_and_cleared()
        self.remote.commit_on("main", "caller\n\nAuthored-with: human", files={"far/caller.py": "import src\n"})
        with self.assertRaises(ship.Refusal) as caught:
            self.prepare("--catch-up")
        self.assertIn("findings", caught.exception.details)
        self.assertIsNone(self.operation().state.get("review_carry_forward"))

    def test_a_clean_pass_after_a_rebuttal_does_not_carry_past_a_far_caller(self):
        """sd:12672, note #114855: the rebutted blocker dropped out of the next pass (`carried`), so that
        pass read clean and carried past main's files by the file-level fence alone. It rests on the
        rebuttal, so main's caller of the cited file, in another directory, has the head reviewed again."""
        self.rebutted_and_cleared()
        (self.root / "notes.txt").write_text("more\n")
        fixture._git(self.root, "add", "notes.txt")
        fixture._git(self.root, "commit", "-q", "-m", "notes\n\nAuthored-with: human")
        self.findings_reviewed()
        self.assertEqual(self.prepare()["phase"], "ready_to_send")
        self.assertEqual(self.operation().state["passes"][-1]["report"]["status"], "clean")
        self.remote.commit_on("main", "caller\n\nAuthored-with: human", files={"far/caller.py": "import src\n"})
        self.assertEqual(self.prepare("--catch-up")["phase"], "ready_to_send")
        self.assertEqual(len(self.operation().state["passes"]), 3, "the catch-up head is reviewed again")

    def test_a_clean_pass_after_a_rebuttal_carries_past_a_far_file_that_names_nothing(self):
        """sd:12672 bound: a far file that names no cited file leaves the rebuttal's ground alone."""
        self.rebutted_and_cleared()
        (self.root / "notes.txt").write_text("more\n")
        fixture._git(self.root, "add", "notes.txt")
        fixture._git(self.root, "commit", "-q", "-m", "notes\n\nAuthored-with: human")
        self.findings_reviewed()
        self.assertEqual(self.prepare()["phase"], "ready_to_send")
        self.remote.commit_on("main", "far\n\nAuthored-with: human", files={"far/away.txt": "main\n"})
        with patch.object(ship, "review_process", side_effect=AssertionError("re-reviewed a far merge")):
            self.assertEqual(self.prepare("--catch-up")["phase"], "ready_to_send")
        self.assertEqual(len(self.operation().state["passes"]), 2)

    def test_a_hot_items_cleared_rejection_carries_across_a_clean_merge_beside_the_branch(self):
        """sd:12869: sd:11216 was hot, and its last pass cleared by a lead ruling. Each lane catch-up
        merge of main was reviewed again, since a ruled pass kept the narrow carry, so the bundle hit
        the 15-pass cap twice. A hot item's ruled pass carries across a clean merge as a clean pass
        does; its rebuttal tests still run at the new head. Since sd:13159 lifted the rulings' directory
        fence, the plain carry covers this merge; the hotfix widening is not needed for it."""
        self.rebutted_and_cleared()
        self.remote.commit_on("main", "beside\n\nAuthored-with: human", files={"beside.py": "value = 1\n"})
        with patch.object(sd_ship_review.SharedReview, "hot", return_value=True), \
                patch.object(ship, "review_process", side_effect=AssertionError("re-reviewed a hot clean merge")):
            self.assertEqual(self.prepare("--catch-up")["phase"], "ready_to_send")
        state = self.operation().state
        self.assertEqual(len(state["passes"]), 1, "the catch-up head is not reviewed again")
        self.assertEqual(state["review_clearance"]["kind"], "adjudicated")

    def hot_catch_up_reviews_again(self):
        """A hot item's catch-up prepare reviews the head again: the ruled pass does not carry."""
        with patch.object(sd_ship_review.SharedReview, "hot", return_value=True), \
                contextlib.suppress(ship.Refusal):  # the fresh review's verdict is the fixture's
            self.prepare("--catch-up")
        state = self.operation().state
        self.assertEqual(len(state["passes"]), 2, "the catch-up head is reviewed again")
        self.assertFalse((state.get("review_carry_forward") or {}).get("hotfix"))

    def test_a_hot_items_ruling_does_not_carry_once_main_adds_a_caller_of_the_cited_file(self):
        """Review of sd:12869: the hotfix widening dropped the rulings' fence, so a caller main adds,
        which can make the rebutted blocker reachable, carried the ruling unread. A file main's
        merge changes that names a cited file still reviews the head."""
        self.rebutted_and_cleared()
        self.remote.commit_on("main", "caller\n\nAuthored-with: human", files={"caller.py": "import src\n"})
        self.hot_catch_up_reviews_again()

    def test_a_hot_items_ruling_does_not_carry_once_main_edits_the_cited_file(self):
        """Review of sd:12869, the same class: the widening also dropped the cited-file check, so main's
        clean edit of the very file a ruling judged carried it. That head is reviewed again."""
        self.rebutted_outside_the_branch()
        self.remote.commit_on("main", "edit cited\n\nAuthored-with: human", files={"lib/cited.txt": "A\nb\n"})
        self.hot_catch_up_reviews_again()

    def test_a_rejection_carries_past_a_file_main_adds_beside_the_branch(self):
        """sd:13159: `carry_rejections` lost every rejection to sd:1485's directory fence, since a repository
        whose code sits in one directory has each merge of main beside the cited file. A file that names
        no cited file leaves the rebuttal's ground alone: the repeat carries."""
        self.blocked()
        self.accepted()
        self.remote.commit_on("main", "beside\n\nAuthored-with: human", files={"beside.py": "value = 1\n"})
        self.assertEqual(self.prepare("--catch-up")["phase"], "ready_to_send")
        [row] = self.carried_proposal()["findings"]
        self.assertTrue(row["reason"].startswith(f"Carried from the review of {self.head[:12]}"), row["reason"])

    def cited_function_moved(self, text, cited="def f():\n    return 1\n\n\ndef g():\n    return 2\n", line=1):
        """A blocker at `line` of lib/cited.py, `cited` by default `f` and `g`, a file main brought,
        rebutted and cleared; then main writes `text` to that file and the lane's prepare catches up."""
        self.rebutted_outside_the_branch(cited={"lib/cited.py": cited}, line=line)
        self.remote.commit_on("main", "edit cited\n\nAuthored-with: human", files={"lib/cited.py": text})

    def judged_again(self):
        """The catch-up head is reviewed and its repeat blocks: the rebuttal does not carry."""
        with self.assertRaises(ship.Refusal) as caught:
            self.prepare("--catch-up")
        self.assertIn("findings", caught.exception.details)

    def test_a_rejection_does_not_carry_once_main_edits_module_code_the_cited_function_reads(self):
        """Review of sd:13159: `f` reads `LIMIT`; main's edit of that module-level line leaves `f`'s
        source alone yet can make the finding true. Module code is part of the ground."""
        self.cited_function_moved("def f():\n    return LIMIT\n\n\nLIMIT = 2\n",
                                  cited="def f():\n    return LIMIT\n\n\nLIMIT = 1\n")
        self.judged_again()

    def test_a_rejection_does_not_carry_once_main_calls_the_cited_methods_class(self):
        """Review of sd:13159: a finding in `C.__init__` is reached by `C()`; the watch named `__init__`
        alone, so main's new `C()` in the same file carried it. The class's name is watched too."""
        cited = "class C:\n    def __init__(self):\n        self.v = 1\n\n\ndef g():\n    return 2\n"
        self.cited_function_moved(cited.replace("return 2", "return C()"), cited=cited, line=3)
        self.judged_again()

    def test_a_rejection_does_not_carry_once_main_adds_a_relative_caller_of_a_cited_package(self):
        """Lane review of sd:13159: a cited `__init__.py` is named by its package, and a sibling reaches it
        with `from . import target`, which names neither; lifting the directory fence carried it."""
        self.rebutted_outside_the_branch(cited={"lib/pkg/__init__.py": "def target():\n    return 1\n"})
        self.remote.commit_on("main", "caller\n\nAuthored-with: human",
                              files={"lib/pkg/caller.py": "from . import target\n"})
        self.judged_again()

    def test_a_rejection_does_not_carry_once_main_edits_a_wrapper_in_the_cited_file(self):
        """Review of sd:13159: `g` holds `f` already; main's edit of `g` names no `f` in its changed lines
        yet now calls it. A changed unit of the cited file that names a cited function is a caller."""
        cited = "def f():\n    return 1\n\n\ndef g():\n    call = f\n    return 0\n"
        self.cited_function_moved(cited.replace("return 0", "return call()"), cited=cited)
        self.judged_again()

    def test_a_rejection_does_not_carry_once_main_calls_the_cited_function_through_an_alias(self):
        """Lead review of sd:13159 at dbfe74017: with `run = f` already in the file, main's edit of `g` to
        `return run()` names neither `f` nor the file, yet now calls it."""
        cited = "def f():\n    return 1\n\n\nrun = f\n\n\ndef g():\n    return 0\n"
        self.cited_function_moved(cited.replace("return 0", "return run()"), cited=cited)
        self.judged_again()

    def test_a_rejection_does_not_carry_once_main_edits_an_earlier_definition_of_a_wrapper(self):
        """Review of sd:13159, round 2: the changed units were keyed by name, so of two `g` the last stood
        in for both, and main's edit of the first, which now calls `f`, went unread."""
        cited = "def f():\n    return 1\n\n\ndef g():\n    return 0\n\n\ndef g():\n    return 2\n"
        self.cited_function_moved(cited.replace("return 0", "return f()"), cited=cited)
        self.judged_again()

    def test_a_carried_rejection_keeps_the_line_of_a_function_the_fresh_finding_drops(self):
        """Review of sd:13159, round 2: the ruled finding cited `f` and `g`; the repeat cites `f` alone. A
        carried row kept the file with no line, and any lined citation of that file stood in for it, so
        after one carry main's edit of `g` carried the ruling. The kept citation holds its line."""
        text = "def f():\n    return 1\n\n\ndef g():\n    return 2\n\n\ndef h():\n    return 3\n"
        self.remote.commit_on("main", "cited\n\nAuthored-with: human", files={"lib/cited.py": text})
        fixture._git(self.root, "fetch", "-q", "origin", "main:refs/remotes/origin/main")
        fixture._git(self.root, "merge", "-q", "--no-ff", "-m", "Merge origin/main into topic\n\nAuthored-with: human",
                     "origin/main")
        self.findings_reviewed("fixture repeat one", path="lib/cited.py", instances=("lib/cited.py:1", "lib/cited.py:5"))
        with self.assertRaises(ship.Refusal):
            self.prepare()
        self.head = fixture._git(self.root, "rev-parse", "HEAD")
        self.proposal_file = self.directory / "dispositions.json"
        self.accepted()
        self.findings_reviewed("fixture repeat one", path="lib/cited.py", instances=("lib/cited.py:1",), verdicts=[
            {"id": "B1", "verdict": "fixed", "evidence": "lib/cited.py:5 is no part of it"}])
        self.remote.commit_on("main", "edit h\n\nAuthored-with: human",
                              files={"lib/cited.py": text.replace("return 3", "return 4")})
        self.assertEqual(self.prepare("--catch-up")["phase"], "ready_to_send")
        self.assertEqual(self.carried_proposal()["findings"][0]["cited"], ["lib/cited.py:1", "lib/cited.py:5"])
        self.remote.commit_on("main", "edit g\n\nAuthored-with: human",
                              files={"lib/cited.py": text.replace("return 3", "return 4").replace("return 2", "return 0")})
        self.judged_again()

    def test_a_carried_rejection_carries_again_across_another_edit_beside_the_cited_function(self):
        """Review of sd:13159: a carried row keeps its files in `cited` with no line, and each was read
        as a whole-file citation, so the second edit of `g` lost the rejection. A file a cited line
        already covers is read by that line."""
        self.cited_function_moved("def f():\n    return 1\n\n\ndef g():\n    return 3\n")
        self.assertEqual(self.prepare("--catch-up")["phase"], "ready_to_send")
        first = self.carried_proposal()["bindings"]["head"]
        self.remote.commit_on("main", "edit again\n\nAuthored-with: human",
                              files={"lib/cited.py": "def f():\n    return 1\n\n\ndef g():\n    return 4\n"})
        self.assertEqual(self.prepare("--catch-up")["phase"], "ready_to_send")
        self.assertNotEqual(self.carried_proposal()["bindings"]["head"], first, "the second edit carries")

    def test_a_rejection_carries_once_main_edits_another_function_of_the_cited_file(self):
        """sd:13159: the rebuttal answers the cited function, not the whole file. Main's edit of `g` leaves
        `f` at lib/cited.py:1 as it was, so the repeat carries."""
        self.cited_function_moved("def f():\n    return 1\n\n\ndef g():\n    return 3\n")
        self.assertEqual(self.prepare("--catch-up")["phase"], "ready_to_send")
        [row] = self.carried_proposal()["findings"]
        self.assertTrue(row["reason"].startswith("Carried from the review of "), row["reason"])

    def test_a_rejection_does_not_carry_once_main_edits_the_cited_function(self):
        """sd:13159: an edit inside `f` moves what the rebuttal answered; the repeat is judged again."""
        self.cited_function_moved("def f():\n    return 0\n\n\ndef g():\n    return 2\n")
        with self.assertRaises(ship.Refusal) as caught:
            self.prepare("--catch-up")
        self.assertIn("findings", caught.exception.details)

    def test_a_rejection_does_not_carry_once_main_calls_the_cited_function_in_its_file(self):
        """sd:13159: `f` stays, but main's edit of the same file adds a caller of it: judged again."""
        self.cited_function_moved("def f():\n    return 1\n\n\ndef g():\n    return f()\n")
        with self.assertRaises(ship.Refusal) as caught:
            self.prepare("--catch-up")
        self.assertIn("findings", caught.exception.details)

    def main_brings_after_a_rebuttal(self, files):
        """A rebutted blocker on src.py, then main commits `files` and the lane's prepare catches up."""
        self.blocked()
        self.accepted()
        self.remote.commit_on("main", "main work\n\nAuthored-with: human", files=files)
        with self.assertRaises(ship.Refusal) as caught:
            self.prepare("--catch-up")
        self.assertIn("findings", caught.exception.details)
        self.assertEqual(self.carried_proposal()["bindings"]["head"], self.head, "nothing new is recorded")

    def test_a_rejection_does_not_carry_once_main_adds_a_caller_in_another_directory(self):
        """sd:11974 review: a directory is no fence. Main brings a caller of the cited file far from it; the
        caller can make the rebutted finding true, so nothing carries."""
        self.main_brings_after_a_rebuttal({"far/caller.py": "import src\n"})

    def test_a_rejection_does_not_carry_once_main_names_the_cited_file_elsewhere(self):
        """A caller need not be code in the same language: a script naming `src.py` runs it."""
        self.main_brings_after_a_rebuttal({"far/run.sh": "python3 src.py --all\n"})

    def test_a_rejection_does_not_carry_once_main_drops_a_far_caller(self):
        """The old side counts too: main editing away a far caller's reference changes what reaches src."""
        self.remote.commit_on("main", "caller\n\nAuthored-with: human", files={"far/caller.py": "import src\n"})
        fixture._git(self.root, "fetch", "-q", "origin")
        fixture._git(self.root, "merge", "-q", "--no-edit", "origin/main")
        self.main_brings_after_a_rebuttal({"far/caller.py": "pass\n"})

    def test_a_rejection_does_not_carry_once_the_branch_changes_another_file(self):
        """sd:11974 review: a caller of the cited code can change while the cited file stays the same; the
        rebuttal answered the old branch, so a branch whose own diff moved is reviewed on its findings."""
        self.moved_past_a_rebuttal({"caller.py": "import src\n"})
        with self.assertRaises(ship.Refusal) as caught:
            self.prepare()
        self.assertIn("findings", caught.exception.details)

    def test_a_rejection_does_not_carry_once_the_cited_file_changes(self):
        """sd:11974: the rebuttal answered lines that are no longer there, so the finding blocks again."""
        self.moved_past_a_rebuttal({"src.py": "changed = 1\n"})
        with self.assertRaises(ship.Refusal) as caught:
            self.prepare()
        self.assertIn("findings", caught.exception.details)

    def test_a_rejection_does_not_carry_past_a_review_restart(self):
        """sd:11974 review: `--restart-review` sets the old passes aside, and with them the rebuttals that
        answered them; the restarted review is judged on its own findings."""
        self.rebutted_and_cleared()
        fixture._git(self.root, "commit", "-q", "--amend", "-m", "reworded\n\nAuthored-with: human")
        with self.assertRaises(ship.Refusal) as caught:
            self.prepare("--restart-review", "the head was reworded")
        self.assertIn("findings", caught.exception.details)
        self.assertEqual(self.carried_proposal()["bindings"]["head"], self.head, "nothing new is recorded")

    def test_a_kept_citation_of_the_wrong_shape_matches_no_file(self):
        """sd:13044: a stored `cited` that is not a list of plain relative paths fails closed."""
        ruled = sd_ship_review.sd_ship_dispositions.ruled_files
        found = {"path": "a.py", "line": 3, "summary": "x", "instances": ["b.py:1"]}
        self.assertEqual(ruled([{"raw_finding": found, "cited": ["c/d.py"]}]), ["a.py", "b.py", "c/d.py"])
        self.assertIn("c/d.py", ruled([{"raw_finding": found, "cited": ["c/d.py:7"]}]), "a kept line names its file")
        for cited in ("c/d.py", [None], ["/abs.py"], ["../up.py"], [""], [":7"], ["/abs.py:7"]):
            with self.subTest(cited=cited):
                self.assertIsNone(ruled([{"raw_finding": found, "cited": cited}]))

    def test_a_finding_matches_on_its_exact_path_and_normalized_summary(self):
        """sd:12836: path and line exact, summary with case, runs of spaces and a final period folded."""
        same = sd_ship_review.sd_ship_dispositions.same_finding
        old = {"path": "a.py", "line": 3, "summary": "x y z"}
        self.assertTrue(same(old, dict(old)))
        for new in ({"path": "a.py", "line": 3, "summary": " X  y\nz. "},
                    {"path": "a.py", "line": 3, "summary": "x y z", "instances": ["a.py:3", "c.py:1"]}):
            with self.subTest(new=new):
                self.assertTrue(same(old, new))
        for new in ({"path": "b/a.py", "line": 3, "summary": "x y z"}, {"path": "a.py ", "line": 3, "summary": "x y z"},
                    {"path": "./a.py", "line": 3, "summary": "x y z"}, {"path": "A.py", "line": 3, "summary": "x y z"},
                    {"path": "a.py", "line": 4, "summary": "x y z"}, {"path": "a.py", "summary": "x y z"},
                    {"path": "a.py", "line": None, "summary": "x y z"}, {"path": "a.py", "line": 3.0, "summary": "x y z"},
                    {"path": "a.py", "line": "3", "summary": "x y z"}, {"path": "a.py", "line": True, "summary": "x y z"},
                    {"path": "a.py", "line": 3, "summary": "x y"}, {"path": "a.py", "line": 3, "summary": "xy z"},
                    {"path": "a.py", "line": 3, "summary": "x y z!"}, {"path": "a.py", "line": 3, "summary": "x y z.."},
                    {"path": "", "line": 3, "summary": "x y z"}, {"path": "a.py", "line": 3, "summary": ""},
                    {"path": "a.py", "line": 3, "summary": " . "}, {"path": None, "line": 3, "summary": "x y z"},
                    {"path": "a.py", "line": 3, "summary": ["x y z"]}, {"summary": "x y z"}):
            with self.subTest(new=new):
                self.assertFalse(same(old, new))
                self.assertFalse(same(new, old))
        self.assertFalse(same(None, {"path": "a.py", "line": 3, "summary": "x"}))
        self.assertFalse(same({"path": "a.py", "summary": "."}, {"path": "a.py", "summary": ""}), "no summary twice")
        self.assertTrue(same({"path": "a.py", "summary": "\u00c9t\u00e9 fails"}, {"path": "a.py", "summary": "\u00e9t\u00e9 FAILS"}),
                        "no line twice")
        self.assertFalse(same({"path": "a.py", "line": 1, "summary": "x"}, {"path": "a.py", "line": True, "summary": "x"}))

    OLD = {"severity": "high", "path": "a.py", "line": 3, "family": "correctness", "disposition": "blocking",
           "summary": "x fails", "evidence": "run f('') -> crash\nrun g() -> crash", "backend": "one"}

    def test_a_repeat_reworded_outside_its_path_and_summary_is_the_same_finding(self):
        """sd:12836, reversing sd:12739's exact match: a reader rewords its evidence, severity and
        family between passes, so a rebuttal never stuck. The file holding the same blob and the
        branch's context unchanged (`carried_rows`) guard what the rebuttal rests on."""
        same, old = sd_ship_review.sd_ship_dispositions.same_finding, self.OLD
        for change in ({"evidence": "run g() -> crash"}, {"evidence": None}, {"evidence": [old["evidence"]]},
                       {"severity": "critical"}, {"family": "security"}, {"instances": ["a.py:3"]},
                       {"prior_blocker": "B2", "backend": "two", "backends": ["two"]}, {"summary": "X  fails."}):
            with self.subTest(change=change):
                self.assertTrue(same(old, {**old, **change}))
                self.assertTrue(same({**old, **change}, old))


sd_ship_review = importlib.import_module("sd_ship_review")


class TheAdjudicatedGate(unittest.TestCase):
    """sd:2605. A blocking review runs no gate, so the prepare that reads its
    accepted dispositions runs the gate itself before clearance."""

    setUp = fixture.ShipCase.setUp
    args = fixture.ShipCase.args
    operation = fixture.ShipCase.operation
    prepare = fixture.ShipCase.prepare
    merge = fixture.ShipCase.merge
    cli = fixture.ShipCase.cli
    blocked = DispositionTests.blocked
    command = DispositionTests.command
    filled = DispositionTests.filled
    accepted = DispositionTests.accepted

    def gate_runs(self):
        """A spy on the one gate run this path makes, passing each call through."""
        spy = patch.object(sd_ship_review, "adjudicated_check", wraps=sd_ship_review.adjudicated_check)
        self.addCleanup(spy.stop)
        return spy.start()

    def test_the_blocking_report_carries_a_gate_that_did_not_run(self):
        self.blocked()
        self.assertEqual(self.raw[-1]["report"]["check"]["status"], "not_run")

    def test_prepare_runs_the_gate_once_before_clearance_and_merge_reads_it(self):
        self.blocked()
        self.accepted()
        runs = self.gate_runs()
        with patch.object(ship, "review_process", side_effect=AssertionError("provider dispatch after adjudication")):
            self.assertEqual(self.prepare()["phase"], "ready_to_send")
        state = self.operation().state
        self.assertEqual((state["adjudicated_gate"]["head"], state["adjudicated_gate"]["status"]), (self.head, "pass"))
        self.assertEqual(state["review_clearance"]["kind"], "adjudicated")
        self.assertEqual(state["passes"], self.raw)
        self.assertEqual(self.merge()["phase"], "merged")
        self.assertEqual([call.args[1] for call in runs.call_args_list], [self.head])

    def test_publication_and_merge_refuse_a_head_whose_gate_never_passed(self):
        self.blocked()
        self.accepted()
        self.prepare()
        for recorded in (None, {"head": "0" * 40, "status": "pass"}, {"head": self.head, "status": "fail"}):
            with self.subTest(recorded=recorded):
                operation = self.operation("merge", "--manual", "--expected-head", self.head)
                operation.state["adjudicated_gate"] = recorded
                runs = self.gate_runs()
                with self.assertRaises(ship.Refusal) as caught:
                    operation.check_review(self.head)
                self.assertEqual(caught.exception.workflow["blocker"]["code"], "gate_not_run")
                self.assertEqual(runs.call_count, 0)

    def test_a_gate_that_fails_after_adjudication_refuses_and_keeps_the_pass(self):
        (self.root / "Makefile").write_text("check:\n\t@echo adjudicated-gate-broke; exit 2\n")
        fixture._git(self.root, "commit", "-qam", "break the gate\n\nAuthored-with: human")
        self.blocked()
        self.accepted()
        with self.assertRaises(ship.Refusal) as caught:
            self.prepare()
        self.assertEqual(caught.exception.workflow["blocker"]["code"], "gate_failed")
        self.assertIn("after its blocking findings were adjudicated; the review pass stays spent", str(caught.exception))
        self.assertIn("adjudicated-gate-broke", str(caught.exception))
        state = self.operation().state
        self.assertEqual(state["passes"], self.raw)
        self.assertEqual(state["adjudicated_gate"]["status"], "fail")
        self.assertIsNone(state.get("review_clearance"))


class GateWaivable(unittest.TestCase):
    """sd:2605. Adjudication waives a gate that passed or never ran, nothing else."""

    def test_a_pass_or_a_gate_that_never_ran(self):
        for check in ({"status": "pass", "exit_code": 0}, {"status": "not_run", "exit_code": None}):
            with self.subTest(check=check):
                self.assertTrue(sd_ship_dispositions.gate_waivable(check))

    def test_never_a_failed_partial_or_malformed_gate(self):
        for check in ({"status": "fail", "exit_code": 1}, {"status": "not_run", "exit_code": 2},
                      {"status": "pass", "exit_code": None}, {"status": "pass", "exit_code": True},
                      {"status": "not_run", "exit_code": "0"}, {}, None, "pass"):
            with self.subTest(check=check):
                self.assertFalse(sd_ship_dispositions.gate_waivable(check))


class OneLineIdentityTests(unittest.TestCase):
    """Review of sd:11281: a flag names its finding by digest, so a newer review at the same head,
    whose index 1 is another finding, cannot take a rebuttal meant for the one the caller saw."""

    @staticmethod
    def rows(*summaries):
        return [{"index": index, "finding_digest": sd_ship_dispositions.digest({"summary": text}),
                 "raw_finding": {"summary": text}} for index, text in enumerate(summaries, 1)]

    @staticmethod
    def flags(reject=(), park=()):
        return SimpleNamespace(dispositions_file=None, reject=[list(pair) for pair in reject],
                               park=[list(pair) for pair in park])

    def test_an_index_names_no_finding(self):
        newer = self.rows("another finding")
        with self.assertRaises(ship.Refusal) as caught:
            sd_ship_dispositions.one_line({}, newer, self.flags(reject=[("1", "why")]))
        self.assertIn(newer[0]["finding_digest"][:12], str(caught.exception))

    def test_a_digest_the_newer_review_lacks_refuses(self):
        seen = self.rows("the finding the caller saw")[0]["finding_digest"]
        with self.assertRaises(ship.Refusal):
            sd_ship_dispositions.one_line({}, self.rows("another finding"),
                                          self.flags(reject=[(seen[:12], "why")]))

    def test_a_digest_prefix_records_and_covers_identical_findings(self):
        rows = self.rows("same", "same", "other")
        same, other = rows[0]["finding_digest"], rows[2]["finding_digest"]
        proposal = sd_ship_dispositions.one_line(
            {}, rows, self.flags(reject=[(same[:12], "why")], park=[(other, "later")]))
        self.assertEqual([row["response_disposition"] for row in proposal["findings"]],
                         ["rebutted", "rebutted", "parked"])
        for short in (same[:11], same[:12].upper(), "١" * 12):
            with self.subTest(short=short), self.assertRaises(ship.Refusal):
                sd_ship_dispositions.one_line({}, rows, self.flags(reject=[(short, "why")], park=[(other, "x")]))


class CarriedReasonBound(unittest.TestCase):
    """Lane review of sd:12740: a valid reason near the 4,096-byte bound grew past it once marked carried."""

    def test_a_reason_at_the_bound_still_validates_once_carried(self) -> None:
        reason = "\u00e9" * 2048
        sd_ship_dispositions.text(reason, "reason")
        carried = sd_ship_dispositions.carried_reason("0" * 40, reason)
        sd_ship_dispositions.text(carried, "reason")
        self.assertEqual(carried, reason)

    def test_a_short_reason_is_marked_carried(self) -> None:
        carried = sd_ship_dispositions.carried_reason("a" * 40, "no data lost")
        self.assertEqual(carried, "Carried from the review of aaaaaaaaaaaa, same finding, code unchanged: no data lost")


if __name__ == "__main__":
    unittest.main()


class CitedFunctionTests(unittest.TestCase):
    """sd:13159: the units a rejection rests on, read from odd citations and odd source."""

    def test_cited_places_reads_odd_lines_as_no_line(self) -> None:
        # `b.py:0` names b.py, as `instance_files` strips it: the file a change to it moves (sd:13159).
        # `g.py:²` is no line number: `str.isdigit` takes it, `int` refuses it.
        rows = [{"path": "a.py", "line": True,
                 "instances": ["b.py:0", "c.py:", "d:e.py:7", "é.py:2", "x\ny.py:3", 5, "g.py:²", "h.py:" + "9" * 5000]},
                {"path": "", "line": 3}, {"path": None}, {"path": "f.py", "line": 10 ** 30}]
        self.assertEqual(sd_ship_dispositions.cited_places(rows), [
            ("a.py", None), ("b.py", None), ("c.py:", None), ("d:e.py", 7), ("é.py", 2), ("x\ny.py", 3),
            ("g.py:²", None), ("h.py:" + "9" * 5000, None), ("f.py", 10 ** 30)])

    def test_python_units_name_nested_and_decorated_code(self) -> None:
        text = "import x\n\n@dec\nclass C:\n    def m(self):\n        return 'é'\n\nasync def f():\n    pass\n"
        units = sd_ship_dispositions.python_units(text)
        self.assertEqual([unit[:3] for unit in units], [("C", 3, 6), ("C.m", 5, 6), ("f", 8, 9)])
        self.assertTrue(units[0][3].startswith("@dec\n"))
        for broken in ("def (:\n", "", "\x00"):
            with self.subTest(broken=broken):
                self.assertEqual(sd_ship_dispositions.python_units(broken), [])

    def test_python_ground_keeps_module_lines_and_drops_other_units(self) -> None:
        text = "X = 1\n\n\nclass C:\n    def m(self):\n        return X\n\n\ndef g():\n    return 2\n"
        name, ground, watch, first = sd_ship_dispositions.python_ground(text, 6)
        self.assertEqual((name, watch, first), ("C", ["C", "m"], 4))
        self.assertIn("X = 1\n", ground)
        self.assertNotIn("def g", ground)
        self.assertEqual(sd_ship_dispositions.python_ground(text, name="C")[1], ground)
        for line in (1, 0, 10 ** 30):  # module code, before the file, past its end
            with self.subTest(line=line):
                self.assertIsNone(sd_ship_dispositions.python_ground(text, line))
        self.assertIsNone(sd_ship_dispositions.python_ground("def f():\n    pass\n\n\ndef f():\n    pass\n", 1))
        for odd in ("if X:\n    def f():\n        pass\n", "def (:\n", "\x00"):  # not in the module's own body; unparsed
            with self.subTest(odd=odd):
                self.assertIsNone(sd_ship_dispositions.python_ground(odd, 2))

    def test_python_ground_holds_the_order_of_a_rebinding_and_the_cited_unit(self) -> None:
        """Lane review of sd:13159: main moved `f = fallback` from before `def f` to after it; each
        source kept its text, so the ground held while `f()` went from 1 to 0. A module statement's
        place against the cited unit, and against a unit it rebinds, is part of the ground."""
        ground = sd_ship_dispositions.python_ground
        old = "def fallback():\n    return 0\n\n\nf = fallback\n\n\ndef f():\n    return 1\n"
        new = "def fallback():\n    return 0\n\n\n\n\n\ndef f():\n    return 1\n\n\nf = fallback\n"
        self.assertNotEqual(ground(old, 9)[1], ground(new, name="f")[1])
        called = "def fallback():\n    return 0\n\n\ndef g():\n    return h()\n\n\nh = fallback\n\n\ndef h():\n    return 1\n"
        moved = called.replace("h = fallback\n", "") + "\n\nh = fallback\n"
        self.assertNotEqual(ground(called, 6)[1], ground(moved, name="g")[1], "a unit `g` calls, rebound")
        beside = old + "\n\ndef added():\n    return 2\n"
        here, there = sd_ship_dispositions.grounds(old, beside, 9)
        self.assertEqual(here[1], there[1], "a unit added beside moves nothing")

    def test_grounds_hold_what_runs_at_import_in_its_order(self) -> None:
        """Lane review of sd:13159 at 6f1e1a300, one class: module code runs in order at import, so a moved
        decorated unit, a moved default, a moved conditional def and two swapped definitions of one name
        each change the cited function while every source stays the same. Each pair must differ."""
        reg = "registry = []\n\n\ndef register(fn):\n    registry.append(fn.__name__)\n    return fn\n\n\n"
        dec, snap = "@register\ndef a():\n    pass\n\n\n", "snapshot = list(registry)\n\n\n"
        use = "def f():\n    return helper()\n"
        cases = {
            "decorator": (reg + dec + snap + "def f():\n    return snapshot\n",
                          reg + snap + dec + "def f():\n    return snapshot\n"),
            "default": ("value = 1\n\n\ndef helper(x=value):\n    return x\n\n\nvalue = 2\n\n\n" + use,
                        "value = 1\nvalue = 2\n\n\ndef helper(x=value):\n    return x\n\n\n\n\n\n" + use),
            "conditional": ("if True:\n    def helper():\n        return 1\n\n\ndef helper():\n    return 0\n\n\n" + use,
                            "def helper():\n    return 0\n\n\nif True:\n    def helper():\n        return 1\n\n\n" + use),
            "swapped": ("def helper():\n    return 0\n\n\ndef helper():\n    return 1\n\n\n" + use,
                        "def helper():\n    return 1\n\n\ndef helper():\n    return 0\n\n\n" + use),
        }
        for case, (old, new) in cases.items():
            with self.subTest(case=case):
                line = len(old.splitlines())
                here, there = sd_ship_dispositions.grounds(old, new, line)
                self.assertIsNotNone(here)
                self.assertNotEqual(here[1], (there or ("", ""))[1])
        old = "def g():\n    return 2\n\n\ndef f():\n    return 1\n"
        for kept in ("def g():\n    return 3\n\n\ndef f():\n    return 1\n",
                     old + "\n\ndef added():\n    return 4\n"):
            with self.subTest(kept=kept):
                here, there = sd_ship_dispositions.grounds(old, kept, 6)
                self.assertEqual(here[1], there[1], "another body edited, or a plain function added beside")

    def test_python_ground_watches_aliases_and_a_call_added_beside(self) -> None:
        """Lead review of sd:13159 at dbfe74017: a caller through `run = target` names `run`, so each alias,
        and an alias of an alias, is watched. A function added beside whose default calls code runs at
        import, so it is ground, unlike a plain one."""
        text = "def target():\n    return 1\n\n\nrun = target\nagain = run\n"
        self.assertEqual(sd_ship_dispositions.python_ground(text, 2)[2], ["target", "run", "again"])
        old = "def f():\n    return 1\n"
        here, there = sd_ship_dispositions.grounds(old, old + "\n\ndef added(x=setup()):\n    return x\n", 2)
        self.assertNotEqual(here[1], there[1])

    def test_grounds_hold_everything_the_cited_unit_reaches_by_name(self) -> None:
        """Lane review of sd:13159 at 0c53c4a1e, and the rule that replaces the patches before it: the ground is
        every name the cited unit reaches in its file. A function added beside that shadows an import or a
        builtin it reads, a callee whose body changes or that turns async: each reaches it. A function out
        of reach may change at will."""
        use = "def f():\n    return helper() + len([])\n"
        imp = "from other import helper\n\n\n"
        callee = "def helper():\n    return 1\n\n\n"
        cases = {
            "shadows an import": (imp + use, imp + "def helper():\n    return 999\n\n\n" + use),
            "shadows a builtin": (imp + use, imp + "def len(xs):\n    return 0\n\n\n" + use),
            "callee body": (callee + use, callee.replace("1", "2") + use),
            "callee async": (callee + use, "async " + callee + use),
            "decorated, registered at import": (
                "results = []\n\n\ndef register(fn):\n    results.append(fn())\n    return fn\n\n\n"
                "@register\ndef a():\n    return 1\n\n\ndef f():\n    return results\n",
                "results = []\n\n\ndef register(fn):\n    results.append(fn())\n    return fn\n\n\n"
                "@register\ndef a():\n    return 2\n\n\ndef f():\n    return results\n"),
            "callee of a callee": ("def inner():\n    return 1\n\n\ndef helper():\n    return inner()\n\n\n" + use,
                                   "def inner():\n    return 2\n\n\ndef helper():\n    return inner()\n\n\n" + use),
        }
        for case, (old, new) in cases.items():
            with self.subTest(case=case):
                here, there = sd_ship_dispositions.grounds(old, new, len(old.splitlines()))
                self.assertNotEqual(here[1], (there or ("", ""))[1])
        old = callee + "def other():\n    return 1\n\n\n" + use
        here, there = sd_ship_dispositions.grounds(old, old.replace("def other():\n    return 1", "def other():\n    return 7"),
                                                   len(old.splitlines()))
        self.assertEqual(here[1], there[1], "a function out of reach changed")

    def test_a_line_separator_in_a_string_moves_no_ast_line(self) -> None:
        """Lead review of sd:13159 at 3777937f6: `str.splitlines` splits on \\u2028, which Python's parser does
        not, so a unit after one lost its last line and an edit there read as no change."""
        old = 'SEP = "a\u2028b"\n\n\ndef f():\n    x = 1\n    return x\n'
        here, there = sd_ship_dispositions.grounds(old, old.replace("return x", "return 2"), 5)
        self.assertNotEqual(here[1], there[1])
        self.assertEqual(sd_ship_dispositions.source_lines("a\r\nb\rc\u2028d\n"), ["a\r\n", "b\r", "c\u2028d\n"])

    def test_a_rebuttal_stays_in_the_unit_it_was_ruled_in(self) -> None:
        """Lead review of sd:13159 at fe858a00b: blank lines above `first` moved it onto the ruled line of
        `second`, and a fresh finding with the same summary there took the rebuttal. A carried rebuttal
        stays in its own top-level unit; within one, a reviewer's line may drift."""
        import tempfile
        with tempfile.TemporaryDirectory() as work:
            root = pathlib.Path(work)
            fixture._git(root, "init", "-q")
            def commit(text):
                (root / "checks.py").write_text(text)
                fixture._git(root, "add", "checks.py")
                fixture._git(root, "-c", "user.name=t", "-c", "user.email=t@example.test", "commit", "-q", "-m", "c")
                return fixture._git(root, "rev-parse", "HEAD")
            old = commit("def first():\n    return 1\n\n\ndef second():\n    return 2\n")
            new = commit("\n\n\n\ndef first():\n    return 1\n\n\ndef second():\n    return 2\n")
            same = sd_ship_dispositions.same_unit
            self.assertFalse(same(root, (old, {"path": "checks.py", "line": 6}), (new, {"path": "checks.py", "line": 6})))
            self.assertTrue(same(root, (old, {"path": "checks.py", "line": 6}), (new, {"path": "checks.py", "line": 9})))
            self.assertTrue(same(root, (old, {"path": "checks.py", "line": 5}), (new, {"path": "checks.py", "line": 10})))
            self.assertTrue(same(root, (old, {"path": "notes.md", "line": 6}), (new, {"path": "notes.md", "line": 2})))

    def test_a_kept_line_follows_its_function_when_code_above_it_moves(self) -> None:
        """Review of sd:13159, round 2: a kept `path:line` is read at a later head, where the line itself
        may hold other code. It moves with its top-level unit, or it is no line at all."""
        old = "def f():\n    return 1\n\n\ndef g():\n    x = 2\n    return x\n"
        new = "def f():\n    return 1\n\n\ndef e():\n    return 0\n\n\ndef g():\n    x = 2\n    return x\n"
        anchored = sd_ship_dispositions.anchored_line
        self.assertEqual(anchored(old, new, 7), 11)
        self.assertEqual(anchored(old, old, 7), 7)
        self.assertIsNone(anchored(old, new.replace("x = 2", "x = 3"), 7), "its function changed")
        self.assertIsNone(anchored(old, "def f():\n    return 1\n", 7), "its function is gone")
        for line in (3, 0, 10 ** 30):
            with self.subTest(line=line):
                self.assertIsNone(anchored(old, new, line))
