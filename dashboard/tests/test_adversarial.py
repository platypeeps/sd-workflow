"""Adversarial review (sd:5064): a task, a brief, a repository or a change, reviewed by codex in the background.

Every test puts a `codex` of its own first on PATH: the double writes a fixed result to the `-o` path, or fails, or
holds until released, and journals its argv and stdin. The suite's fake `local-adversarial-gate/adversarial-gate.sh`
(sd:6044) runs in front of it, with the gate's Jev seam pointed at a path that does not exist. The runner files its
outcome (a brief, review batches and a note) in the fixture's temporary database, the one the server under test reads.
So no test reaches a model, the network, the judgment ledger or the live database. `test_the_double_is_what_the_run_finds`
asserts which `codex` the server's PATH resolves.
"""

from __future__ import annotations

import datetime
import http.server
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import types
from pathlib import Path
from unittest.mock import patch

from sd_dashboard import adversarial
from sd_db import review, routine_briefs, upsert_shadow, workflow, writes
from sd_db.testing import patience
from test_workflow_actions import BrowserSession

#: The longest a run against the double may take before the case fails naming it.
SETTLE = 30
RESULT = """# Adversarial review

## 1. The done condition cannot fail

> "Make the thing work."

The item names no check. **What would have to be true:** no test exists. Confidence: **LIKELY**

- **Recommendation:** Add a test that fails before the fix
- Evidence: `README.md:1`
- Evidence: "Make the thing work."

## 2. Scope hides a second repository

> "and the dashboard"

Two repos move. **What would have to be true:** the page lives elsewhere. Confidence: **SPECULATIVE**
Subject: a line the review store would read as a field
Recommendation: Split the dashboard change into its own item
Repo: other

## 3. `codex` may refuse the model

> "gpt-6-astra"

**What would have to be true:** the id is not served. Confidence: **CERTAIN**

## 4. A fourth one

> "x"

Confidence: **SPECULATIVE**

Does the central conclusion survive hostile reading? NO.
"""
CODEX = r"""#!/bin/sh
printf '%s\n' "$@" > "$CODEX_ARGV"
cat > "$CODEX_STDIN"
out=""
while [ $# -gt 0 ]; do
  [ "$1" = "-o" ] && out="$2"
  shift
done
mode=$(cat "$CODEX_MODE" 2>/dev/null || echo ok)
if [ "$mode" = hold ]; then
  n=0
  while [ ! -f "$CODEX_RELEASE" ] && [ "$n" -lt 300 ]; do sleep 0.1; n=$((n + 1)); done
fi
if [ "$mode" = fail ]; then
  echo "error: model gpt-6-astra is not served to this account" >&2
  exit 3
fi
cp "$CODEX_RESULT" "$out"
"""
TITLES = "1. The done condition cannot fail; 2. Scope hides a second repository; 3. codex may refuse the model"


def git(directory, *args):
    return subprocess.run(["git", "-C", str(directory), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                           *args], capture_output=True, text=True, check=True, timeout=30).stdout.strip()


def _gone(pid):
    """Whether `pid` ended; a child of this process is reaped, so its zombie does not read as running."""
    try:
        return os.waitpid(pid, os.WNOHANG)[0] == pid
    except ChildProcessError:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        return False


class AdversarialCase(BrowserSession):
    def setUp(self):
        super().setUp()
        # sd:6106: what a case starts ends before its folder goes. A released runner files into the case's database:
        # one writing while the folder was removed failed the case with 'Directory not empty'. Its journal watch is
        # `ScreenCase.end_journal_watches`'s, which runs after this one, once the runners are gone (sd:6324).
        self.addCleanup(self.drain)
        # Resolved, as git names a checkout: macOS's temporary folder is a symlink.
        root = Path(self.tmp.name).resolve()
        self.root = root
        self.bin, self.work, self.state = root / "bin", root / "checkout", root / "state"
        self.bin.mkdir()
        self.work.mkdir()
        (self.bin / "codex").write_text(CODEX)
        (self.bin / "codex").chmod(0o755)
        self.result_fixture = root / "result.md"
        self.result_fixture.write_text(RESULT)
        self.argv, self.stdin, self.mode = root / "codex.argv", root / "codex.stdin", root / "codex.mode"
        self.release = root / "codex.release"
        self.config = root / "config"
        environment = patch.dict(os.environ, {
            "PATH": f"{self.bin}{os.pathsep}{os.environ.get('PATH', '')}", "XDG_STATE_HOME": str(self.state),
            "SYSTEM_TOOLS_CONFIG": str(self.config), "ADVERSARIAL_GATE_JEV": str(root / "no-jev"),
            "CODEX_ARGV": str(self.argv), "CODEX_STDIN": str(self.stdin), "CODEX_MODE": str(self.mode),
            "CODEX_RELEASE": str(self.release), "CODEX_RESULT": str(self.result_fixture)})
        environment.start()
        self.addCleanup(environment.stop)
        for name in ("ADVERSARIAL_MODEL", "ADVERSARIAL_EFFORT", "JEV_ADVERSARIAL_GATE"):
            os.environ.pop(name, None)
        git(self.work, "init", "-q", "-b", "main")
        (self.work / "README.md").write_text("# fixture\n")
        git(self.work, "add", "README.md")
        git(self.work, "commit", "-q", "-m", "first")
        self.key = self.repo(str(self.work))
        self.runs = self.state / "system" / "adversarial-gate" / "runs"
        # sd:13644: the registry beside the case's database names the engines, and the review slots are the case's.
        self.registry = self.path.parent / "providers.yaml"
        self.registry.write_text((Path(__file__).resolve().parents[2] / "providers.yaml").read_text())
        self.slots = root / "review-slots"
        slots = patch.dict(os.environ, {"SD_REVIEW_SLOTS_DIR": str(self.slots)})
        slots.start()
        self.addCleanup(slots.stop)
        # A run still holding the lock when a case ends would hold it into the next case's state folder: release it.
        self.addCleanup(self.release.write_text, "")

    def drain(self):
        """Wait for each runner the case started; `ScreenCase.end_journal_watches` then ends its journal watches."""
        deadline = time.monotonic() + patience(SETTLE)
        # A case that runs the runner in this process records this process.
        pids = ({json.loads(path.read_text()).get("pid") for path in self.runs.glob("*.json")} if self.runs.exists()
                else set()) - {None, os.getpid()}
        for pid in pids:
            while not _gone(pid) and time.monotonic() < deadline:
                time.sleep(0.05)
        self.assertEqual([pid for pid in pids if not _gone(pid)], [], "a runner outlived its case")

    def review(self, kind, target, **extra):
        return self.post("/api/adversarial", {"kind": kind, "target": target, **extra})

    def read(self, run_id):
        status, _, body = self.request(f"/api/adversarial/{run_id}", headers={"Cookie": self.cookie})
        return status, json.loads(body)

    def settled(self, run_id):
        deadline = time.monotonic() + SETTLE
        while time.monotonic() < deadline:
            status, document = self.read(run_id)
            self.assertEqual(status, 200, document)
            if document["state"] in ("done", "failed") and (not adversarial._files(document) or document["filed"]):
                return document
            time.sleep(0.1)
        self.fail(f"run {run_id} did not settle in {SETTLE} s: {document}")

    def comments(self, item):
        return [note["body"] for note in workflow.item_state(self.connection, item)["notes"] if note["kind"] == "comment"]

    def brief(self, stem):
        row = writes.item_by_external(self.connection, routine_briefs.SOURCE, stem)
        return None if row is None else (row["id"], json.loads(row["body"])["text"], row["repo"])

    def batches(self):
        return [row["id"] for row in self.connection.execute(
            "SELECT id FROM item WHERE source = ? AND external_id LIKE 'review:adversarial:%' ORDER BY id",
            (review.REF_SOURCE,))]

    def codex_argv(self):
        return self.argv.read_text().splitlines()

    def task(self, title="Make the thing work", **columns):
        columns.setdefault("repo", self.key)
        return self.item(title, kind="task", **columns)

    def wait_for_codex(self):
        deadline = time.monotonic() + SETTLE
        while not self.argv.exists() and time.monotonic() < deadline:
            time.sleep(0.05)


