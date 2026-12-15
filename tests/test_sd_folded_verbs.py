"""The utility commands are `sd` verbs; the old `sd-*` names are thin shims (sd:13597).

`sd note`, `sd rules`, `sd size-report`, `sd pr-state`, `sd skill-adopt` and
`sd status` print what `sd-note`, `sd-rules`, `sd-size-report`,
`sd-pr-state`, `sd-skill-adopt` and `sd-status` print; each old name only
runs `sd` with its verb, until every caller moves.
"""

from __future__ import annotations

import pathlib
import subprocess
import sys
import unittest

from tests.clean_env import clean_environment

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
BIN = REPO_ROOT / "bin"
FOLDED = ("note", "rules", "size-report", "pr-state", "skill-adopt", "status")


def run(*argv: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, *argv], cwd=REPO_ROOT, text=True, capture_output=True,
                          timeout=120, env=clean_environment())


class TheFoldedVerbs(unittest.TestCase):
    def test_each_verb_prints_the_old_commands_help(self) -> None:
        for verb in FOLDED:
            with self.subTest(verb=verb):
                folded = run(str(BIN / "sd"), verb, "--help")
                old = run(str(BIN / f"sd-{verb}"), "--help")
                self.assertEqual(folded.returncode, 0, folded.stderr)
                self.assertEqual(folded.stdout, old.stdout)
                self.assertTrue(folded.stdout.startswith(f"usage: sd-{verb}"), folded.stdout[:80])

    def test_each_old_name_is_a_shim_that_runs_sd(self) -> None:
        for verb in FOLDED:
            with self.subTest(verb=verb):
                text = (BIN / f"sd-{verb}").read_text()
                self.assertLess(len(text.splitlines()), 15, f"bin/sd-{verb} holds code, not a shim")
                self.assertIn(f'"{verb}"', text)

    def test_a_verb_runs_with_its_arguments(self) -> None:
        folded = run(str(BIN / "sd"), "rules", "--for", "README.md", "--json")
        old = run(str(BIN / "sd-rules"), "--for", "README.md", "--json")
        self.assertEqual((folded.returncode, folded.stdout), (0, old.stdout))

    def test_a_usage_error_keeps_its_exit_code(self) -> None:
        folded = run(str(BIN / "sd"), "pr-state", "--limit", "0")
        self.assertEqual(folded.returncode, 2)
        self.assertIn("sd-pr-state: error: --limit takes a positive number", folded.stderr)


if __name__ == "__main__":
    unittest.main()
