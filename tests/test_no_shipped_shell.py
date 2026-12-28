"""The pack ships no shell, and this is what keeps that true.

Step 3e removed the `Shell coverage` CI job and its required status context
(R11-D6). That removal is only defensible because of a fact about the tree
rather than a judgement about the job: the payload it measured -- the shell
under `templates/scripts/` that every consumer received a copy of -- no longer
exists. The installer renders Markdown payloads and Codex invocation-policy
metadata. It ships no shell.

A deleted CI job leaves nothing behind that notices when its premise stops
holding. This test is that notice. If shell reappears on the render surface,
or a script lands outside the repository's own tooling directory, the coverage
lane's removal has quietly become wrong and this fails with the reason.

The two checks are deliberately different in kind. The render-surface check is
absolute: `skills/` is what gets copied onto a machine, and a shell file there
is shipped shell by definition. The location check is an allow-list, because
this repository may run shell on itself. A script under `.github/scripts/` is
ordinary work, though none is there since the test runner moved to Python
(sd:13610); adding one anywhere else is the change that needs a decision
record. `dashboard/dashboard.sh` is one: the operator moved the workflow dashboard here from the system checkout
(sd:5987), and its entrypoint runs on the operator's machine, never through the
installer.
`dashboard/tests/fake_system/` is another (sd:6044): the dashboard's tests run
small fakes of the system checkout's tools there, and none is ever installed.
`install.sh` is the third (sd:15849): the operator ruled one pasted install line, which runs before the pack or its
Python is there. The installer copies it nowhere, `make lint` runs ShellCheck on it, and `test_install_line.py` runs it.
"""

# This module reads the whole checkout, so no changed-files fast path may
# narrow it away. `.github/scripts/select-tests.py` greps for the line below.
# select-tests: always-run


import os
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

# Where this repository is allowed to keep shell it runs on itself. Prefixes,
# matched against forward-slash paths as git reports them.
# `dashboard/dashboard.sh` is the dashboard's entrypoint (sd:5987); `fake_system`
# holds its tests' fakes of the system checkout's tools (sd:6044); `install.sh` is the pasted install line (sd:15849).
TOOLING_PREFIXES = (".github/scripts/", "dashboard/dashboard.sh", "dashboard/tests/fake_system/", "install.sh")

# What the installer copies onto a machine. Anything here reaches a consumer.
RENDER_ROOT = "skills/"

SHELL_SUFFIXES = (".sh", ".bash", ".zsh")


def tracked_files(root=REPO_ROOT):
    """Every tracked path under `root`, as git reports it.

    `--deduplicate` because the index holds an unmerged path once per merge
    stage, and plain `ls-files` prints it once per stage. A file being merged
    therefore entered every sweep below three times: linted three times, and
    listed three times in whichever message named it. No verdict moved --
    these results are filtered into lists and compared as lists, so three
    copies of an offender is still an offender and three copies of a compliant
    file is still nothing -- which is exactly why it went unnoticed. The cost
    was a report that named one file three times to somebody mid-merge who was
    already hunting for what they had just broken.

    Bytes, split on NUL before anything is decoded, and each name through
    `os.fsdecode` (sd:999, review-839). `text=True` applied universal newlines
    first, so a `\\r` in a tracked name arrived as `\\n`.

    `root` is the test seam, kept off the callers below: the case at the foot
    of this file points the enumeration at a throwaway repository, because
    nothing about a clean checkout separates the two behaviours and a check
    made against this one would pass either way.
    """

    result = subprocess.run(
        ["git", "ls-files", "-z", "--deduplicate"],
        cwd=root,
        capture_output=True,
        check=True,
    )
    return [os.fsdecode(p) for p in result.stdout.split(b"\0") if p]