class TheTaskReview(AdversarialCase):
    def test_the_double_is_what_the_run_finds(self):
        self.assertEqual(Path(shutil.which("codex")).parent, self.bin)

    def test_a_task_runs_codex_read_only_at_the_default_model_and_effort(self):
        design = self.work / "docs" / "work" / "plan" / "design.md"
        design.parent.mkdir(parents=True)
        design.write_text("# plan\n")
        git(self.work, "add", "docs")
        git(self.work, "commit", "-q", "-m", "plan")
        item = self.task(body={"text": "Make it, and the dashboard."}, path="docs/work/plan/design.md")
        self.note(item, "Ruling: keep it small.", kind="decision")
        status, _, run = self.review("task", item)
        self.assertEqual(status, 202, run)
        self.assertRegex(run["id"], rf"^task-{item}-[0-9]{{8}}T[0-9]{{6}}Z$")
        self.assertEqual(run["state"], "queued")
        result = self.runs / f"{run['id']}.md"
        self.assertEqual((run["result"], run["input"]), (str(result), str(self.runs / f"{run['id']}.input.md")))
        self.assertEqual((run["model"], run["effort"]), ("gpt-6-astra", "high"))
        self.assertNotIn("database", run)
        done = self.settled(run["id"])
        self.assertEqual((done["state"], done["reason"], done["filed"]), ("done", None, "written"), done)
        self.assertEqual(result.read_text(), RESULT)
        self.assertEqual(self.codex_argv(), ["exec", "-m", "gpt-6-astra", "-c", "model_reasoning_effort=high",
                                             "-s", "read-only", "-C", str(self.work), "-o", str(result), "-"])
        prompt = self.stdin.read_text()
        self.assertIn("The document is a work item", prompt)
        self.assertIn(f"`{run['input']}`", prompt)
        self.assertIn(f"`{design}`", prompt)
        given = Path(run["input"]).read_text()
        for text in (f"sd:{item}: Make the thing work", "Make it, and the dashboard.", "Ruling: keep it small.",
                     f"design document: {design}"):
            self.assertIn(text, given)
        self.assertNotIn("opened as planning", given)
        # Nothing lands in the reviewed checkout: no result file and no .gitignore line.
        self.assertEqual(git(self.work, "status", "--porcelain", "--ignored"), "")

    def test_a_design_path_outside_the_items_checkout_is_not_read(self):
        """Round-cap ruling on build/sd-3023: a design from another repository would be quoted under this one's review
        consent, so a path outside the item's checkout is named, not read."""
        other = Path(self.tmp.name) / "other-repo" / "design.md"
        other.parent.mkdir(parents=True)
        other.write_text("# private plan\n")
        item = self.task(body={"text": "Make it."}, path=str(other))
        found = adversarial._resolve_task(self.connection, item)
        self.assertEqual(found["sets"]["DESIGN_PATH"], "none")
        self.assertIn("outside the checkout, not read", found["input"])

    def test_the_setting_rows_name_the_model_and_effort(self):
        """sd:5109: the adversarial.model and adversarial.effort rows, not <config>/adversarial-gate/.env."""
        (self.config / "adversarial-gate").mkdir(parents=True)
        (self.config / "adversarial-gate" / ".env").write_text("ADVERSARIAL_MODEL=gpt-file\nADVERSARIAL_EFFORT=medium\n")
        writes.set_setting(self.connection, "adversarial.model", "gpt-fixture")
        writes.set_setting(self.connection, "adversarial.effort", "low")
        status, _, run = self.review("task", self.task())
        self.assertEqual(status, 202, run)
        self.settled(run["id"])
        self.assertEqual(self.codex_argv()[:5], ["exec", "-m", "gpt-fixture", "-c", "model_reasoning_effort=low"])

    def test_a_task_without_a_repository_is_refused_and_runs_nothing(self):
        item = self.item("Personal errand", kind="task")
        status, _, answer = self.review("task", item)
        self.assertEqual(status, 400)
        self.assertIn("names no repository", answer["error"])
        self.assertFalse(self.argv.exists())
        # The refusal released the lock: the next review starts.
        status, _, run = self.review("task", self.task())
        self.assertEqual(status, 202, run)
        self.settled(run["id"])


