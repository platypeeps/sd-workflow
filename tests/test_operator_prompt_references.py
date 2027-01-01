"""Operator prompts live as reference files in existing skills (sd:10795).

The operator ruled on 2026-11-25 to fold each standing prompt into a skill
that already answers its kind of question, rather than add a skill or a
command. A prompt is reachable only if its file exists and its skill names
the trigger the operator types, so this checks both, exactly.
"""

from __future__ import annotations

import json
import re
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
from clean_env import clean_environment  # noqa: E402

#: skill -> reference file -> the triggers the operator types.
PROMPTS = {
    "sd-next": {
        "triage.md": ("triage", "park review"),
        "health.md": ("machine health",),
        "open-threads.md": ("open threads", "collect followups"),
    },
    "sd-status": {
        "deep.md": ("/sd-status deep",),
    },
    "sd-ship": {
        "open-prs.md": ("check open PRs",),
    },
}


def skill_text(skill: str) -> str:
    return (ROOT / "skills" / skill / "SKILL.md").read_text(encoding="utf-8")


def description(skill: str) -> str:
    return next(line for line in skill_text(skill).splitlines()
                if line.startswith("description:"))


class OperatorPromptReferences(unittest.TestCase):
    def test_each_reference_exists_and_has_a_heading(self):
        for skill, files in PROMPTS.items():
            for name in files:
                path = ROOT / "skills" / skill / "references" / name
                with self.subTest(path=str(path.relative_to(ROOT))):
                    self.assertTrue(path.is_file())
                    self.assertTrue(path.read_text(encoding="utf-8").startswith("# "))

    def test_skill_cites_each_reference_with_its_triggers_on_one_line(self):
        for skill, files in PROMPTS.items():
            lines = skill_text(skill).splitlines()
            for name, triggers in files.items():
                with self.subTest(skill=skill, reference=name):
                    cited = [line for line in lines if f"references/{name}`" in line]
                    self.assertEqual(len(cited), 1, cited)
                    for trigger in triggers:
                        self.assertRegex(cited[0], rf"['\"`]{re.escape(trigger)}['\"`]")

    def test_model_invoked_skill_descriptions_name_the_triggers(self):
        """A plain ask loads the skill only through its description."""
        for skill in [s for s in PROMPTS if model_invocable(s)]:
            for triggers in PROMPTS[skill].values():
                for trigger in triggers:
                    with self.subTest(skill=skill, trigger=trigger):
                        self.assertIn(trigger, description(skill))

    def test_references_carry_no_home_path(self):
        """The repo is public: a prompt names no operator path."""
        for skill, files in PROMPTS.items():
            for name in files:
                text = (ROOT / "skills" / skill / "references" / name).read_text(encoding="utf-8")
                with self.subTest(skill=skill, reference=name):
                    self.assertNotRegex(text, r"~/|/(Users|Volumes)/")


def model_invocable(skill: str) -> bool:
    head = skill_text(skill).split("\n---", 1)[0]
    return "disable-model-invocation: true" not in head


def reference(skill: str, name: str) -> str:
    return (ROOT / "skills" / skill / "references" / name).read_text(encoding="utf-8")


class OpenPrSweep(unittest.TestCase):
    """The open-PR sweep (sd:10803), split from sd:10795 after review rounds.

    Class pass (sd:10803), identity by proxy: nothing durable names a PR's items. A lane entry holds a
    branch and no PR number; a note can quote any PR's URL; a build's run id leaves the build list
    when the run is released, and its bundle rows list members the PR leaves open. Each proxy the sweep
    tried sent a note, a retry or a delivery to another item. So it writes to no item and queues nothing.
    """

    def text(self) -> str:
        return reference("sd-ship", "open-prs.md")

    def kinds(self) -> set[str]:
        return {" ".join(parse(command)[1]) for command in prescribed_commands(self.text())}

    def test_sd_next_routes_the_plain_ask(self):
        self.assertIn("check open PRs", description("sd-next"))
        self.assertIn("skills/sd-ship/references/open-prs.md`", skill_text("sd-next"))

    def test_a_fork_pr_is_reported_before_any_match(self):
        """A fork's head branch can share a name with one in the base repo."""
        text = self.text()
        fork = text.index("head.repo.full_name")
        self.assertLess(fork, text.index("lane list"))
        self.assertIn("is a fork PR: report it and act on nothing", text)

    def test_sweep_prescribes_no_item_keyed_command(self):
        """Every instance of the class: the two notes, the enqueue, the
        retry, the finding send and the two item lookups."""
        keyed = [command for command in prescribed_commands(self.text())
                 if re.search(r"(build|retry|note|show) N\b|--item\b", command)]
        self.assertEqual(keyed, [])
        self.assertEqual(self.kinds(), {"lane list", "db repo list"})

    def test_sweep_derives_no_item_from_a_proxy(self):
        text = self.text()
        self.assertIn("It writes to no item of a PR and queues nothing in the lane", text)
        for proxy in ("build_run", "builds list", "whose note names", "the lead"):
            with self.subTest(proxy=proxy):
                self.assertNotIn(proxy, text)

    def test_sweep_names_no_item_keyed_action_for_the_operator(self):
        """Fix and Retry act on an item's newest build or entry."""
        text = self.text()
        self.assertNotIn("the operator's Fix", text)
        self.assertNotIn("the operator's Retry", text)

    def test_the_report_names_no_item_of_its_own(self):
        """The table's item column was the proxy's guess."""
        table = self.text().split("End with a table:")[1]
        self.assertNotRegex(table.split(";")[0], r"\bitem\b")

    def test_entries_on_the_branch_are_reported_with_their_own_fields(self):
        """A catch-up push moves the head past a failed entry's; an older
        PR's entry can sit on the branch. The operator reads which."""
        text = self.text()
        self.assertIn("whose `branch` equals the PR's head branch exactly, at any `expected_head` and in any `status`", text)
        self.assertIn("`item`, `status` and `expected_head`", text)

    def test_a_stacked_pr_is_reported(self):
        """A squash merge of a parent strands each PR whose base is its branch."""
        text = self.text()
        self.assertIn("`base.ref`", text)
        self.assertIn("another open PR's base is this PR's head branch", text)
        self.assertIn("its base is not the repo's default branch", text)

    def test_review_requests_count_only_by_name(self):
        """sd:14712: `review-requested` also matches a team's request; 55
        team requests read as the operator's, `user-review-requested` 0."""
        text = self.text()
        self.assertIn("user-review-requested:@me", text)
        self.assertNotRegex(text, r"(?<!user-)review-requested:")

    def test_each_finding_is_filed_under_the_runs_ref(self):
        """A filed item needs no PR-to-item match, and a rerun's add refuses."""
        text = self.text()
        self.assertIn("--ref open-prs:<date>:<slug>", text)
        self.assertIn("a blocking one at priority 1", text)
        self.assertIn("the PR's URL in its body", text)

    # Shell expansion: a PR title, URL or review finding is text others wrote. In double quotes the
    # shell expands `$(...)`, backticks and `$NAME` in it before the CLI reads it.

    def test_no_external_value_sits_in_double_quotes(self):
        for command in prescribed_commands(self.text()):
            with self.subTest(command=command):
                self.assertNotRegex(command, r'"[^"]*<[^>]+>[^"]*"')

    def test_the_quoting_rule_is_stated(self):
        self.assertIn("written as `'\\''`", self.text())


class KissAudit(unittest.TestCase):
    """The grill's seed audit ships in the pack (sd:11440): a scheduled run follows the file."""

    def test_the_grill_section_names_the_audit_and_its_ref(self):
        grill = skill_text("sd-next").split("## Grill", 1)[1].split("\n## ", 1)[0]
        self.assertIn("`references/kiss-audit.md`", grill)
        self.assertIn("--ref grill:<YYYY-MM-DD>", reference("sd-next", "kiss-audit.md"))

    def test_the_audit_reads_managed_repos_and_changes_nothing_else(self):
        text = reference("sd-next", "kiss-audit.md")
        self.assertTrue(text.startswith("# "))
        self.assertIn("sd db repo list", text)
        self.assertIn("Change nothing else", text)
        self.assertIn("10 question notes", text)
        self.assertNotRegex(text, r"~/|/(Users|Volumes)/|sd-workflow|repos/system")

    def test_each_audit_command_is_one_the_cli_takes(self):
        commands = prescribed_commands(reference("sd-next", "kiss-audit.md"))
        self.assertGreater(len(commands), 3)
        with tempfile.TemporaryDirectory() as home:
            for command in commands:
                tool, verbs, flags = parse(command)
                with self.subTest(command=command):
                    answer = subprocess.run([sys.executable, str(ROOT / "bin" / tool), *verbs, "--help"],
                                            capture_output=True, text=True, check=False,
                                            env=clean_environment(HOME=home))
                    if verbs == ["skill", "list"]:
                        # The skills plugin's (sd:16812); `tests/test_plugin_verbs.py` runs it. Without the plugin the audit goes on.
                        self.assertIn("ships with the skills plugin", answer.stderr)
                        self.assertIn("If it refuses and names the skills plugin", reference("sd-next", "kiss-audit.md"))
                        continue
                    self.assertEqual(answer.returncode, 0, answer.stderr[-300:])
                    for flag in flags:
                        self.assertRegex(answer.stdout, rf"(?<![\w-]){re.escape(flag)}(?![\w-])")



class KissAuditFriction(unittest.TestCase):
    """sd:12856: the weekly audit reads the window's review friction, read-only, hub only."""

    READS = ("sd store items ", "sd note list ", "sd task show ", "sd builds list ", "sd today",
             "sd-ship -C <checkout> lane list", "sd db fence")

    def section(self) -> str:
        text = reference("sd-next", "kiss-audit.md")
        self.assertIn("## 3a. Review friction", text)
        return text.split("## 3a. Review friction", 1)[1].split("\n## ", 1)[0]

    def test_the_section_probes_reviews_builds_and_decisions(self):
        section = self.section()
        for probe in ("Repeats", "Late gate failures", "Reviewer precision", "Round spend", "Lane waste",
                      "Lane time", "Prechecks", "Builds", "Decisions"):
            with self.subTest(probe=probe):
                self.assertRegex(section, rf"\n\d\. {probe}: ")
        for read in ("'Review round blockers:'", "'Lane failed in prepare at'", "sd builds list --json"):
            self.assertIn(read, section)
        # Lead review of sd:12856: parked items hold the pass-capped builds, and every enqueue
        # writes a lane entry, a build's or a hand one.
        self.assertIn("Run every store items read in this step again with `--parked`", section)
        self.assertIn("`enqueued_at` in `sd-ship -C <checkout> lane list --json`", section)

    def test_every_store_read_also_runs_with_parked(self):
        """Review of sd:12856: probe 4's pass-cap read ran without `--parked`, so it missed the parked
        builds it counts. The parked rule names every probe that runs an `sd store items` read."""
        section = self.section()
        probes = re.findall(r"^(\d)\. [^\n]*`sd store items [^\n]*$", section, re.M)
        self.assertEqual(probes, ["4", "5", "7"])
        rule = re.search(r"^Run every store items read in this step again with `--parked`[^\n]*$",
                         section, re.M)
        self.assertIsNotNone(rule, "no parked rule covers the probes' reads")
        named = re.search(r"probes ([\d, and]+) name", rule.group(0))
        self.assertIsNotNone(named, rule.group(0))
        self.assertEqual(re.findall(r"\d", named.group(1)), probes)
        self.assertLess(section.index(rule.group(0)), section.index("Probe, one finding per pattern"))

    def test_its_commands_only_read(self):
        commands = prescribed_commands(self.section())
        self.assertGreater(len(commands), 5)
        for command in commands:
            with self.subTest(command=command):
                self.assertTrue(command.startswith(self.READS), command)
        self.assertIn("Read only", self.section())

    def test_it_runs_on_the_hub_and_reads_the_audits_window(self):
        section = self.section()
        self.assertIn("where `sd db fence` exits 0", section)
        self.assertEqual([c for c in prescribed_commands(section) if "--since" in c], [])
        self.assertIn("Keep only the notes dated inside the window", section)
        self.assertIn("skip steps 1, 3, 3a and 4", reference("sd-next", "kiss-audit.md"))

    def test_its_questions_count_toward_the_ten(self):
        section = self.section()
        self.assertIn("at most 5 lines from probes 1 to 7 and at most 3 each from probes 8 and 9", section)
        self.assertIn("count toward the 10 question notes step 5 stops at", section)
        self.assertIn("the drift, the review friction,", reference("sd-next", "kiss-audit.md"))

