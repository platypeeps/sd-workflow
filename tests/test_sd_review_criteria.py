"""The acceptance criteria of the items a branch names, in its review prompt and disposition (sd:16533).

Each test runs a branch review over a fixture repository whose commits carry `Closes:` or `Refs:` trailers,
with the items in a fixture database under a scratch `HOME`; the operator's database is never opened.
"""

from __future__ import annotations

import contextlib
import io
import json
import unittest.mock
from typing import Any

from tests.test_sd_review import FakeRunner, namespace, sd_review
from tests.test_sd_review_repeats import RepeatFixture

material = sd_review.sd_review_material
ASK = "Stop the runner.\n\nDone when: a stopped run writes no row.\n\nNotes follow."


class CriteriaFixture(RepeatFixture):
    def setUp(self) -> None:
        super().setUp()
        self.commit("add", "src.py")  # a branch with no change, or with docs alone, asks no reader

    def item(self, text: str = ASK) -> int:  # type: ignore[override]
        with contextlib.closing(self.library.connect(self.database())) as connection, connection:
            return self.library.writes.create_item(connection, kind="task", title="work", body={"text": text})

    def note(self, item: int, body: str, kind: str = "decision") -> None:
        with contextlib.closing(self.library.connect(self.database())) as connection, connection:
            self.library.writes.add_note(connection, item, kind, body)

    def design(self, name: str, item: int, *criteria: str) -> None:
        page = self.root / "docs" / "work" / name / "design.md"
        page.parent.mkdir(parents=True)
        listed = "\n".join(f"- [ ] {text}" for text in criteria)
        page.write_text(f"---\ntitle: page\nitem: sd:{item}\n---\n\n## Acceptance criteria\n\n{listed}\n\n## Risks\n\n- none\n",
                        encoding="utf-8")
        self.commit("add", "docs")

    def asked(self, **overrides: Any) -> tuple[str, str, str]:
        """One planned prompt of a branch review, the report's criteria line, and stderr."""
        prompts, result, stderr = self.prompts(scope="branch", **overrides)
        return prompts[0], result["criteria"], stderr

    def reviewed(self, summary: str, **changes: Any) -> dict[str, Any]:
        """The disposed finding of a branch review whose readers each report `summary` at the floor."""
        found = {"path": "bin/tool.py", "line": 3, "severity": "high", "summary": summary, "family": "criterion",
                 "evidence": "bin/tool.py:3 writes the row", "instances": ["bin/tool.py:3"], "trigger": "recorded",
                 "base": "lacks", **changes}
        answer = sd_review.Completed(0, json.dumps({"findings": [found], "verdicts": [], "checks": []}), "")
        with contextlib.redirect_stderr(io.StringIO()):
            result = sd_review.review(self.root, namespace(scope="branch"), FakeRunner(default=answer),
                                      self.environment(), self.chatgpt_home())
        [row] = result["findings"]
        return row