class TheOutcome(AdversarialCase):
    """Note #22943 on sd:5064: a brief listing the recommendations, and a review batch to pick them from."""

    def filed(self, item=None):
        item = item or self.task()
        status, _, run = self.review("task", item)
        self.assertEqual(status, 202, run)
        return item, self.settled(run["id"])

    def test_the_brief_lists_each_recommendation_and_names_its_batch(self):
        item, done = self.filed()
        self.assertEqual(done["filed"], "written", done)
        [batch] = self.batches()
        self.assertEqual(done["batches"], [batch])
        stem = done["brief"]
        self.assertRegex(stem, rf"^[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}} - Adversarial review · task {item} · [0-9]{{6}}Z$")
        brief, text, repo = self.brief(stem)
        self.assertEqual((done["brief_item"], repo), (brief, self.key))
        self.assertTrue(text.startswith(f"---\nreview: adversarial\nrun: {done['id']}\ntarget: task {item}\n"
                                        f"model: gpt-6-astra\neffort: high\nbatches: sd:{batch}\n---\n"), text)
        for line in (f"- Review batches: sd:{batch} ({self.key}); approve a question there to file its task, "
                     f"reject it to drop it", "Does the central conclusion survive hostile reading? NO.",
                     "Recommendations: 4. These are hypotheses for a person to check, not findings.",
                     "### 1. Add a test that fails before the fix", "- Hypothesis: The done condition cannot fail",
                     "- Evidence: `README.md:1`", "### 2. Split the dashboard change into its own item",
                     "### 3. codex may refuse the model", "### 4. A fourth one", f"- Review batch: sd:{batch}",
                     f"- Repo: {self.key}"):
            self.assertIn(line, text.splitlines())
        self.assertEqual(text.count(f"- Review batch: sd:{batch}"), 4)
        self.assertEqual(routine_briefs.rows(self.connection)[0]["brief"]["series"],
                         f"Adversarial review · task {item} · {stem[-7:]}")

    def test_each_recommendation_is_one_approve_or_reject_question_whose_header_names_the_brief(self):
        item, done = self.filed()
        found = review.read(self.connection, done["batches"][0])
        self.assertEqual((found["header"]["queue"], found["header"]["source"]),
                         ("adversarial", f"{self.work.name}@local-adversarial-gate; brief {done['brief']}"))
        self.assertEqual(found["item"]["repo"], self.key)
        self.assertEqual(found["item"]["title"],
                         f"Adversarial review of task {item}: pick the recommendations to file as tasks")
        questions = found["questions"]
        self.assertEqual([q["options"] for q in questions], [["Approve", "Reject"]] * 4)
        self.assertEqual([q["text"].splitlines()[0] for q in questions],
                         ["Add a test that fails before the fix", "Split the dashboard change into its own item",
                          "codex may refuse the model", "A fourth one"])
        self.assertEqual([q["subject"] for q in questions],
                         [f"task {item}: The done condition cannot fail", f"task {item}: Scope hides a second repository",
                          f"task {item}: codex may refuse the model", f"task {item}: A fourth one"])
        self.assertEqual(questions[0]["evidence"], ["`README.md:1`", '"Make the thing work."'])
        self.assertIn("> Subject: a line the review store would read as a field", questions[1]["text"])
        self.assertTrue(questions[0]["text"].endswith(f"From the adversarial review in brief {done['brief']}."))
        # The verdict is the brief's summary, not the last hypothesis's reasoning.
        self.assertNotIn("survive hostile reading", questions[3]["text"])

    def test_the_item_s_note_names_the_brief_and_the_batch(self):
        item, done = self.filed()
        [batch] = done["batches"]
        self.assertEqual(self.comments(item), [adversarial.NOTE.format(
            model="gpt-6-astra", effort="high", stem=done["brief"], brief=done["brief_item"], count=4,
            batches=f"sd:{batch}", titles=TITLES)])

    def test_approving_a_question_files_its_task_in_the_recommendation_s_repository(self):
        _, done = self.filed()
        [batch] = done["batches"]
        first = review.read(self.connection, batch)["questions"][0]
        state = workflow.item_state(self.connection, batch)
        ruled = review.rule(self.connection, batch, first["note"], "Approve", expected_revision=state["revision"],
                            who="operator")
        task = workflow.item_state(self.connection, ruled["filed"]["item"])["item"]
        self.assertEqual((task["title"], task["repo"], task["kind"]), ("Add a test that fails before the fix",
                                                                       self.key, "task"))
        self.assertIn("Evidence: `README.md:1`", adversarial._text(task["body"]))
        self.assertIn(f"From the adversarial review in brief {done['brief']}.", adversarial._text(task["body"]))

    def test_a_recommendation_naming_another_registered_repository_is_asked_in_a_batch_of_its_own(self):
        other = self.root / "other"
        other.mkdir()
        other_key = self.repo(str(other))
        _, done = self.filed()
        home, away = done["batches"]
        self.assertEqual([q["text"].splitlines()[0] for q in review.read(self.connection, away)["questions"]],
                         ["Split the dashboard change into its own item"])
        self.assertEqual(len(review.read(self.connection, home)["questions"]), 3)
        _, text, _ = self.brief(done["brief"])
        self.assertIn(f"- Review batches: sd:{home} ({self.key}), sd:{away} ({other_key}); approve a question there "
                      f"to file its task, reject it to drop it", text)
        self.assertIn(f"- Repo: {other_key}", text)
        # Review at 091e67f2b: the batch filed under `other` carries its material's source checkout, and Suggest reads
        # the consent of both before it sends a row of it.
        from sd_dashboard import review_suggest

        filed = review.read(self.connection, away)
        self.assertTrue(filed["header"]["source"].startswith(f"{self.work.name}@"), filed["header"]["source"])
        self.assertIn(str(self.work), review_suggest.sources(self.connection, filed, filed["questions"][0]))
        question = review.read(self.connection, away)["questions"][0]
        ruled = review.rule(self.connection, away, question["note"], "Approve",
                            expected_revision=workflow.item_state(self.connection, away)["revision"], who="operator")
        task = workflow.item_state(self.connection, ruled["filed"]["item"])["item"]
        self.assertEqual((task["title"], task["repo"]), ("Split the dashboard change into its own item", other_key))

    def test_hypotheses_sharing_a_long_heading_each_get_a_subject_within_the_store_s_bound(self):
        # Round 1 class: a batch's subjects were made unique by adding a mark each, past the store's 200 characters.
        # A 60-character label and a 120-character heading make a subject of about 186 characters before any mark, so 20 repeats pass 200.
        checkout = self.root / ("a-checkout-whose-name-runs-to-the-label-bound-" + "x" * 14)
        checkout.mkdir()
        git(checkout, "init", "-q", "-b", "main")
        key = self.repo(str(checkout))
        heading = ("The same long heading " * 12).strip()
        self.result_fixture.write_text("# Adversarial review\n\n" + "".join(
            f"## {n}. {heading}\n\nConfidence: **LIKELY**\n\n- **Recommendation:** Fix part {n}\n\n" for n in range(1, 21))
            + "Does the central conclusion survive hostile reading? NO.\n")
        status, _, run = self.review("repo", key)
        self.assertEqual(status, 202, run)
        done = self.settled(run["id"])
        self.assertEqual((done["state"], done["filed"]), ("done", "written"), done)
        subjects = [q["subject"] for q in review.read(self.connection, done["batches"][0])["questions"]]
        self.assertEqual((len(subjects), len(set(subjects))), (20, 20))
        self.assertLessEqual(max(map(len, subjects)), review.SUBJECT_CHARS)
        self.assertEqual([subject[-5:] for subject in subjects[17:]], [" (18)", " (19)", " (20)"])

    def test_a_result_with_no_titled_hypothesis_files_a_brief_and_no_batch(self):
        self.result_fixture.write_text("Nothing survives.\n")
        item, done = self.filed()
        self.assertEqual((done["state"], done["filed"], done["batches"]), ("done", "written", []), done)
        self.assertEqual(self.batches(), [])
        _, text, _ = self.brief(done["brief"])
        self.assertIn("- Review batches: none; approve a question there to file its task, reject it to drop it", text)
        self.assertIn("Recommendations: 0.", text)
        [note] = self.comments(item)
        self.assertIn("recommendations: 0, to pick in review batch none. Top hypotheses: none titled in the result; "
                      "read the brief.", note)

    def test_a_recommendation_the_queue_rejected_is_not_asked_again(self):
        item = self.task()
        _, done = self.filed(item)
        [batch] = done["batches"]
        first = review.read(self.connection, batch)["questions"][0]
        review.rule(self.connection, batch, first["note"], "Reject",
                    expected_revision=workflow.item_state(self.connection, batch)["revision"], who="operator")
        time.sleep(1.1)  # The next run's id carries the next second.
        _, again = self.filed(item)
        [second] = again["batches"]
        self.assertEqual(len(review.read(self.connection, second)["questions"]), 3)
        _, text, _ = self.brief(again["brief"])
        self.assertIn("- Not asked: ", text)

    def test_parsing_takes_the_tagged_lines_and_quotes_a_reserved_one(self):
        found, verdict, _ = adversarial.recommendations(RESULT)
        self.assertEqual(verdict, "Does the central conclusion survive hostile reading? NO.")
        self.assertEqual([(one["title"], one["repo"]) for one in found[:2]],
                         [("Add a test that fails before the fix", None),
                          ("Split the dashboard change into its own item", "other")])
        self.assertNotIn("Recommendation:", found[0]["why"])
        self.assertIn("> Subject:", found[1]["why"])
        many = "".join(f"## {n}. Hypothesis {n}\n\n{'x' * 5000}\nEvidence: a\nConfidence: **LIKELY**\n\n"
                       for n in range(1, 41))
        found, _, total = adversarial.recommendations(many)
        self.assertEqual((len(found), total), (adversarial.RECOMMENDATIONS, 40))
        self.assertLessEqual(max(len(one["why"].encode()) for one in found), adversarial.WHY_BYTES + 4)

    def test_a_missing_verdict_is_flagged_and_the_last_tagged_line_is_kept(self):
        """sd:16707: a result cut short after a tagged line lost that line, which then read as the verdict."""
        cut = RESULT.split("Confidence: **SPECULATIVE**\n\nDoes the central")[0] + "Confidence: **SPECULATIVE**\n"
        for line, key, want in (("- **Recommendation:** Say NO. Stop it", "title", "Say NO. Stop it"),
                                ("Evidence: `a.py:9`: NO.", "evidence", ["`a.py:9`: NO."]),
                                ("Repo: other", "repo", "other")):
            with self.subTest(line=line):
                found, verdict, _ = adversarial.recommendations(f"{cut}\n{line}\n")
                self.assertEqual((found[-1][key], verdict), (want, ""))
        for line in ("> Is it safe? NO.", "There is NO test", "It stops. NO test covers", "## 5. Is it safe? NO", "The page"):
            with self.subTest(line=line):
                self.assertEqual(adversarial.recommendations(f"{cut}\n{line}\n")[1], "")
        for line in ("NO", "**NO.** Hypothesis 1 blocks it.", "Should this change merge as it stands: YES",
                     "Should the item be built as written, NO. Hypothesis 2 blocks it.", "Can it be trusted? **NO** — 1."):
            with self.subTest(line=line):
                found, verdict, _ = adversarial.recommendations(f"{cut}\n{line}\n")
                self.assertEqual(verdict, line)
                self.assertNotIn(line, found[-1]["why"])

    def test_findings_past_the_cap_are_counted_as_deferred(self):
        """sd:16706: 33 findings filed 30 and the brief said it lists every finding."""
        for count, said, feeds in (
                (0, "Recommendations: 0. These", None), (30, "Recommendations: 30. These", "lists every finding."),
                (33, "Recommendations: 30 of 33 (3 deferred: read them in the result above). These",
                 "lists the first 30 of 33 findings and links the rest.")):
            with self.subTest(count=count):
                self.result_fixture.write_text("# Review\n\n" + "".join(
                    f"## {n}. Finding {n} of {count}\n\nConfidence: **LIKELY**\n\n" for n in range(1, count + 1)) + "NO.\n")
                item, done = self.filed()
                self.assertEqual(done["filed"], "written", done)
                _, text, _ = self.brief(done["brief"])
                self.assertIn(said, text)
                self.assertIn(f"- Result as codex wrote it: {done['result']}", text.splitlines())
                self.assertLess(len(text.encode()), 200_000)
                [note] = self.comments(item)
                self.assertIn("recommendations: 30 of 33 (3 deferred)," if count == 33 else f"recommendations: {count},", note)
                if feeds:
                    [batch] = done["batches"]
                    held = review.read(self.connection, batch)
                    self.assertEqual(len(held["questions"]), 30)
                    self.assertTrue(held["header"]["context"]["feeds"].endswith(feeds), held["header"]["context"])

    def test_a_result_cut_short_reads_so_in_the_brief_and_the_note(self):
        self.result_fixture.write_text(RESULT.split("Does the central")[0] + "Recommendation: Keep this line\n")
        item, done = self.filed()
        _, text, _ = self.brief(done["brief"])
        self.assertIn(f"## Summary\n\n{adversarial.NO_VERDICT}\n", text)
        self.assertIn("### 4. Keep this line", text.splitlines())
        [note] = self.comments(item)
        self.assertTrue(note.endswith(f" {adversarial.NO_VERDICT}"), note)


