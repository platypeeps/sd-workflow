"""No two skills answer the same phrase, and each says what it is not for (sd:11298).

A session picks a skill by its front-matter description. A quoted phrase there
is a trigger the skill claims: `help_screen.described` reads them the same way.
A newcomer audit found plain "status" always running sd-next, "ship it"
running Claude Code's own `/ship`, which pushes outside the lane, and
"health check" sitting beside sd-check.
"""

from __future__ import annotations

import collections
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

#: Phrases that name another surface: a sibling skill (`sd-check`, `sd-review`, `sd-ship`, `sd-status`) or a
#: Claude Code built-in (`/review`, `/code-review`, `/ship`). A description that claims one steals that surface's ask.
TAKEN = {"status", "check", "health check", "review", "code review", "ship", "ship it"}


def descriptions() -> dict[str, str]:
    found = {}
    for path in sorted((ROOT / "skills").glob("*/SKILL.md")):
        head = re.search(r"\A---\n(.*?)\n---", path.read_text(encoding="utf-8"), re.S)
        line = re.search(r"^description: (.*)$", head.group(1) if head else "", re.M)
        found[path.parent.name] = line.group(1) if line else ""
    return found


def claimed(description: str) -> list[str]:
    return [" ".join(phrase.lower().split()) for phrase in re.findall(r'"([^"]+)"', description)]


class SkillTriggers(unittest.TestCase):
    def test_the_descriptions_are_found(self) -> None:
        self.assertGreater(len(descriptions()), 1)

    def test_no_two_skills_claim_one_phrase(self) -> None:
        owners = collections.defaultdict(set)
        for skill, description in descriptions().items():
            for phrase in claimed(description):
                owners[phrase].add(skill)
        self.assertEqual({phrase: sorted(skills) for phrase, skills in owners.items() if len(skills) > 1}, {})

    def test_no_skill_claims_another_surfaces_phrase(self) -> None:
        for skill, description in descriptions().items():
            with self.subTest(skill=skill):
                self.assertEqual(sorted(set(claimed(description)) & TAKEN), [])

    def test_each_description_says_what_it_is_not_for(self) -> None:
        for skill, description in descriptions().items():
            with self.subTest(skill=skill):
                self.assertRegex(description, r"\bNot for\b")

    def test_the_readme_maps_each_skill_to_what_it_answers(self) -> None:
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("\n### Which skill answers what\n", readme)
        table = readme.split("\n### Which skill answers what\n", 1)[1].split("\n#", 1)[0]
        for skill in descriptions():
            with self.subTest(skill=skill):
                self.assertRegex(table, rf"(?m)^\| `/?{skill}` \|", "no row in README's skill table")


if __name__ == "__main__":
    unittest.main()
