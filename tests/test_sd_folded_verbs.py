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
import tempfile
import unittest
from unittest import mock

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


class TheDirectory(unittest.TestCase):
    """Review of build/sd-3780: `sd -C A VERB -C B` acted on B, outside the checkout an allow rule named."""

    def test_a_second_directory_is_refused_for_every_verb(self) -> None:
        with tempfile.TemporaryDirectory() as other:
            for verb in FOLDED:
                for argv in ((str(BIN / "sd"), "-C", str(REPO_ROOT), verb, "-C", other),
                             (str(BIN / "sd"), f"-C{REPO_ROOT}", verb, "-C", other),
                             (str(BIN / f"sd-{verb}"), "-C", str(REPO_ROOT), "-C", other)):
                    with self.subTest(argv=argv[1:]):
                        done = run(*argv)
                        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
                        self.assertIn("-C given twice", done.stderr)


def _sd_main():
    for folder in (BIN, REPO_ROOT / "lib" / "sd_pack"):
        if str(folder) not in sys.path:
            sys.path.append(str(folder))
    import sd_main

    return sd_main


class TheFollow(unittest.TestCase):
    """`sd note` keeps the follow it had as an `sd` group (sd:4748); no other folded verb gains one.

    Review of build/sd-3780, round 3: armed for all six, a hub that refused each of `sd status`'s
    reads started a failed follow per read. The old `sd-status` armed none, and neither does the verb.
    """

    def test_only_note_arms_the_follow_and_the_rerun_names_no_directory(self) -> None:
        sd_main = _sd_main()
        import sd_lib

        for verb in FOLDED:
            module, entry = sd_main.FOLDED_VERBS[verb][:2]
            seen = {}

            def record(argv, *_rest, seen=seen, **_named):
                seen.update(armed=sd_lib.on_mismatch, argv=list(sys.argv), passed=list(argv))
                return 0

            with self.subTest(verb=verb), \
                    mock.patch.object(__import__(module), entry, record), \
                    mock.patch.object(sd_lib, "on_mismatch", None), \
                    mock.patch.object(sys, "argv", ["sd", "-C", "tests", verb, "--json"]):
                self.assertEqual(sd_main.main(), 0)
                self.assertIs(seen["armed"], sd_main.follow_and_rerun if verb == "note" else None)
                # DIR reaches the verb's parser as typed: it alone checks and enters it.
                self.assertEqual(seen["passed"], ["-C", "tests", "--json"])
                # A follow re-runs `sys.argv` from DIR, so note's re-run names none; no other verb re-runs.
                self.assertEqual(seen["argv"], ["sd", verb, "--json"] if verb == "note"
                                 else ["sd", "-C", "tests", verb, "--json"])


#: Arguments each verb parses cleanly, so a run reaches the directory check.
MINIMAL = {"note": ("list", "1"), "rules": ("--for", "README.md"), "size-report": (), "pr-state": (),
           "skill-adopt": ("-",), "status": ()}


class TheDirectoryAsTyped(unittest.TestCase):
    """Review of build/sd-3780, round 3: `sd` made DIR absolute before the check, which collapsed
    `..` (so `-C /approved/../other` passed) and read `~` as a folder named `~`."""

    def test_a_parent_step_is_refused_for_every_verb(self) -> None:
        for verb in FOLDED:
            for directory in (f"{REPO_ROOT}/tests/..", "tests/../lib", ".."):
                with self.subTest(verb=verb, directory=directory):
                    done = run(str(BIN / "sd"), "-C", directory, verb, *MINIMAL[verb])
                    self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
                    self.assertIn("'..' is not allowed, name the directory", done.stderr)

    def test_a_home_relative_directory_is_expanded_once(self) -> None:
        plain = run(str(BIN / "sd"), "rules", "--for", "README.md", "--json")
        home = subprocess.run([sys.executable, str(BIN / "sd"), "-C", "~", "rules", "--for", "README.md", "--json"],
                              cwd=REPO_ROOT / "tests", text=True, capture_output=True, timeout=120,
                              env=clean_environment(HOME=str(REPO_ROOT)))
        self.assertEqual((home.returncode, home.stdout), (0, plain.stdout), home.stderr)

    def test_an_empty_directory_is_refused(self) -> None:
        done = run(str(BIN / "sd"), "-C", "", "status")
        self.assertEqual(done.returncode, 2)
        self.assertIn("-C: expected a directory", done.stderr)


if __name__ == "__main__":
    unittest.main()
