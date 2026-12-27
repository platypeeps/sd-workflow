"""One word per thing in the build flow (pack sd:11274).

`WORKFLOW.md` § Glossary names the words. A retired word may stay in three
places only: the glossary's own line that retires it, a migration file (it
renames the old name, so it must say it), and a mypy error code.
"""

# A builder runs this shape check before its report, not the lane gate first (sd:15149).
# select-tests: always-run

import re
import subprocess
import unittest
from pathlib import Path

from tests.clean_env import clean_environment

ROOT = Path(__file__).resolve().parent.parent
RETIRED = r"\b(" + "assign" + r"ments?|build press(es)?)\b"
SCOPE = ("bin", "lib", "dashboard", "skills", "WORKFLOW.md", "README.md",
         "docs/sd-db-reference.md", "docs/configuration.md", "docs/current-architecture.md",
         "docs/installation.md", "docs/providers.md", "docs/tasks.md")
#: The glossary line that retires the words, and mypy's own error code.
ALLOWED = (re.compile(r"^Retired words: "), re.compile(r"type: ?ignore\[[a-z-]+\]"))


def hits() -> list[str]:
    found = subprocess.run(["git", "grep", "-n", "-I", "-i", "-P", RETIRED, "--", *SCOPE,
                            ":!lib/sd_db/schema/*.sql"],
                           cwd=ROOT, capture_output=True, text=True, check=False,
                           env=clean_environment())
    if found.returncode not in (0, 1):
        raise AssertionError(found.stderr)
    return [line for line in found.stdout.splitlines()
            if not any(allowed.search(line.split(":", 2)[2]) for allowed in ALLOWED)]


class TheVocabulary(unittest.TestCase):
    def test_no_retired_word_outside_the_glossary_and_the_migrations(self):
        self.assertEqual(hits(), [])

    def test_the_glossary_names_each_word(self):
        text = (ROOT / "WORKFLOW.md").read_text(encoding="utf-8")
        glossary = text[text.index("## Glossary"):text.index("## Two flows, one spine")]
        for word in ("item", "build", "bundle", "run", "lane", "lane entry"):
            self.assertRegex(glossary, rf"\n\| {word} \|", word)
        self.assertEqual(len(re.findall(r"^Retired words: ", glossary, re.M)), 1)

    def test_the_cli_names_the_build_group(self):
        source = (ROOT / "lib" / "sd_pack" / "sd_operations.py").read_text(encoding="utf-8")
        self.assertIn('"builds"', source)


if __name__ == "__main__":
    unittest.main()
