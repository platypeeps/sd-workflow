"""The utility commands are `sd` verbs; the old `sd-*` names are thin shims (sd:13597).

`sd note`, `sd rules`, `sd size-report`, `sd pr-state` and `sd status` print
what `sd-rules`, `sd-size-report`, `sd-pr-state` and `sd-status` print; each
old name only runs `sd` with its verb, until every caller moves. `note`'s old
name is gone (sd:12589). `skill-adopt` runs from the skills plugin, so
`tests/test_plugin_verbs.py` holds it (sd:16812).
"""

from __future__ import annotations

import argparse
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from tests.clean_env import clean_environment

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
BIN = REPO_ROOT / "bin"
#: The entry of each verb's module that is not `main`.
ENTRIES = {"rules": "run_rules_for", "size-report": "run_size_report"}
FOLDED = ("note", "rules", "size-report", "pr-state", "status")
#: The verbs whose old name is still a command.
SHIMS = FOLDED[1:]


def run(*argv: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, *argv], cwd=REPO_ROOT, text=True, capture_output=True,
                          timeout=120, env=clean_environment())


class TheFoldedVerbs(unittest.TestCase):
    def test_each_verb_prints_the_old_commands_help(self) -> None:
        for verb in SHIMS:
            with self.subTest(verb=verb):
                folded = run(str(BIN / "sd"), verb, "--help")
                old = run(str(BIN / f"sd-{verb}"), "--help")
                self.assertEqual(folded.returncode, 0, folded.stderr)
                self.assertEqual(folded.stdout, old.stdout)
                self.assertTrue(folded.stdout.startswith(f"usage: sd-{verb}"), folded.stdout[:80])

    def test_each_old_name_is_a_shim_that_runs_sd(self) -> None:
        for verb in SHIMS:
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
                old = [(str(BIN / f"sd-{verb}"), "-C", str(REPO_ROOT), "-C", other)] if verb in SHIMS else []
                for argv in ((str(BIN / "sd"), "-C", str(REPO_ROOT), verb, "-C", other),
                             (str(BIN / "sd"), f"-C{REPO_ROOT}", verb, "-C", other), *old):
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
            entry = ENTRIES.get(verb, "main")
            module = f"sd_{verb.replace('-', '_')}_cli"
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
                self.assertEqual(seen["argv"], [os.path.abspath("sd"), *([] if verb == "note" else ["-C", "tests"]),
                                                verb, "--json"])

    def test_the_rerun_resolves_from_the_directory_the_first_run_entered(self) -> None:
        """Lane review of build/sd-3780: a relative DIR after `note`
        stayed in `sys.argv`, so the re-run looked for DIR/DIR. `bin/sd` by a relative path did too."""
        sd_main = _sd_main()
        import sd_lib
        import sd_notes

        tail = ["list", "1"]
        lines = (["-C", "tests", "note", *tail], ["-Ctests", "note", *tail],
                 ["note", "-C", "tests", *tail], ["note", "-Ctests", *tail])
        self.addCleanup(os.chdir, os.getcwd())
        for line in lines:
            os.chdir(REPO_ROOT)
            seen = {}

            def record(_args, *_rest, seen=seen):
                seen.update(argv=list(sys.argv), cwd=os.getcwd())
                return 0

            with self.subTest(line=line), \
                    mock.patch.object(sd_notes, "cmd_list", record), \
                    mock.patch.object(sd_lib, "on_mismatch", None), \
                    mock.patch.object(sys, "argv", ["bin/sd", *line]):
                self.assertEqual(sd_main.main(), 0)
                self.assertEqual(seen["cwd"], str(REPO_ROOT / "tests"))
                self.assertEqual(seen["argv"], [str(BIN / "sd"), "note", *tail])

    def test_a_verb_of_the_shared_parser_reruns_by_an_absolute_path_too(self) -> None:
        sd_main = _sd_main()
        import sd_lib

        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(REPO_ROOT)
        seen = {}

        class Parser:
            def parse_args(self, _argv):
                return argparse.Namespace(chdir=None, handler=lambda _args: seen.update(argv=list(sys.argv)) or 0)

        with mock.patch.object(sd_main, "build_parser", lambda _argv: Parser()), \
                mock.patch.object(sd_lib, "on_mismatch", None), \
                mock.patch.object(sys, "argv", ["bin/sd", "-C", "tests", "today"]):
            self.assertEqual(sd_main.main(), 0)
        self.assertEqual(seen["argv"], [str(BIN / "sd"), "today"])