class CriteriaPromptTests(CriteriaFixture):
    def test_the_prompt_holds_the_criteria_of_each_item_the_commits_name(self) -> None:
        finished, slice_of = self.item(), self.item("Check: the log names the run.")
        self.commit(f"feat: stop\n\nCloses: sd:{finished}")
        self.commit(f"feat: log\n\nRefs: sd:{slice_of}, sd:{finished}")
        prompt, line, stderr = self.asked()
        self.assertIn(material.CRITERIA_HEADER, prompt)
        self.assertIn(f"\n- sd:{finished} criterion 1: a stopped run writes no row.\n- sd:{slice_of} criterion 1: the log", prompt)
        self.assertNotIn("Notes follow", prompt)
        self.assertIn("loss_or_leak when the miss loses data", prompt.split(material.CRITERIA_HEADER, 1)[1].split("\n- sd:", 1)[0])
        self.assertEqual(line, f"sd:{finished} (finished): 1 of 1 sent from the item body; "
                               f"sd:{slice_of} (slice): 1 of 1 sent from the item body")
        self.assertEqual(stderr, "")

    def test_an_item_with_no_criteria_sends_the_prompt_as_before(self) -> None:
        item = self.item("Pre-build check: read the page. The Check: word inside a sentence states none.")
        self.commit(f"feat: stop\n\nCloses: sd:{item}")
        prompt, line, _stderr = self.asked()
        with unittest.mock.patch.object(material, "branch_criteria", return_value=material.Criteria()):
            before, _line, _stderr = self.asked()
        self.assertEqual(prompt, before)
        self.assertEqual(line, f"sd:{item} (finished): no criteria stated")

    def test_a_waived_criterion_is_not_in_the_prompt(self) -> None:
        item = self.item("Acceptance criteria:\n- [ ] the first  thing\n- the second\n  thing\n- the third")
        self.note(item, "Dropped.\nWaive: the second thing")
        self.note(item, "Waive: the third", kind="comment")
        self.commit(f"feat: stop\n\nCloses: sd:{item}")
        prompt, line, _stderr = self.asked()
        self.assertIn(f"sd:{item} criterion 1: the first thing\n- sd:{item} criterion 3: the third", prompt)
        self.assertNotIn("the second", prompt)
        self.assertEqual(line, f"sd:{item} (finished): 2 of 3 sent from the item body, 1 waived")

    def test_a_waiver_names_a_criterion_that_a_label_follows(self) -> None:
        item = self.item("Check: tests/a.py passes. Scope: lib/x.py stays as is.")
        self.note(item, "Waive: tests/a.py passes.")
        self.commit(f"feat: stop\n\nCloses: sd:{item}")
        prompt, line, _stderr = self.asked()
        self.assertNotIn(material.CRITERIA_HEADER, prompt)
        self.assertEqual(line, f"sd:{item} (finished): 0 of 1 sent from the item body, 1 waived")

    def test_the_design_page_at_the_reviewed_head_states_them_before_the_body(self) -> None:
        item = self.item()
        self.design("one", item, "the page's\n      own criterion", "a second")
        self.commit(f"feat: stop\n\nCloses: sd:{item}")
        (self.root / "docs/work/one/design.md").write_text("an uncommitted edit\n", encoding="utf-8")
        prompt, line, _stderr = self.asked()
        self.assertIn(f"sd:{item} criterion 1: the page's own criterion\n- sd:{item} criterion 2: a second", prompt)
        self.assertNotIn("a stopped run", prompt)
        self.assertEqual(line, f"sd:{item} (finished): 2 of 2 sent from docs/work/one/design.md")

    def test_what_a_design_states(self) -> None:
        """sd:16589: a design whose criteria are a table stated none, and the review read the item body in their place."""
        numbered = "| # | Check | Result |\n| --- | :-: | --- |\n| 1 | a run at $10 | It stops |\n| 2 | `é` \\| b | It starts |\n"
        for name, section, stated in (
                ("a numbered table", f"Each fails first.\n\n{numbered}", ["a run at $10 | It stops", "`é` \\| b | It starts"]),
                ("the section ends the page", numbered.rstrip("\n"), ["a run at $10 | It stops", "`é` \\| b | It starts"]),
                ("no outer pipes", "Check | Result\n--- | ---\na | b\n\nc | d\n", ["a | b"]),
                ("two tables", "| Check |\n| --- |\n| a |\n\n| Check |\n|---|\n| b |\n| |\n", ["a", "b"]),
                ("a table with no row", "| Check |\n| --- |\n", []),
                ("no table", "a | b\n\n---\n\nc | d\n", []),
                ("bullets read as before", f"- [ ] first\n- second\n\n{numbered}", ["first", "second"])):
            with self.subTest(name):
                page = f"## Acceptance criteria\n\n{section}"
                self.assertEqual([material.criterion_text(text) for text in material.design_criteria(page)], stated)

    def test_two_designs_for_one_item_send_no_criteria(self) -> None:
        item = self.item()
        self.design("one", item, "a")
        self.design("two", item, "b")
        self.commit(f"feat: stop\n\nCloses: sd:{item}")
        prompt, line, _stderr = self.asked()
        self.assertNotIn(material.CRITERIA_HEADER, prompt)
        self.assertEqual(line, f"sd:{item} (finished): none sent, docs/work/one/design.md and docs/work/two/design.md each name it")

    def test_a_cut_list_says_how_many_were_sent(self) -> None:
        item = self.item("Check:\n" + "\n".join(f"- criterion {index} {'x' * 900}" for index in range(6)) + "\n- short")
        self.commit(f"feat: stop\n\nCloses: sd:{item}")
        prompt, line, _stderr = self.asked()
        self.assertEqual(line, f"sd:{item} (finished): 4 of 7 sent from the item body")
        self.assertIn(f"The list is cut at {material.CRITERIA_CHARS} characters", prompt)
        self.assertIn(f"sd:{item} criterion 4: criterion 3 {'x' * 900}", prompt)
        self.assertNotIn(f"sd:{item} criterion 5", prompt)
        self.assertNotIn("short", prompt.split(material.CRITERIA_HEADER, 1)[1].split("\n\n", 1)[0])

    def test_an_unread_item_reviews_without_criteria_and_says_so(self) -> None:
        self.commit(f"feat: stop\n\nCloses: sd:{self.item()}")
        with unittest.mock.patch.object(material, "item_criteria", side_effect=sd_review.sqlite3.OperationalError("locked")):
            prompt, line, stderr = self.asked()
        self.assertNotIn(material.CRITERIA_HEADER, prompt)
        self.assertEqual(line, "not read: OperationalError")
        self.assertEqual(stderr, "sd-review: reviewing without the acceptance criteria: OperationalError: locked\n")

    def test_a_verify_pass_and_a_worktree_review_ask_for_none(self) -> None:
        self.commit(f"feat: stop\n\nCloses: sd:{self.item()}")
        for scope, report in (("branch", "report.json"), ("worktree", None)):
            with self.subTest(scope=scope):
                subject = sd_review.resolve_subject(self.root, scope)
                self.assertEqual(material.branch_criteria(self.root, subject, namespace(verify_report=report), None,
                                                          self.environment()), material.Criteria())

    def test_the_report_shows_the_line(self) -> None:
        item = self.item("No ask.")
        self.commit(f"feat: stop\n\nCloses: sd:{item}")
        _prompts, result, _stderr = self.prompts(scope="branch")
        for line, shown in ((result["criteria"], f"  criteria    sd:{item} (finished): no criteria stated\n"), ("", "")):
            with self.subTest(line=line):
                out = io.StringIO()
                sd_review.render({**result, "criteria": line}, out)
                self.assertEqual("".join(row for row in out.getvalue().splitlines(True) if "criteria" in row), shown)

    def test_what_a_body_states(self) -> None:
        for text, stated in (
                ("Done when: a. Check: b\nstill b\n\nother", ["a.", "b still b"]),
                ("Do it. Done when: a.", ["a."]),
                ("**Check:** a\n\n- another list", ["a"]),
                ("Check: a.\n- lib/x.py: another finding", ["a."]),
                ("Check: all of:\n\n1. a\n\n2. b\n   c\n\nother", ["all of:", "a", "b c"]),
                ("- Check: a\n- Owner: b", ["a"]),
                ("Check: a\n## Next\ntext", ["a"]),
                ("Check:\n\nCheck: \ud800 é", ["? é"]),
                # A `Label:` ends a criterion as it ends the `Check:` the lane reads (`sd_db.build_lane.CITED`).
                ("Check: tests/a.py passes. Scope: lib/x.py stays as is.", ["tests/a.py passes."]),
                ("Check: tests/a.py\n  Reason: lib/x.py broke.", ["tests/a.py"]),
                ("Check: tests/a.py passes. Root cause: lib/x.py.", ["tests/a.py passes."]),
                ("Done when: a\n**Reason:** b", ["a"]),
                ("Done when:\n- a\n- b. Note: c\nScope:\n- x", ["a", "b."]),
                ("Check: a. Scope:\n- x\n- y", ["a."]),
                ("Check:\n- Makefile: a target\n- b", ["Makefile: a target", "b"]),
                ("sd-check: pass. | Check: a table cell |", []), ("", [])):
            with self.subTest(text=text):
                self.assertEqual(list(filter(None, map(material.criterion_text, material.body_criteria(text)))), stated)


