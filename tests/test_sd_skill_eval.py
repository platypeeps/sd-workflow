"""`sd skill review --eval` (sd:15100), on recorded answers: no test here asks a model."""

from __future__ import annotations

import argparse
import contextlib
import importlib
import io
import json
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path[:0] = [path for path in (str(ROOT / "bin"), str(ROOT / "lib" / "sd_pack")) if path not in sys.path]

sd_skill = importlib.import_module("sd_skill")
sd_skill_eval = importlib.import_module("sd_skill_eval")
EvalError = sd_skill_eval.EvalError
SHIPPED = ROOT / "tests" / "fixtures" / "skill_evals" / "sd-humanizer.json"
TOKENS = {"input_tokens": 1, "output_tokens": 2}


class SkillEval(unittest.TestCase):
    def setUp(self) -> None:
        self.root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        folder = self.root / "skills" / "sd-example"
        (folder / "references").mkdir(parents=True)
        (folder / "SKILL.md").write_text("say good\n", encoding="utf-8")
        (folder / "references" / "more.md").write_text("and why\n", encoding="utf-8")
        self.path = self.root / "example.json"
        self.asked: list[tuple[str, bool]] = []
        self.write([{"prompt": f"question {n}", "must": ["good"], "must_not": ["bad"]} for n in range(5)])

    def write(self, prompts: object, model: object = "a-model") -> None:
        self.path.write_text(json.dumps({"model": model, "prompts": prompts}), encoding="utf-8")

    def runner(self, bare: dict[str, str] | None = None):
        """A runner that answers "good" with the skill, and `bare`'s answer, or "bad", without it."""
        def ask(_model: str, prompt: str, text: str) -> dict:
            self.asked.append((prompt, bool(text)))
            return {"answer": "good" if text else (bare or {}).get(prompt, "bad"), "tokens": TOKENS}
        return ask

    def evaluate(self, max_runs: int = 10, **bare: str) -> dict:
        return sd_skill_eval.eval_skill(self.path, "sd-example", self.root, max_runs,
                                      self.runner({key.replace("_", " "): value for key, value in bare.items()}))

    def test_a_skill_better_on_all_five_prompts_beats_the_bare_model(self) -> None:
        report = self.evaluate()
        self.assertEqual((report["wins"], report["p"], report["beats_bare"]), (5, 1 / 32, True))
        self.assertEqual(report["tokens"]["bare"], {"input_tokens": 5, "output_tokens": 10})

    def test_a_tie_counts_against_the_skill(self) -> None:
        report = self.evaluate(question_3="good")
        self.assertEqual([row["result"] for row in report["rows"]], ["better", "better", "better", "tie", "better"])
        self.assertEqual((report["wins"], report["beats_bare"]), (4, False))
        self.assertIn("not shown to beat", sd_skill_eval.eval_report(report))

    def test_a_prompt_that_names_the_skill_is_refused(self) -> None:
        for named in ("use sd-example here", "the SD Example way", "sd_example", "/sd-example"):
            with self.subTest(named=named):
                self.write([{"prompt": f"question {n}", "must": ["good"]} for n in range(5)]
                           + [{"prompt": named, "must": ["good"]}])
                with self.assertRaisesRegex(EvalError, "prompt 6 names sd-example"):
                    self.evaluate()
        self.assertEqual(self.asked, [])

    def test_a_prompt_that_holds_the_name_inside_a_word_is_taken(self) -> None:
        def prompts(last: str) -> None:
            self.write([{"prompt": text, "must": ["good"]} for text in ("a", "b", "c", "d", last)])
        prompts("list the USD shipments")
        self.assertEqual(len(sd_skill_eval.load_eval(self.path, "sd-ship")["prompts"]), 5)
        for named in ("run sd ship now", "_sd-ship_"):
            with self.subTest(named=named):
                prompts(named)
                with self.assertRaisesRegex(EvalError, "prompt 5 names sd-ship"):
                    sd_skill_eval.load_eval(self.path, "sd-ship")

    def test_fewer_than_five_distinct_prompts_is_refused(self) -> None:
        same = [{"prompt": text, "must": ["good"]} for text in ("a", "b", "c", "d", " A ")]
        for prompts in (same[:4], same, [*same, {"prompt": "e", "must": ["good"]}]):
            with self.subTest(count=len(prompts)):
                self.write(prompts)
                with self.assertRaisesRegex(EvalError, "distinct prompts"):
                    self.evaluate()
        self.assertEqual(self.asked, [])

    def test_an_eval_of_another_shape_is_refused(self) -> None:
        good = {"prompt": "q", "must": ["good"]}
        for prompts, model in ((None, "m"), ([good], ""), ([good], 3), (["q"], "m"), ([{"must": ["x"]}], "m"),
                               ([{"prompt": "q"}], "m"), ([{"prompt": "q", "must": "x"}], "m"),
                               ([{"prompt": "q", "must": ["("]}], "m"), ([{"prompt": "q", "must": [""]}], "m")):
            with self.subTest(prompts=prompts, model=model):
                self.write(prompts, model)
                with self.assertRaises(EvalError):
                    self.evaluate()
        self.path.write_text("{", encoding="utf-8")
        self.assertRaisesRegex(EvalError, "does not read", self.evaluate)

    def test_no_run_is_paid_for_unasked_or_twice(self) -> None:
        with self.assertRaisesRegex(EvalError, "10 of 10 answers are not recorded"):
            self.evaluate(max_runs=9)
        self.assertEqual(self.asked, [])
        self.evaluate()
        self.assertEqual(len(self.asked), 10)
        self.assertEqual(self.evaluate(max_runs=0)["runs"], 0)
        (self.root / "skills" / "sd-example" / "references" / "more.md").write_text("changed\n", encoding="utf-8")
        self.assertRaisesRegex(EvalError, "5 of 10 answers", self.evaluate, 0)
        self.assertEqual(len(self.asked), 10)

    def test_a_blank_recorded_answer_is_asked_for_again(self) -> None:
        self.evaluate()
        kept = self.path.with_suffix(".answers.json")
        answers = json.loads(kept.read_text(encoding="utf-8"))
        next(iter(answers.values()))["answer"] = " \n"
        kept.write_text(json.dumps(answers), encoding="utf-8")
        self.assertRaisesRegex(EvalError, "1 of 10 answers are not recorded", self.evaluate, 0)
        self.assertEqual(self.evaluate(max_runs=1)["runs"], 1)

    def test_a_run_that_fails_halfway_keeps_the_answers_before_it(self) -> None:
        answer, calls = self.runner(), []

        def stops(*asked: str) -> dict:
            calls.append(asked)
            if len(calls) == 4:
                raise EvalError("stopped")
            return answer(*asked)
        with self.assertRaisesRegex(EvalError, "stopped"):
            sd_skill_eval.eval_skill(self.path, "sd-example", self.root, 10, stops)
        self.assertEqual(self.evaluate(max_runs=7)["runs"], 7)

    def test_recording_an_answer_keeps_a_file_it_did_not_make(self) -> None:
        theirs = self.path.with_suffix(".answers.tmp")
        theirs.write_text("not the eval's\n", encoding="utf-8")
        before = sorted(self.path.parent.iterdir())
        self.evaluate()
        self.assertEqual(theirs.read_text(encoding="utf-8"), "not the eval's\n")
        self.assertEqual(sorted(self.path.parent.iterdir()), sorted([*before, self.path.with_suffix(".answers.json")]))

    def test_recording_an_answer_writes_through_no_link(self) -> None:
        kept, theirs = self.path.with_suffix(".answers.json"), self.path.with_name("theirs.json")
        theirs.write_text("{}\n", encoding="utf-8")
        kept.symlink_to(theirs)
        self.assertEqual(self.evaluate()["runs"], 10)
        self.assertEqual((theirs.read_text(encoding="utf-8"), kept.is_symlink()), ("{}\n", False))
        self.assertEqual(self.evaluate(max_runs=0)["runs"], 0)

    def test_a_record_of_another_shape_is_neither_read_nor_replaced(self) -> None:
        kept = self.path.with_suffix(".answers.json")
        for text in ("[]", '{"k": 3}', '{"k": {"answer": 1, "tokens": {}}}', '{"k": {"answer": "a", "tokens": {"n": "1"}}}', "{"):
            with self.subTest(text=text):
                kept.write_text(text, encoding="utf-8")
                self.assertRaises(EvalError, self.evaluate)
                self.assertEqual(kept.read_text(encoding="utf-8"), text)
        self.assertEqual(self.asked, [])

    def test_a_skill_file_outside_the_skill_is_never_sent(self) -> None:
        """Review of build/sd-4818: a link in the skill put a private file into the model's prompt."""
        private = self.root / "private.md"
        private.write_text("a secret\n", encoding="utf-8")
        (self.root / "skills" / "sd-example" / "notes.md").symlink_to(private)
        with self.assertRaisesRegex(EvalError, "notes.md is a link out of the skill"):
            self.evaluate()
        self.assertEqual(self.asked, [])

    def test_a_pattern_too_large_to_compile_is_refused(self) -> None:
        self.write([{"prompt": f"question {n}", "must": ["a{99999999999}"]} for n in range(5)])
        self.assertRaisesRegex(EvalError, "does not compile", self.evaluate)

    def test_an_unknown_skill_is_refused(self) -> None:
        for name in ("sd-none", "../skills/sd-example", ""):
            with self.subTest(name=name), self.assertRaisesRegex(EvalError, "has no skill"):
                sd_skill_eval.eval_skill(self.path, name, self.root)

    def test_a_model_reply_is_checked_before_it_is_recorded(self) -> None:
        def reply(stdout: str, code: int = 0):
            return mock.patch.object(sd_skill_eval.sd_lib, "run_group",
                                     return_value=mock.Mock(stdout=stdout, stderr="", returncode=code))
        usage = dict.fromkeys(("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens"), 1)
        good = {"result": "text", "usage": usage, "is_error": False}
        with reply(json.dumps(good)) as ran:
            self.assertEqual(sd_skill_eval.ask_model("m", "p", "skill"), {"answer": "text", "tokens": usage})
            self.assertEqual(ran.call_args.args[0][-2:], ["--append-system-prompt", "skill"])
            sd_skill_eval.ask_model("m", "p", "")
            self.assertNotIn("--append-system-prompt", ran.call_args.args[0])
        for stdout, code in (("not json", 0), ("[]", 0), (json.dumps({**good, "is_error": True}), 0),
                             (json.dumps({**good, "result": " "}), 0), (json.dumps({**good, "usage": {}}), 0),
                             (json.dumps({**good, "usage": {**usage, "output_tokens": None}}), 0),
                             (json.dumps(good), 1)):
            with self.subTest(stdout=stdout, code=code), reply(stdout, code), \
                    self.assertRaisesRegex(EvalError, "no answer"):
                sd_skill_eval.ask_model("m", "p", "")

    def test_the_verb_scores_the_shipped_eval_from_its_record(self) -> None:
        """The committed answers score with no model run, so the printed result is one a reader can repeat."""
        parser = argparse.ArgumentParser()
        sd_skill.register_extra(parser.add_subparsers())
        out = io.StringIO()
        args = parser.parse_args(["review", "sd-humanizer", "--eval", str(SHIPPED)])
        with mock.patch.object(sd_skill_eval, "ask_model", side_effect=AssertionError("a model run")), \
                contextlib.redirect_stdout(out):
            self.assertEqual(args.handler(args), 0)
        self.assertIn("sd-humanizer against bare claude-opus-5-6: better on ", out.getvalue())
        self.assertIn("model runs now: 0", out.getvalue())
        with self.assertRaisesRegex(sd_skill.SkillRefusal, "goes with --eval"):
            lone = parser.parse_args(["review", "sd-humanizer", "--max-runs", "3"])
            lone.handler(lone)


if __name__ == "__main__":
    unittest.main()