class KissAuditRuns(unittest.TestCase):
    """Review of sd:11440, two class passes over every command kiss-audit.md prescribes.

    Quoting: each value the audit fills in (a path, a title, a body built from commit subjects
    or skill names, a question) reaches a shell. Rerun: an interrupted audit runs again under
    the same weekly ref, finds what it filed and files the rest, never a second item.
    """

    HOSTILE = "it's $(touch pwned) `touch pwned2` -x\nsecond line"
    FILL = {"<date>": "2026-11-30", "<YYYY-MM-DD>": "2026-11-30"}

    def setUp(self) -> None:
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.home = Path(scratch.name)
        self.assertEqual(self.tool("sd", "db", "init").returncode, 0)

    def tool(self, *words: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(ROOT / "bin" / words[0]), *words[1:]], capture_output=True,
                              text=True, check=False, cwd=self.home,
                              env=clean_environment(HOME=str(self.home), XDG_CONFIG_HOME=str(self.home)))

    def shell(self, command: str, item: int | None = None, value: str = HOSTILE) -> subprocess.CompletedProcess:
        """Run a prescribed command as the audit would: every other placeholder holds `value`, quoted by its rule."""
        quoted = value.replace("'", "'\\''")
        for placeholder, value in self.FILL.items():
            command = command.replace(placeholder, value)
        command = re.sub(r"<[^>]*>", lambda _: quoted, command)
        if item is not None:
            command = command.replace(" N ", f" {item} ", 1)
        command = re.sub(r"^sd ", f"{shlex.quote(sys.executable)} {shlex.quote(str(ROOT / 'bin' / 'sd'))} ", command)
        return subprocess.run(["/bin/sh", "-c", command], capture_output=True, text=True, check=False, cwd=self.home,
                              env=clean_environment(HOME=str(self.home), XDG_CONFIG_HOME=str(self.home)))

    def commands(self, start: str) -> list[str]:
        return [c for c in prescribed_commands(reference("sd-next", "kiss-audit.md"))
                if c.startswith(start) and c != start]

    def test_each_write_keeps_hostile_text_as_text(self):
        adds = self.commands("sd task add")
        self.assertEqual(len(adds), 2, adds)
        for command in adds:
            with self.subTest(command=command):
                done = self.shell(command + " --json")
                self.assertEqual(done.returncode, 0, done.stderr)
                item = json.loads(done.stdout)["item"]
                self.assertEqual(json.loads(item["body"])["text"], self.HOSTILE)
        notes = [c for c in self.commands("sd task note") if "--kind question" in c]
        self.assertEqual(len(notes), 1, notes)
        question = self.HOSTILE + "\nOption: keep (Recommended)\nOption: drop"
        done = self.shell(notes[0].replace("<n>", "1") + " --json", item=item["id"], value=question)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("[1] " + question, [n["body"] for n in json.loads(done.stdout)["notes"]])
        self.assertEqual(sorted(p.name for p in self.home.iterdir() if p.name.startswith("pwned")), [])

    def test_the_friction_reads_find_a_note_written_in_the_window_on_an_older_item(self):
        """Review of sd:12856: `--since` filters items by their own created and updated
        stamps, and a note does not move `updated_at`, so a blocker note written this
        week on an item last touched before it was left out of the weekly read."""
        section = reference("sd-next", "kiss-audit.md").split("## 3a. Review friction", 1)[1].split("\n## ", 1)[0]
        reads = [c for c in prescribed_commands(section) if c.startswith("sd store items --grep")]
        self.assertGreaterEqual(len(reads), 5, reads)
        added = self.shell("sd task add 'an older item' --priority 3 --no-repo --json")
        self.assertEqual(added.returncode, 0, added.stderr)
        item = json.loads(added.stdout)["item"]["id"]
        with sqlite3.connect(self.home / ".local/share/sd/sd.db") as store:
            store.execute("UPDATE item SET created_at = '2026-01-05T00:00:00+00:00', "
                          "updated_at = '2026-01-05T00:00:00+00:00' WHERE id = ?", (item,))
        body = ("Review round blockers: a finding rejected\nLane failed in prepare at abc: "
                "SchemaTooNew, then a merge conflict\nreview prechecks\nOption: keep (Recommended)\n"
                "all 15 automatic code review passes are spent")
        noted = self.shell(f"sd task note {item} --body='{body}'")
        self.assertEqual(noted.returncode, 0, noted.stderr)
        for command in reads:
            with self.subTest(command=command):
                done = self.shell(command.replace("<from>", "2026-11-30"))
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertIn(item, [row["id"] for row in json.loads(done.stdout)])

    # Class pass, round 3 (sd:12856): step 3a named a read, then relied on a field that read does not
    # print. Instances, read from the section: a note's time and offset (`sd note list` prints a date),
    # a note's kind, the `reviews:` rounds (it counts no passes), the spent-pass refusal, `matches`,
    # a done item's `status_since`, a build's `status`, `started` and `ended`, the recommended option.

    def friction(self) -> str:
        return reference("sd-next", "kiss-audit.md").split("## 3a. Review friction", 1)[1].split("\n## ", 1)[0]

    def test_each_friction_read_prints_the_field_the_step_relies_on(self):
        section = self.friction()
        added = self.shell("sd task add 'a reviewed item' --priority 3 --no-repo --json")
        self.assertEqual(added.returncode, 0, added.stderr)
        item = json.loads(added.stdout)["item"]["id"]
        self.assertEqual(self.shell(f"sd task note {item} --kind decision --body='Review round blockers: x'").returncode, 0)
        # The window filter turns a note's time from UTC to local: the read must print time and offset.
        notes = next(c for c in prescribed_commands(section) if c.startswith(("sd note list", "sd task show")))
        self.assertIn("`timestamp`", section)
        shown = self.shell(notes.replace("<id>", str(item)))
        self.assertEqual(shown.returncode, 0, shown.stderr)
        stamps = [note["timestamp"] for note in json.loads(shown.stdout)["notes"]]
        self.assertRegex(stamps[-1], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d\d:\d\d$")
        self.assertIn("decision", [note["kind"] for note in json.loads(shown.stdout)["notes"]])
        self.assertEqual([c for c in prescribed_commands(section) if c.startswith("sd note list")], [])
        # The plain form's `reviews:` line counts rounds, and no passes.
        # An item with no review yet prints none, so the line is read from the function that writes it.
        plain = next(c for c in prescribed_commands(section) if c.startswith("sd task show") and "--json" not in c)
        self.assertEqual(self.shell(plain.replace("<id>", str(item))).returncode, 0)
        line = (ROOT / "lib/sd_pack/sd_work.py").read_text().split("def _reviews_line", 1)[1].split("\n\n\n", 1)[0]
        self.assertIn("reviews: {row['rounds']} rounds", line)
        self.assertNotIn("pass", line)
        self.assertNotRegex(section, r"rounds and passes|15-pass cap")
        # The pass cap is read from the lane's own refusal text.
        self.assertIn("--grep 'automatic code review passes are spent'", section)
        self.assertIn("automatic code review passes are spent", (ROOT / "lib/sd_pack/sd_ship_review.py").read_text())
        # A grep row names its notes and, for a done item, when it closed.
        row = json.loads(self.shell("sd store items --grep 'Review round blockers:' --json").stdout)[0]
        for field in ("matches", "status", "status_since"):
            self.assertIn(field, row)
            self.assertIn(f"`{field}`", section)
        # A build row's fields, from the library that prints them.
        builds = self.shell("sd builds list --json")
        self.assertEqual((builds.returncode, json.loads(builds.stdout)), (0, []), builds.stderr)
        for field in ("status", "started", "ended"):
            self.assertIn(f"`{field}`", section.split("8. Builds:", 1)[1].split("\n", 1)[0])
        # Probe 9 reads the questions its decisions answer.
        self.assertIn("--grep '(Recommended)'", section)

    def test_the_decision_probe_pairs_an_answer_with_its_own_question(self):
        """Ruling on sd:12856: the probe paired a question with "the decision note that follows it".
        Answered out of order, the second question's answer was credited to the first, and a declined
        recommendation could seed a standing-rule question. The ruling's body names its question's id."""
        added = self.shell("sd task add 'two questions' --priority 3 --no-repo --json")
        self.assertEqual(added.returncode, 0, added.stderr)
        item = json.loads(added.stdout)["item"]["id"]
        for number in (1, 2):
            asked = self.shell(f"sd task note {item} --kind question "
                               f"--body='[{number}] Keep it?\nOption: keep (Recommended)\nOption: drop'")
            self.assertEqual(asked.returncode, 0, asked.stderr)

        def notes() -> list[dict]:
            return json.loads(self.shell(f"sd task show {item} --json").stdout)["notes"]

        first, second = (note["id"] for note in notes() if note["kind"] == "question")
        # The second is answered first, with the recommended option; the first is declined after it.
        for question, answer in ((second, "keep"), (first, "drop")):
            ruled = self.shell(f"sd task note {item} --kind decision --answers {question} --body='{answer}'")
            self.assertEqual(ruled.returncode, 0, ruled.stderr)
        decisions = [note["body"] for note in notes() if note["kind"] == "decision"]
        self.assertEqual(decisions, [f"Ruling on note #{second}: keep", f"Ruling on note #{first}: drop"])
        # By order, the first question would read as answered `keep`; by its id, it reads `drop`.
        self.assertTrue(decisions[0].endswith("keep"))
        by_id = {int(body.split("#", 1)[1].split(":", 1)[0]): body.rsplit(": ", 1)[1] for body in decisions}
        self.assertEqual(by_id, {first: "drop", second: "keep"})
        probe = self.friction().split("9. Decisions:", 1)[1].split("\n", 1)[0]
        self.assertIn("starts `Ruling on note #<id>:` with that question's `id`", probe)
        self.assertIn("never by order", probe)
        self.assertNotIn("the decision note that follows it", probe)
        self.assertIn("A question no such decision names counts as not taken", probe)

    def test_a_keep_ruling_on_any_item_drops_the_skill(self):
        """sd:14390: the audit read keep rulings only on items whose ref starts `skill-retire:`, so a keep ruled on
        any other item was missed and the skill was proposed for retirement again. Each read the section prescribes
        for a skill's rulings finds a decision note on an item with no such ref, and none reads the ref alone."""
        section = reference("sd-next", "kiss-audit.md").split("## 2. Unused skills", 1)[1].split("\n## ", 1)[0]
        self.assertNotIn("starts `skill-retire:`", section)
        added = self.shell("sd task add 'Grill: which skills stay' --priority 3 --no-repo --json")
        self.assertEqual(added.returncode, 0, added.stderr)
        item = json.loads(added.stdout)["item"]["id"]
        ruled = self.shell(f"sd task note {item} --kind decision --body='Keep sd-example-skill: the weekly run uses it'")
        self.assertEqual(ruled.returncode, 0, ruled.stderr)
        reads = [c for c in prescribed_commands(section) if c.startswith("sd store items")]
        self.assertTrue(reads and all("<name>" in c for c in reads), reads)
        for command in reads:
            with self.subTest(command=command):
                done = self.shell(command.replace("<name>", "sd-example-skill"))
                self.assertEqual(done.returncode, 0, done.stderr)
                # `--parked` lists only parked items, which the plain read hides; the plain read finds this one.
                if "--parked" not in command:
                    self.assertIn(item, [row["id"] for row in json.loads(done.stdout)])
        shown = next(c for c in prescribed_commands(section) if c.startswith("sd task show"))
        notes = json.loads(self.shell(shown.replace("<id>", str(item))).stdout)["notes"]
        self.assertIn(("decision", "Keep sd-example-skill: the weekly run uses it"),
                      [(note["kind"], note["body"]) for note in notes])

    def test_each_path_is_quoted(self):
        text = reference("sd-next", "kiss-audit.md")
        self.assertGreater(text.count("git -C '<path>'"), 2)
        self.assertNotIn("git -C <path>", text)

    def test_a_rerun_finds_the_weeks_items_and_adds_none(self):
        for prefix in ("grill:", "skill-retire:"):
            add = next(c for c in self.commands("sd task add") if f"--ref {prefix}" in c)
            looks = [c for c in self.commands("sd store items") if f"--ref {prefix}" in c]
            with self.subTest(ref=prefix):
                self.assertEqual(len(looks), 1, looks)
                before = self.shell(looks[0])
                self.assertEqual((before.returncode, json.loads(before.stdout)), (0, []), before.stderr)
                first = self.shell(add + " --json")
                self.assertEqual(first.returncode, 0, first.stderr)
                after = json.loads(self.shell(looks[0]).stdout)
                self.assertEqual([row["id"] for row in after], [json.loads(first.stdout)["item"]["id"]])
                self.assertEqual(self.shell(add).returncode, 1)

    def test_the_weekly_ref_holds_all_week_and_questions_are_not_refiled(self):
        text = reference("sd-next", "kiss-audit.md")
        self.assertIn("the Monday that starts this week", text)
        self.assertIn("10 question notes, earlier ones included", text)

    # Class pass, round 3 (sd:11440): a rerun decided what to resume from what it derived again (a window
    # relative to now, question wording, live lane state), not from what the first run recorded. Each
    # instance is read from the file: the window, both lookups, the question source, the dedupe, the end
    # mark and the week boundary.

    def test_the_window_is_fixed_by_the_weeks_monday_not_by_now(self):
        """A finding at the window's edge aged out of a rerun a day later."""
        text = reference("sd-next", "kiss-audit.md")
        self.assertNotRegex(text, r"--since=7\.days|days ago|last 7 days")
        self.assertEqual(text.count("--since='<from> 00:00' --until='<YYYY-MM-DD> 00:00'"), 2)
        self.assertIn("60 days before that Monday", text)

    def test_no_lookup_waits_on_what_this_run_found(self):
        """The grill lookup ran only "if steps 1 and 3 found anything": an aged-out finding skipped a resume."""
        text = reference("sd-next", "kiss-audit.md")
        self.assertNotRegex(text, r"(?i)if steps 1 and 3 found anything, run `sd store|if any remain, run `sd store")
        first = text.split("## 1. ", 1)[0]
        self.assertIn("sd store items --grep 'KISS audit and grill' --open --json", first)
        for prefix in ("grill:", "skill-retire:"):
            self.assertIn(f"sd store items --ref {prefix}<YYYY-MM-DD> --json", first)

    def test_a_resume_reads_the_item_not_a_second_audit(self):
        text = reference("sd-next", "kiss-audit.md")
        self.assertIn("ask from that body, never from a second read of the repositories", text)
        self.assertNotIn("same first line", text)
        self.assertIn("starts `[<n>] `", text)

    # Class pass, round 5 (sd:11440): a run stopped halfway left a state no rerun recovers. Instances, read
    # from the file's writes: the grill add (one call, a ref refusal), the skill-retire add (one call), each
    # question note, the end mark, and a grill the older job seeded and never marked. Two lacked a recovery.

    def test_a_grill_an_older_procedure_seeded_is_resumed_not_left(self):
        """Round 5 (sd:11440): round 4 left any grill with an untagged question, so one the older job seeded
        and stopped halfway never received its remaining questions, and never got its end mark."""
        text = reference("sd-next", "kiss-audit.md")
        opening = text.split("## Open with", 1)[1].split("## 1. ", 1)[0]
        seed = text.split("## 5. Seed the questions", 1)[1]
        self.assertNotIn("leave it, whatever else it holds", opening)
        self.assertIn("an older procedure seeded the item and filed no end mark: it is unfinished too", opening)
        self.assertIn("skip a line one of its untagged questions already asks about", seed)

    def test_a_rerun_counts_the_questions_already_filed_toward_ten(self):
        """Round 5 (sd:11440): a run stopped after its 10th question and before the mark; the rerun, counting
        only what it filed itself, asked 10 more from lines 11 to 20."""
        seed = reference("sd-next", "kiss-audit.md").split("## 5. Seed the questions", 1)[1]
        self.assertNotIn("at most 10 in all", seed)
        self.assertIn("stop when the item holds 10 question notes, earlier ones included", seed)

    # Class pass, round 6 (sd:11440): a partial grill is visible, so the walk could close it before a rerun
    # finished it, and every rerun lookup then passed it by. Instances, read from the files: the walk's close
    # (sd-next SKILL.md), the open-grill lookup, the weekly ref lookup and the end mark.

    def test_the_walk_closes_no_grill_before_its_end_mark(self):
        """The walk closed a grill once its questions had rulings, a partial one too; the rerun's `--open`
        lookup then missed it and its weekly ref lookup skipped it, so its other findings were never asked."""
        walk = skill_text("sd-next").split("## Grill", 1)[1].split("## Operator runs", 1)[0]
        self.assertIn("and the item holds the `grill seeded` note, close it", walk)
        self.assertIn("Without that note a run is still seeding it: leave it open", walk)

    def test_a_grill_answered_before_its_mark_is_closed_by_the_rerun(self):
        """A run stopped after its last question, before the mark; the operator answered them all. The walk
        then refused to close it, and once the rerun added the mark no open question was left, so `sd today`
        named no grill and no walk ever closed the item."""
        seed = reference("sd-next", "kiss-audit.md").split("## 5. Seed the questions", 1)[1]
        self.assertIn("when no question note on the item is open, close it: `sd task status N done --reason 'grill answered'`", seed)
        self.assertIn("no other status", seed)
        # Lead review of sd:11199: a refused question write must not be followed by the mark.
        self.assertIn("If any of these writes is refused, stop the run there: write no mark", seed)

    def test_each_rerun_lookup_finishes_a_partial_grill(self):
        text = reference("sd-next", "kiss-audit.md")
        opening = text.split("## Open with", 1)[1].split("## 1. ", 1)[0]
        self.assertIn("The walk closes no grill without the mark, so an unfinished one stays open", opening)
        # Lane review of sd:11199: a run that stopped after the mark left an answered grill open.
        self.assertIn("when no question note on it is open, close it as step 5's last line says", opening)
        # Lane review of sd:11199: `sd db repo list` prints `~/`-relative paths, and a quoted `~` is literal.
        self.assertIn("with a leading tilde written out as the home folder's absolute path", text)
        self.assertIn("When that item is not done and holds no `grill seeded` note, seed it as step 5 says", opening)
        seed = text.split("## 5. Seed the questions", 1)[1]
        self.assertIn("the walk closes the item only once it holds the mark", seed)

    def test_an_interrupted_grill_is_told_from_a_finished_one_and_resumed(self):
        """Run the prescribed commands: add, one tagged question, stop; the rerun's reads show what is left."""
        body = "a adds flag --x (abc1234)\nb misses README.md\nlane entry 7 pending 2 days"
        add = next(c for c in self.commands("sd task add") if "--ref grill:" in c)
        done = self.shell(add + " --json", value=body)
        self.assertEqual(done.returncode, 0, done.stderr)
        item = json.loads(done.stdout)["item"]["id"]
        ask = next(c for c in self.commands("sd task note") if "--kind question" in c)
        self.assertIn("[<n>] ", ask)
        asked = self.shell(ask.replace("<n>", "1"), item=item, value="Keep --x?\nOption: drop (Recommended)\nOption: keep")
        self.assertEqual(asked.returncode, 0, asked.stderr)
        # The rerun: the open-grill lookup names the item, its body and notes say lines 2 and 3 wait.
        look = next(c for c in self.commands("sd store items") if "--open" in c)
        found = [row for row in json.loads(self.shell(look).stdout) if str(row["ref"]).startswith("grill:")]
        self.assertEqual([row["id"] for row in found], [item])
        notes = self.shell(next(c for c in self.commands("sd note list")).replace("<id>", str(item))).stdout
        shown = self.shell(next(c for c in self.commands("sd task show") if "--json" in c)
                           .replace("<id>", str(item))).stdout
        self.assertIn("[1] Keep --x?", notes)
        self.assertNotIn("grill seeded", notes)
        self.assertEqual(json.loads(json.loads(shown)["item"]["body"])["text"], body)
        mark = next(c for c in self.commands("sd task note") if "grill seeded" in c)
        self.assertEqual(self.shell(mark, item=item).returncode, 0)
        self.assertIn("grill seeded", self.shell(f"sd note list {item}").stdout)

    # sd:14455: a hand-run audit filed 6 of 10 questions that left out earlier context: one proposed
    # a refusal the code already had, and others reversed rulings the operator had made. Step 4 checks
    # each finding against the decision notes and the code first. Each fixture runs the prescribed
    # lookups as the audit would, with the audit's own placeholders and quoting.

    def filing(self) -> str:
        return reference("sd-next", "kiss-audit.md").split("## 4. File the grill", 1)[1].split("\n## ", 1)[0]

    def rulings(self, term: str) -> dict[int, str]:
        """Every decision note the step's lookups find for `term`, by id, the parked read included."""
        section = self.filing()
        [grep] = [c for c in prescribed_commands(section) if c.startswith("sd store items --grep='<term>'")]
        [show] = [c for c in prescribed_commands(section) if c.startswith("sd task show")]
        self.assertIn("again with `--parked`", section)
        found: dict[int, str] = {}
        for read in (grep, grep.replace(" --json", " --parked --json")):
            done = self.shell(read, value=term)
            self.assertEqual(done.returncode, 0, done.stderr)
            for row in json.loads(done.stdout):
                notes = json.loads(self.shell(show.replace("<id>", str(row["id"]))).stdout)["notes"]
                found.update({n["id"]: n["body"] for n in notes if n["kind"] == "decision"})
        return found

    def test_a_finding_that_reverses_a_ruling_cites_it_and_keeps_it(self):
        """The ruling's body holds only the answer; its question holds the term. A parked item's
        ruling counts too. The question the audit files names the ruling and recommends keeping it."""
        ids = []
        for title, term, answer in (("Builder caps", "cap at 4 builders", "keep"),
                                    ("Gate scratch", "gate RAM disk", "keep it")):
            added = self.shell(f"sd task add '{title}' --priority 3 --no-repo --json")
            self.assertEqual(added.returncode, 0, added.stderr)
            item = json.loads(added.stdout)["item"]["id"]
            asked = self.shell(f"sd task note {item} --kind question --json "
                               f"--body='Keep the {term}?\nOption: keep (Recommended)\nOption: drop'")
            self.assertEqual(asked.returncode, 0, asked.stderr)
            question = json.loads(asked.stdout)["notes"][-1]["id"]
            ruled = self.shell(f"sd task note {item} --kind decision --answers {question} --body='{answer}' --json")
            self.assertEqual(ruled.returncode, 0, ruled.stderr)
            ids.append((json.loads(ruled.stdout)["notes"][-1]["id"], term, item))
        parked = self.shell(f"sd task edit {ids[1][2]} --park --reason 'idle'")
        self.assertEqual(parked.returncode, 0, parked.stderr)
        for ruling, term, _ in ids:
            with self.subTest(term=term):
                found = self.rulings(term)
                self.assertIn(ruling, found)
                self.assertTrue(found[ruling].startswith("Ruling on note #"), found[ruling])
        # The finding line carries what it read; step 5 files that line as the question.
        section = self.filing()
        self.assertIn("`Rulings read: #<id>, #<id>` or `Rulings read: none found`", section)
        self.assertIn("recommend keeping it", section)
        self.assertIn("Recommend the reversal only when a commit or note dated inside the window", section)
        ruling = ids[0][0]
        line = f"raise the builder cap to 8 (abc1234). Rulings read: #{ruling}"
        add = next(c for c in self.commands("sd task add") if "--ref grill:" in c)
        grill = json.loads(self.shell(add + " --json", value=line).stdout)["item"]["id"]
        seed = reference("sd-next", "kiss-audit.md").split("## 5. Seed the questions", 1)[1]
        self.assertIn("the recommended option keeps that ruling unless the line names new evidence", seed)
        ask = next(c for c in self.commands("sd task note") if "--kind question" in c)
        body = f"{line}\nOption: keep the cap, ruling #{ruling} (Recommended)\nOption: raise it to 8"
        asked = self.shell(ask.replace("<n>", "1") + " --json", item=grill, value=body)
        self.assertEqual(asked.returncode, 0, asked.stderr)
        filed = json.loads(asked.stdout)["notes"][-1]["body"]
        self.assertIn(f"Rulings read: #{ruling}", filed)
        recommended = next(o for o in filed.splitlines() if o.endswith("(Recommended)"))
        self.assertIn(f"keep the cap, ruling #{ruling}", recommended)

    def test_a_finding_whose_mechanism_exists_is_found_in_the_code(self):
        """The refusal the finding proposes already sits in a managed repository's default branch."""
        section = self.filing()
        [grep] = re.findall(r"`(git -C '<path>' grep [^`]+)`", section)
        self.assertIn("Its fix already exists in the code: drop the finding, or reword it to the gap", section)
        repo = self.home / "repo"
        (repo / "lib").mkdir(parents=True)
        (repo / "lib" / "ship.py").write_text("REFUSE = 'enqueue refuses a body trailer'\n", encoding="utf-8")
        for words in (["init", "-q"], ["add", "."], ["-c", "user.name=t", "-c", "user.email=t@example.test",
                                                       "commit", "-qm", "init"],
                      ["update-ref", "refs/remotes/origin/HEAD", "HEAD"]):
            subprocess.run(["git", "-C", str(repo), *words], check=True, capture_output=True,
                           env=clean_environment(HOME=str(self.home), XDG_CONFIG_HOME=str(self.home)))

        def run(path: str, term: str) -> subprocess.CompletedProcess:
            quoted = term.replace("'", "'\\''")
            command = grep.replace("<path>", path).replace("<term>", quoted)
            return subprocess.run(["/bin/sh", "-c", command], capture_output=True, text=True,
                                  check=False, cwd=self.home,
                                  env=clean_environment(HOME=str(self.home), XDG_CONFIG_HOME=str(self.home)))

        hit = run(str(repo), "refuses a body trailer")
        self.assertEqual(hit.returncode, 0, hit.stderr)
        self.assertIn("origin/HEAD:lib/ship.py:1:", hit.stdout)
        # Hostile text stays a term: no hit, exit 1, and nothing runs.
        miss = run(str(repo), self.HOSTILE.replace("it's", "-it's"))
        self.assertEqual((miss.returncode, miss.stdout), (1, ""), miss.stderr)
        self.assertEqual(sorted(p.name for p in self.home.iterdir() if p.name.startswith("pwned")), [])
        # A failed lookup is no answer: it exits above 1, which the step tells from no hit.
        self.assertGreater(run(str(self.home / "absent"), "refuses").returncode, 1)
        self.assertIn("Exit 1 means no hit", section)
        self.assertIn("exits above 1, is no answer", section)

    def test_an_incidental_text_match_binds_no_ruling(self):
        """Lane review of sd:14455: the lookups match on shared words, so a ruling on an unrelated
        question, on an item whose title only holds the term, came back as a binding ruling. A hit
        is a candidate. It binds when it decides the finding's change, linked by `--answers` or
        recorded with `--kind decision` alone, or cites the finding's item as a whole token; the
        lookups also search that cite, which may share no term with the finding."""
        section = self.filing()
        self.assertIn("These hits are candidates, never rulings by themselves", section)
        self.assertIn("A candidate binds the finding only when one of these holds:", section)
        self.assertIn("A decision note decides the change the finding proposes", section)
        self.assertIn("recorded with `--kind decision` alone", section)
        self.assertIn("whose subject is the question its `Ruling on note #<id>` link names", section)
        self.assertIn("a whole token with no digit after it", section)
        self.assertIn("A decision or a rule line about another mechanism stays a candidate", section)
        self.assertIn("states policy for the mechanism the finding's fix adds, removes or changes, with or without a cite",
                      section)
        self.assertIn("and the item it names, as the term `sd:<n>`", section)
        self.assertIn("Drop every other candidate: it enters no `Rulings read` list", section)
        self.assertNotIn("treat it as a ruling", section)
        term = "cap at 4 builders"
        options = "\nOption: keep (Recommended)\nOption: drop"

        def note(item: int, args: str, body: str) -> int:
            done = self.shell(f"sd task note {item} {args} --json --body='{body}'")
            self.assertEqual(done.returncode, 0, done.stderr)
            return json.loads(done.stdout)["notes"][-1]["id"]

        def item(title: str) -> int:
            done = self.shell(f"sd task add '{title}' --priority 3 --no-repo --json")
            self.assertEqual(done.returncode, 0, done.stderr)
            return json.loads(done.stdout)["item"]["id"]

        caps = item("Builder caps")
        on_point = note(caps, f"--kind decision --answers {note(caps, '--kind question', f'Keep the {term}?{options}')}",
                        "keep")
        copy = item(f"Help copy names the {term}")
        incidental = note(copy, f"--kind decision --answers "
                                f"{note(copy, '--kind question', 'Use sentence case in Help headings?' + options)}", "yes")
        memory = item("Machine memory")
        bare = note(memory, "--kind decision", f"Keep the {term} because of memory pressure")
        colours = item("Dashboard colours")
        aside = note(colours, "--kind decision", f"Use teal headings; the {term} is unrelated")
        finding_item = item("Raise the builder cap")
        gate = item("Gate scheduling")
        cites = note(gate, "--kind decision", f"sd:{finding_item} stays as filed")
        longer = note(item("Other work"), "--kind decision", f"sd:{finding_item}0 stays as filed")
        section_commands = prescribed_commands(section)
        [by_term] = [c for c in section_commands if c.startswith("sd store items --grep='<term>'")]
        [show] = [c for c in section_commands if c.startswith("sd task show")]

        def decisions(grep: str, value: str) -> dict[int, dict]:
            found: dict[int, dict] = {}
            for read in (grep, grep.replace(" --json", " --parked --json")):
                done = self.shell(read, value=value)
                self.assertEqual(done.returncode, 0, done.stderr)
                for row in json.loads(done.stdout):
                    shown = json.loads(self.shell(show.replace("<id>", str(row["id"]))).stdout)["notes"]
                    found.update({n["id"]: n for n in shown})
            return found

        notes = decisions(by_term, term)
        # The term reads miss the cite: it shares no word with the finding.
        self.assertNotIn(cites, notes)
        notes.update(decisions(by_term, f"sd:{finding_item}"))
        candidates = {i for i, n in notes.items() if n["kind"] == "decision"}
        self.assertEqual(candidates, {on_point, incidental, bare, aside, cites, longer})

        def binds(body: str) -> bool:
            linked = re.match(r"Ruling on note #(\d+)", body)
            subject = notes[int(linked.group(1))]["body"] if linked else body
            decided = re.match(rf"(Keep|Drop|Raise) the {re.escape(term)}", subject) is not None
            cited = re.search(rf"(?<![\w:])sd:{finding_item}(?!\d)", body) is not None
            return decided or cited

        self.assertEqual({i for i in candidates if binds(notes[i]["body"])}, {on_point, bare, cites})
        # A rule line that cites the item binds too; only the `sd:<n>` term's repository search finds it.
        [git_grep] = re.findall(r"`(git -C '<path>' grep [^`]+)`", section)
        repo = self.home / "rules-repo"
        (repo / ".claude" / "rules").mkdir(parents=True)
        (repo / ".claude" / "rules" / "lane.md").write_text(
            f"Keep the lane serial (fleet sd:{finding_item}).\nRetry twice (sd:{finding_item}0).\n"
            f"Keep the {term} per machine: memory pressure.\n"
            f"Write the Help section on the {term} in sentence case.\n", encoding="utf-8")
        for words in (["init", "-q"], ["add", "."], ["-c", "user.name=t", "-c", "user.email=t@example.test",
                                                       "commit", "-qm", "init"],
                      ["update-ref", "refs/remotes/origin/HEAD", "HEAD"]):
            subprocess.run(["git", "-C", str(repo), *words], check=True, capture_output=True,
                           env=clean_environment(HOME=str(self.home), XDG_CONFIG_HOME=str(self.home)))

        def rule_hits(value: str) -> list[str]:
            command = git_grep.replace("<path>", str(repo)).replace("<term>", value)
            done = subprocess.run(["/bin/sh", "-c", command], capture_output=True, text=True, check=False,
                                  cwd=self.home, env=clean_environment(HOME=str(self.home), XDG_CONFIG_HOME=str(self.home)))
            self.assertIn(done.returncode, (0, 1), done.stderr)
            return done.stdout.splitlines()

        def rule_binds(hit: str) -> bool:
            return binds(hit.split(":", 3)[3])

        # A rule line on the same mechanism binds with no cite; one on another mechanism that
        # shares the term stays a candidate.
        self.assertEqual(len(rule_hits(term)), 2)
        self.assertEqual([hit for hit in rule_hits(term) if rule_binds(hit)],
                         [f"origin/HEAD:.claude/rules/lane.md:3:Keep the {term} per machine: memory pressure."])
        cited = [hit for hit in rule_hits(f"sd:{finding_item}") if rule_binds(hit)]
        self.assertEqual(cited, [f"origin/HEAD:.claude/rules/lane.md:1:Keep the lane serial (fleet sd:{finding_item})."])


class ReviewRoundFixes(unittest.TestCase):
    def test_a_plain_trigger_reaches_a_skill_the_model_may_load(self):
        """A plain trigger must reach a skill the model may load."""
        for skill, files in PROMPTS.items():
            for name, triggers in files.items():
                for trigger in triggers:
                    if trigger.startswith("/"):
                        continue
                    with self.subTest(trigger=trigger):
                        loaders = [s for s in PROMPTS if model_invocable(s)
                                   and trigger in description(s)
                                   and f"skills/{skill}/references/{name}`" in skill_text(s)
                                   or (s == skill and model_invocable(s) and trigger in description(s))]
                        self.assertTrue(loaders, trigger)

    def test_review_batch_questions_go_to_the_review_page(self):
        """A review batch's questions are labelled on the dashboard, not answered with --answers."""
        self.assertIn("dashboard's Review page", reference("sd-next", "triage.md"))

    def test_each_state_move_names_its_command(self):
        """`unpark`, `set it ready` and `retry` are verbs of real commands; say which."""
        for skill, name in (("sd-next", "triage.md"), ("sd-status", "deep.md")):
            with self.subTest(reference=name):
                self.assertIn("sd task status N ready", reference(skill, name))
        triage = reference("sd-next", "triage.md")
        self.assertIn("sd task edit N --unpark", triage)
        self.assertIn("sd builds cancel <build>", triage)

    def test_triage_cancels_no_member_of_a_live_bundle(self):
        """Cancelling one member of a running bundle parks the whole run (sd:10795)."""
        triage = reference("sd-next", "triage.md")
        self.assertIn("Cancel only a build whose run has ended or lost its beat", triage)
        self.assertIn("A member of a live bundle waits for its run to end", triage)

    def test_triage_closes_a_left_out_item_as_fixed_only_once_main_has_the_fix(self):
        """sd:12143: a triage closed a left-out bundle member as fixed while the fix sat on a pending bundle
        branch; that bundle may still fail or drop it, so the item waits on its lane entry instead."""
        triage = reference("sd-next", "triage.md")
        decide = triage.split("\n2. Decide", 1)[1].split("\n3. Build\n", 1)[0]
        self.assertIn("only once the fix is on the default branch", decide)
        self.assertIn("A fix still on a bundle branch, in the lane or building, is not landed", decide)
        # Review of build/sd-3059: the lead done is a proxy; the bundle may have dropped or never held the fix.
        self.assertNotIn("close the item once that lead is done", decide)
        # Round 2: the lane squashes, so no branch sha reaches the default branch; a sha check read a landed
        # fix as dropped and built the item again. The evidence is the change itself, read on the default branch.
        self.assertNotIn("holds the fix's commit", decide)
        self.assertNotIn("citing the commit (", decide)
        self.assertIn("The lane squashes, so a branch commit's sha never reaches the default branch", decide)
        self.assertIn("close the item only once the default branch holds the fix itself", decide)
        self.assertIn("citing the squash commit there", decide)
        # Lane review of build/sd-3059: a satellite lane may merge the fix, so a stale origin/main reads it
        # absent; and a wait on the lead clears when it is done, so auto-pickup rebuilt the item before triage
        # read the fix. Fetch first, and hold the item planning: auto-pickup takes ready items only.
        self.assertIn("fetch the default branch first (`git fetch origin`)", decide)
        self.assertIn("set the item planning (`sd task status N planning`)", decide)
        self.assertNotIn("so add a wait on the bundle's lead", decide)
        # Lead review round 2: a bundle cancelled out of the lane never finishes its lead, so the held item
        # waited forever; and a failed fetch read stale main, so the item is decided on the next run instead.
        # Round 3, class pass: the hold ends when the bundle ends in any state, not on its lead (a merge may
        # omit the lead; a cancel never finishes it), and a failed fetch holds the item, as Build presses ready.
        self.assertIn("Once that bundle has left the lane and stopped building, merged, failed or cancelled", decide)
        self.assertIn("if the fetch fails, set the item planning as below and decide it on the next run", decide)
        self.assertNotIn("Once that lead is done", decide)

    def test_triage_presses_each_ready_item_alone(self):
        """sd:12053: one press for several items refuses them all when one waits."""
        triage = reference("sd-next", "triage.md")
        self.assertIn("Press each item alone, one `sd builds build N` per item", triage)

    def test_triage_moves_every_planning_item_it_can_to_ready(self):
        """sd:12338: triage set ready only a suggested planning item that already had an acceptance check, so
        items with an empty body stayed planning. An item with a code title and an empty body ends ready with a
        drafted check; one with an open question stays planning."""
        triage = reference("sd-next", "triage.md")
        decide = triage.split("\n2. Decide", 1)[1].split("\n3. Build\n", 1)[0]
        self.assertNotIn("A suggested planning item that waits on nothing", decide)
        self.assertIn("Every planning item", decide)
        self.assertIn("draft one from its title, its notes and the code it names", decide)
        self.assertIn("--kind decision", decide)
        self.assertIn("veto table", decide)
        self.assertIn("only hold is an unfinished waits-on item is set ready too", decide)
        planning = decide.split("Leave planning only", 1)[1].split("\n", 1)[0]
        for hold in ("an open question", "new spend", "an operator-only step", "no runnable kind"):
            with self.subTest(hold=hold):
                self.assertIn(hold, planning)

    def test_triage_names_the_queued_design_ride_as_the_waits_on_exception(self):
        """Lane review of sd:12338: the text promised no build before a waits-on item is done, but a queued
        written design rides its dependent's bundle and builds with it (`build._riding`)."""
        triage = reference("sd-next", "triage.md")
        decide = triage.split("\n2. Decide", 1)[1].split("\n3. Build\n", 1)[0]
        waits = decide.split("only hold is an unfinished waits-on item", 1)[1].split("\n", 1)[0]
        self.assertIn("no press or auto-pickup builds it before that item is done", waits)
        self.assertIn("queued written design", waits)
        self.assertIn("the two build together", waits)

    def test_triage_saves_a_drafted_check_any_kind_takes_and_no_shell_runs(self):
        """sd:12338 review: the drafted check went to `sd task edit --body`, which edit_item refuses for any
        kind but task and followup, and into double quotes, where a backtick in the check runs as a command.
        The check goes in a decision note alone, in single quotes, which keep markup literal."""
        triage = reference("sd-next", "triage.md")
        decide = triage.split("\n2. Decide", 1)[1].split("\n3. Build\n", 1)[0]
        drafted = decide.split("lacks only the acceptance check", 1)[1].split("\n   - ", 1)[0]
        self.assertNotIn("sd task edit N --body", drafted)
        [template] = re.findall(r"`(sd task note N '[^`]*' --kind decision)`", drafted)
        check = "`touch pwned` $(id) passes; it's \\ done"
        escaped = check.replace("'", "'\\''")
        line = template.replace("<the check>", escaped).replace("<reason>", "a <b>reason</b>")
        argv = subprocess.run(
            ["bash", "-c", "printf '%s\\0' " + line.split(" ", 4)[4]],
            capture_output=True, text=True, check=True).stdout.split("\0")
        self.assertEqual(argv[0], f"Check: {check}. Reason: a <b>reason</b>")

    def test_triage_collects_failed_lane_entries_from_queues(self):
        """sd:11185: two triages missed four failed lane entries the Queues table listed."""
        triage = reference("sd-next", "triage.md")
        collect = triage.split("\n1. Collect\n", 1)[1].split("\n2. Decide", 1)[0]
        decide = triage.split("\n2. Decide", 1)[1].split("\n3. Build\n", 1)[0]
        report = triage.split("\n5. Report\n", 1)[1]
        self.assertIn("every failed lane entry", collect)
        self.assertIn("State `failed`", collect)
        self.assertIn("A failed lane entry", decide)
        self.assertIn("lane entry", report)

    def test_triage_reads_a_failed_entry_from_the_lane_not_a_followup(self):
        """Review of sd:11185: a hub-hosted lane notes a failure as a comment, never a followup,
        and a build row is never `failed`: triage must read the entry's reason from the lane."""
        triage = reference("sd-next", "triage.md")
        collect = triage.split("\n1. Collect\n", 1)[1].split("\n2. Decide", 1)[0]
        decide = triage.split("\n2. Decide", 1)[1].split("\n3. Build\n", 1)[0]
        self.assertIn("`sd-ship lane list`, run in that repo's checkout", collect)
        self.assertIn("a comment on a hub-hosted lane", collect)
        self.assertNotIn("followup notes", collect)
        self.assertNotIn("`build`)", collect)
        self.assertIn("A failed lane entry: read its reason", decide)
        self.assertNotIn("read its followup", decide)

    def test_triage_queues_a_bundle_again_with_every_item(self):
        """Lead review of sd:11185: a failed bundle entry queued again with one `--item N` names one closing
        item, so prepare refuses `closing_set_incomplete` while another member is open. Every enqueue the
        triage file gives names each item of the bundle."""
        triage = reference("sd-next", "triage.md")
        # sd:11280's `--build <build>` reads its items from the build; the long form names them.
        commands = re.findall(r"`sd-ship lane enqueue --item[^`]*`", triage)
        self.assertGreaterEqual(len(commands), 1)
        for command in commands:
            self.assertIn("--item N --item M ...", command)
        self.assertGreaterEqual(triage.count("one `--item` per member the lane still delivers"), 2)

    def test_triage_leaves_out_a_member_cancelled_on_its_own(self):
        """Lead review round 4+ of sd:11185: copying every `closes` member into `--item` named one cancelled on
        its own out of the bundle; enqueue and retry refuse it (`member_cancelled_alone`)."""
        triage = reference("sd-next", "triage.md")
        decide = triage.split("\n2. Decide", 1)[1].split("\n3. Build\n", 1)[0]
        self.assertNotIn("one `--item` per item of the bundle", triage)
        self.assertIn("`member_cancelled_alone`", decide)
        self.assertIn("was cancelled on its own out of the build bundle", decide)
        self.assertIn("leave it out", decide)
        self.assertIn("never `lane retry`", decide)

    def test_triage_sends_a_skipped_entry_to_review_not_blocker_steps(self):
        """sd:11385: an entry skipped before review (`head_moved`) went through the lane-blocker rule, which
        rules blockers at a head the lane never reviewed; its recovery is a review of the worktree head."""
        triage = reference("sd-next", "triage.md")
        decide = triage.split("\n2. Decide", 1)[1].split("\n3. Build\n", 1)[0]
        skipped = decide.split("A skipped lane entry", 1)[1].split("\n   - ", 1)[0]
        self.assertIn("no lane blocker", skipped)
        self.assertIn("`head_moved`", skipped)
        self.assertIn("`sd-review`", skipped)
        self.assertIn("sd-ship lane enqueue --build <build>", skipped)

    def test_triage_queues_a_lone_cancel_failure_again_not_retry(self):
        """sd:11386: a merge failure `member_cancelled_alone` read as a failure with no review blocker, whose
        line offers `lane retry`; retry checks the saved closes again and refuses."""
        triage = reference("sd-next", "triage.md")
        decide = triage.split("\n2. Decide", 1)[1].split("\n3. Build\n", 1)[0]
        failed = decide.split("A failed lane entry", 1)[1].split("\n   - ", 1)[0]
        retry = failed.split("A gate or merge failure", 1)[1]
        self.assertIn("`member_cancelled_alone`", retry)
        self.assertIn("never `sd-ship lane retry N`", retry)
        self.assertIn("sd-ship lane enqueue --build <build>", retry)

    def test_triage_builds_suggested_items(self):
        """Triage moves the Queue's Suggested planning items into the build queue (sd:10945)."""
        triage = reference("sd-next", "triage.md")
        collect = triage.split("\n1. Collect\n", 1)[1].split("\n2. Decide", 1)[0]
        decide = triage.split("\n2. Decide", 1)[1].split("\n3. Build\n", 1)[0]
        self.assertIn("every suggested item", collect)
        self.assertIn("sd today --here --all", collect)
        self.assertIn("Every planning item a build can finish unattended, suggested or not", decide)
        self.assertIn("so step 3 builds it", decide)

    def test_triage_reads_the_whole_conversation_since_a_nudge(self):
        """sd:12012: a top-level DM reply to a nudge sat unread 14 days; the
        triage read only the nudge's thread. Parked rows must not be cut."""
        triage = reference("sd-next", "triage.md")
        collect = triage.split("\n1. Collect\n", 1)[1].split("\n2. Decide", 1)[0]
        decide = triage.split("\n2. Decide", 1)[1].split("\n3. Build\n", 1)[0]
        park = triage.split("\n## Park review\n", 1)[1]
        for part in (decide, park):
            self.assertIn("every message since the nudge, top-level and in threads", part)
        self.assertIn("`oldest`", decide)
        for part in (collect, park):
            self.assertIn("every row, never cut by `head`", part)

    def test_triage_collects_and_reports_filed_advisory_items(self):
        """sd:11413: two triages skipped every filed advisory item; ten sat planning."""
        triage = reference("sd-next", "triage.md")
        collect = triage.split("\n1. Collect\n", 1)[1].split("\n2. Decide", 1)[0]
        decide = triage.split("\n2. Decide", 1)[1].split("\n3. Build\n", 1)[0]
        report = triage.split("\n5. Report\n", 1)[1].split("\n## Park review\n", 1)[0]
        # Review of sd:11413: `--grep` reads title, body and notes, not the ref; an advisory whose prefix
        # is only in its ref was missed. The list is read whole and filtered on the ref field itself.
        self.assertIn("sd store items --open --belongs-to <repo> --json", collect)
        self.assertIn("its `external_id` field starts with `advisory:`", collect)
        self.assertNotIn("--grep advisory:", triage)
        self.assertIn("whose ref starts with `advisory:`", collect)
        # Review of sd:11413: `--blocked-by` replaces the set (sd_work edit), so naming M alone drops every
        # item the advisory waited on before; the step names each `waits on:` item plus M.
        self.assertIn("sd task edit N --blocked-by K ... --blocked-by M", decide)
        self.assertIn("every item `sd task show N` lists under `waits on:`", decide)
        self.assertIn("`Advisories: <n> open; scheduled <n>", report)
        # The routing summary a lead reads first names advisories too.
        route = next(line for line in skill_text("sd-next").splitlines() if "references/triage.md" in line)
        self.assertIn("every stalled, suggested and advisory item, then builds", route)
        self.assertIn("every stalled, suggested or advisory item", triage.splitlines()[3])

    def test_a_followup_is_a_persons_step_with_a_date_or_a_wait(self):
        """sd:16606: work a builder could do sat as ready followups no build takes, and 42 of 87 open ones had
        no date. Filing names the kind; each followup names who, and a due date or a wait."""
        triage = reference("sd-next", "triage.md")
        collect = triage.split("\n1. Collect\n", 1)[1].split("\n2. Decide", 1)[0]
        decide = triage.split("\n2. Decide", 1)[1].split("\n3. Build\n", 1)[0]
        threads = reference("sd-next", "open-threads.md")
        shared = (ROOT / "skills/_shared/references/decide-ask-record.md").read_text(encoding="utf-8")
        self.assertIn("sd store items --open --kind followup --belongs-to <repo>", collect)
        for name, text in (("open-threads", threads), ("decide-ask-record", shared)):
            with self.subTest(reference=name):
                self.assertIn("(code, docs, tests) as `--kind task`", text)
                self.assertIn("only for a step a person or a session does", text)
        for name, text in (("triage", decide), ("open-threads", threads)):
            with self.subTest(reference=name):
                self.assertIn("says who does the step, and has a due date or a waits-on item", text)
                self.assertIn("one a builder can do becomes a task (`sd task edit N --kind task`)", text)
                self.assertIn("one with neither a date nor a wait gets one or is closed", text)
        # A ready followup turned task is auto-pickup's at once, before its holds are read.
        self.assertIn("First set a ready one to planning", decide)

    def test_triage_promotes_only_build_ready_suggestions(self):
        """sd:11159: a suggested item goes ready only when a build can finish it unattended."""
        triage = reference("sd-next", "triage.md")
        decide = triage.split("\n2. Decide", 1)[1].split("\n3. Build\n", 1)[0]
        for need in ("a concrete acceptance check", "a runnable kind", "`runner_merge` is not `manual`",
                     "paused", "no open question", "no new spend"):
            with self.subTest(need=need):
                self.assertIn(need, decide)
        self.assertNotIn("A suggested item is work the operator wants built", decide)

    def test_unpark_waits_on_no_keep_parked_ruling(self):
        """sd:11159: an ended park reason unparks nothing an operator ruling or a repo pause still holds."""
        triage = reference("sd-next", "triage.md")
        decide = triage.split("\n2. Decide", 1)[1].split("\n3. Build\n", 1)[0]
        park = triage.split("\n## Park review\n", 1)[1]
        for part in (decide, park):
            self.assertIn("no operator keep-parked ruling", part)

    def test_a_capped_item_is_requeued_with_no_class_pass(self):
        """sd:11159: past the round cap, rule each blocker, then retry; sd:14520: no class pass is asked."""
        triage = reference("sd-next", "triage.md")
        decide = triage.split("\n2. Decide", 1)[1].split("\n3. Build\n", 1)[0]
        park = triage.split("\n## Park review\n", 1)[1]
        for part in (decide, park):
            with self.subTest(part=part[:20]):
                self.assertNotIn("class pass", part)
        self.assertIn("a fix covers the instance reported", decide)
        self.assertIn("Parked by the round cap: rule each build or review blocker", park)

    def test_a_capped_lane_blocker_is_fixed_or_rejected_not_retried(self):
        """sd:11159: a lane blocker past the cap is fixed or rejected, never filed or retried."""
        triage = reference("sd-next", "triage.md")
        decide = triage.split("\n2. Decide", 1)[1].split("\n3. Build\n", 1)[0]
        park = triage.split("\n## Park review\n", 1)[1]
        for part in (decide, park):
            with self.subTest(part=part[:20]):
                self.assertIn("A lane blocker", part)
                self.assertIn("never file it or retry the build", part)

    def test_a_capped_ruling_is_recorded_where_its_reader_looks(self):
        """sd:11159: past the cap a rejection is an adjudication, and a lane item gets a way back in."""
        triage = reference("sd-next", "triage.md")
        decide = triage.split("\n2. Decide", 1)[1].split("\n3. Build\n", 1)[0]
        park = triage.split("\n## Park review\n", 1)[1]
        cap = decide.split("Past round 3", 1)[1].split("\n   - A stale build", 1)[0]
        lane = cap.split("A lane blocker", 1)[1]
        build = cap.split("A lane blocker", 1)[0]
        self.assertIn("`sd-ship adjudicate`", build)  # a rejected build blocker reaches the next review
        for need in ("`sd-ship adjudicate`", "`sd-ship lane retry N`", "`unruled_blockers`",
                     "`sd-ship lane enqueue --build <build>`", "`sd-ship lane enqueue --item N ",
                     "skills/sd-ship/references/adjudication.md"):
            with self.subTest(need=need):
                self.assertIn(need, lane)
        self.assertNotIn("reject with `--kind decision`", lane)
        park_lane = park.split("A lane blocker", 1)[1].split("\n- ", 1)[0]
        # a build's way back in (sd:11280); the long form for a hand branch is step 2's, which it names
        for need in ("`sd-ship adjudicate`", "`sd-ship lane retry N`", "`sd-ship lane enqueue --build <build>`",
                     "as step 2 says"):
            with self.subTest(park=need):
                self.assertIn(need, park_lane)

    def test_item_writes_bind_to_the_revision_read(self):
        """A status move or a cancel decided from a read carries that read's revision."""
        for skill, name in (("sd-next", "triage.md"), ("sd-status", "deep.md")):
            with self.subTest(reference=name):
                self.assertIn("--if-revision <revision>", reference(skill, name))
        self.assertIn("sd builds cancel <build> --if-revision <revision>",
                      reference("sd-next", "triage.md"))

    def test_deep_review_writes_only_as_its_reference_says(self):
        """sd-status writes nothing, except the deep run's items and report (sd:10795)."""
        self.assertIn("`/sd-status deep`", description("sd-status"))
        self.assertIn("**Never write, anywhere**, outside a `/sd-status deep` run", skill_text("sd-status"))

    def test_deep_review_reads_the_kiss_audit_for_new_mechanisms(self):
        """The weekly audit already counts new mechanisms; the run reads it (sd:10800 suggestion 3)."""
        self.assertIn("sd store items --grep 'KISS audit and grill' --json", reference("sd-status", "deep.md"))

    def test_deep_review_verifies_class_instances_before_filing(self):
        """sd:11099: the class pass enumerates new instances after the verifier ran, unchecked."""
        verify = reference("sd-status", "deep.md").split("## 2. Verify", 1)[1].split("## 3.", 1)[0]
        cls = verify.split("Class pass:", 1)[1]
        self.assertIn("Send each instance the lenses did not find to the same verifier", cls)
        self.assertIn("a refuted instance leaves the class", cls)


class ScopeOfEachWrite(unittest.TestCase):
    """Class pass (sd:10821): a run's write reaches past what its scope or the operator chose.

    The open blockers at the split (triage.md:40, open-threads.md:9, fleet-review.md:21, deep.md:65) are
    instances; each test reads every reference, not only the one a finding named.
    """

    def test_an_answer_is_decided_as_the_run_decides_before_it_builds(self):
        """triage.md:40: "set it ready and build it" after an answer starts a fresh build of a failed item."""
        for path, text in all_references().items():
            with self.subTest(path=path):
                self.assertNotRegex(text, r"(?i)answer unblocks an item, set it ready")

    def test_no_reference_keeps_its_own_ask_and_record_rules(self):
        """open-threads.md:9: an own --answers step had no question note to answer; the shared block files one."""
        for path, text in all_references().items():
            if path == SHARED_RELATIVE:
                continue
            with self.subTest(path=path):
                self.assertNotIn("--answers", text)
                self.assertNotIn("AskUserQuestion", text)

    # Class pass, round 3 (sd:10821): a run predicts what a press will queue. The press picks the bundle a
    # Retry takes (`_retry_row`: the one that ran last, past a newer build cancelled before its claim), so a
    # check of the bundle the run guessed missed a questioned member. No run names a bundle now: a question
    # on any item of a repository holds every press there, and the deep run presses only items it filed.

    PRESSING = ("skills/sd-next/references/triage.md", "skills/sd-status/references/deep.md")

    def test_the_pressing_runs_are_the_ones_listed(self):
        """Read from the files: every reference that prescribes a press is held to the rules below."""
        found = tuple(sorted(path for path, text in all_references().items() if "`sd builds build N`" in text))
        self.assertEqual(found, tuple(sorted(self.PRESSING)))

    def test_no_run_predicts_which_bundle_a_press_takes(self):
        for path in self.PRESSING:
            text = all_references()[path]
            with self.subTest(path=path):
                self.assertNotIn("build_run", text)
                self.assertNotRegex(text, r"(?i)newest (one|assignment)")
                self.assertNotRegex(text, r"(?i)every member of the item's bundle")

    def test_a_question_holds_every_press_in_its_repository(self):
        """Triage and the fleet review read every item a Retry can take, so the hold needs no bundle."""
        for path in self.PRESSING[:2]:
            text = all_references()[path]
            with self.subTest(path=path):
                self.assertIn("The press, not this run, picks what a build queues", text)
                self.assertIn("holds every press in that repository", text)
                self.assertIn("planning, ready, blocked or parked", text)
                # No per-item skip stands in for the hold: a skipped item's sibling pressed it anyway.
                self.assertNotRegex(text, r"Skip an item with an open question note")

    def test_the_deep_run_presses_only_items_it_filed(self):
        """A new item has no bundle: its press queues it alone. An older item's build is triage's."""
        rule = reference("sd-status", "deep.md").split("## 6.", 1)[1]
        self.assertIn("only for an item this run filed", rule)
        self.assertNotIn("is only retried with", rule)

    def test_the_deep_run_holds_a_press_in_a_questioned_repository(self):
        """deep.md:69: a claim bundles a fresh row with the repository's other queued rows (`_bundle`)."""
        rule = reference("sd-status", "deep.md").split("## 6.", 1)[1]
        self.assertNotIn("queues that item alone", rule)
        self.assertIn("planning, ready, blocked or parked", rule)
        self.assertIn("holds every press in that repository", rule)

    # Class pass, round 6 (sd:10821): the hold reads a question's state at a moment that disagrees with its
    # answer's record. Every press that follows an answer, read from the files: deep step 6, triage step 4,
    # park review, fleet review step 6.

    def test_a_build_now_answer_is_not_held_by_its_own_question(self):
        """deep.md:70: the status is written before the decision note, so the answered question reads open."""
        rule = reference("sd-status", "deep.md").split("## 6.", 1)[1]
        self.assertIn("named by its note id, does not count", rule)
        self.assertIn("Read the hold now, not from an earlier read", rule)

    def test_a_held_build_now_sets_nothing_ready(self):
        """A ready item builds without a press, so a held answer leaves its item planned."""
        rule = reference("sd-status", "deep.md").split("## 6.", 1)[1]
        self.assertIn("Held: record the answer", rule)
        self.assertIn("never set it ready", rule)
        self.assertLess(rule.index("Held: record the answer"), rule.index("`sd task status N ready --if-revision"))

    def test_a_press_after_an_answer_reads_the_questions_again(self):
        """The read before the asking is older than the answers: an answered question would still hold."""
        triage = reference("sd-next", "triage.md")
        parts = {"triage step 4": triage.split("\n4. Ask\n", 1)[1].split("\n5. Report", 1)[0],
                 "park review": triage.split("## Park review\n", 1)[1]}
        for name, part in parts.items():
            with self.subTest(part=name):
                self.assertIn("read its open question notes again", part)

    def test_park_review_reads_the_whole_repository_before_a_press(self):
        """triage.md:51: park review skips step 1, where the step-0 hold reads its questions."""
        park = reference("sd-next", "triage.md").split("## Park review\n", 1)[1]
        self.assertIn("open question notes of every planning, ready, blocked or parked item", park)

    def test_a_routine_ruling_queues_no_build(self):
        """deep.md:65: a routine ruling built items the operator did not choose."""
        rule = reference("sd-status", "deep.md").split("## 6.", 1)[1]
        self.assertIn("A routine ruling never builds", rule)

def all_references() -> dict[str, str]:
    found = {f"skills/{skill}/references/{name}": reference(skill, name)
             for skill, files in PROMPTS.items() for name in files}
    found[SHARED_RELATIVE] = SHARED.read_text(encoding="utf-8")
    return found


#: The one copy of the decide-ask-record rules every operator run follows (sd:10800).
SHARED_RELATIVE = "skills/_shared/references/decide-ask-record.md"
SHARED = ROOT / SHARED_RELATIVE
#: What makes a question routine; only the shared block may say it.
ROUTINE = "money, risk, a standing ruling or scope"
#: Runs about one machine: their refs name the host, so two machines never share one.
MACHINE_RUNS = (("sd-next", "health.md"),)


class SharedDecideAskRecord(unittest.TestCase):
    """Each operator run names the shared block, a ref tag and a RESULT line (sd:10800)."""

    def test_the_shared_block_holds_the_rules(self):
        text = SHARED.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("# "))
        for phrase in (ROUTINE, "AskUserQuestion", "(Recommended)", "--answers", "veto table", "`Waive: <criterion>`",
                       "RESULT: filed <n>, built <n>, asked <n>"):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, text)

    def test_each_reference_names_the_block_a_ref_tag_and_a_result_line(self):
        for skill, files in PROMPTS.items():
            for name in files:
                text = reference(skill, name)
                with self.subTest(skill=skill, reference=name):
                    self.assertIn("references/decide-ask-record.md", text)
                    self.assertRegex(text, r"`--ref [a-z-]+(:<repo>|:<host>)?:<date>:<slug>`")
                    self.assertRegex(text, r"(?m)^End with .*`RESULT: ")
                    self.assertRegex(text, r"(?i)budget: about \d+ minutes")

    def test_each_citing_skill_ships_the_block(self):
        """Only a SKILL.md citation copies a shared file into the installed skill."""
        for skill in PROMPTS:
            with self.subTest(skill=skill):
                self.assertIn("references/decide-ask-record.md`", skill_text(skill))

    def test_a_machine_run_puts_its_host_in_the_tag(self):
        """Two machines' health checks file the same finding as two items (review of sd:10800)."""
        self.assertIn("`<host>`", SHARED.read_text(encoding="utf-8"))
        for skill, name in MACHINE_RUNS:
            with self.subTest(reference=name):
                text = reference(skill, name)
                self.assertIn("this run's base tag is `health` and its tag `health:<host>`", text)
                self.assertNotRegex(text, r"--ref health:<date>")

    def test_no_other_file_repeats_the_routine_definition(self):
        repeats = [str(path.relative_to(ROOT)) for path in sorted((ROOT / "skills").rglob("*.md"))
                   if path != SHARED and ROUTINE in path.read_text(encoding="utf-8")]
        self.assertEqual(repeats, [])