def looks_like_shell(path):
    """Extension or shebang. Neither alone is enough.

    `dashboard.sh` announces itself by name; a hook or helper checked in
    without an extension announces itself only on its first line. Enumerating
    from git and testing both is what makes this a sweep rather than a search
    for the spelling already known about.
    """
    if path.endswith(SHELL_SUFFIXES):
        return True
    target = REPO_ROOT / path
    try:
        with target.open("rb") as handle:
            first = handle.readline(128)
    except OSError:
        return False
    if not first.startswith(b"#!"):
        return False
    line = first.decode("utf-8", "replace")
    return "bash" in line or "/sh" in line or " sh" in line


class NoShippedShellTests(unittest.TestCase):
    def test_the_render_surface_is_markdown_only(self):
        """A skill's companions are copied; a script there is shipped.

        The surface is `skills/<name>/...`, not everything under `skills/`.
        Requirement 10 put one file at the root of the tree -- `paths.json`,
        which says *which* directories install -- and the installer reads it
        rather than rendering it: it iterates the named skills, each of which
        is a directory, so a file beside them cannot reach a platform home.
        The test below pins that, so the carve-out here stays one named file
        rather than a hole anything at the root can fall through.
        """
        rendered = [
            p for p in tracked_files()
            if p.startswith(RENDER_ROOT) and "/" in p[len(RENDER_ROOT):]
        ]
        self.assertTrue(rendered, "render surface is empty; the pack ships nothing")

        offenders = [p for p in rendered if not p.endswith(".md")]
        self.assertEqual(
            offenders,
            [],
            "the installer renders this tree onto platform homes, "
            "so a non-markdown file here is payload. If that is intended, the "
            "renderer, its parity test, and R11-D6's premise all need revisiting",
        )

    def test_the_only_file_at_the_root_of_the_tree_is_the_paths_file(self):
        """The carve-out above, pinned to one name.

        `paths.json` is exempt from the markdown rule because the installer
        reads it instead of rendering it. Nothing else may join it quietly:
        a second root file would be exempt by shape rather than by decision,
        and if it *were* rendered the exemption would have hidden it.
        """
        root_files = [
            p for p in tracked_files()
            if p.startswith(RENDER_ROOT) and "/" not in p[len(RENDER_ROOT):]
        ]
        self.assertEqual(root_files, ["skills/paths.json"])

    def test_shell_lives_only_in_this_repository_s_own_tooling(self):
        offenders = [
            path
            for path in tracked_files()
            if looks_like_shell(path)
            and not path.startswith(TOOLING_PREFIXES)
        ]
        self.assertEqual(
            offenders,
            [],
            "shell outside .github/scripts/ is shell the pack may hand to "
            "someone else. The `Shell coverage` CI job that used to measure "
            "shipped shell was removed at step 3e (R11-D6) on the premise that "
            "none exists. Restore the lane or move the script",
        )


def _repo_with_a_script_being_merged(root):
    """Leave `root` holding `tool.sh` unmerged in the index, resolved on disk.

    A real merge rather than a hand-built index: the three stages have to come
    from git's own conflict machinery, or this restates the belief under test
    instead of evidencing it.

    The working tree is then repaired and deliberately left unstaged, which is
    the state this is actually met in. The conflict has been fixed in the
    editor, the script on disk is a valid file again so nothing complains about
    it, and the index goes on carrying three stages until somebody runs
    `git add`. Identity and signing are passed per invocation rather than read
    from the machine, so this does not fail on a host with no `user.email` or
    one that signs every commit.
    """

    def git(*argv, check=True):
        return subprocess.run(
            ["git", "-c", "user.email=shell@example.invalid",
             "-c", "user.name=no shipped shell",
             "-c", "commit.gpgsign=false", *argv],
            cwd=root, capture_output=True, text=True, check=check)

    script = root / "tool.sh"
    git("init", "-q", "-b", "main", ".")
    script.write_text("#!/bin/bash\necho base\n")
    git("add", "tool.sh")
    git("commit", "-qm", "base")
    git("checkout", "-q", "-b", "other")
    script.write_text("#!/bin/bash\necho other\n")
    git("commit", "-qam", "other")
    git("checkout", "-q", "main")
    script.write_text("#!/bin/bash\necho mine\n")
    git("commit", "-qam", "mine")
    git("merge", "other", check=False)
    script.write_text("#!/bin/bash\necho resolved\n")  # fixed, not yet staged


