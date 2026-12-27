"""Live rules and docs state the reason, not an item number or a dated ruling.

A reader outside the workflow database cannot follow `(sd:5617)` or
`(operator 2026-11-04)`; citations stay in `docs/work` and commit messages.
"""

# This module reads the whole tree in under 5 s, so no changed-files fast
# path may narrow it away (sd:12838).
# select-tests: always-run

from __future__ import annotations

import re
import subprocess
import unittest
from pathlib import Path

from tests.clean_env import clean_environment

REPO_ROOT = Path(__file__).resolve().parents[1]
#: Help (`dashboard/sd_dashboard/v2/help.md`) and the site pages that took its reference sections cite the
#: item behind a line on purpose: they are the operator's map, read beside the database.
SCOPE = ("skills", "agents", "WORKFLOW.md", "README.md")
CITATION = re.compile(r"\(sd:[0-9]+|operator 20[0-9]{2}-")


def citations(text: str) -> list[str]:
    return [line for line in text.splitlines() if CITATION.search(line)]


class LiveDocsCiteNoItems(unittest.TestCase):
    def test_the_pattern_finds_each_citation_form(self) -> None:
        for line in ("the rule (sd:5617).", "a ruling (operator 2026-11-04)", "(sd:1, sd:2)"):
            self.assertEqual(citations(line), [line])
        self.assertEqual(citations("a `Closes: sd:42` trailer, sd:<n> in prose"), [])

    def test_no_live_doc_cites_an_item_or_a_dated_ruling(self) -> None:
        # ls-files-form: plain -- each tracked doc path once, to read its text
        listed = subprocess.run(["git", "ls-files", "-z", "--", *SCOPE], cwd=REPO_ROOT, check=True,
                                capture_output=True, env=clean_environment()).stdout.decode().split("\0")
        found = {}
        for name in filter(None, listed):
            path = REPO_ROOT / name
            if path.suffix == ".md" and path.is_file():
                hits = citations(path.read_text(encoding="utf-8"))
                if hits:
                    found[name] = hits
        self.assertEqual(found, {})


if __name__ == "__main__":
    unittest.main()