def prescribed_commands(text: str) -> list[str]:
    """Each `sd ...` or `sd-ship ...` command a reference prescribes, inline or fenced."""
    joined = text.replace("\\\n", " ")
    inline = re.findall(r"`((?:sd|sd-ship) [^`]+)`", joined)
    fenced = [line.strip() for block in re.findall(r"```bash\n(.*?)```", joined, re.S)
              for line in block.splitlines() if line.strip().startswith(("sd ", "sd-ship "))]
    return inline + fenced


def parse(command: str) -> tuple[str, list[str], list[str]]:
    """(tool, subcommand words, flags) of a prescribed command; placeholders are not words."""
    words = shlex.split(re.sub(r"<[^>]*>", "PLACEHOLDER", command))
    tool, rest = words[0], words[1:]
    if rest[:1] == ["-C"]:
        rest = rest[2:]
    verbs: list[str] = []
    for word in rest:
        if not re.fullmatch(r"[a-z][a-z-]*", word):
            break
        verbs.append(word)
    return tool, verbs, re.findall(r"(?<![\w-])--[a-z][a-z-]*", " ".join(rest))


class PrescribedCommandsMatchTheCli(unittest.TestCase):
    """The class three review rounds found: a reference prescribes a command the CLI refuses.

    Every instance is read from the references, not from a finding: each
    prescribed command is parsed and held against the tool's own --help.
    """

    @classmethod
    def setUpClass(cls) -> None:
        cls.scratch = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.scratch.cleanup)
        cls.helps: dict[tuple[str, ...], subprocess.CompletedProcess] = {}

    def help(self, tool: str, verbs: list[str]) -> subprocess.CompletedProcess:
        key = (tool, *verbs)
        if key not in self.helps:
            self.helps[key] = subprocess.run(
                [sys.executable, str(ROOT / "bin" / tool), *verbs, "--help"], capture_output=True,
                text=True, env=clean_environment(HOME=self.scratch.name), check=False)
        return self.helps[key]

    def test_each_command_names_a_real_verb_and_real_flags(self):
        seen = 0
        for path, text in all_references().items():
            for command in prescribed_commands(text):
                tool, verbs, flags = parse(command)
                with self.subTest(path=path, command=command):
                    seen += 1
                    answer = self.help(tool, verbs)
                    self.assertEqual(answer.returncode, 0, answer.stderr[-300:])
                    if [tool, *verbs[:1]] == ["sd", "db"]:
                        # `sd db VERB --help` prints the verbs' own usage, which names each verb
                        # but no verb's flags (sd:11278).
                        self.assertIn("Usage: sd db <verb>", answer.stderr)
                        self.assertRegex(answer.stderr, rf"(?<![\w-]){re.escape(verbs[1])}(?![\w-])")
                        continue
                    self.assertIn(" ".join([tool, *verbs]), answer.stdout.split("\n\n")[0].replace("\n", " "))
                    for flag in flags:
                        self.assertRegex(answer.stdout, rf"(?<![\w-]){re.escape(flag)}(?![\w-])")
        self.assertGreater(seen, 0)

    def test_each_command_carries_its_required_arguments(self):
        required = {
            ("sd", "builds", "build"): r"build (N|sd:N)\b",
            ("sd", "builds", "cancel"): r"cancel PLACEHOLDER",
            ("sd", "task", "note"): r"note N \S",
            ("sd", "task", "status"): r"status N \w+",
            ("sd", "task", "edit"): r"edit N --",
            # A run's follow-up reads every repo's tagged items in one window (sd:10800).
            ("sd", "store", "items"): (r"--(belongs-to PLACEHOLDER|here)"
                                       r"|^sd store items (--parked )?(--grep 'PLACEHOLDER:' )?--json$"
                                       # The weekly audit item lives in the system repo, not the reviewed one.
                                       r"|^sd store items --grep 'KISS audit and grill' --json$"),
            # A task filed with no priority is refused (sd:10800 class pass).
            ("sd", "task", "add"): r"--priority PLACEHOLDER .*--ref \S+ --body ",
            # Enqueue refuses a command that names no delivery claim (sd:11159); `--build` alone reads
            # each of those from the build and claims `--deliver`, and refuses beside them (sd:11280).
            ("sd-ship", "lane", "enqueue"): (r"--item N .*--title .*--body-file .*--expected-head \S+"
                                             r" --(deliver|associate-only)\b"
                                             r"|^sd-ship lane enqueue --build PLACEHOLDER$"),
            ("sd-ship", "lane", "retry"): r"retry N\b",
        }
        for path, text in all_references().items():
            for command in prescribed_commands(text):
                tool, verbs, _ = parse(command)
                pattern = required.get((tool, *verbs))
                if pattern is None:
                    continue
                with self.subTest(path=path, command=command):
                    self.assertRegex(re.sub(r"<[^>]*>", "PLACEHOLDER", command), pattern)

    def test_a_decision_note_carries_its_text(self):
        for path, text in all_references().items():
            for command in prescribed_commands(text):
                if "--kind decision" in command:
                    with self.subTest(path=path, command=command):
                        # Single quotes hold drafted text a double quote would run (sd:12338 review).
                        self.assertRegex(command, r"note N (\"<[^>]+>\"|'[^']*<[^>]+>[^']*') --kind decision")

    def test_the_unattended_run_s_texts_use_forms_its_shell_check_passes(self):
        """sd:15993: the morning run holds these texts, and its check refused every note in `$'...'` and
        `sd-ship -C <checkout> lane list`: it reads a command from its first word, and no `$'...'`."""
        shared = (ROOT / "skills/_shared/references/decide-ask-record.md").read_text(encoding="utf-8")
        for name, text in (("triage", reference("sd-next", "triage.md")), ("health", reference("sd-next", "health.md")),
                           ("decide-ask-record", shared), ("sd-next", skill_text("sd-next"))):
            with self.subTest(text=name):
                self.assertNotRegex(text, r"`[^`\n]* \$'[^`\n]*`|sd-ship -C <checkout> lane")
        [asked] = re.findall(r"(?ms)^```\n(sd task note N .*? --kind question)\n```$", shared)
        argv = subprocess.run(["bash", "-c", "printf '%s\\0' " + asked.split(" ", 4)[4]],
                              capture_output=True, text=True, check=True).stdout.split("\0")
        self.assertEqual(argv[0].splitlines(), ["<question>", "Option: <a> (Recommended)", "Option: <b>"])

    def test_no_reference_looks_a_ref_up_by_wildcard(self):
        """`sd store items --ref` matches one exact reference; `--grep` reads the body."""
        for path, text in all_references().items():
            with self.subTest(path=path):
                self.assertNotRegex(text, r":\*`")

    # Class pass (sd:10795): no reference predicts, from an earlier read, whether a write applies. The write
    # checks in its own transaction; the reference binds it to what was read and says what a refusal means.

    def test_no_reference_prefilters_a_build_press(self):
        """The press refuses an item it cannot build; a list read earlier says nothing by then."""
        for path, text in all_references().items():
            with self.subTest(path=path):
                self.assertNotRegex(text, r"(with no|unless a build is already) queued or running")
                if "sd builds build N`" in text:
                    self.assertIn("the press refuses", text)