class OneAtATime(AdversarialCase):
    def test_a_second_review_while_one_runs_is_refused_naming_the_first(self):
        self.mode.write_text("hold")
        status, _, first = self.review("task", self.task())
        self.assertEqual(status, 202, first)
        self.wait_for_codex()
        self.assertEqual(self.read(first["id"])[1]["state"], "running")
        status, _, refused = self.review("repo", self.key)
        self.assertEqual(status, 409, refused)
        self.assertIn(f"already running (run {first['id']})", refused["error"])
        self.assertIn("one runs at a time", refused["error"])
        self.release.write_text("")
        self.assertEqual(self.settled(first["id"])["state"], "done")
        status, _, after = self.review("repo", self.key)
        self.assertEqual(status, 202, after)
        self.settled(after["id"])


    def test_the_lock_is_free_once_the_run_reads_settled(self):
        """A page that starts the next review as soon as the last reads settled gets a 202, not a 409: the runner
        lets go of the lock before its last state write (a test that posted at once failed under load)."""
        import fcntl

        import sd_db

        self.runs.mkdir(parents=True)
        run_id = "repo-checkout-20261018T120000Z"
        record = self.runs / f"{run_id}.json"
        record.write_text(json.dumps({
            "id": run_id, "kind": "repo", "target": self.key, "label": "checkout", "state": "queued", "reason": None,
            "repo": str(self.work), "checkout": str(self.work), "result": str(self.runs / f"{run_id}.md"),
            "input": None, "item": None, "sets": {"REPO_NAME": "checkout"}, "model": "gpt-6-astra", "effort": "high",
            "timeout": 60, "started": "2026-10-18T12:00:00Z", "finished": None, "filed": None, "brief": None,
            "brief_item": None, "batches": None, "pid": None, "database": str(self.path),
            "library": str(Path(sd_db.__file__).resolve().parent.parent)}))
        held = open(self.runs.parent / "lock", "a+")
        self.addCleanup(held.close)
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        lock = os.dup(held.fileno())
        held.close()
        self.assertEqual(adversarial.run(record, lock), 0)
        self.assertEqual(json.loads(record.read_text())["filed"], "written")
        with open(self.runs.parent / "lock", "a+") as probe:
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)


class TheTeardown(AdversarialCase):
    def test_no_runner_or_journal_watch_outlives_the_case(self):
        """sd:6106: under load the execution journal's watch wrote its log into the case's folder while the folder was
        removed, and the case failed 'Directory not empty'. Every runner and watch a case starts ends before it goes."""
        before = set(threading.enumerate())
        self.mode.write_text("hold")
        status, _, run = self.review("task", self.task())
        self.assertEqual(status, 202, run)
        self.wait_for_codex()
        pid = json.loads((self.runs / f"{run['id']}.json").read_text())["pid"]
        watches = [thread for thread in threading.enumerate()
                   if thread not in before and thread.name.startswith("sd-journal ")]
        self.assertEqual(len(watches), 1, watches)
        self.doCleanups()
        self.assertEqual([thread.name for thread in watches if thread.is_alive()], [])
        self.assertTrue(_gone(pid), f"the runner {pid} outlived its case")
        self.assertFalse(Path(self.tmp.name).exists())


class SharedReviewCapacity(AdversarialCase):
    """sd:13644: a dashboard review holds a machine review slot (`sd_review_slots`) and runs only a reader the
    registry holds as an enabled reviewer that sits out no cooldown."""

    def test_a_run_holds_a_review_slot_until_it_settles(self):
        import fcntl

        self.mode.write_text("hold")
        with patch.dict(os.environ, {"SD_REVIEW_SLOTS": "1"}):
            status, _, run = self.review("task", self.task())
            self.assertEqual(status, 202, run)
            self.wait_for_codex()
            with open(self.slots / "slot.1.lock", "a") as probe:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.release.write_text("")
            self.assertEqual(self.settled(run["id"])["state"], "done")
            with open(self.slots / "slot.1.lock", "a") as probe:
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_a_full_review_cap_refuses_and_runs_nothing(self):
        import fcntl

        self.slots.mkdir()
        held = open(self.slots / "slot.1.lock", "a")
        self.addCleanup(held.close)
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with patch.dict(os.environ, {"SD_REVIEW_SLOTS": "1"}):
            status, _, refused = self.review("task", self.task())
        self.assertEqual(status, 409, refused)
        self.assertIn("review slot", refused["error"])
        self.assertFalse(self.argv.exists())
        self.assertEqual(list(self.runs.glob("*.json")) if self.runs.exists() else [], [])

    def test_an_engine_the_registry_does_not_hold_as_a_reviewer_is_refused(self):
        text = self.registry.read_text().replace("roles: [author, reviewer], reader: codex-json",
                                                 "roles: [author], reader: codex-json")
        self.assertIn("roles: [author], reader: codex-json", text)
        # The order is the file's own line: a copy pinned here stopped matching when a seed left it (sd:13595).
        order = next(line for line in text.splitlines() if line.startswith("  reviewer: ["))
        names = [name.strip() for name in order.partition("[")[2].rstrip("]").split(",")]
        self.assertIn("codex", names)
        kept = ", ".join(name for name in names if name != "codex")
        self.registry.write_text(text.replace(order, f"  reviewer: [{kept}]"))
        status, _, refused = self.review("task", self.task())
        self.assertEqual(status, 409, refused)
        self.assertIn("codex", refused["error"])
        self.assertIn("reviewer", refused["error"])
        self.assertFalse(self.argv.exists())

    def test_an_engine_sitting_out_its_cooldown_is_refused_naming_when_it_ends(self):
        from sd_db import reads

        recent = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=5)
        answers = [("codex", True, recent)] * reads.PROVIDER_STREAK
        with patch.object(reads, "provider_answers", lambda *_, **__: answers):
            status, _, refused = self.review("task", self.task())
        self.assertEqual(status, 409, refused)
        self.assertIn("codex", refused["error"])
        self.assertIn("cooldown", refused["error"])
        self.assertFalse(self.argv.exists())