class EnumerationTests(unittest.TestCase):
    def test_a_script_being_merged_is_enumerated_once(self):
        """An unmerged path must arrive once, not once per merge stage.

        Cosmetic, and stated as such rather than dressed up: every sweep above
        filters this list and compares lists, so three copies of an offender is
        still an offender and three copies of a compliant file is still
        nothing. No verdict moves. What moves is the report -- the last
        assertion here is the one a reader would actually see, and before the
        fix it named one script three times to somebody mid-merge who was
        already looking for what they had just broken.

        Nothing about a clean checkout separates the two behaviours, so the
        conflict is built for real and the premises are asserted before the
        conclusion: the index is genuinely unmerged, and plain `ls-files` does
        repeat the path there. Drop either and what follows would pass against
        any ordinary repository, which is how this survived.
        """

        with tempfile.TemporaryDirectory() as home:
            root = Path(home)
            _repo_with_a_script_being_merged(root)

            stages = subprocess.run(
                ["git", "ls-files", "-u", "--", "tool.sh"], cwd=root,
                capture_output=True, text=True, check=True).stdout
            self.assertEqual(
                [line.split("\t")[0].split()[-1] for line in stages.splitlines()],
                ["1", "2", "3"],
                "the fixture did not leave an unmerged index, so the case "
                "below proves nothing")

            repeated = subprocess.run(
                # ls-files-form: plain -- the repetition is what this asserts
                ["git", "ls-files", "-z", "--", "tool.sh"], cwd=root,
                capture_output=True, text=True, check=True).stdout
            self.assertEqual(
                [name for name in repeated.split("\0") if name],
                ["tool.sh", "tool.sh", "tool.sh"],
                "this git no longer repeats an unmerged path; if that is now "
                "the default, say so here rather than deleting the case")

            self.assertEqual(
                tracked_files(root=root), ["tool.sh"],
                "a file being merged entered the sweep once per merge stage")

            # The shape every check above consumes: one script, named once.
            # `looks_like_shell` settles a `.sh` name on the suffix alone, so
            # this stays inside the throwaway repository.
            self.assertEqual(
                [p for p in tracked_files(root=root) if looks_like_shell(p)],
                ["tool.sh"],
                "a script being merged was reported once per merge stage")

    def test_a_path_with_a_carriage_return_arrives_whole(self):
        """sd:999 (review-839). The NUL split comes before any decoding.

        `text=True` decodes with universal newlines, so a `\\r` inside a
        tracked name arrived as `\\n` and named a file that does not exist.
        Git permits the byte in a path. Reading bytes, splitting on NUL and
        decoding each name with `os.fsdecode` keeps the name git reported.
        """

        with tempfile.TemporaryDirectory() as home:
            root = Path(home)
            name = "carriage\rreturn.sh"
            (root / name).write_text("#!/bin/sh\n")
            subprocess.run(["git", "init", "-q", "-b", "main", "."], cwd=root, check=True)
            subprocess.run(["git", "add", "-A"], cwd=root, check=True)
            self.assertEqual(tracked_files(root=root), [name])
            self.assertTrue((root / tracked_files(root=root)[0]).is_file())

    def test_the_seam_reads_the_repository_it_is_pointed_at(self):
        """`root` must move the enumeration, not merely be accepted.

        A seam that were ignored would let the case above read this
        repository, find no conflict in it, and pass whatever the helper does.
        """

        with tempfile.TemporaryDirectory() as home:
            root = Path(home)
            _repo_with_a_script_being_merged(root)
            self.assertEqual(tracked_files(root=root), ["tool.sh"])
            self.assertNotIn("tool.sh", tracked_files())


if __name__ == "__main__":
    unittest.main()