def section(title: str) -> str:
    return SHARED.read_text(encoding="utf-8").split(f"## {title}\n", 1)[1].split("\n## ", 1)[0]


class LastRunLookup(unittest.TestCase):
    """Class pass (sd:10800): the lookup reached an item only through what its filing may not have written.

    Each instance is an item in a scratch store that one filter of the earlier lookups hid; the commands
    are read from the shared block and run, so the block cannot name a read that misses one.
    """

    FILL = {"<base>": "health", "<tag>": "health:hub", "<date>": "2026-11-20", "<slug>": "swap",
            "<title>": "swap is full", "<1-4>": "3", "<path>": "PLACEHOLDER"}

    @classmethod
    def setUpClass(cls) -> None:
        scratch = tempfile.TemporaryDirectory()
        cls.addClassCleanup(scratch.cleanup)
        cls.home = Path(scratch.name)
        cls.run_tool("sd", "db", "init")

    @classmethod
    def run_tool(cls, tool: str, *words: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(ROOT / "bin" / tool), *words], capture_output=True, text=True, check=False,
            env=clean_environment(HOME=str(cls.home), XDG_CONFIG_HOME=str(cls.home)))

    def filled(self, command: str) -> list[str]:
        for placeholder, value in self.FILL.items():
            command = command.replace(placeholder, value)
        self.assertNotRegex(command, r"<[^>]*>")
        return shlex.split(command)

    def add(self, title: str, ref: str, *more: str) -> int:
        done = self.run_tool("sd", "task", "add", title, "--no-repo", "--priority", "3", "--ref", ref, "--json", *more)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)["item"]["id"]

    def lookup(self) -> dict[int, str]:
        commands = [c for c in prescribed_commands(section("Open with the last run")) if c.startswith("sd store items")]
        self.assertGreater(len(commands), 0)
        found: dict[int, str] = {}
        for command in commands:
            answer = self.run_tool(*self.filled(command))
            self.assertEqual(answer.returncode, 0, answer.stderr)
            found.update({row["id"]: row["ref"] for row in json.loads(answer.stdout)})
        return found

    def test_the_lookup_reads_every_way_an_item_was_filed_or_hidden(self):
        cases = {
            "an open item filed before the host and body-line rules": self.add("low disk", "health:2026-11-25:low-disk"),
            "an open item whose body line was edited away": self.add("load", "health:hub:2026-11-24:load", "--body", "x"),
            "a parked item with no body line": self.add("fan", "health:hub:2026-09-01:fan"),
            "a parked item with its body line": self.add("temp", "health:hub:2026-09-02:temp", "--body",
                                                         "ref: health:hub:2026-09-02:temp"),
            "a done item past the list's week": self.add("swap", "health:hub:2026-10-01:swap", "--body",
                                                         "ref: health:hub:2026-10-01:swap"),
        }
        old = cases["a done item past the list's week"]
        self.assertEqual(self.run_tool("sd", "task", "status", str(old), "done", "--reason", "fixed").returncode, 0)
        store = sqlite3.connect(self.home / ".local" / "share" / "sd" / "sd.db")
        self.addCleanup(store.close)
        store.execute("UPDATE note SET timestamp = '2026-01-01T00:00:00+00:00' WHERE item = ?", (old,))
        for name in ("a parked item with no body line", "a parked item with its body line"):
            store.execute("UPDATE item SET status = 'parked', fields = json_set(COALESCE(fields, '{}'), '$.park', json_object('from', status, 'at', '2026-01-01T00:00:00+00:00')) WHERE id = ?", (cases[name],))
        store.commit()
        found = self.lookup()
        for name, item in cases.items():
            with self.subTest(case=name):
                self.assertIn(item, found)

    def test_the_filing_command_is_accepted_and_refuses_its_rerun(self):
        commands = [c for c in prescribed_commands(section("Tag what the run files")) if c.startswith("sd task add")]
        self.assertEqual(len(commands), 1, commands)
        words = [word for word in self.filled(commands[0]) if word != "PLACEHOLDER"]
        words = [word if word != "--belongs-to" else "--no-repo" for word in words]
        first = self.run_tool(*words)
        self.assertEqual(first.returncode, 0, first.stderr)
        again = self.run_tool(*words)
        self.assertEqual(again.returncode, 1)
        self.assertIn("already carries --ref health:hub:2026-11-20:swap", again.stderr)

    def test_the_lookup_drops_no_tagged_item_in_silence(self):
        """Each ref under the base tag gets a named place; none is filtered out unseen."""
        text = section("Open with the last run")
        for phrase in ("`host unknown`", "another host", "`unreadable ref`", "not as no previous run",
                       "older than a week"):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, text)
        self.assertNotIn("'<tag>:'", text)


