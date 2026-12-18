"""Bounded fix review keeps original blockers, authors, and exact endpoints."""

from __future__ import annotations

import json
import os
import pwd
import subprocess
from unittest.mock import patch

from tests.clean_env import clean_environment
from tests.test_sd_review import (
    FakeRunner,
    ReviewFixture,
    codex_sessions,
    namespace,
    sd_review,
)


class FixReviewTests(ReviewFixture):
    #: These pin the two-reader turns of a merge-only head (sd:12661); below deep one reader reads (sd:13592).
    reviewing_depth = 2

    def commit(self, root, path, text, message="change\n\nAuthored-with: human"):
        (root / path).write_text(text)
        subprocess.run(["git", "add", "--", path], cwd=root, capture_output=True, check=True)
        subprocess.run(["git", "commit", "-m", message], cwd=root, capture_output=True, check=True)
        return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()

    def branch(self):
        root = self.make_repo()
        subprocess.run(["git", "checkout", "-b", "topic"], cwd=root, capture_output=True, check=True)
        first = self.commit(root, "src.py", "the_original_defect = True\n")
        return root, first

    def test_exact_ancestor_is_the_whole_fix_subject(self):
        root, first = self.branch()
        second = self.commit(root, "other.py", "only_the_fix = 1\n")
        subject = sd_review.resolve_subject(root, "branch", base=first)
        self.assertEqual((subject.base, subject.head, subject.paths), (first, second, ("other.py",)))
        for scope, base in (("worktree", first), ("pr", first), ("branch", first[:12]), ("branch", "f" * 40)):
            with self.subTest(scope=scope, base=base), self.assertRaises(sd_review.UsageError):
                sd_review.resolve_subject(root, scope, base=base)

    def test_unchanged_blocker_and_source_reach_the_fix_reviewer(self):
        root, first = self.branch()
        blocking = json.dumps({"findings": [{"path": "src.py", "line": 1, "summary": "original unresolved defect",
                                            "family": "correctness", "severity": "high", "instances": ["src.py:1"],
                                            "evidence": "python3 src.py: Traceback"}]})
        prior = sd_review.review(root, namespace(scope="branch"), FakeRunner({"codex": sd_review.Completed(0, blocking, "")}),
                                 self.environment(), self.chatgpt_home())
        report = self.tmp / "prior.json"
        report.write_text(json.dumps(prior))
        self.commit(root, "other.py", "unrelated_fix = True\n")
        runner = FakeRunner({"codex": sd_review.Completed(0, blocking, "")})
        result = sd_review.review(root, namespace(scope="branch", base=first, verify_report=str(report)), runner,
                                  self.environment(), self.chatgpt_home())
        self.assertEqual(result["status"], "blocking")
        self.assertEqual(result["subject"]["paths"], ["other.py"])
        handed = json.dumps(runner.calls, default=str)
        self.assertIn("original unresolved defect", handed)
        self.assertIn("the_original_defect = True", handed)
        self.assertTrue(result["verification_report_digest"])

    def test_a_grouped_blocker_hands_the_reviewer_every_instance_file(self):
        """Lead ruling on sd:9769 (15:20 local time): a fix to the primary file alone must not clear a blocker whose
        second instance sits in another file; the verifier gets each listed file's current source and is told
        the blocker clears only when every instance is fixed."""
        root, _ = self.branch()
        first = self.commit(root, "second.py", "the_second_instance = True\n")
        blocking = json.dumps({"findings": [{"path": "src.py", "line": 1, "summary": "grouped unresolved defect",
                                            "family": "correctness", "severity": "high",
                                            "instances": ["src.py:1", "second.py:1"],
                                            "evidence": "python3 src.py: Traceback"}]})
        prior = sd_review.review(root, namespace(scope="branch"), FakeRunner({"codex": sd_review.Completed(0, blocking, "")}),
                                 self.environment(), self.chatgpt_home())
        report = self.tmp / "prior.json"
        report.write_text(json.dumps(prior))
        self.commit(root, "src.py", "the_original_defect = False\n")
        runner = FakeRunner({"codex": sd_review.Completed(0, blocking, "")})
        result = sd_review.review(root, namespace(scope="branch", base=first, verify_report=str(report)), runner,
                                  self.environment(), self.chatgpt_home())
        handed = json.dumps(runner.calls, default=str)
        self.assertIn("Current source for prior finding second.py", handed, "an instance file's source was not attached")
        self.assertIn("the_second_instance = True", handed)
        self.assertIn("every listed instance", handed, "the verifier was not told each instance must be fixed")
        self.assertEqual(result["status"], "blocking")

    def test_an_uncited_repeat_at_a_remaining_instance_still_blocks(self):
        """build/sd-1623 review (bin/sd-review:1833): a blocker at src.py:1 that also lists second.py:1. With
        src.py fixed, its uncited repeat at second.py posted as advisory. With no `fixed` verdict the prior
        blocker is carried whatever the repeat says or where it moved (pack sd:10087)."""
        self.remaining_instance_repeat("# a comment\n" * 12)

    def test_a_remaining_instance_in_place_still_blocks(self):
        self.remaining_instance_repeat("")

    def remaining_instance_repeat(self, above):
        sd_review.READER_GROUPS.reopen_groups()  # a failed reader in an earlier test closes them
        root, _ = self.branch()
        first = self.commit(root, "second.py", "the_second_instance = True\n")
        prior = {"scope": "branch", "subject": {"head": first}, "status": "blocking", "findings": [
            {"path": "src.py", "line": 1, "summary": "grouped unresolved defect", "family": "correctness",
             "severity": "high", "instances": ["src.py:1", "second.py:1"],
             "evidence": "python3 src.py: Traceback", "disposition": "blocking"}]}
        report = self.tmp / "prior.json"
        report.write_text(json.dumps(prior))
        self.commit(root, "src.py", "the_original_defect = False\n")
        if above:
            self.commit(root, "second.py", above + "the_second_instance = True\n")
        line = 1 + above.count("\n")
        repeat = json.dumps({"findings": [{"path": "second.py", "line": line,
                                           "summary": "grouped unresolved defect", "family": "correctness",
                                           "severity": "high", "instances": [f"second.py:{line}"]}]})
        result = sd_review.review(root, namespace(scope="branch", base=first, verify_report=str(report)),
                                  FakeRunner({"codex": sd_review.Completed(0, repeat, "")}),
                                  self.environment(), self.chatgpt_home())
        self.assertEqual(result["status"], "blocking")
        self.assertEqual([row.get("evidence") for row in result["findings"] if row.get("prior_blocker") == "B1"],
                         ["python3 src.py: Traceback"])

    def test_a_respelled_repeat_of_a_prior_blocker_still_blocks(self):
        """build/sd-1423 class pass: a finding is matched across reports and readers in any spelling the review
        accepts. A prior blocker at an absolute path, repeated uncited as `src.py`, posted as advisory; so did
        the reverse spellings. Each is now matched on one repository-relative spelling."""
        sd_review.READER_GROUPS.reopen_groups()  # the failed reader above closes them
        root, first = self.branch()
        spellings = (f"{root}/src.py", f"{root.resolve()}/src.py", "./src.py", "src.py")
        # sd:9962: an absolute prior path, as older reports recorded, is read by its repository spelling.
        for before, after in [(a, b) for a in spellings for b in spellings if a != b]:
            with self.subTest(before=before, after=after):
                prior = {"scope": "branch", "subject": {"head": first}, "status": "blocking", "findings": [
                    {"path": before, "line": 1, "summary": "original unresolved defect", "family": "correctness",
                     "severity": "high", "evidence": "python3 src.py: Traceback", "disposition": "blocking"}]}
                report = self.tmp / "prior.json"
                report.write_text(json.dumps(prior))
                if not (root / "other.py").exists():
                    self.commit(root, "other.py", "unrelated_fix = True\n")
                repeat = json.dumps({"findings": [{"path": after, "line": 1, "summary": "original unresolved defect",
                                                   "family": "correctness", "severity": "high",
                                                   "instances": [f"{after}:1"]}]})
                result = sd_review.review(root, namespace(scope="branch", base=first, verify_report=str(report)),
                                          FakeRunner({"codex": sd_review.Completed(0, repeat, "")}),
                                          self.environment(), self.chatgpt_home())
                self.assertEqual(result["status"], "blocking")
                self.assertEqual([(row["path"], row["evidence"]) for row in result["findings"] if row.get("prior_blocker")],
                                 [("src.py", "python3 src.py: Traceback")])

    def test_an_absolute_prior_path_is_read_by_its_repository_spelling(self):
        """sd:9962: a report written before build/sd-1423 recorded the absolute path the review accepted.
        Verify and resume refused it as outside the repository; each now reads the file it names."""
        root, first = self.branch()
        self.commit(root, "other.py", "unrelated_fix = True\n")
        for spelling in (f"{root}/src.py", f"{root.resolve()}/src.py", "./src.py"):
            prior = {"scope": "branch", "subject": {"head": first}, "status": "blocking", "findings": [
                {"path": spelling, "line": 1, "summary": "original unresolved defect", "family": "correctness",
                 "severity": "high", "instances": [f"{spelling}:1"], "evidence": "python3 src.py: Traceback",
                 "disposition": "blocking"}]}
            report = self.tmp / "prior.json"
            report.write_text(json.dumps(prior))
            for mode in ({"verify_report": str(report), "base": first}, {"resume_report": str(report)}):
                sd_review.READER_GROUPS.reopen_groups()
                with self.subTest(spelling=spelling, mode=sorted(mode)):
                    runner = FakeRunner({"codex": sd_review.Completed(0, json.dumps({"findings": []}), "")})
                    sd_review.review(root, namespace(scope="branch", **mode), runner,
                                     self.environment(), self.chatgpt_home())
                    handed = json.dumps(runner.calls, default=str)
                    self.assertIn("Current source for prior finding src.py:", handed)
                    self.assertIn("the_original_defect = True", handed)

    def test_a_reader_that_raises_after_a_prior_report_ends_with_its_own_error(self):
        """sd:7569. The prior finding's source is read in the main thread
        through `subprocess_runner`, which registers that thread as a group
        holder; the cleanup after a failed reader must not join it."""
        root, first = self.branch()
        blocking = json.dumps({"findings": [{"path": "src.py", "line": 1, "summary": "original unresolved defect",
                                            "family": "correctness", "severity": "high", "instances": ["src.py:1"],
                                            "evidence": "python3 src.py: Traceback"}]})
        prior = sd_review.review(root, namespace(scope="branch"), FakeRunner({"codex": sd_review.Completed(0, blocking, "")}),
                                 self.environment(), self.chatgpt_home())
        report = self.tmp / "prior.json"
        report.write_text(json.dumps(prior))
        self.commit(root, "other.py", "unrelated_fix = True\n")

        class ReaderBroke(Exception):
            pass

        def broken_reader(*_args):
            raise ReaderBroke("the reader failed")
        for mode in ({"verify_report": str(report), "base": first}, {"resume_report": str(report)}):
            sd_review.READER_GROUPS.reopen_groups()
            with self.subTest(mode=sorted(mode)), self.assertRaises(ReaderBroke):
                sd_review.review(root, namespace(scope="branch", **mode), FakeRunner({"codex": broken_reader}),
                                 self.environment(), self.chatgpt_home())

    def test_a_docs_only_fix_still_verifies_the_prior_code_blockers(self):
        """Review of sd:9769: a delta the router would skip must not clear blockers nobody checked."""
        root, first = self.branch()
        blocking = json.dumps({"findings": [{"path": "src.py", "line": 1, "summary": "original unresolved defect",
                                            "family": "correctness", "severity": "high", "instances": ["src.py:1"],
                                            "evidence": "python3 src.py: Traceback"}]})
        prior = sd_review.review(root, namespace(scope="branch"), FakeRunner({"codex": sd_review.Completed(0, blocking, "")}),
                                 self.environment(), self.chatgpt_home())
        self.assertEqual(prior["status"], "blocking")
        report = self.tmp / "prior.json"
        report.write_text(json.dumps(prior))
        self.commit(root, "notes.md", "a note\n")
        runner = FakeRunner({"codex": sd_review.Completed(0, blocking, "")})
        result = sd_review.review(root, namespace(scope="branch", base=first, verify_report=str(report)), runner,
                                  self.environment(), self.chatgpt_home())
        self.assertEqual(result["status"], "blocking", "a docs-only delta skipped the prior blockers")

    def test_a_verify_pass_carries_the_base_its_chain_covers(self):
        """Review of sd:9769: a verify pass covers from where its first full pass started, and no further."""
        root, first = self.branch()
        full = sd_review.review(root, namespace(scope="branch"), FakeRunner(), self.environment(), self.chatgpt_home())
        self.assertEqual(full["covers_from"], full["subject"]["base"])
        report = self.tmp / "prior.json"
        report.write_text(json.dumps(full))
        second = self.commit(root, "fix.py", "fix = True\n")
        chained = sd_review.review(root, namespace(scope="branch", base=first, verify_report=str(report)),
                                   FakeRunner(), self.environment(), self.chatgpt_home())
        self.assertEqual(chained["covers_from"], full["subject"]["base"])
        narrow = {**full, "subject": {**full["subject"], "base": first, "head": second}}  # delta-only, no covers_from
        narrow.pop("covers_from")
        report.write_text(json.dumps(narrow))
        self.commit(root, "more.py", "more = True\n")
        unchained = sd_review.review(root, namespace(scope="branch", base=second, verify_report=str(report)),
                                     FakeRunner(), self.environment(), self.chatgpt_home())
        self.assertIsNone(unchained["covers_from"], "a narrow prior report was read as a full pass")

    def test_a_fix_delta_prompt_quotes_each_literal_path(self):
        """sd:12713: the delta's diff command in the prompt names each path as a quoted literal pathspec, so a
        reader who runs it reads a space or a glob character as part of the name."""
        delta = {"tree": "a" * 40, "fork": "b" * 40, "from": "c" * 40, "paths": [], "merge_only": False}
        subject = sd_review.Subject("branch", "c" * 40, "d" * 40, ("my file.py", "src/*.py"), 2, "fix", "", delta)
        prompt = sd_review.build_prompt(subject, False, "")
        self.assertIn(f"`git diff {'a' * 40} {'d' * 40} -- ':(literal)my file.py' ':(literal)src/*.py'`", prompt)

    def caught_up_fix(self, main_path, fix_path="fix.py", **prior):
        """sd:11510: a full pass of `first` (with `prior` over its report), main moves (`main_path`), a fix
        commit (`fix_path`), then main merged in."""
        root, first = self.branch()
        full = sd_review.review(root, namespace(scope="branch"), FakeRunner(), self.environment(), self.chatgpt_home())
        report = self.tmp / "prior.json"
        report.write_text(json.dumps({**full, **{name: value(first) for name, value in prior.items()}}))
        subprocess.run(["git", "checkout", "-q", "main"], cwd=root, check=True, env=clean_environment())
        (root / main_path).parent.mkdir(parents=True, exist_ok=True)
        fork = self.commit(root, main_path, "main_work = 1\n")
        subprocess.run(["git", "checkout", "-q", "topic"], cwd=root, check=True, env=clean_environment())
        (root / fix_path).parent.mkdir(parents=True, exist_ok=True)
        self.commit(root, fix_path, "fix = True\n")
        subprocess.run(["git", "merge", "-q", "--no-ff", "-m", "Merge main", "main"], cwd=root, check=True, env=clean_environment())
        result = sd_review.review(root, namespace(scope="branch", base=first, verify_report=str(report)),
                                  FakeRunner(), self.environment(), self.chatgpt_home())
        return result, first, fork

    def test_a_verify_after_a_catch_up_reviews_the_fix_alone(self):
        """sd:11510: main merged in since the reviewed head stays out of the fix verification."""
        result, first, fork = self.caught_up_fix("far/main.py")
        self.assertEqual(result["subject"]["paths"], ["fix.py"], "main's commits reached the fix verification")
        self.assertEqual(result["subject"]["base"], first, "the verification no longer links to its prior pass")
        self.assertEqual(result["covers_from"], fork, "the chain does not cover the branch from its new fork")

    def test_a_verify_after_a_catch_up_beside_the_branch_reads_the_fix_alone(self):
        """sd:12629: main's file beside src.py is no branch file, so the verification leaves it out."""
        result, first, _fork = self.caught_up_fix("near.py")
        self.assertEqual(result["subject"]["paths"], ["fix.py"], "main's sibling file reached the verification")
        self.assertEqual(result["subject"]["base"], first)

    def test_a_verify_after_a_catch_up_beside_the_fix_reads_the_fix_alone(self):
        """sd:12629: main's commit beside a file only the fix touches stays out, as a sibling of src.py does."""
        result, first, _fork = self.caught_up_fix("far/main.py", fix_path="far/fix.py")
        self.assertEqual(result["subject"]["paths"], ["far/fix.py"], "main's sibling file reached the verification")
        self.assertEqual(result["subject"]["base"], first)

    def test_a_merge_of_main_into_a_branch_file_reviews_the_merge_delta(self):
        """sd:12629: a head that only merges main, whose edit reaches a branch file, reviews that file's delta
        from the reviewed head: main's change there, and not main's other files or the whole branch."""
        root, _first = self.branch()
        lines = [f"line {number}\n" for number in range(12)]
        self.merge_main(root, ("shared.txt", "".join(lines)))
        reviewed = self.commit(root, "shared.txt", "".join(["branch edit\n", *lines[1:]]))
        full = sd_review.review(root, namespace(scope="branch"), FakeRunner(), self.environment(), self.chatgpt_home())
        report = self.tmp / "prior.json"
        report.write_text(json.dumps(full))
        self.merge_main(root, ("shared.txt", "".join([*lines[:11], "main edit\n"])), ("far/main.py", "main_work = 1\n"))
        subject = sd_review.resolve_subject(root, "branch", base=reviewed, verify=True)
        self.assertEqual(subject.paths, ("shared.txt",), "main's other file, or none of the merge, reached the subject")
        self.assertEqual(subject.delta["tree"], reviewed)
        material, inventory = sd_review.sd_review_material.collect_review_material(root, subject)
        self.assertEqual([row["path"] for row in inventory], ["shared.txt"])
        self.assertIn("+main edit", material, "main's change to the branch's file is not in the delta")
        self.assertNotIn("+branch edit", material, "the reviewed change was sent again")
        result = sd_review.review(root, namespace(scope="branch", base=reviewed, verify_report=str(report)),
                                  FakeRunner(), self.environment(), self.chatgpt_home())
        self.assertEqual(result["subject"]["paths"], ["shared.txt"])

    def test_a_merge_only_head_is_read_by_one_reader_in_turn(self):
        """sd:12661: a head that only merges main into a branch file is read by one reader, the primaries in
        turn across such heads; a head that also carries a fix is read by both."""
        root, _first = self.branch()
        lines = [f"line {number}\n" for number in range(12)]
        self.merge_main(root, ("shared.txt", "".join(lines)))
        head = self.commit(root, "shared.txt", "".join(["branch edit\n", *lines[1:]]))
        report = self.tmp / "prior.json"
        result = sd_review.review(root, namespace(scope="branch"), FakeRunner(), self.environment(), self.chatgpt_home())
        self.assertEqual(result["providers"], ["codex", "second"])
        for turn, (reader, fix) in enumerate((("codex", False), ("second", False), ("codex", False),
                                              (None, True))):
            report.write_text(json.dumps(result))
            if fix:
                self.commit(root, "fix.py", "fix = True\n")
            lines[11] = f"main edit {turn}\n"
            self.merge_main(root, ("shared.txt", "".join(lines)))
            result = sd_review.review(root, namespace(scope="branch", base=head, verify_report=str(report)),
                                      FakeRunner(), self.environment(), self.chatgpt_home())
            head = result["subject"]["head"]
            with self.subTest(turn=turn):
                self.assertEqual(result["subject"]["paths"], ["fix.py", "shared.txt"] if fix else ["shared.txt"])
                self.assertEqual(result["providers"], [reader] if reader else ["codex", "second"])
                self.assertEqual(result["requested_reviews"], 1 if reader else 2)
                self.assertEqual(result["reviewed_by"], result["providers"])

    def merge_only_setup(self, findings=()):
        """A full pass of a branch that edits shared.txt (its report's `findings` replaced when given), then main's
        edit to shared.txt; returns (root, reviewed head, report path) with main not yet merged."""
        root, _first = self.branch()
        lines = [f"line {number}\n" for number in range(12)]
        self.merge_main(root, ("shared.txt", "".join(lines)))
        reviewed = self.commit(root, "shared.txt", "".join(["branch edit\n", *lines[1:]]))
        full = sd_review.review(root, namespace(scope="branch"), FakeRunner(), self.environment(), self.chatgpt_home())
        report = self.tmp / "prior.json"
        report.write_text(json.dumps({**full, "status": "blocking", "findings": list(findings)} if findings else full))
        subprocess.run(["git", "checkout", "-q", "main"], cwd=root, check=True, env=clean_environment())
        self.commit(root, "shared.txt", "".join([*lines[:11], "main edit\n"]))
        subprocess.run(["git", "checkout", "-q", "topic"], cwd=root, check=True, env=clean_environment())
        return root, reviewed, report

    def test_a_catch_up_finding_main_already_has_is_judged_on_main(self):
        """sd:12714: a catch-up verification reads main's edit to a branch file; a defect there that main already
        has is asked about at the main merge base and, where git shows the line untouched since, blocks nothing."""
        root, reviewed, _report = self.merge_only_setup()
        subprocess.run(["git", "merge", "-q", "--no-ff", "-m", "Merge main", "main"], cwd=root, check=True,
                       env=clean_environment())
        subject = sd_review.resolve_subject(root, "branch", base=reviewed, verify=True)
        self.assertIsNotNone(subject.delta)
        self.assertIn(f"commit {subject.main_base}, the merge base", sd_review.base_ask(subject))
        check = sd_review.base_check(root, subject, {"local"})
        self.assertIs(check({"path": "shared.txt", "line": 12, "backend": "local", "base": "has"}), True,
                      "main's own line in the merge delta was judged the branch's")
        self.assertIs(check({"path": "shared.txt", "line": 12, "backend": "local", "base": "has",
                             "instances": [" shared.txt:12 "]}), True, "a raw instance is read as its place")
        self.assertIs(check({"path": "shared.txt", "line": 1, "backend": "local", "base": "has"}), False)
        plain = sd_review.resolve_subject(root, "branch", base=reviewed)  # not a catch-up delta: still nothing holds
        self.assertIs(sd_review.base_check(root, plain, {"local"})({"path": "shared.txt", "line": 12,
                                                                    "backend": "local", "base": "has"}), False)

    def test_a_merge_that_adds_its_own_edit_is_read_by_both(self):
        """Review of sd:12661: code a merge commit adds past git's clean merge is the branch's own change,
        so the head is not merge-only and both primaries read it."""
        root, reviewed, report = self.merge_only_setup()
        subprocess.run(["git", "merge", "-q", "--no-commit", "main"], cwd=root, check=True, env=clean_environment())
        head = self.commit(root, "src.py", "the_original_defect = True\nsmuggled = 1\n", "Merge main")
        delta = sd_review.sd_review_material.fix_delta(root, reviewed, head, "main")
        self.assertFalse(delta["merge_only"], "an edit inside the merge commit read as merge-only")
        result = sd_review.review(root, namespace(scope="branch", base=reviewed, verify_report=str(report)),
                                  FakeRunner(), self.environment(), self.chatgpt_home())
        self.assertEqual(result["providers"], ["codex", "second"])

    def test_a_held_blocker_on_a_merge_only_head_is_read_by_both(self):
        """Review of sd:12661: a prior blocker is verified by both readers at any tier (pack sd:9769); a
        merge-only head neither cuts that to one reader nor hands it to the other primary."""
        blocker = {"path": "shared.txt", "line": 1, "summary": "original unresolved defect", "family": "correctness",
                   "severity": "high", "instances": ["shared.txt:1"], "evidence": "python3 x: Traceback",
                   "disposition": "blocking"}
        root, reviewed, report = self.merge_only_setup([blocker])
        subprocess.run(["git", "merge", "-q", "--no-ff", "-m", "Merge main", "main"], cwd=root, check=True,
                       env=clean_environment())
        head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True, env=clean_environment()).strip()
        self.assertTrue(sd_review.sd_review_material.fix_delta(root, reviewed, head, "main")["merge_only"])
        result = sd_review.review(root, namespace(scope="branch", base=reviewed, verify_report=str(report)),
                                  FakeRunner(), self.environment(), self.chatgpt_home())
        self.assertEqual(result["providers"], ["codex", "second"], "a held blocker was verified by one reader")

    def test_a_resolution_that_drops_main_s_edit_reviews_the_whole_branch(self):
        """Lane reviews of sd:12629: a merge that drops main's edit to a branch file shows no line of it from
        the reviewed head, whether the file is otherwise unchanged, edited elsewhere, or merged clean."""
        lines = [f"line {number}\n" for number in range(12)]
        cases = {"conflict, branch side": (["branch\n", *lines[1:]], ["main\n", *lines[1:]], None),
                 "conflict, edited elsewhere": (["branch\n", *lines[1:]], ["main\n", *lines[1:]], ["branch\n", *lines[1:11], "extra\n"]),
                 "clean, main's hunk reverted": (["branch\n", *lines[1:]], [*lines[:11], "main\n"], ["branch\n", *lines[1:]])}
        for name, (branch, main, resolved) in cases.items():
            with self.subTest(name), patch.object(self, "tmp", self.tmp / name.replace(" ", "-").replace(",", "").replace("'", "")):
                root = self.make_repo()
                self.commit(root, "src.py", "".join(lines))
                subprocess.run(["git", "checkout", "-q", "-b", "topic"], cwd=root, check=True, env=clean_environment())
                reviewed = self.commit(root, "src.py", "".join(branch))
                subprocess.run(["git", "checkout", "-q", "main"], cwd=root, check=True, env=clean_environment())
                self.commit(root, "src.py", "".join(main))
                subprocess.run(["git", "checkout", "-q", "topic"], cwd=root, check=True, env=clean_environment())
                self.commit(root, "fix.py", "fix = True\n")
                subprocess.run(["git", "merge", "-q", "--no-commit", "-X", "ours", "main"], cwd=root, check=True,
                               env=clean_environment())
                if resolved is not None:
                    (root / "src.py").write_text("".join(resolved))
                head = self.commit(root, "src.py", (root / "src.py").read_text(), "Merge main")
                self.assertIsNone(sd_review.sd_review_material.fix_delta(root, reviewed, head, "main"),
                                  "a dropped edit from main left the full review")

    def test_a_dropped_main_edit_in_a_renamed_branch_file_reviews_the_whole_branch(self):
        """Lane review of sd:12629: the branch renamed src.py to app.py; git's merge lands main's src.py edit in
        app.py, and a head that keeps the reviewed app.py dropped it under a name main never touched."""
        def git(*args):
            subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, env=clean_environment())
        lines = "".join(f"line {number}\n" for number in range(12))
        root = self.make_repo()
        self.commit(root, "src.py", lines)
        git("checkout", "-q", "-b", "topic")
        git("mv", "src.py", "app.py")
        git("commit", "-q", "-m", "rename")
        reviewed = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True, env=clean_environment()).strip()
        git("checkout", "-q", "main")
        self.commit(root, "src.py", lines + "main\n")
        git("checkout", "-q", "topic")
        self.commit(root, "fix.py", "fix = True\n")
        git("merge", "-q", "--no-commit", "main")
        head = self.commit(root, "app.py", lines, "Merge main")
        self.assertIsNone(sd_review.sd_review_material.fix_delta(root, reviewed, head, "main"),
                          "main's edit dropped from the renamed file left the full review")

    def test_a_catch_up_does_not_renew_a_chain_that_covers_another_fork(self):
        """Review of sd:11510: a prior chain whose coverage is not its own head's fork gains no fork."""
        result, _first, _fork = self.caught_up_fix("far/main.py", covers_from=lambda first: first)
        self.assertEqual(result["subject"]["paths"], ["fix.py"])
        self.assertIsNone(result["covers_from"], "a stale chain became coverage from the new fork")

    def test_a_fix_delta_git_cannot_read_narrows_nothing(self):
        root, first = self.branch()
        for reviewed, base_ref in (("f" * 40, "main"), (first, "no-such-ref"), ("--output=x", "main")):
            with self.subTest(reviewed=reviewed, base_ref=base_ref):
                self.assertIsNone(sd_review.sd_review_material.fix_delta(root, reviewed, first, base_ref))
        self.assertFalse((root / "x").exists())

    def merge_main(self, root, *changes):
        """Commit each (path, text) of `changes` on main, then merge main into topic."""
        subprocess.run(["git", "checkout", "-q", "main"], cwd=root, check=True, env=clean_environment())
        for path, text in changes:
            (root / path).parent.mkdir(parents=True, exist_ok=True)
            self.commit(root, path, text)
        subprocess.run(["git", "checkout", "-q", "topic"], cwd=root, check=True, env=clean_environment())
        subprocess.run(["git", "merge", "-q", "--no-ff", "-m", "Merge main", "main"], cwd=root, check=True, env=clean_environment())
        return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True, env=clean_environment()).strip()

    def test_a_standalone_base_review_after_a_catch_up_keeps_its_range(self):
        """Review of sd:11510: without --verify-report, --base H reviews H..HEAD, main's merged commits too."""
        root, first = self.branch()
        self.merge_main(root, ("far/main.py", "main_work = 1\n"))
        result = sd_review.review(root, namespace(scope="branch", base=first), FakeRunner(),
                                  self.environment(), self.chatgpt_home())
        self.assertEqual(result["subject"]["paths"], ["far/main.py"], "the requested --base range lost main's commits")
        self.assertIsNone(sd_review.resolve_subject(root, "branch", base=first).delta)

    def test_a_verify_after_a_catch_up_with_no_fix_reads_the_base_range(self):
        """Review of sd:11510: a catch-up alone leaves no fix to verify, so the delta is no subject."""
        root, first = self.branch()
        full = sd_review.review(root, namespace(scope="branch"), FakeRunner(), self.environment(), self.chatgpt_home())
        report = self.tmp / "prior.json"
        report.write_text(json.dumps(full))
        self.merge_main(root, ("far/main.py", "main_work = 1\n"))
        result = sd_review.review(root, namespace(scope="branch", base=first, verify_report=str(report)),
                                  FakeRunner(), self.environment(), self.chatgpt_home())
        self.assertEqual(result["subject"]["paths"], ["far/main.py"], "an empty fix delta became the subject")

    def test_a_fix_that_matches_an_upstream_edit_is_still_the_branch_s(self):
        """Review of sd:11510: the fix adds main's own far/fix.py, which stays the branch's file; main's
        far/config.py beside it is not one (sd:12629)."""
        root, first = self.branch()
        full = sd_review.review(root, namespace(scope="branch"), FakeRunner(), self.environment(), self.chatgpt_home())
        report = self.tmp / "prior.json"
        report.write_text(json.dumps(full))
        (root / "far").mkdir()
        self.commit(root, "far/fix.py", "fixed = True\n")
        self.commit(root, "src.py", "from far.fix import fixed\n")
        head = self.merge_main(root, ("far/fix.py", "fixed = True\n"), ("far/config.py", "config = 1\n"))
        delta = sd_review.sd_review_material.fix_delta(root, first, head, "main")
        self.assertEqual(delta["paths"], ["far/fix.py", "src.py"], "the identical edit hid the branch's file")
        result = sd_review.review(root, namespace(scope="branch", base=first, verify_report=str(report)),
                                  FakeRunner(), self.environment(), self.chatgpt_home())
        self.assertEqual(result["subject"]["paths"], ["far/fix.py", "src.py"])

    def test_a_reviewed_edit_that_main_also_made_stays_the_branch_s(self):
        """Review of sd:11510: the reviewed head merged main's identical far/fix.py, which stays the branch's;
        main's far/config.py beside it is not the branch's file (sd:12629)."""
        root, _first = self.branch()
        (root / "far").mkdir()
        self.commit(root, "far/fix.py", "fixed = True\n")
        reviewed = self.merge_main(root, ("far/fix.py", "fixed = True\n"))
        self.commit(root, "src.py", "the_fix = True\n")
        head = self.merge_main(root, ("far/config.py", "config = 1\n"))
        self.assertEqual(sd_review.sd_review_material.fix_delta(root, reviewed, head, "main")["paths"], ["src.py"])

    def test_a_verify_pass_under_another_binding_covers_nothing(self):
        """Review of sd:9769: a policy changed between rounds never reviewed the branch the chain stands for."""
        root, first = self.branch()
        full = sd_review.review(root, namespace(scope="branch"), FakeRunner(), self.environment(), self.chatgpt_home())
        report = self.tmp / "prior.json"
        report.write_text(json.dumps({**full, "binding": {"review_declaration": {"severity_floor": "high"}}}))
        self.commit(root, "fix.py", "fix = True\n")
        chained = sd_review.review(root, namespace(scope="branch", base=first, verify_report=str(report)),
                                   FakeRunner(), self.environment(), self.chatgpt_home())
        self.assertIsNone(chained["covers_from"], "a pass under another policy extended the chain")

    def test_an_unreadable_binding_seeds_no_chain_and_extends_none(self):
        """Review of sd:9767: two unreadable bindings (None) are not one binding; a pass under no binding
        covers nothing, full or delta."""
        root, first = self.branch()
        with patch.object(sd_review.sd_lib, "lead_review_binding", return_value=None):
            full = sd_review.review(root, namespace(scope="branch"), FakeRunner(), self.environment(),
                                    self.chatgpt_home())
            self.assertIsNone(full["covers_from"], "a full pass under no binding covers the branch")
            report = self.tmp / "prior.json"
            report.write_text(json.dumps({**full, "covers_from": full["subject"]["base"]}))
            self.commit(root, "fix.py", "fix = True\n")
            chained = sd_review.review(root, namespace(scope="branch", base=first, verify_report=str(report)),
                                       FakeRunner(), self.environment(), self.chatgpt_home())
        self.assertIsNone(chained["covers_from"], "a delta under no binding inherited coverage")

    def test_a_verify_report_from_a_sibling_branch_is_refused(self):
        """Review of sd:9767: a report whose head is not an ancestor of HEAD never chains."""
        root, first = self.branch()
        full = sd_review.review(root, namespace(scope="branch"), FakeRunner(), self.environment(), self.chatgpt_home())
        report = self.tmp / "prior.json"
        report.write_text(json.dumps(full))
        subprocess.run(["git", "checkout", "-b", "sibling", full["subject"]["base"]], cwd=root,
                       capture_output=True, check=True, env=clean_environment())
        self.commit(root, "src.py", "the_original_defect = True\n", message="same change\n\nAuthored-with: other")
        with self.assertRaisesRegex(sd_review.UsageError, "ancestor of HEAD"):
            sd_review.review(root, namespace(scope="branch", base=first, verify_report=str(report)),
                             FakeRunner(), self.environment(), self.chatgpt_home())

    def test_a_pass_the_lane_would_not_record_seeds_no_chain(self):
        """Review of sd:9769: a --draft or --provider pass must not hand its coverage to a verify pass."""
        root, first = self.branch()
        for option in ({"draft": True}, {"provider": "codex"}):
            with self.subTest(option=option):
                full = sd_review.review(root, namespace(scope="branch", **option), FakeRunner(),
                                        self.environment(), self.chatgpt_home())
                self.assertIsNone(full["covers_from"], "an unrecordable pass covers the branch")

    def test_a_blocking_pass_by_the_reader_that_answered_covers_the_branch(self):
        """sd:12530 replaces sd:9769 here: depth is best effort, so whoever answered is the review."""
        blocker = {"path": "src.py", "line": 1, "summary": "defect", "family": "correctness",
                   "severity": "high", "instances": ["src.py:1"]}
        answered = sd_review.Outcome("codex", sd_review.FINDINGS, (blocker,), "", (), ())
        missing = sd_review.Outcome("claude", sd_review.UNAVAILABLE, (), "no answer", (), ())
        result = sd_review.finish_review({"severity_floor": "medium", "requested_reviews": 2, "covers_from": "a" * 40},
                                         [answered, missing], ["codex"])
        self.assertEqual(result["status"], "blocking")
        self.assertEqual((result["requested_reviews"], result["completed_reviews"]), (1, 1))
        self.assertEqual(result["covers_from"], "a" * 40)

    def test_a_pass_short_of_its_policy_depth_covers_nothing(self):
        """Review of sd:9769: `requested_reviews` is capped to the readers left; the shortfall is not a full pass."""
        answered = sd_review.Outcome("codex", sd_review.CLEAN, (), "", (), ())
        result = sd_review.finish_review({"severity_floor": "medium", "requested_reviews": 1, "covers_from": "a" * 40,
                                          "review_shortfall": {"requested": 2, "eligible": 1}}, [answered], ["codex"])
        self.assertIsNone(result["covers_from"], "a pass one provider short of its policy covers the branch")

    def test_a_verify_pass_keeps_the_branch_s_copilot_requirement(self):
        """Review of sd:9769: a small fix's tier must not drop the Copilot review the branch's tier required."""
        root, first = self.branch()
        full = sd_review.review(root, namespace(scope="branch"), FakeRunner(), self.environment(), self.chatgpt_home())
        full["remote_reviews"]["copilot"]["automatic"] = True  # the deep branch's own requirement
        report = self.tmp / "prior.json"
        report.write_text(json.dumps(full))
        self.commit(root, "fix.py", "fix = True\n")
        chained = sd_review.review(root, namespace(scope="branch", base=first, verify_report=str(report)),
                                   FakeRunner(), self.environment(), self.chatgpt_home())
        self.assertIs(chained["remote_reviews"]["copilot"]["automatic"], True, "the fix tier dropped Copilot")

    def test_a_verify_pass_routes_the_whole_branch_for_copilot(self):
        """Review of sd:9769: two standard deltas that cross the deep line together still select Copilot."""
        root, first = self.branch()
        real = sd_review.sd_route.route

        def route(paths, lines, draft, policy):
            plan = real(paths, lines, draft, policy)
            return plan._replace(tier="deep") if {"src.py", "fix.py"} <= set(paths) else plan._replace(tier="standard")

        with patch.object(sd_review.sd_route, "route", route), patch.object(sd_review.sd_lib, "reported_copilot_policy", lambda *a: ("deep", "test")):
            full = sd_review.review(root, namespace(scope="branch"), FakeRunner(), self.environment(), self.chatgpt_home())
            self.assertIs(full["remote_reviews"]["copilot"]["automatic"], False)
            report = self.tmp / "prior.json"
            report.write_text(json.dumps(full))
            self.commit(root, "fix.py", "fix = True\n")
            chained = sd_review.review(root, namespace(scope="branch", base=first, verify_report=str(report)),
                                       FakeRunner(), self.environment(), self.chatgpt_home())
        self.assertIs(chained["remote_reviews"]["copilot"]["automatic"], True,
                      "two standard deltas crossed the deep line and Copilot was not selected")

    def test_mismatched_or_malformed_previous_report_cannot_verify(self):
        root, first = self.branch()
        self.commit(root, "fix.py", "fix = True\n")
        report = self.tmp / "prior.json"
        for prior in ({}, {"scope": "branch", "subject": {"head": "0" * 40}, "status": "clean", "findings": []},
                      {"scope": "branch", "subject": {"head": first}, "status": "clean", "findings": ["forged"]}):
            report.write_text(json.dumps(prior))
            runner = FakeRunner()
            with self.assertRaises(sd_review.UsageError):
                sd_review.review(root, namespace(scope="branch", base=first, verify_report=str(report)), runner,
                                 self.environment(), self.chatgpt_home())
            self.assertEqual(runner.calls, [])

    def test_a_review_that_cleared_before_its_gate_failed_can_be_verified(self):
        """sd:2721. sd-ship keeps that pass, so the fix after it verifies a `gate_failed` report."""
        root, first = self.branch()
        prior = sd_review.review(root, namespace(scope="branch", challenge=True), FakeRunner({"sd-check": sd_review.Completed(1, "{}", "")}),
                                 self.environment(), self.chatgpt_home())
        self.assertEqual(prior["status"], "gate_failed")
        report = self.tmp / "prior.json"
        report.write_text(json.dumps(prior))
        self.commit(root, "fix.py", "fix = True\n")
        result = sd_review.review(root, namespace(scope="branch", base=first, verify_report=str(report)), FakeRunner(),
                                  self.environment(), self.chatgpt_home())
        self.assertEqual((result["status"], result["subject"]["paths"]), ("clean", ["fix.py"]))
        self.assertTrue(result["verification_report_digest"])

    def test_resume_reviews_full_branch_and_repeats_prior_blockers(self):
        root, first = self.branch()
        blocking = json.dumps({"findings": [{"path": "src.py", "line": 1, "summary": "original unresolved defect",
                                            "family": "correctness", "severity": "high", "instances": ["src.py:1"],
                                            "evidence": "python3 src.py: Traceback"}]})
        prior = sd_review.review(root, namespace(scope="branch"), FakeRunner({"codex": sd_review.Completed(0, blocking, "")}),
                                 self.environment(), self.chatgpt_home())
        prior["completed_reviews"] = 0
        report = self.tmp / "prior.json"
        report.write_text(json.dumps(prior))
        self.commit(root, "other.py", "unrelated_fix = True\n")
        runner = FakeRunner({"codex": sd_review.Completed(0, blocking, "")})
        result = sd_review.review(root, namespace(scope="branch", resume_report=str(report)), runner,
                                  self.environment(), self.chatgpt_home())
        self.assertEqual(result["status"], "blocking")
        self.assertEqual(set(result["subject"]["paths"]), {"src.py", "other.py"})
        self.assertEqual(result["subject"]["base"], result["authorship_base"])
        self.assertNotEqual(result["subject"]["base"], first)
        handed = json.dumps(runner.calls, default=str)
        self.assertIn("original unresolved defect", handed)
        self.assertIn("the_original_defect = True", handed)
        self.assertTrue(result["resume_report_digest"])
        self.assertIsNone(result["verification_report_digest"])

    def test_explain_refuses_oversized_resume_report_and_current_source(self):
        root, first = self.branch()
        report = self.tmp / "prior.json"
        row = {"path": "src.py", "line": 1, "severity": "high", "instances": ["src.py:1"], "family": "correctness",
               "disposition": "blocking", "summary": "x" * (sd_review.MAX_OUTPUT_BYTES + 1)}
        prior = {"scope": "branch", "subject": {"head": first}, "findings": [row]}
        for oversized in ("report", "source"):
            if oversized == "source":
                row["summary"] = "original blocker"
                self.commit(root, "src.py", "x" * (sd_review.MAX_OUTPUT_BYTES + 1))
            report.write_text(json.dumps(prior))
            for explain in (True, False):
                runner = FakeRunner()
                with self.subTest(oversized=oversized, explain=explain):
                    if oversized == "report":
                        with self.assertRaises(sd_review.UsageError):
                            sd_review.review(root, namespace(scope="branch", resume_report=str(report), explain=explain),
                                             runner, self.environment(), self.chatgpt_home())
                    else:
                        result = sd_review.review(root, namespace(scope="branch", resume_report=str(report), explain=explain),
                                                  runner, self.environment(), self.chatgpt_home())
                        self.assertEqual(result["input_manifest"]["status"], "oversized")
                        self.assertEqual(result["readiness"]["status"], "blocked")
                self.assertEqual(runner.calls, [])

    def test_prior_findings_never_open_untracked_or_git_metadata_sources(self):
        root, first = self.branch()
        report = self.tmp / "prior.json"
        for name in (".env", ".git/fixture-marker"):
            marker = "harmless-untracked-fixture-" + name
            (root / name).write_text(marker)
            row = {"path": name, "line": 1, "disposition": "blocking", "summary": "model-selected path"}
            report.write_text(json.dumps({"scope": "branch", "subject": {"head": first},
                                          "findings": [row]}))
            runner = FakeRunner()
            with self.subTest(path=name):
                try:
                    sd_review.review(root, namespace(scope="branch", resume_report=str(report)), runner,
                                     self.environment(), self.chatgpt_home())
                except sd_review.UsageError as error:
                    self.assertIn("tracked regular file", str(error))
                else:
                    self.fail(f"unsafe source entered reviewer prompt: {marker in json.dumps(runner.calls, default=str)}")
                self.assertEqual(runner.calls, [])

    def test_prior_source_uses_exact_committed_regular_blob_not_worktree_replacement(self):
        root, first = self.branch()
        report = self.tmp / "prior.json"
        row = {"path": "src.py", "line": 1, "disposition": "blocking", "summary": "original finding"}
        report.write_text(json.dumps({"scope": "branch", "subject": {"head": first},
                                      "findings": [row]}))
        marker = "harmless-uncommitted-replacement"
        (root / ".env").write_text(marker)
        for replacement in ("dirty", "symlink"):
            (root / "src.py").unlink()
            if replacement == "symlink":
                (root / "src.py").symlink_to(root / ".env")
            else:
                (root / "src.py").write_text(marker)
            runner = FakeRunner()
            with self.subTest(replacement=replacement):
                sd_review.review(root, namespace(scope="branch", resume_report=str(report)), runner,
                                 self.environment(), self.chatgpt_home())
                handed = json.dumps(runner.calls, default=str)
                self.assertIn("the_original_defect = True", handed)
                self.assertNotIn(marker, handed)

    def test_prior_source_refuses_committed_symlinks_and_directories(self):
        root, first = self.branch()
        (root / "linked.py").symlink_to("src.py")
        (root / "folder").mkdir()
        self.commit(root, "folder/child.py", "child = True\n")
        subprocess.run(["git", "add", "linked.py"], cwd=root, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "link\n\nAuthored-with: human"], cwd=root, check=True, capture_output=True)
        report = self.tmp / "prior.json"
        for name in ("linked.py", "folder"):
            report.write_text(json.dumps({"scope": "branch", "subject": {"head": first},
                                          "findings": [{"path": name, "disposition": "blocking", "summary": "finding"}]}))
            runner = FakeRunner()
            with self.subTest(path=name), self.assertRaisesRegex(sd_review.UsageError, "tracked regular file"):
                sd_review.review(root, namespace(scope="branch", resume_report=str(report)), runner,
                                 self.environment(), self.chatgpt_home())
            self.assertEqual(runner.calls, [])

    def test_deleted_prior_source_keeps_raw_finding_and_absence_marker(self):
        root, first = self.branch()
        subprocess.run(["git", "rm", "src.py"], cwd=root, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "remove\n\nAuthored-with: human"], cwd=root, check=True, capture_output=True)
        findings = [{"path": "src.py", "disposition": "blocking", "summary": "original blocker"}]
        report = self.tmp / "prior.json"
        original = json.dumps({"scope": "branch", "subject": {"head": first}, "findings": findings})
        report.write_text(original)
        runner = FakeRunner()
        sd_review.review(root, namespace(scope="branch", resume_report=str(report)), runner,
                         self.environment(), self.chatgpt_home())
        prompt = next(call["stdin"] for call in codex_sessions(runner))
        self.assertIn("[file absent at current HEAD]", prompt)
        recovered, _ = json.JSONDecoder().raw_decode(prompt.split("Prior findings:\n", 1)[1])
        # Round 4 of build/sd-2205: the deletion is marked, so a file added later at the name is not read as it.
        self.assertEqual(recovered, [{"id": "B1", **findings[0], "deleted_since_review": ["src.py"]}])
        self.assertEqual(report.read_text(), original)

    def test_prior_blob_read_failure_refuses_before_check_or_provider(self):
        root, first = self.branch()
        report = self.tmp / "prior.json"
        report.write_text(json.dumps({"scope": "branch", "subject": {"head": first},
                                      "findings": [{"path": "src.py", "disposition": "blocking", "summary": "finding"}]}))
        runner = FakeRunner()
        with patch.object(sd_review, "subprocess_runner", return_value=sd_review.Completed(1, "", "fixture failure")), \
                self.assertRaisesRegex(sd_review.UsageError, "cannot read prior finding source"):
            sd_review.review(root, namespace(scope="branch", resume_report=str(report)), runner,
                             self.environment(), self.chatgpt_home())
        self.assertEqual(runner.calls, [])

    def test_history_over_64k_preserves_every_raw_finding_and_provenance(self):
        root, first = self.branch()
        self.commit(root, "other.py", "unrelated_change = True\n")
        findings = [{"path": "src.py", "line": 1, "disposition": "blocking", "summary": "x" * 1500,
                     "prior_review": {"pass": index, "head": first, "backend": "original", "status": "blocking"}}
                    for index in range(60)]
        prior = {"scope": "branch", "subject": {"head": first}, "status": "blocking",
                 "findings": findings}
        evidence = json.dumps([{"id": f"B{index}", **row} for index, row in enumerate(findings, 1)], sort_keys=True)
        self.assertGreater(len(evidence.encode()), 65536)
        report = self.tmp / "large-prior.json"
        original = json.dumps(prior).encode()
        report.write_bytes(original)
        for mode in ("resume", "verify"):
            kwargs = {"resume_report": str(report)} if mode == "resume" else {"verify_report": str(report), "base": first}
            runner = FakeRunner()
            with self.subTest(mode=mode):
                result = sd_review.review(root, namespace(scope="branch", **kwargs), runner,
                                          self.environment(), self.chatgpt_home())
                self.assertEqual(result["status"], "blocking")  # no reader said `fixed` (pack sd:10087)
                prompts = [call["stdin"] for call in codex_sessions(runner)]
                self.assertEqual(len(prompts), 1)
                self.assertIn("Prior findings:\n" + evidence, prompts[0])
                recovered, _ = json.JSONDecoder().raw_decode(prompts[0].split("Prior findings:\n", 1)[1])
                self.assertEqual(recovered, json.loads(evidence))
                self.assertIn("the_original_defect = True", prompts[0])
                self.assertEqual(report.read_bytes(), original)

    def test_final_prompt_bound_applies_without_blocking_history_before_any_dispatch(self):
        root, first = self.branch()
        report = self.tmp / "prior.json"
        for history in (None, [], [{"path": "src.py", "disposition": "advisory", "summary": "advice"}]):
            kwargs = {}
            if history is not None:
                report.write_text(json.dumps({"scope": "branch", "subject": {"head": first},
                                              "findings": history}))
                kwargs["resume_report"] = str(report)
            for text in ("x" * sd_review.MAX_OUTPUT_BYTES, "é" * (sd_review.MAX_OUTPUT_BYTES // 2 + 1)):
                for explain in (True, False):
                    runner = FakeRunner()
                    with self.subTest(history=history, multibyte=text[0] == "é", explain=explain), \
                            patch.object(sd_review, "local_conventions", return_value=text):
                        result = sd_review.review(root, namespace(scope="branch", explain=explain, **kwargs), runner,
                                                  self.environment(), self.chatgpt_home())
                        self.assertEqual(result["input_manifest"]["status"], "oversized")
                    self.assertEqual(runner.calls, [])

    def test_cumulative_current_source_remains_bounded_before_any_dispatch(self):
        root, first = self.branch()
        report = self.tmp / "prior.json"
        findings = [{"path": name, "disposition": "blocking", "summary": "unchanged blocker"}
                    for name in ("src.py", "other.py")]
        for finding in findings:
            self.commit(root, finding["path"], "x" * (sd_review.MAX_OUTPUT_BYTES // 2))
        report.write_text(json.dumps({"scope": "branch", "subject": {"head": first},
                                      "findings": findings}))
        for explain in (True, False):
            runner = FakeRunner()
            with self.subTest(explain=explain):
                result = sd_review.review(root, namespace(scope="branch", resume_report=str(report), explain=explain), runner,
                                          self.environment(), self.chatgpt_home())
                self.assertEqual(result["input_manifest"]["status"], "oversized")
                self.assertGreater(result["input_manifest"]["context_bytes"], sd_review.MAX_OUTPUT_BYTES)
            self.assertEqual(runner.calls, [])

    def test_oversized_prior_sources_keep_inventory_without_unbounded_reads_or_dry_run_stdin(self):
        for sizes in ((sd_review.MAX_OUTPUT_BYTES + 1,), (1_100_000,) * 3):
            root = self.make_repo("sources-" + str(len(sizes)))
            subprocess.run(["git", "checkout", "-b", "topic"], cwd=root, check=True, capture_output=True)
            findings = []
            for index, size in enumerate(sizes):
                name = f"source-{index}.py"
                first = self.commit(root, name, "x" * size)
                findings.append({"path": name, "disposition": "blocking", "summary": "unchanged original blocker"})
            self.commit(root, "fix.py", "unrelated = True\n")
            report = self.tmp / "prior.json"
            original = json.dumps({"scope": "branch", "subject": {"head": first}, "status": "blocking",
                                   "findings": findings})
            report.write_text(original)
            for mode in ({}, {"explain": True}, {"dry_run": True}):
                runner = FakeRunner()
                with self.subTest(sizes=sizes, mode=mode), \
                        patch.object(sd_review, "subprocess_runner", wraps=sd_review.subprocess_runner) as blobs:
                    result = sd_review.review(root, namespace(scope="branch", provider="codex", base=first,
                        verify_report=str(report), **mode), runner, self.environment(), self.chatgpt_home())
                    self.assertEqual(blobs.call_count, 0 if sizes[0] > sd_review.MAX_OUTPUT_BYTES else 1)
                    self.assertEqual(result["readiness"]["status"], "blocked")
                    manifest = result["input_manifest"]
                    self.assertEqual(manifest["status"], "oversized")
                    paths = {row["path"]: row for row in manifest["paths"]}
                    self.assertTrue({row["path"] for row in findings}.issubset(paths))
                    for index, size in enumerate(sizes):
                        self.assertGreater(paths[f"source-{index}.py"]["bytes"], size)
                    self.assertGreater(manifest["transport_bytes"]["codex"], sd_review.MAX_OUTPUT_BYTES)
                    self.assertEqual(result.get("planned_invocations", []), [])
                    self.assertEqual(runner.calls, [])
                    self.assertEqual(report.read_text(), original)

    def test_dry_run_never_emits_an_oversized_convention_prompt(self):
        root, _first = self.branch()
        runner = FakeRunner()
        with patch.object(sd_review, "local_conventions", return_value="é" * sd_review.MAX_OUTPUT_BYTES):
            result = sd_review.review(root, namespace(scope="branch", provider="codex", dry_run=True), runner,
                                      self.environment(), self.chatgpt_home())
        self.assertEqual(result["readiness"]["status"], "blocked")
        self.assertEqual(result["planned_invocations"], [])
        self.assertEqual(runner.calls, [])

    def test_resume_refuses_fix_only_or_unrelated_prior_head(self):
        root, first = self.branch()
        prior = sd_review.review(root, namespace(scope="branch"), FakeRunner(), self.environment(), self.chatgpt_home())
        report = self.tmp / "prior.json"
        report.write_text(json.dumps(prior))
        runner = FakeRunner()
        for args in (namespace(scope="branch", base=first, resume_report=str(report)),
                     namespace(scope="worktree", resume_report=str(report))):
            with self.assertRaises(sd_review.UsageError):
                sd_review.review(root, args, runner, self.environment(), self.chatgpt_home())
        prior["subject"]["head"] = "0" * 40
        report.write_text(json.dumps(prior))
        with self.assertRaises(sd_review.UsageError):
            sd_review.review(root, namespace(scope="branch", resume_report=str(report)), runner,
                             self.environment(), self.chatgpt_home())
        self.assertEqual(runner.calls, [])

    def test_refreshed_default_code_is_reviewed_without_requiring_item_authorship(self):
        root, first = self.branch()
        subprocess.run(["git", "checkout", "main"], cwd=root, check=True, capture_output=True)
        target = self.commit(root, "upstream.py", "fresh_target = True\n", "upstream change without local attribution")
        subprocess.run(["git", "checkout", "topic"], cwd=root, check=True, capture_output=True)
        subprocess.run(["git", "merge", "--no-edit", "main"], cwd=root, check=True, capture_output=True)
        result = sd_review.review(root, namespace(scope="branch", base=first), FakeRunner(), self.environment(), self.chatgpt_home())
        self.assertEqual(result["status"], "clean")
        self.assertIn("upstream.py", result["subject"]["paths"])
        self.assertEqual(result["subject"]["base"], first)
        self.assertEqual(result["authorship_base"], target)

    def test_provider_user_is_actual_uid_and_unrelated_keys_stay_absent(self):
        provider = sd_review.sd_registry.Provider(name="fixture", vendor="fixture", bill="first", env=("OWN_KEY",))
        result = sd_review.sd_registry.provider_environment(provider, {"USER": "spoofed", "OWN_KEY": "mine", "OTHER_KEY": "secret"})
        self.assertEqual(result["USER"], pwd.getpwuid(os.getuid()).pw_name)
        self.assertEqual(result["OWN_KEY"], "mine")
        self.assertNotIn("OTHER_KEY", result)

    def test_native_auth_error_is_reported_while_structured_blocker_survives(self):
        findings = {"findings": [{"path": "src.py", "line": 1, "summary": "blocker", "family": "correctness", "severity": "high", "instances": ["src.py:1"]}]}
        result, parsed = sd_review.claude_answer(sd_review.Completed(0, json.dumps({"type": "result", "subtype": "error",
                                 "is_error": True, "result": "Not logged in", "structured_output": findings}), ""))
        self.assertEqual(result.exit_code, 1)
        self.assertEqual(result.stderr, "Not logged in")
        self.assertTrue(parsed)
