"""The lane rules the operator prompt carried live once in the sd-ship skill.

The prompt's 'Commits and merges' and 'Merge lane' sections held the shipping
rules; they moved into `skills/sd-ship` so the prompt can cut them. Each
phrase below is a moved rule's own words: one that is missing was dropped,
one that appears twice drifts in two places.
"""

from __future__ import annotations

import pathlib
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
SKILL_DIR = REPO_ROOT / "skills" / "sd-ship"

MOVED = {
    "runner_merge": "never prose; set it with `sd-db repo runner-merge <path> manual|auto`",
    "prepare then merge": "say which PR merged and at which commit",
    "second-PR reasons": "A second PR needs one of three reasons",
    "non-P1 file waits": "A non-P1 item touching a file a lane branch changes waits for the next bundle",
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


if __name__ == "__main__":
    unittest.main()