class FailedRuns(AdversarialCase):
    def test_a_failed_settings_read_starts_no_run_and_releases_the_lock(self):
        """sd:5109: the model and effort are unknown when their rows do not read: no run file, codex never runs."""
        def refuse(connection, keys):
            raise sqlite3.OperationalError("database is locked")

        with patch.object(writes, "read_settings", refuse):
            status, _, answer = self.review("task", self.task())
        self.assertEqual(status, 503, answer)
        self.assertIn("did not read from the workflow database", answer["error"])
        self.assertEqual(sorted(self.runs.glob("*")) if self.runs.exists() else [], [])
        self.assertFalse(self.argv.exists())
        status, _, run = self.review("task", self.task())
        self.assertEqual(status, 202, run)
        self.settled(run["id"])

    def test_a_codex_failure_reads_failed_with_its_own_words_and_notes_the_failure(self):
        self.mode.write_text("fail")
        item = self.task()
        status, _, run = self.review("task", item)
        self.assertEqual(status, 202, run)
        done = self.settled(run["id"])
        self.assertEqual((done["state"], done["filed"], done["brief"]), ("failed", "written", None))
        self.assertEqual(done["reason"], "error: model gpt-6-astra is not served to this account (exit 3)")
        self.assertEqual(self.comments(item), [adversarial.FAILED.format(
            model="gpt-6-astra", effort="high", reason=done["reason"], input=run["input"])])
        self.assertEqual(self.batches(), [])

    def test_a_filing_that_fails_writes_nothing_and_says_why(self):
        # The brief's stem is taken by another text, so the brief fails after its batch was filed: the one
        # transaction takes the batch and the note back with it.
        self.mode.write_text("hold")
        item = self.task()
        status, _, run = self.review("task", item)
        self.assertEqual(status, 202, run)
        stem = adversarial._stem({**run, "label": str(item)})
        routine_briefs.add(self.connection, stem, "---\nseries: x\n---\n\nAnother text.\n", repo=self.key, who="test")
        self.release.write_text("")
        done = self.settled(run["id"])
        self.assertEqual(done["state"], "done")
        self.assertTrue(done["filed"].startswith("not written: BriefConflict: "), done["filed"])
        self.assertEqual((done["brief"], done["batches"]), (None, None))
        self.assertEqual((self.batches(), self.comments(item)), ([], []))

    def test_a_runner_that_died_reads_failed_naming_the_result_it_may_have_left(self):
        gone = subprocess.Popen(["true"])
        gone.wait()
        self.runs.mkdir(parents=True)
        run_id = "repo-checkout-20261018T120000Z"
        (self.runs / f"{run_id}.json").write_text(json.dumps({
            "id": run_id, "kind": "repo", "target": self.key, "state": "running", "reason": None, "pid": gone.pid,
            "result": "/fixture/result.md", "item": None, "filed": None, "started": "2026-10-18T12:00:00Z"}))
        status, document = self.read(run_id)
        self.assertEqual(status, 200)
        self.assertEqual(document["state"], "failed")
        self.assertEqual(document["reason"], f"the runner (pid {gone.pid}) stopped without recording an outcome; "
                                             f"look for /fixture/result.md")
        self.assertNotIn("pid", document)

    def test_a_queued_run_that_never_started_reads_failed_after_the_startup_window(self):
        self.runs.mkdir(parents=True)
        run_id = "repo-checkout-20261018T120000Z"
        (self.runs / f"{run_id}.json").write_text(json.dumps({
            "id": run_id, "state": "queued", "pid": None, "result": "/fixture/result.md", "item": None,
            "started": "2026-10-18T12:00:00Z"}))
        early = datetime.datetime(2026, 10, 18, 12, 0, 30, tzinfo=datetime.timezone.utc)
        self.assertEqual(adversarial.status(run_id, now=early)[1]["state"], "queued")
        late = early + datetime.timedelta(seconds=adversarial.STARTUP)
        document = adversarial.status(run_id, now=late)[1]
        self.assertEqual((document["state"], document["reason"]),
                         ("failed", f"the runner never started within {adversarial.STARTUP} s"))

    def test_a_runner_that_died_before_its_filing_reads_the_filing_as_not_known(self):
        gone = subprocess.Popen(["true"])
        gone.wait()
        self.runs.mkdir(parents=True)
        run_id = "repo-checkout-20261018T120000Z"
        (self.runs / f"{run_id}.json").write_text(json.dumps({
            "id": run_id, "kind": "repo", "label": "checkout", "state": "done", "reason": None, "pid": gone.pid,
            "result": "/fixture/result.md", "item": None, "filed": None, "started": "2026-10-18T12:00:00Z"}))
        document = self.read(run_id)[1]
        self.assertEqual((document["state"], document["filed"]),
                         ("done", "not known: the runner stopped before it recorded the filing; look for brief "
                                  "2026-10-18 - Adversarial review · repo checkout · 120000Z on the Briefs page"))

    def test_a_runner_that_cannot_start_leaves_the_run_failed_and_the_lock_free(self):
        real = subprocess.Popen

        def refuse(argv, *args, **kwargs):
            if argv[0] == sys.executable:
                raise OSError("fork refused")
            return real(argv, *args, **kwargs)

        with patch.object(adversarial.subprocess, "Popen", side_effect=refuse):
            status, _, answer = self.review("task", self.task())
        self.assertEqual(status, 503, answer)
        self.assertIn("fork refused", answer["error"])
        [record] = self.runs.glob("*.json")
        document = self.read(record.stem)[1]
        self.assertEqual((document["state"], document["reason"]), ("failed", "the runner did not start: fork refused"))
        status, _, run = self.review("repo", self.key)
        self.assertEqual(status, 202, run)
        self.settled(run["id"])

    def test_an_unknown_run_is_a_404(self):
        self.assertEqual(self.read("repo-checkout-20261018T120000Z")[0], 404)
        self.assertEqual(self.read("..%2Fsecret")[0], 404)


class OtherKinds(AdversarialCase):
    def test_a_repo_review_reads_the_checkout_with_no_input_and_files_a_brief_but_no_note(self):
        status, _, run = self.review("repo", self.key)
        self.assertEqual(status, 202, run)
        self.assertRegex(run["id"], r"^repo-checkout-[0-9]{8}T[0-9]{6}Z$")
        done = self.settled(run["id"])
        self.assertEqual((done["state"], done["input"], done["item"], done["filed"]), ("done", None, None, "written"))
        self.assertEqual(self.codex_argv()[7:9], ["-C", str(self.work)])
        self.assertIn("The document is a whole repository, `checkout`", self.stdin.read_text())
        self.assertIsNotNone(self.brief(done["brief"]))
        self.assertEqual(len(done["batches"]), 1)

    def test_a_checkout_whose_path_holds_a_quote_is_reviewed(self):
        # The gate passes its words without `eval` now (sd:5064), so the dashboard no longer refuses such a path.
        quoted = self.root / "it's-repo"
        quoted.mkdir()
        git(quoted, "init", "-q", "-b", "main")
        key = self.repo(str(quoted))
        status, _, run = self.review("repo", key)
        self.assertEqual(status, 202, run)
        done = self.settled(run["id"])
        self.assertEqual((done["state"], done["filed"]), ("done", "written"), done)
        self.assertEqual(self.codex_argv()[7:9], ["-C", str(quoted)])

    def test_an_unregistered_repository_is_refused(self):
        status, _, answer = self.review("repo", str(self.root / "elsewhere"))
        self.assertEqual(status, 400)
        self.assertIn("is not a registered repository", answer["error"])

    def test_a_brief_is_reviewed_as_a_brief_and_noted_on_itself(self):
        brief = self.item("2026-10-18 - Morning", kind="report", source="brief", repo=self.key,
                          external_id="2026-10-18 - Morning", body={"text": "---\njob: morning\n---\n\nThree things."})
        status, _, run = self.review("brief", brief)
        self.assertEqual(status, 202, run)
        done = self.settled(run["id"])
        self.assertEqual(done["filed"], "written", done)
        self.assertIn("The document is a brief", self.stdin.read_text())
        self.assertIn("Three things.", Path(run["input"]).read_text())
        [note] = self.comments(brief)
        self.assertIn(f"brief {done['brief']} (sd:{done['brief_item']})", note)

    def test_a_task_is_not_reviewed_as_a_brief(self):
        status, _, answer = self.review("brief", self.task())
        self.assertEqual(status, 400)
        self.assertIn("is not a routine brief", answer["error"])

    def test_a_change_reads_its_diff_against_the_merge_base_with_its_body_and_notes_its_item(self):
        worktree = self.root / "wt-feature"
        git(self.work, "worktree", "add", "-q", "-b", "feature", str(worktree), "main")
        base = git(self.work, "rev-parse", "main")
        (worktree / "x.txt").write_text("x\n")
        git(worktree, "add", "x.txt")
        git(worktree, "commit", "-q", "-m", "add x")
        head = git(worktree, "rev-parse", "HEAD")
        body = self.root / "pr-body.md"
        body.write_text("## Summary\n\n- adds x\n")
        item = self.task()
        status, _, run = self.review("change", str(worktree), base="main", item=item, body=str(body))
        self.assertEqual(status, 202, run)
        self.assertRegex(run["id"], r"^change-wt-feature-[0-9]{8}T[0-9]{6}Z$")
        done = self.settled(run["id"])
        self.assertEqual((done["state"], done["filed"]), ("done", "written"), done)
        self.assertEqual(self.codex_argv()[7:9], ["-C", str(worktree)])
        self.assertIn(f"git diff {base}...{head}", self.stdin.read_text())
        given = Path(run["input"]).read_text()
        for text in ("- branch: feature", f"- head: {head}", f"merge base {base}", f"- item: sd:{item}", "- adds x"):
            self.assertIn(text, given)
        [note] = self.comments(item)
        self.assertIn(f"brief {done['brief']}", note)
        # The batch and the brief belong to the main repository, not the worktree.
        self.assertEqual(review.read(self.connection, done["batches"][0])["item"]["repo"], self.key)

    def test_a_change_with_no_commits_on_its_base_is_refused(self):
        status, _, answer = self.review("change", str(self.work), base="main")
        self.assertEqual(status, 400)
        self.assertIn("has no commits on top of main", answer["error"])

    def test_a_directory_outside_a_registered_repository_is_refused(self):
        stray = self.root / "stray"
        stray.mkdir()
        git(stray, "init", "-q", "-b", "main")
        status, _, answer = self.review("change", str(stray))
        self.assertEqual(status, 400)
        self.assertIn("is not a checkout of a registered repository", answer["error"])