class TheSelection(unittest.TestCase):
    """Lane review of build/sd-3780: the dispatch imported a name held in a variable, which
    `.github/scripts/select-tests.py` cannot read, so a change to a folded module skipped its tests."""

    def test_a_change_to_a_folded_module_selects_the_tests_that_run_its_command(self) -> None:
        for verb in FOLDED:
            path = f"lib/sd_pack/sd_{verb.replace('-', '_')}_cli.py"
            with self.subTest(path=path):
                done = run(str(REPO_ROOT / ".github/scripts/select-tests.py"), path)
                self.assertEqual(done.returncode, 0, done.stderr)
                chosen = set(done.stdout.split())
                if "full" in chosen:
                    continue
                # The command as a whole string is one a test runs; in prose it is not,
                # and the `test_skill_*` modules mean the skill of that name.
                runs = re.compile(rf"""["'/]sd-{verb}["']""")
                expected = {f"tests.{test.stem}" for test in (REPO_ROOT / "tests").glob("test_*.py")
                            if not test.stem.startswith("test_skill_")
                            and runs.search(test.read_text(encoding="utf-8"))}
                self.assertEqual((expected | {"tests.test_sd_folded_verbs"}) - chosen, set())


#: Arguments each verb parses cleanly, so a run reaches the directory check.
MINIMAL = {"note": ("list", "1"), "rules": ("--for", "README.md"), "size-report": (), "pr-state": (),
           "status": ()}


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


class TheNoteReads(unittest.TestCase):
    """Ruling #136189 on build/sd-3780: folded into `sd`, `sd note list` and `sd note resolve`
    ran `sd_lib.repo_root`, which the `sd note` group on main never did, so a slow git refused
    a database read. Only `add` needs the checkout; the reads need no git and no repository."""

    def test_a_read_needs_no_git_and_no_repository(self) -> None:
        sd_main = _sd_main()
        import subprocess as process

        import sd_lib
        import sd_notes

        stalled = process.TimeoutExpired(["git"], sd_lib.GIT_TIMEOUT_SECONDS)
        self.addCleanup(os.chdir, os.getcwd())
        with tempfile.TemporaryDirectory() as outside:
            for verb, tail in (("cmd_list", ["list", "1"]), ("cmd_resolve", ["resolve", "1"])):
                for where, git in ((str(REPO_ROOT), stalled), (outside, AssertionError("a read ran git"))):
                    os.chdir(where)
                    seen = {}
                    with self.subTest(verb=tail[0], where=where), \
                            mock.patch.object(sd_notes, verb, lambda *_a, seen=seen: seen.update(ran=True) or 0), \
                            mock.patch.object(sd_lib.subprocess, "run", side_effect=git), \
                            mock.patch.object(sd_lib, "on_mismatch", None), \
                            mock.patch.object(sys, "argv", ["sd", "note", *tail]):
                        self.assertEqual(sd_main.main(), 0)
                        self.assertTrue(seen.get("ran"))

    def test_add_still_refuses_outside_a_repository(self) -> None:
        import io

        _sd_main()
        import sd_note_cli

        self.addCleanup(os.chdir, os.getcwd())
        with tempfile.TemporaryDirectory() as outside:
            os.chdir(outside)
            err = io.StringIO()
            self.assertEqual(sd_note_cli.main(["add", "x", "--item", "y"], io.StringIO(), err), 1)
            self.assertIn("not inside a git repository", err.getvalue())


if __name__ == "__main__":
    unittest.main()
