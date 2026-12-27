"""The lane rules the operator prompt carried live once in the sd-ship skill.

The prompt's 'Commits and merges', 'Merge lane' and 'Review rounds' sections,
and the lane lines of 'Parallel work', held the shipping rules; they moved into `skills/sd-ship` so the prompt can cut them. Each
phrase below is a moved rule's own words: one that is missing was dropped,
one that appears twice drifts in two places.
"""

from __future__ import annotations

import ast
import pathlib
import re
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
SKILL_DIR = REPO_ROOT / "skills" / "sd-ship"
RULES = SKILL_DIR / "references" / "lane-rules.md"
TEAMMATE = REPO_ROOT / "lib" / "sd_db" / "teammate.py"

MOVED = {
    "runner_merge": "never prose; set it with `sd db repo runner-merge <path> manual|auto`",
    "prepare then merge": "say which PR merged and at which commit",
    "second-PR reasons": "A second PR needs one of three reasons",
    "non-urgent file waits": "A non-urgent item touching a file a lane branch changes waits for the next bundle",
    "beat --reason": "`sd builds beat --start` refuses a second open branch for a repo",
    "blocking finding": "A review finding blocks only when it names a concrete failing input",
    "round 3": "At round 3, builder and lane rounds counted together",
    "follow-up tracking": "Note each follow-up on the PR and track it as an sd item",
    "rebuttals": "Reject a finding with a checkable reason, in the Status or PR thread",
    "Actions CI off": "Actions CI is off (billing); never re-enable it",
    "Dependabot": "Land Dependabot PRs through `sd-ship`",
    "shift left": "Shift failures left: each builder merges `origin/main` and reports",
    "lane enqueue and watch": "then keep one background `sd-ship lane watch",
    "build watch": "Keep one background watch on every build you own",
    "Copilot": "Request Copilot only on a PR the operator names",
    "gate counting": "Count gates with `sd gate status --json`",
    "builder merge-main": "Before a builder merges main, stop every queued ship for that item",
    "builder models": "Run mechanical builder work on Sonnet",
    "suite runs": "Run a suite as the gate does, `make test SUITE=<name>`",
    "pending approval": "Pause a scheduled job, or hold its merge, while an approval it depends on is pending",
    # The prompt's 'Review rounds' and three lane-only 'Parallel work' lines (sd:15077).
    "failure table": "gets a failure table (step, state moved, failure, recovery, test)",
    "property test": "New validation code carries a property test over extreme values",
    "only add commits": "After a review pass, only add commits; never amend, rebase or squash",
    "class finding": "A fix covers the reported instance; a class finding becomes one follow-up item",
    "split a PR": "Split a PR the table shows does too much; cite a deferred advisory in later rounds",
    "one bundle branch": "One open bundle branch per repo takes every ready item, filed item and builder",
    "claim when picked": "Set an item in_progress when you pick it for a bundle or builder",
    "no auto-retry": "Never auto-retry a ship on a locked repo or use `sd-ship --wait` outside the lane",
}


def skill_text() -> str:
    return "\n".join(path.read_text(encoding="utf-8") for path in sorted(SKILL_DIR.rglob("*.md")))