class TheRequestShape(AdversarialCase):
    def test_bad_requests_are_refused_before_anything_runs(self):
        item = self.task()
        for payload, said in (({"kind": "essay", "target": item}, "kind is one of task, brief, repo, change, deep"),
                              ({"kind": "task"}, "takes a kind and a target"),
                              ({"kind": "task", "target": item, "extra": 1}, "takes a kind and a target"),
                              ({"kind": "task", "target": item, "base": "main"}, "Only a change review"),
                              ({"kind": "task", "target": "sd:1"}, "The target is an item id."),
                              ({"kind": "change", "target": str(self.work), "base": "--output=x"}, "A base is a git ref")):
            with self.subTest(payload=payload):
                status, _, answer = self.post("/api/adversarial", payload)
                self.assertEqual(status, 400, answer)
                self.assertIn(said, answer["error"])
        self.assertFalse(self.argv.exists())

    def test_a_read_needs_a_dashboard_session(self):
        status, _, _ = self.request("/api/adversarial/repo-checkout-20261018T120000Z")
        self.assertEqual(status, 403)

    def test_a_missing_item_is_a_404(self):
        status, _, answer = self.review("task", 999999)
        self.assertEqual(status, 404, answer)


class ThePullRequest(AdversarialCase):
    """sd:5100: a repo row's open pull request, from the shadow rows `sd shadow sync` keeps, reviewed as a change."""

    def setUp(self):
        super().setUp()
        # A bare origin that holds the pull request's head the way GitHub does, at refs/pull/<n>/head; the checkout's
        # GitHub remote is rewritten to it, so `git ls-remote origin` reads it with no network.
        self.origin = self.root / "origin.git"
        git(self.root, "init", "-q", "--bare", str(self.origin))
        self.remote = "https://github.com/example/checkout"
        git(self.work, "remote", "add", "origin", self.remote)
        git(self.work, "config", f"url.{self.origin}.insteadOf", self.remote)
        git(self.work, "push", "-q", "origin", "main")
        git(self.work, "update-ref", "refs/remotes/origin/main", "main")
        writes.upsert_repo(self.connection, self.key, remote=self.remote)
        self.main = git(self.work, "rev-parse", "main")
        git(self.work, "switch", "-q", "-c", "feature")
        (self.work / "x.txt").write_text("x\n")
        git(self.work, "add", "x.txt")
        git(self.work, "commit", "-q", "-m", "add x")
        self.head = git(self.work, "rev-parse", "HEAD")
        git(self.work, "push", "-q", "origin", "feature:refs/pull/7/head")
        git(self.work, "switch", "-q", "main")

    def pull(self, number, *, repo="example/checkout", state="open"):
        upsert_shadow(self.connection, tracker="github", url=f"https://github.com/{repo}/pull/{number}", repo=repo,
                      number=number, kind="pull", title=f"Pull {number}", state=state, author="someone")

    def test_an_open_pull_request_is_reviewed_with_the_change_lens_at_its_head(self):
        self.pull(7)
        item = self.task()
        status, _, run = self.review("change", self.key, pr=7, item=item)
        self.assertEqual(status, 202, run)
        self.assertRegex(run["id"], r"^change-checkout-pr-7-[0-9]{8}T[0-9]{6}Z$")
        done = self.settled(run["id"])
        self.assertEqual((done["state"], done["filed"]), ("done", "written"), done)
        self.assertEqual(self.codex_argv()[7:9], ["-C", str(self.work)])
        prompt = self.stdin.read_text()
        self.assertIn("The document is a proposed change", prompt)
        self.assertIn(f"git diff {self.main}...{self.head}", prompt)
        given = Path(run["input"]).read_text()
        for text in ("- pull request: https://github.com/example/checkout/pull/7", "- title: Pull 7",
                     f"- head: {self.head}", f"merge base {self.main}", f"- item: sd:{item}"):
            self.assertIn(text, given)
        self.assertEqual(review.read(self.connection, done["batches"][0])["item"]["repo"], self.key)
        # The checkout is where it was: still on main, nothing fetched into it beyond what it held.
        self.assertEqual(git(self.work, "rev-parse", "--abbrev-ref", "HEAD"), "main")

    def test_a_pull_request_the_shadow_rows_do_not_hold_open_here_is_refused(self):
        self.pull(7, repo="example/other")
        self.pull(9, state="closed")
        for number in (7, 9, 11):
            with self.subTest(pr=number):
                status, _, answer = self.review("change", self.key, pr=number)
                self.assertEqual(status, 400, answer)
                self.assertIn(f"pull request #{number} is not open in example/checkout", answer["error"])
        self.assertFalse(self.argv.exists())

    def test_a_head_the_checkout_does_not_hold_is_refused_naming_the_fetch(self):
        # Pushed from another clone, so origin has it and the checkout does not.
        other = self.root / "elsewhere"
        git(self.root, "clone", "-q", str(self.origin), str(other))
        (other / "y.txt").write_text("y\n")
        git(other, "add", "y.txt")
        git(other, "commit", "-q", "-m", "add y")
        git(other, "push", "-q", "origin", "HEAD:refs/pull/8/head")
        self.pull(8)
        status, _, answer = self.review("change", self.key, pr=8)
        self.assertEqual(status, 400, answer)
        self.assertIn(f"Run git -C {self.work} fetch origin pull/8/head", answer["error"])
        self.assertFalse(self.argv.exists())

    def test_a_pull_request_review_takes_a_number_and_no_body(self):
        self.pull(7)
        for extra, said in (({"pr": "7"}, "A pull request is its number."),
                            ({"pr": 7, "body": "/x"}, "reads no body file")):
            with self.subTest(extra=extra):
                status, _, answer = self.review("change", self.key, **extra)
                self.assertEqual(status, 400, answer)
                self.assertIn(said, answer["error"])


DEEP_CLAUDE = r"""#!/bin/sh
printf '%s\n' "$@" > "$CODEX_ARGV"
pwd > "$CODEX_ARGV.cwd"
cat > "$CODEX_STDIN"
mode=$(cat "$CODEX_MODE" 2>/dev/null || echo ok)
if [ "$mode" = hold ]; then
  n=0
  while [ ! -f "$CODEX_RELEASE" ] && [ "$n" -lt 300 ]; do sleep 0.1; n=$((n + 1)); done
fi
cat "$CODEX_RESULT"
"""