class CriteriaDispositionTests(CriteriaFixture):
    def test_a_missed_criterion_blocks_only_on_a_branch_that_finishes_the_item(self) -> None:
        item = self.item()
        self.commit(f"feat: a slice\n\nRefs: sd:{item}")
        row = self.reviewed(f"sd:{item} criterion 1: nothing stops the write")
        self.assertEqual(row["disposition"], "advisory")
        self.assertTrue(row["summary"].endswith(material.SLICE_NOTE), row["summary"])
        self.commit(f"feat: the rest\n\nCloses: sd:{item}")
        row = self.reviewed(f"sd:{item} criterion 1: nothing stops the write")
        self.assertEqual((row["disposition"], row["summary"]), ("blocking", f"sd:{item} criterion 1: nothing stops the write"))

    def test_a_missed_criterion_that_loses_data_blocks_on_a_slice(self) -> None:
        item = self.item()
        self.commit(f"feat: a slice\n\nRefs: sd:{item}")
        for said, changes in (("nothing stops the write", {"trigger": "loss_or_leak"}), ("the stop loses data", {}),
                              ("nothing stops the write", {"family": "data-loss"})):
            with self.subTest(said=said, **changes):
                row = self.reviewed(f"sd:{item} criterion 1: {said}", **changes)
                self.assertEqual((row["disposition"], row["summary"]), ("blocking", f"sd:{item} criterion 1: {said}"))

    def test_a_missed_criterion_blocks_when_the_reader_says_the_base_lacks_it_too(self) -> None:
        item = self.item()
        self.commit(f"feat: stop\n\nCloses: sd:{item}")
        self.assertEqual(self.reviewed("nothing stops the write", base="has")["disposition"], "advisory")
        self.assertEqual(self.reviewed(f"sd:{item} criterion 1: nothing stops the write", base="has")["disposition"], "blocking")

    def test_an_unknown_criterion_takes_the_ordinary_rules(self) -> None:
        item = self.item()
        self.commit(f"feat: a slice\n\nRefs: sd:{item}")
        for summary in (f"sd:{item} criterion 2: not sent", f"sd:{item}1 criterion 1: another item", "criterion 1: no item",
                        f"the write of sd:{item} criterion 1: races"):
            with self.subTest(summary=summary):
                self.assertEqual(self.reviewed(summary)["disposition"], "blocking")
        # A defect in what the slice does is no plain miss, though it names a criterion that was sent.
        row = self.reviewed(f"sd:{item} criterion 1: the stop skips a row", family="correctness")
        self.assertEqual((row["disposition"], row["summary"]), ("blocking", f"sd:{item} criterion 1: the stop skips a row"))


if __name__ == "__main__":
    unittest.main()