class MovedLaneRules(unittest.TestCase):
    def test_each_moved_rule_appears_once_under_the_skill(self) -> None:
        text = skill_text()
        counts = {rule: text.count(phrase) for rule, phrase in MOVED.items()}
        self.assertEqual({rule: n for rule, n in counts.items() if n != 1}, {})

    def test_the_skill_links_the_file_that_holds_them(self) -> None:
        skill = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
        self.assertTrue("`skills/sd-ship/references/lane-rules.md`" in skill, "SKILL.md links no lane-rules reference")

    def test_the_lead_rule_names_auto_and_the_three_waits(self) -> None:
        """sd:15858. A lead enqueues unasked only under `sd.auto` `enqueue` and `repo.runner_merge` `auto`, with a
        pass at the head; the rule names what waits, and gives the lead no review request and no model-run ship."""
        rules = RULES.read_text(encoding="utf-8").splitlines()
        found = [line for line in rules if line.startswith("- A lead enqueues its build with no word from the operator")]
        self.assertEqual(len(found), 1, "lane-rules.md holds no lead enqueue rule, or two")
        rule, waits = found[0], rules[rules.index(found[0]) + 1]
        for phrase in ("while `sd.auto` names `enqueue` and `repo.runner_merge` is `auto`",
                       "Its review passed at the head and the touched suites passed first.",
                       "the fix head of a one-round branch whose first round blocked",
                       "a head whose review blocked and whose blockers are all ruled"):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, rule)
        self.assertNotIn("manual", rule, "the rule that lets a lead enqueue names `auto` alone")
        self.assertEqual(waits, "- It waits for the operator in three cases. The setting is `manual`, has no row or does "
                                "not read. A member that names a `docs/work` design has no failure table. A blocker or a question is open "
                                "on a member.")
        self.assertTrue(rules[rules.index(waits) + 1].startswith("- Request Copilot only on a PR the operator names"),
                        "a review request reaches a person: that line stays, right after the lead rule")
        front = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8").split("---")[1]
        self.assertIn("disable-model-invocation: true", front)

    def test_the_second_branch_reasons_are_the_ones_beat_takes(self) -> None:
        """Review of build/sd-4455: the rules named `--reason p1`, which beat refuses, and a P1 item, while
        priority grants no branch; the reasons are teammate.SECOND_BRANCH, the urgent mark the third."""
        source = TEAMMATE.read_text(encoding="utf-8")
        taken = ast.literal_eval(re.search(r"^SECOND_BRANCH = (\(.*\))$", source, re.MULTILINE).group(1))
        rules = RULES.read_text(encoding="utf-8")
        named = re.search(r"`--reason ([a-z0-9|-]+)`", rules).group(1).split("|")
        self.assertEqual(named, list(taken))
        self.assertEqual(re.findall(r"\bP1\b", rules), [], "a priority grants no second branch")

    def test_a_restarted_item_watch_leaves_out_the_item_that_failed(self) -> None:
        """Review of build/sd-4455: a watch restarted on every lane item ends again at its first read of the entry
        that failed, so it names the items still pending, the failed one only once it is queued again."""
        rules = RULES.read_text(encoding="utf-8")
        for phrase, want in (("for all your lane items", False), ("naming the items still pending", True),
                             ("once it is queued again", True)):
            self.assertEqual(phrase in rules, want, phrase)

    def test_the_watch_rule_restarts_on_the_exits_a_watch_has(self) -> None:
        """Review of build/sd-4455, round 2: a watch prints no `ok: true` on any exit, as it never reaches
        `succeed`, so "restart on an exit without `ok: true`" restarted it after a failure too; `--mine`, which
        reports what ended before it started, then exits 1 again at once. The rule names the exits a watch has."""
        watch = (REPO_ROOT / "lib" / "sd_pack" / "sd_lane_watch.py").read_text(encoding="utf-8")
        self.assertNotIn("succeed", watch, "a watch prints `ok: true` now; the restart rule may name it")
        bullets = [line for line in RULES.read_text(encoding="utf-8").splitlines() if MOVED["lane enqueue and watch"] in line]
        self.assertEqual(len(bullets), 1)
        self.assertNotIn("`ok: true`", bullets[0])
        for phrase in ("exits 0 once every one merged", "1 at the first end that is not a delivered merge",
                       "`ok: false`", "After exit 1"):
            self.assertIn(phrase, bullets[0])
        self.assertIn("exits 1 again at once", bullets[0].split("`--mine`", 1)[1])

    def test_the_build_watch_rule_names_the_watch_that_waits_on_a_teammate_build(self) -> None:
        """sd:14993: the rule named no command, so the lane watch above it was used; that one does not wait on a
        teammate build (`WatchMine.test_no_lane_watch_waits_on_a_running_teammate_build` of test_sd_lane)."""
        rule = next(line for line in RULES.read_text(encoding="utf-8").splitlines() if MOVED["build watch"] in line)
        self.assertIn(MOVED["build watch"] + ", `sd builds watch --item N`", rule)
        self.assertIn("Never use `sd-ship lane watch` for a teammate build", rule)


    def test_the_copilot_rule_lets_a_stale_review_be_requested_again(self) -> None:
        """sd:14992: "never again after a push" forbade the one explicit request a merge asks for once a fix
        commit leaves the requested review stale (`copilot_review_stale`, interface.md's `--copilot-review
        request`); the rule names that request and the adapter's cap instead."""
        bullet = next(line for line in RULES.read_text(encoding="utf-8").splitlines()
                      if "Request Copilot only" in line)
        self.assertNotIn("never again after a push", bullet)
        for phrase in ("`copilot_review_stale`", "`--copilot-review request`"):
            self.assertIn(phrase, bullet)
        sources = (REPO_ROOT / "lib" / "sd_pack" / "sd_ship_cli_copilot.py").read_text(encoding="utf-8")
        self.assertIn('code="copilot_review_stale"', sources)


if __name__ == "__main__":
    unittest.main()