class TheDeepReview(AdversarialCase):
    """sd:5100: a registered repository reviewed by headless claude with read-only sub-agents, filed like the others."""

    def setUp(self):
        super().setUp()
        self.claude = self.bin / "claude-double"
        self.claude.write_text(DEEP_CLAUDE)
        self.claude.chmod(0o755)
        # The stand-in, reached by the gate's seam, and a fixture HOME, so the operator's shell env file is never read.
        home = self.root / "home"
        home.mkdir()
        environment = patch.dict(os.environ, {"CLAUDE_BIN": str(self.claude), "HOME": str(home)})
        environment.start()
        self.addCleanup(environment.stop)

    def test_a_deep_review_runs_claude_read_only_in_the_checkout_and_files_a_brief(self):
        status, _, run = self.review("deep", self.key)
        self.assertEqual(status, 202, run)
        self.assertRegex(run["id"], r"^deep-checkout-[0-9]{8}T[0-9]{6}Z$")
        self.assertEqual((run["model"], run["effort"], run["timeout"]), ("opus", "max", 90 * 60))
        done = self.settled(run["id"])
        self.assertEqual((done["state"], done["item"], done["filed"]), ("done", None, "written"), done)
        argv = self.codex_argv()
        self.assertEqual(argv[argv.index("--tools") + 1], "Read,Grep,Glob,Agent")
        self.assertEqual((argv[argv.index("--model") + 1], argv[argv.index("--effort") + 1]), ("opus", "max"))
        self.assertEqual(Path(Path(f"{self.argv}.cwd").read_text().strip()).resolve(), self.work)
        self.assertIn("**Use at most 8 areas.**", self.stdin.read_text())
        self.assertIn("The document is a whole repository, `checkout`", self.stdin.read_text())
        _, text, _ = self.brief(done["brief"])
        self.assertIn(f"- Result as claude wrote it: {done['result']}", text)
        self.assertIn("### 1. Add a test that fails before the fix", text.splitlines())
        self.assertEqual(len(done["batches"]), 1)
        self.assertEqual(git(self.work, "status", "--porcelain", "--ignored"), "")

    def test_the_setting_rows_name_the_deep_model_effort_bound_and_agents(self):
        # sd:5109: the settings are workflow-database rows; a `.env` key of the old name is not read.
        (self.config / "adversarial-gate").mkdir(parents=True)
        (self.config / "adversarial-gate" / ".env").write_text("DEEP_MODEL=from-the-file\nDEEP_TIMEOUT_MINUTES=1\n")
        for key, value in (("model", "fixture-model"), ("effort", "high"), ("bound_minutes", "5"), ("agents", "3")):
            writes.set_setting(self.connection, f"adversarial.deep.{key}", value)
        status, _, run = self.review("deep", self.key)
        self.assertEqual(status, 202, run)
        self.assertEqual((run["model"], run["effort"], run["timeout"]), ("fixture-model", "high", 300))
        self.settled(run["id"])
        argv = self.codex_argv()
        self.assertEqual(argv[argv.index("--model") + 1], "fixture-model")
        self.assertIn("**Use at most 3 areas.**", self.stdin.read_text())

    def test_a_setting_row_that_fails_its_pattern_is_refused_and_runs_nothing(self):
        writes.set_setting(self.connection, "adversarial.deep.bound_minutes", "soon")
        status, _, answer = self.review("deep", self.key)
        self.assertEqual(status, 400, answer)
        self.assertIn("adversarial.deep.bound_minutes wants whole minutes, such as 90, not 'soon'", answer["error"])
        self.assertFalse(self.argv.exists())

    def test_a_second_deep_review_of_the_repository_is_refused_while_one_runs(self):
        self.mode.write_text("hold")
        status, _, first = self.review("deep", self.key)
        self.assertEqual(status, 202, first)
        self.wait_for_codex()
        self.assertEqual(self.read(first["id"])[1]["state"], "running")
        status, _, refused = self.review("deep", self.key)
        self.assertEqual(status, 409, refused)
        self.assertIn(f"A deep review of checkout is already running (run {first['id']})", refused["error"])
        self.assertIn("one runs at a time per repository", refused["error"])
        self.release.write_text("")
        self.assertEqual(self.settled(first["id"])["state"], "done")
        time.sleep(1.1)  # The next run's id carries the next second.
        status, _, after = self.review("deep", self.key)
        self.assertEqual(status, 202, after)
        self.settled(after["id"])

    def test_a_claude_that_answers_nothing_reads_failed_and_files_no_brief(self):
        self.result_fixture.write_text("\n")
        status, _, run = self.review("deep", self.key)
        self.assertEqual(status, 202, run)
        done = self.settled(run["id"])
        self.assertEqual((done["state"], done["brief"]), ("failed", None), done)
        self.assertEqual(done["reason"], "claude exited 0 but wrote no result")
        self.assertEqual(self.batches(), [])

    def test_an_unregistered_repository_is_refused(self):
        status, _, answer = self.review("deep", str(self.root / "elsewhere"))
        self.assertEqual(status, 400)
        self.assertIn("is not a registered repository", answer["error"])


LEDGER = """# Sources

| Grade | Source | Used for |
|---|---|---|
| A | [Spec](http://127.0.0.1:{port}/spec) | the limit |
| B | [Gone](http://127.0.0.1:{port}/gone) | an old page |
| C | [Closed](http://127.0.0.1:{closed}/closed) | nothing answers |
| U | Notes kept by hand | a date |
"""


def ledger_reader():
    """The research plugin's bounded reader (sd:13594) as a source review calls it: this ledger's rows and their claims."""
    from sd_dashboard import source_intake

    def sources(target, *, now):
        checkout = source_intake.research_checkout(source_intake.repo_root(), target)
        if checkout is None:
            return None
        rows, claims = [], []
        for line in (checkout / "SOURCES.md").read_text().splitlines()[4:]:
            cells = source_intake._row(line)
            url = source_intake._url(cells)
            rows.append({"id": cells[0], "title": source_intake._cell(cells[1]), "f": "SOURCES.md", "sec": "Sources",
                         "h": ["Grade", "Source", "Used for", ""], "c3": cells[2], "url": url, "key": url})
        for number, line in enumerate((checkout / "30-brief" / "BRIEF.md").read_text().splitlines(), 1):
            claims += [{"doc": "30-brief/BRIEF.md", "line": number, "s": "supported", "text": source_intake._cell(text) + ".",
                        "keys": [match[1] for match in source_intake.LINK.findall(text)]} for text in line.split(". ")]
        return {"error": "", "checkout": str(checkout), "rows": rows,
                "claims": {"rows": claims, "dirs": ["20-map", "30-brief", "40-docs"]}}

    return types.SimpleNamespace(KEY=source_intake.KEY, GRADES=frozenset("ABCUM"), sources=sources,
                                 is_id=lambda value: len(value) > 1)


CLAIMS = "The limit is 10 requests ([spec](http://127.0.0.1:{port}/spec)). It always holds ([s](http://127.0.0.1:{port}/spec)).\n"
READER = "sd_plugin_pages_research.lib.research_screen"
PAGE = b"<html><head><title>The spec</title><script>ignore()</script></head><body><p>The limit is 10 requests per minute.</p></body></html>"


