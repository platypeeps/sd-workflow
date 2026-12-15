"""No two skills answer the same phrase, each says what it is not for (sd:11298),
and a table of prompts routes to the skill each names (sd:13231).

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


#: Words too common to tell one skill from another.
STOPWORDS = frozenset("""a an and any are as at be by do does each every for from has have how i in into is it its
me my no not of on one or our run runs so that the their them then this to up use used user users wants was we
what when where which who whose will with without you your""".split())

#: sd:13231. Prompts a session might type, the skill each must route to (None: no pack skill), and a near
#: miss it must not route to. Every shipped skill needs a row, so a new skill lands with its own cases.
ROUTES = (
    ("run the checks and the linters for this repository", "sd-check", "sd-review"),
    ("run the tests and lint entrypoints here", "sd-check", "sd-next"),
    ("fact-check the claims in my draft", "sd-fact-check", "sd-research"),
    ("audit each claim in this post against evidence", "sd-fact-check", "sd-humanizer"),
    ("write a handoff packet so a killed session can restart", "sd-handoff", None),
    ("remove the AI-written signs from this prose", "sd-humanizer", "sd-fact-check"),
    ("what next", "sd-next", "sd-status"),
    ("status across all repos", "sd-next", "sd-status"),
    ("grill", "sd-next", None),
    ("deep multi-source research on a question, as a written brief", "sd-research", "sd-fact-check"),
    ("review my research repos", "sd-research-repo", "sd-review"),
    ("render the provenance blocks of a research repo document", "sd-research-repo", "sd-research"),
    ("review the current diff with local providers", "sd-review", "sd-research-repo"),
    ("take this verified branch to a merged pull request", "sd-ship", "sd-review"),
    ("is anything wrong in the repository I am standing in", "sd-status", "sd-next"),
    ("what is pending in this repository, with protection gaps", "sd-status", "sd-next"),
    ("book a table for dinner", None, "sd-ship"),
)


def words(text: str) -> set[str]:
    """Content words, lowercased, a plural `s` dropped: the same spelling for a prompt and a description."""
    found = set()
    for word in re.findall(r"[a-z0-9]+(?:-[a-z0-9]+)*", text.lower()):
        if word not in STOPWORDS:
            found.add(word[:-1] if len(word) > 3 and word.endswith("s") and not word.endswith("ss") else word)
    return found


def route(prompt: str, found: dict[str, str]) -> str | None:
    """The skill `prompt` routes to, by its description alone; None for no clear owner.

    Deterministic: a quoted trigger the prompt holds wins outright, longest first; otherwise each skill scores
    the prompt's words its description's use part shares, less those only its `Not for` part names, and the
    single top score above zero wins. A tie answers None: two descriptions that overlap fail their rows.
    """
    text = " ".join(prompt.lower().split())
    quoted = sorted(((len(phrase), skill) for skill, description in found.items()
                     for phrase in claimed(description) if re.search(rf"(?<![a-z]){re.escape(phrase)}(?![a-z])", text)),
                    reverse=True)
    if quoted:
        return quoted[0][1] if len(quoted) == 1 or quoted[0][0] != quoted[1][0] else None
    asked, scores = words(prompt), {}
    for skill, description in found.items():
        use, _sep, refused = description.partition("Not for")
        positive = words(use) | words(skill.removeprefix("sd-"))
        scores[skill] = len(asked & positive) - len(asked & (words(refused) - positive))
    best = max(scores.values(), default=0)
    top = [skill for skill, score in scores.items() if score == best]
    return top[0] if best > 0 and len(top) == 1 else None


class SkillRoutes(unittest.TestCase):
    """sd:13231: which skill a prompt routes to, checked against each shipped description in make check."""

    def test_each_prompt_routes_to_its_skill_and_not_its_near_miss(self) -> None:
        found = descriptions()
        for prompt, expected, near_miss in ROUTES:
            with self.subTest(prompt=prompt):
                chosen = route(prompt, found)
                self.assertEqual(chosen, expected)
                self.assertNotEqual(chosen, near_miss)

    def test_every_shipped_skill_has_a_row(self) -> None:
        self.assertEqual(sorted(set(descriptions()) - {expected for _prompt, expected, _near in ROUTES}), [])

    def test_each_row_names_a_shipped_skill(self) -> None:
        shipped = set(descriptions()) | {None}
        for prompt, expected, near_miss in ROUTES:
            with self.subTest(prompt=prompt):
                self.assertIn(expected, shipped)
                self.assertIn(near_miss, shipped)
                self.assertNotEqual(expected, near_miss)

    def test_the_router_answers_none_for_a_tie_and_for_nothing_shared(self) -> None:
        found = {"sd-one": "Use for apples. Not for pears.", "sd-two": "Use for apples. Not for plums."}
        self.assertIsNone(route("apples", found))
        self.assertIsNone(route("", found))
        self.assertIsNone(route("ünïcödé <b>markup</b>\nnewline", found))
        self.assertEqual(route("plums", {**found, "sd-two": "Use for plums."}), "sd-two")
        self.assertIsNone(route("pears", found), "a word only a Not-for part names routes nowhere")


if __name__ == "__main__":
    unittest.main()