class TakenUnasked(unittest.TestCase):
    """sd:15856: while `sd.auto` names `rule`, a session takes the option it recommends for a step that can be
    undone. Each test pins sentences, not a session's behaviour; the ask-class and the order of the steps are
    what the sentences must keep."""

    def decide(self) -> list[str]:
        text = SHARED.read_text(encoding="utf-8")
        return text.split("## Decide or ask\n", 1)[1].split("\n## ", 1)[0].strip().splitlines()

    def line(self, start: str) -> str:
        found = [line for line in self.decide() if line.startswith(start)]
        self.assertEqual(len(found), 1, f"decide-ask-record.md holds {len(found)} lines that start {start!r}")
        return found[0]

    def test_the_ask_class_is_named_whatever_the_setting(self):
        always = self.line("- These always ask, whatever the setting:")
        for member in ("a delete", "an irreversible action", "publishing outside managed repositories", "new spend",
                       "a security or privacy risk", "reversing a standing ruling",
                       "a scope two readings make different work"):
            with self.subTest(member=member):
                self.assertIn(member, always)
        taken = self.line("- While `sd config get sd.auto` names `rule`:")
        for bound in ("one command or one revert puts back all it changed",
                      "nothing it wrote left the managed repositories", "it reached no other person"):
            with self.subTest(bound=bound):
                self.assertIn(bound, taken)
        # The sentence that forbids a veto-after proposal stays; the next one names the class the key covers.
        self.assertIn("Do not replace required approval with a proposal that the user can veto afterward.\n"
                      "A step `sd.auto` covers needs no approval; `skills/_shared/references/decide-ask-record.md` "
                      "names that class and what always asks.\n", (ROOT / "WORKFLOW.md").read_text(encoding="utf-8"))

    def test_an_action_that_reaches_a_person_always_asks(self):
        person = self.line("- An action that reaches another person always asks too:")
        for member in ("a message sent or drafted to a person", "a post to a channel", "a page in a shared space",
                       "a review request", "a comment on someone's pull request or ticket"):
            with self.subTest(member=member):
                self.assertIn(member, person)

    def test_the_question_is_filed_before_the_step(self):
        take = self.line("- Take the option you recommend for such a step:")
        steps = [take.index(step) for step in ("file its question", "answer it at once", "do the step",
                                               "report it in one line")]
        self.assertEqual(steps, sorted(steps), "the question is filed and answered before the step runs")
        # In single quotes, as every drafted note: a double quote would run a command the `Undo:` text holds (sd:12338).
        self.assertIn("`sd task note N 'Taken unasked: <option>. Reason: <why>. Cost if wrong: <cost>. Undo: <command>' "
                      "--kind decision --answers <note>`", self.line("- Write the answer as"))
        # The five lines stand before the rule that asks every other question, in the design's order.
        lines = self.decide()
        order = [lines.index(self.line(start)) for start in (
            "- Rule each routine question yourself", "- While `sd config get sd.auto` names `rule`:",
            "- Take the option you recommend for such a step:", "- Write the answer as",
            "- These always ask, whatever the setting:", "- An action that reaches another person always asks too:",
            "- Ask the operator every other question.")]
        self.assertEqual(order, list(range(order[0], order[0] + 7)))
        self.assertEqual(self.line("- End the run with a veto table"),
                         "- End the run with a veto table of the routine rulings and the steps taken unasked: item, "
                         "ruling, reason. The operator vetoes a row by saying its item, or with Reverse on Decide.")
        skill = skill_text("sd-next")
        for sentence in (
                "4. Walk the waiting questions. Then start step 1 of Next steps yourself when "
                "`references/decide-ask-record.md` lets you take it, and say so; else stop.\n",
                "5. **Next steps**: a numbered list. Put the recommended step first and mark it. The operator "
                "redirects by number; with no word, the session takes step 1 when it can be undone. ",
                "- Never write anything but the question and decision notes of the walks above, a grill item's "
                "close, and what the step it takes unasked writes; "):
            with self.subTest(sentence=sentence[:40]):
                self.assertIn(sentence, skill)
        self.assertIn("carry out the ruling's `Undo:` line first", reference("sd-next", "triage.md"))

    def test_an_undo_runs_only_on_the_state_its_line_names(self):
        """sd:15856: the ruling, with its `Undo:`, is recorded before the step, so a stop between the two leaves an
        Undo for a change nobody made. The shared rule and triage's reversal both check the state first."""
        triage = [line for line in reference("sd-next", "triage.md").splitlines()
                  if "carry out the ruling's `Undo:` line first" in line]
        self.assertEqual(len(triage), 1)
        for name, text in (("decide-ask-record.md", self.line("- Write the answer as")), ("triage.md", triage[0])):
            for clause in ("check that the state its line names is the state now",
                           "the step never ran or something changed it since",
                           "note that on the item and skip the Undo"):
                with self.subTest(name=name, clause=clause):
                    self.assertIn(clause, text)

    def test_an_unattended_run_files_and_does_not_take(self):
        """The line for a run with no operator stays as it was, after the lines that let a session take a step:
        such a run files the question, answers none, and so takes no step."""
        lines = self.decide()
        alone = self.line("- With no operator present,")
        self.assertEqual(alone, "- With no operator present, file each question and skip the asking; it waits on "
                                "the dashboard.")
        self.assertGreater(lines.index(alone), lines.index(self.line("- Take the option you recommend")))