class _Pages(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802 - the handler's name
        if self.path == "/spec":
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(PAGE)
        elif self.path == "/odd":
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=x-not-a-charset")
            self.end_headers()
            self.wfile.write(PAGE)
        elif self.path in ("/drip-body", "/drip-head"):
            # Round 2: a byte every 50 ms never trips a 1 s socket timeout; 200 of them take 10 s.
            try:
                if self.path == "/drip-body":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain")
                    self.send_header("Content-Length", "200")
                    self.end_headers()
                else:
                    self.wfile.write(b"HTTP/1.1 200 OK\r\nX-Slow: ")
                for _ in range(200):
                    self.wfile.write(b"x")
                    time.sleep(0.05)
                if self.path == "/drip-head":
                    self.wfile.write(b"\r\nContent-Length: 0\r\n\r\n")
            except OSError:
                pass  # the fetch gave up and closed the connection
        else:
            self.send_error(404, "Not Found")

    def log_message(self, *args):
        pass


class TheSourceReview(AdversarialCase):
    """sd:5101: one ledger row of a research checkout, checked by codex against the source as the runner fetched it.

    The source is a page on a loopback server this case runs, so the fetch leaves no machine; `no_proxy` keeps it off
    any proxy the environment names.
    """

    def setUp(self):
        super().setUp()
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Pages)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        closed = socket.socket()
        closed.bind(("127.0.0.1", 0))
        self.closed = closed.getsockname()[1]
        closed.close()  # nothing listens there now, so its fetch is refused
        self.port = server.server_address[1]
        self.repos = self.root / "repos"
        self.notes = self.repos / "research" / "notes"
        (self.notes / "30-brief").mkdir(parents=True)
        (self.notes / "research.conf.py").write_text("DOCS=[]\n")
        self.write_ledger()
        (self.notes / "30-brief" / "BRIEF.md").write_text(CLAIMS.format(port=self.port))
        self.repo(str(self.notes))
        environment = patch.dict(os.environ, {"REPO_ROOT": str(self.repos), "no_proxy": "*", "NO_PROXY": "*"})
        environment.start()
        self.addCleanup(environment.stop)
        self.spec = f"http://127.0.0.1:{self.port}/spec"
        self.enterContext(patch.dict(sys.modules, {READER: ledger_reader()}))

    def test_without_the_plugin_a_source_review_is_refused_and_says_how_to_get_it(self):
        del sys.modules[READER]
        status, _, answer = self.source(self.spec)
        self.assertEqual(status, 400, answer)
        self.assertIn("through the research plugin, which is not loaded here: register it with sd plugin add", answer["error"])
        self.assertFalse(self.argv.exists())

    def write_ledger(self, text=LEDGER):
        (self.notes / "SOURCES.md").write_text(text.format(port=getattr(self, "port", 0), closed=getattr(self, "closed", 0)))

    def source(self, key):
        return self.review("source", "research/notes", source=key)

    def test_a_source_is_checked_against_its_fetched_text_and_the_claims_citing_it(self):
        status, _, run = self.source(self.spec)
        self.assertEqual(status, 202, run)
        self.assertRegex(run["id"], r"^source-notes-127\.0\.0\.1-[0-9]+-spec-[0-9]{8}T[0-9]{6}Z$")
        done = self.settled(run["id"])
        self.assertEqual((done["state"], done["filed"]), ("done", "written"), done)
        text = Path(done["input"]).read_text()
        self.assertIn(f"- source key: {self.spec}", text)
        self.assertIn("- grade: A", text)
        self.assertIn("2 claims cite it in 20-map, 30-brief, 40-docs; 2 are listed.", text)
        self.assertIn("- 30-brief/BRIEF.md:1 (supported): The limit is 10 requests (spec).", text)
        self.assertIn(f"Fetched {self.spec}: HTTP 200, text/html", text)
        self.assertIn("Its title: The spec.", text)
        self.assertIn("The limit is 10 requests per minute.", text)
        self.assertNotIn("ignore()", text)
        self.assertIn("A fetch that failed is not evidence", self.stdin.read_text())
        _, brief, repo = self.brief(done["brief"])
        self.assertEqual(repo, str(self.notes))
        self.assertIn(f"source: {self.spec}\n", brief.split("\n---\n")[0])

    def test_a_re_run_adds_a_brief_and_the_reviews_survive_a_ledger_edit_that_keeps_the_key(self):
        first = self.settled(self.source(self.spec)[2]["id"])
        time.sleep(1.1)  # The next run's id carries the next second.
        self.write_ledger(LEDGER.replace("| A | [Spec]", "| B | [The spec, renamed]"))
        second = self.settled(self.source(self.spec)[2]["id"])
        reviews = adversarial.source_reviews(self.connection, str(self.notes))
        self.assertEqual([b["item"] for b in reviews[self.spec]], [second["brief_item"], first["brief_item"]])
        self.assertEqual(reviews[self.spec][0]["verdict"], "Does the central conclusion survive hostile reading? NO.")
        self.assertEqual(reviews[self.spec][0]["stem"], second["brief"])
        self.assertNotEqual(first["brief"], second["brief"])
        self.assertIsNotNone(self.brief(first["brief"]), "a re-run replaced the first brief")

    def test_a_page_that_answers_an_error_or_nothing_is_written_as_such(self):
        for key, said in ((f"http://127.0.0.1:{self.port}/gone", f"Fetched http://127.0.0.1:{self.port}/gone: HTTP 404"),
                          (f"http://127.0.0.1:{self.closed}/closed", "Whether the page is still there is not known."),
                          ("id:U", None)):
            with self.subTest(key=key):
                status, _, run = self.source(key)
                if said is None:
                    # A row with no link and no ID has no key a claim or a review could name.
                    self.assertEqual(status, 400, run)
                    continue
                self.assertEqual(status, 202, run)
                done = self.settled(run["id"])
                self.assertIn(said, Path(done["input"]).read_text())
                time.sleep(1.1)

    def test_a_page_in_a_charset_python_does_not_know_is_read_as_utf8(self):
        fetched = adversarial._fetch(f"http://127.0.0.1:{self.port}/odd")
        self.assertIn("HTTP 200, text/html", fetched)
        self.assertIn("The limit is 10 requests per minute.", fetched)

    def test_a_body_that_drips_is_cut_at_the_fetch_s_whole_bound(self):
        # Round 2 class: a per-wait socket timeout is not a bound on the whole read.
        started = time.monotonic()
        fetched = adversarial._fetch(f"http://127.0.0.1:{self.port}/drip-body", seconds=1)
        # The 1 s bound and its 2 s grace; the drip's 10 s at the least is far past, the rest is slack (sd:6468).
        self.assertLess(time.monotonic() - started, 8, fetched)
        self.assertIn("the read stopped at its 1 s bound", fetched)

    def test_headers_that_drip_are_not_fetched_within_the_bound(self):
        started = time.monotonic()
        fetched = adversarial._fetch(f"http://127.0.0.1:{self.port}/drip-head", seconds=1)
        self.assertLess(time.monotonic() - started, 8, fetched)  # as the body's drip above (sd:6468)
        self.assertIn("gave no whole answer within 1 s", fetched)

    def test_a_source_review_is_refused_for_an_unregistered_checkout_an_unknown_row_or_another_shape(self):
        self.connection.execute("DELETE FROM repo WHERE path = ?", (str(self.notes),))
        status, _, answer = self.source(self.spec)
        self.assertEqual(status, 400, answer)
        self.assertIn("research/notes is not a registered repository", answer["error"])
        self.repo(str(self.notes))
        for payload, said in (({"kind": "source", "target": "research/notes", "source": "https://example.test/none"},
                               "is not a row of research/notes's ledger"),
                              ({"kind": "source", "target": "research/missing", "source": self.spec},
                               "research/missing is not a research checkout"),
                              ({"kind": "source", "target": "research/notes"}, "A source review takes"),
                              ({"kind": "repo", "target": self.key, "source": self.spec}, "Only a change review takes"),
                              ({"kind": "change", "target": str(self.work), "source": self.spec}, "Only a source review")):
            with self.subTest(payload=payload):
                status, _, answer = self.post("/api/adversarial", payload)
                self.assertEqual(status, 400, answer)
                self.assertIn(said, answer["error"])
        self.assertFalse(self.argv.exists())


class ThePieceReview(AdversarialCase):
    """pack sd:6699: Refresh review on a writing piece runs `sd writing adversarial`'s steps and writes its adversarial.md."""

    def setUp(self):
        super().setUp()
        from sd_db import upsert_repo
        from sd_db import writing as writing_rows

        self.folder = self.work / "content" / "2026" / "fixture"
        self.folder.mkdir(parents=True)
        words = " ".join(["The argument holds because the evidence says so."] * 20)
        (self.folder / "index.md").write_text(f"---\ntitle: Fixture piece\nstatus: review\n---\n\n## Draft\n\n{words}\n")
        upsert_repo(self.connection, str(self.work))
        self.piece = writing_rows.import_piece(self.connection, str(self.work), "2026/fixture", who="operator")["item"]["id"]
        upsert_repo(self.connection, str(self.work))
        self.connection.commit()
        bin_dir = str(Path(adversarial.__file__).resolve().parents[2] / "bin")
        with patch.object(sys, "path", [bin_dir, str(Path(bin_dir).parent / "lib" / "sd_pack"), *sys.path]):
            import sd_writing
        self.sd_writing = sd_writing

    def started(self):
        with patch.object(adversarial.subprocess, "Popen") as popen:
            status, run = adversarial.request({"kind": "piece", "target": str(self.piece)})(self.connection)
        self.assertEqual(status, 202, run)
        self.assertEqual(popen.call_args.args[0][2:4], ["run", str(self.runs / f"{run['id']}.json")])
        return run

    def test_a_piece_names_its_adversarial_md_as_the_output(self):
        run = self.started()
        self.assertEqual((run["kind"], run["item"], run["result"]),
                         ("piece", self.piece, str(self.folder / "adversarial.md")))
        self.assertIsNone(run["input"])

    def test_the_runner_writes_adversarial_md_and_notes_the_piece(self):
        run = self.started()
        with patch.object(self.sd_writing, "_render", return_value="Review the draft hostilely."):
            code = adversarial.run(self.runs / f"{run['id']}.json")
        document = json.loads((self.runs / f"{run['id']}.json").read_text())
        self.assertEqual((code, document["state"], document["filed"]), (0, "done", "written"), document)
        self.assertIn("The done condition cannot fail", (self.folder / "adversarial.md").read_text())
        self.assertIn("-s\nread-only", self.argv.read_text())
        self.assertIn("adversarial.md for 2026/fixture", self.comments(self.piece)[-1])
        self.assertEqual(self.batches(), [], "a piece's review files no review batch")

    def test_the_runner_sends_the_recorded_model_and_effort_to_codex(self):
        """pack sd:6978: the effort the run records is the one codex runs at, not codex's default."""
        writes.set_setting(self.connection, "adversarial.model", "gpt-fixture")
        writes.set_setting(self.connection, "adversarial.effort", "low")
        run = self.started()
        with patch.object(self.sd_writing, "_render", return_value="Review the draft hostilely."):
            adversarial.run(self.runs / f"{run['id']}.json")
        document = json.loads((self.runs / f"{run['id']}.json").read_text())
        self.assertEqual((document["model"], document["effort"]), ("gpt-fixture", "low"))
        self.assertEqual(self.codex_argv()[:5], ["exec", "-m", "gpt-fixture", "-c", "model_reasoning_effort=low"])

    def test_a_draft_too_short_to_review_is_refused_and_starts_nothing(self):
        (self.folder / "index.md").write_text("---\ntitle: Fixture piece\n---\n\n## Draft\n\nToo short.\n")
        with patch.object(adversarial.subprocess, "Popen") as popen, self.assertRaisesRegex(Exception, "only 2 words"):
            adversarial.request({"kind": "piece", "target": str(self.piece)})(self.connection)
        popen.assert_not_called()
