"""Each `.claude/rules/*.md` `paths:` glob matches a tracked file (sd:13835).

A rule loads only for its `paths:`. sd:11310 moved `bin/sd_research*.py` to
`lib/sd_pack/`, and publication.md still named the old place, so the rule
stopped loading for the files it governs, and nothing said so.
"""

from __future__ import annotations

import pathlib
import subprocess
import unittest

from tests.clean_env import clean_environment

ROOT = pathlib.Path(__file__).resolve().parents[1]


def globs(text: str) -> list[str]:
    """The `paths:` entries of a rule's front matter, unquoted."""
    lines = text.splitlines()
    if not lines or lines[0] != "---":
        return []
    found, inside = [], False
    for line in lines[1:]:
        if line == "---":
            break
        if line.startswith("paths:"):
            inside = True
        elif inside and line.lstrip().startswith("- "):
            found.append(line.lstrip()[2:].strip().strip('"'))
        else:
            inside = False
    return found


class RulePaths(unittest.TestCase):
    def test_the_front_matter_reader_finds_each_glob(self):
        self.assertEqual(globs('---\npaths:\n  - "a/**"\n  - "b.py"\n---\n# x\n- "c"\n'), ["a/**", "b.py"])
        self.assertEqual(globs("# no front matter\n"), [])

    def test_every_rule_glob_matches_a_tracked_file(self):
        rules = sorted((ROOT / ".claude" / "rules").glob("*.md"))
        self.assertTrue(rules)
        for rule in rules:
            for glob in globs(rule.read_text(encoding="utf-8")):
                with self.subTest(rule=rule.name, glob=glob):
                    listed = subprocess.run(["git", "ls-files", "-z", "--deduplicate", "--", f":(glob){glob}"], cwd=ROOT,
                                            capture_output=True, text=True, env=clean_environment(),
                                            timeout=60, check=True).stdout
                    self.assertTrue(listed.strip("\0"), f"{rule.name}: {glob} matches no tracked file")


if __name__ == "__main__":
    unittest.main()