class RunsNobodyTyped(unittest.TestCase):
    """sd:15857, sd:15859: the collection the Stop hook starts, and a run with no operator. Each test pins
    sentences, not a session's behaviour."""

    def test_the_unprompted_collection_files_and_asks_nothing(self):
        """`bin/sd-session-threads` sends a session to this section. It files each thread and question and asks
        none; a session that stops halfway files the rest on a rerun, since the same ref refuses."""
        text = reference("sd-next", "open-threads.md")
        self.assertEqual(text.count("\n## Unprompted\n"), 1)
        section = text.split("\n## Unprompted\n", 1)[1]
        for phrase in ("`bin/sd-session-threads`", "while `sd.auto` names `threads`", "Skip step 0",
                       "file each other question and do not ask it", "the same ref refuses and names the item",
                       "Budget: about 5 minutes"):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, section)

    def test_a_run_with_no_operator_files_and_lists_what_needs_a_session(self):
        """sd:15859: the morning run reads triage and machine health with no operator and holds no lane or review
        tool. Each text says so once: file and answer none, no lane retry and no adjudication, and a named table."""
        for name in ("triage.md", "health.md"):
            with self.subTest(reference=name):
                lines = [line for line in reference("sd-next", name).splitlines()
                         if line.startswith("With no operator present")]
                self.assertEqual(len(lines), 1, f"{name} holds {len(lines)} lines for a run with no operator")
                for phrase in ("file each question as that file says and answer none",
                               "run no lane retry and no adjudication", "the exact next action",
                               'under "needs a session"'):
                    with self.subTest(phrase=phrase):
                        self.assertIn(phrase, lines[0])


if __name__ == "__main__":
    unittest.main()
