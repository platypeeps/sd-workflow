"""The README's one-machine quick start runs as written (sd:11286).

No page said to make the database, so a newcomer's first `sd task add` failed;
`--repo` makes it now (sd:15151).
This test reads the quick start's command block out of `README.md` and runs it
in a fresh `HOME`, so the page cannot name a step the pack does not take.
The one substitution is the clone: the test links this checkout instead of
fetching it over the network.
"""

from __future__ import annotations

import contextlib
import importlib.machinery
import importlib.util
import io
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

from tests.clean_env import clean_environment

ROOT = Path(__file__).resolve().parents[1]
README = ROOT / "README.md"
CLONE = re.compile(r"^git clone https://github\.com/platypeeps/sd-workflow (\S+)$", re.M)


def quick_start() -> str:
    text = README.read_text(encoding="utf-8")
    head = "## Quick start, one machine\n"
    if head not in text:
        return ""
    return text.split(head, 1)[1].split("\n## ", 1)[0]


def commands(section: str) -> list[str]:
    """The section's `bash` blocks, in page order: the review, then the tasks and checks."""
    return re.findall(r"```bash\n(.*?)```", section, re.S)


#: Codex as `sd-review` runs it: a version, the skill probe's render, and one finding about the change on stdin.
CODEX = '''#!{python}
import json, pathlib, sys
argv = sys.argv[1:]
if argv[:1] == ["exec"]:
    sys.stdin.read()
    subject = pathlib.Path(argv[argv.index("-C") + 1], "sum.py").read_text()  # Codex reads the checkout itself
    said = "the total is wrong" if "total = 1" in subject else "the change did not arrive"
    pathlib.Path(argv[argv.index("--output-last-message") + 1]).write_text(json.dumps({{"findings": [
        {{"path": "sum.py", "line": 1, "severity": "high", "summary": said, "family": "correctness",
          "evidence": "python3 -i sum.py leaves total at 1, sum.py:1", "instances": ["sum.py:1"], "base": "lacks"}}],
        "verdicts": []}}))
elif argv[:2] == ["debug", "prompt-input"]:
    print(json.dumps([{{"type": "message", "role": "developer", "content": [{{"type": "input_text", "text": "none"}}]}}]))
else:
    print("codex-cli 0.0.0")
'''


def fresh_project(scratch: str) -> tuple[Path, Path, dict[str, str]]:
    """A home `sd` never set up: one repository with a `make check`, a change in it, Python, Git and a Codex on `PATH`."""
    home, programs = Path(scratch) / "home", Path(scratch) / "python"
    project = home / "repos" / "my-project"
    project.mkdir(parents=True)
    (project / "Makefile").write_text("check:\n\t@echo checked\n", encoding="utf-8")
    programs.mkdir()
    env = clean_environment(HOME=str(home), XDG_CONFIG_HOME="", XDG_DATA_HOME="", XDG_STATE_HOME="", SYSTEM_TOOLS_CONFIG="",
                            SD_GATE_SLOTS="0", PATH=os.pathsep.join([str(programs), "/usr/bin", "/bin"]))
    git = ["git", "-C", str(project), "-c", "user.name=operator", "-c", "user.email=operator@example.test"]
    for step in (["init", "-q", "-b", "main"], ["add", "Makefile"], ["commit", "-q", "-m", "seed"]):
        subprocess.run([*git, *step], check=True, env=env)
    (programs / "python3").symlink_to(sys.executable)
    (programs / "codex").write_text(CODEX.format(python=sys.executable), encoding="utf-8")
    (programs / "codex").chmod(0o755)
    (home / ".codex").mkdir()
    (home / ".codex/auth.json").write_text('{"auth_mode": "chatgpt"}', encoding="utf-8")
    (project / "sum.py").write_text("total = 1\n", encoding="utf-8")
    return home, project, env


class QuickStartTests(unittest.TestCase):
    def test_the_quick_start_comes_first(self) -> None:
        text = README.read_text(encoding="utf-8")
        self.assertIn("## Quick start, one machine\n", text)
        self.assertLess(text.index("## Quick start, one machine"), text.index("## Overview"))

    def test_one_machine_is_the_plain_case(self) -> None:
        """sd:11289: the quick start names no hub, satellite or tailnet; the database page opens on one
        machine; the fleet stamp and the serving tree live in the advanced page, not the README."""
        self.assertIsNone(re.search(r"(?i)\b(hub|satellites?|tailnet)\b", quick_start()))
        first_screen = "".join((ROOT / "docs" / "sd-db.md").read_text(encoding="utf-8").splitlines(True)[:25])
        self.assertIn("## One machine\n", first_screen)
        self.assertIn("no Tailscale", first_screen)
        readme = README.read_text(encoding="utf-8")
        self.assertNotIn("### A dedicated serving tree", readme)
        self.assertNotIn("SECRET_READ_DENY", readme)
        advanced = (ROOT / "docs" / "advanced.md").read_text(encoding="utf-8")
        for head in ("## The fleet stamp\n", "## A dedicated serving tree\n"):
            with self.subTest(head=head):
                self.assertIn(head, advanced)

    def test_it_lists_every_prerequisite(self) -> None:
        section = quick_start()
        for needed in ("Python 3.15", "Git 2.31", "`gh`", "Codex CLI", "`codex login`", "macOS",
                       "Tailscale", "`make check`"):
            with self.subTest(prerequisite=needed):
                self.assertIn(needed, section)

    def test_the_commands_run_in_a_fresh_home(self) -> None:
        """sd:15153: the review of the reader's own change comes first, before any command is installed."""
        blocks = commands(quick_start())
        self.assertEqual(len(blocks), 2)
        self.assertNotIn("--user", blocks[0])
        clones = CLONE.findall("\n".join(blocks))
        self.assertEqual(len(clones), 1, "the quick start clones the pack exactly once")
        with tempfile.TemporaryDirectory() as scratch:
            home, _project, env = fresh_project(scratch)

            def run(script: str) -> subprocess.CompletedProcess[str]:
                script = CLONE.sub(lambda m: f'ln -s "{ROOT}" {m.group(1)}', script)
                return subprocess.run(["bash", "-euo", "pipefail", "-c", script], capture_output=True, text=True,
                                      stdin=subprocess.DEVNULL, env=env, timeout=300, check=False)

            reviewed = run(blocks[0])
            self.assertEqual(reviewed.returncode, 1, reviewed.stdout + reviewed.stderr)  # a finding that blocks
            self.assertIn("the total is wrong", reviewed.stdout)
            self.assertIn("1 path(s)", reviewed.stdout, "the review holds the reader's change and no file of the pack")
            self.assertIn("still missing", reviewed.stdout, "`--repo` lists what ship lacks (sd:15151)")
            self.assertNotIn("a reviewer", reviewed.stdout.split("still missing", 1)[1].split("sd-review", 1)[0])
            self.assertFalse((home / ".local/bin").exists(), "the review needs no installed command")
            done = run(blocks[1])
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            self.assertIn("sd-check: pass", done.stdout)
            self.assertTrue((home / ".config/system/privacy-patterns").is_file())
            store = sqlite3.connect(home / ".local" / "share" / "sd" / "sd.db")
            self.addCleanup(store.close)
            rows = store.execute("SELECT title, repo FROM item").fetchall()
            self.assertEqual(len(rows), 1, rows)
            self.assertTrue(rows[0][1].endswith("my-project"), rows)


def ship_parser():
    if str(ROOT / "bin") not in sys.path:
        sys.path.insert(0, str(ROOT / "bin"))
        sys.path.insert(1, str(ROOT / "lib" / "sd_pack"))
    module = importlib.import_module("sd_ship_cli")  # the verbs, split from bin/sd-ship (sd:11310)
    return module.parser()


def ship_commands() -> list[str]:
    """Every `sd-ship` command the quick start names, in page order."""
    return re.findall(r"`(sd-ship [^`]+)`", " ".join(quick_start().split()))


def write_patterns(home: Path, **env: str) -> None:
    """Run the step of `sd_install.py --repo` that starts the pattern file, in `home` (sd:15151)."""
    ship_parser()  # puts `lib/sd_pack` on the path
    setup = importlib.import_module("sd_repo_setup")
    with setup.process_environment({"HOME": str(home), "PATH": os.environ["PATH"], **env}):
        setup.start_privacy(io.StringIO(), False)


def screened(patterns: Path, body: str) -> int:
    """How many lines of `body` the file's rules match, read as `sd-docs-lint` reads them: `grep -E`."""
    rules = [line for line in patterns.read_text(encoding="utf-8").splitlines() if line.strip()]
    done = subprocess.run(["grep", "-c", "-E", *(arg for rule in rules for arg in ("-e", rule))],
                          input=body, capture_output=True, text=True, timeout=30, check=False)
    assert done.returncode in (0, 1), done.stderr
    return int(done.stdout.strip())


class UndoUpdateTests(unittest.TestCase):
    def test_the_undo_keeps_uncommitted_work(self) -> None:
        """Review of sd:15325: the README's undo was `git reset --hard`, which wiped an edit made since the update.
        The page's own commands run here: over an edit they would lose they stop, else they go back. They keep an edit
        that only the index holds, and move no branch: `git reset --keep` lost both (reviews of build/sd-4797)."""
        section = README.read_text(encoding="utf-8").split("### Update, and undo an update\n", 1)[1].split("\n## ", 1)[0]
        undo = commands(section)[1]
        for label, edit in (("clean", None), ("edited", "my work\n"), ("staged", None), ("work", None)):
            with self.subTest(label), tempfile.TemporaryDirectory() as scratch:
                root = Path(scratch)

                def git(*argv: str, root: Path = root) -> str:
                    return subprocess.run(["git", "-c", "user.name=operator", "-c", "user.email=operator@example.test", *argv],
                                          cwd=root, env=clean_environment(HOME=str(root)), check=True, capture_output=True,
                                          text=True).stdout.strip()
                git("init", "-q", "-b", "main")
                (root / "bin").mkdir()
                (root / "bin/sd_install.py").write_text("print('rendered')\n", encoding="utf-8")
                for text in ("old\n", "new\n"):
                    (root / "page.md").write_text(text, encoding="utf-8")
                    (root / "other.md").write_text("same\n", encoding="utf-8")
                    git("add", "-A")
                    git("commit", "-qm", "step")
                git("update-ref", "ORIG_HEAD", "HEAD~1")  # as the fast-forward of `--pull` leaves it
                before, updated = git("rev-parse", "HEAD~1"), git("rev-parse", "HEAD")
                if label == "work":  # a commit on a branch of its own, and a reset that rewrites ORIG_HEAD
                    git("switch", "-qc", "work")
                    git("commit", "-q", "--allow-empty", "-m", "my work")
                    git("reset", "-q", "HEAD")
                if edit:
                    (root / "page.md").write_text(edit, encoding="utf-8")
                if label == "staged":
                    (root / "other.md").write_text("only the index holds this\n", encoding="utf-8")
                    git("add", "other.md")
                    (root / "other.md").write_text("same\n", encoding="utf-8")
                stops, staged, branches = label == "edited", git("diff", "--cached"), git("show-ref", "--heads")
                done = subprocess.run(["bash", "-c", undo], cwd=root, env=clean_environment(HOME=scratch), check=False,
                                      capture_output=True, text=True)
                self.assertEqual(git("diff", "--cached"), staged)
                self.assertEqual(git("show-ref", "--heads"), branches)
                self.assertEqual((root / "page.md").read_text(encoding="utf-8"), edit or ("new\n" if stops else "old\n"))
                self.assertEqual(git("rev-parse", "HEAD"), updated if stops else before)
                self.assertEqual("rendered" in done.stdout, not stops, done.stderr)


class PatternStepTests(unittest.TestCase):
    """The pattern file `--repo` starts screens the home directory it runs in, whatever its name holds."""

    def test_a_home_with_regex_characters_is_still_screened(self) -> None:
        """Review of sd:11407: the block wrote `$HOME` raw, so `/Users/ops+dev` became a rule that
        matched no path under it, and a body naming one passed. Each ERE metacharacter is escaped."""
        for name in ("ops+dev", "a.b (c) [d] {2}", "x|y^z$w*?", "back\\slash"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                home = Path(directory) / name
                home.mkdir()
                write_patterns(home)
                patterns = home / ".config/system/privacy-patterns"
                self.assertEqual(screened(patterns, f"see {home}/repos/project\n"), 1, patterns.read_text())
                self.assertEqual(screened(patterns, "see docs/x and bin/sd\n"), 0)

    def test_the_step_writes_where_prepare_reads(self) -> None:
        """Review of bundle 2573 (README.md:54): the block wrote `~/.config/system` while prepare
        reads `$SYSTEM_TOOLS_CONFIG`, else `$XDG_CONFIG_HOME/system`."""
        for name, env, where in (("system", "SYSTEM_TOOLS_CONFIG", "tools"), ("xdg", "XDG_CONFIG_HOME", "xdg/system")):
            with self.subTest(name), tempfile.TemporaryDirectory() as directory:
                home = Path(directory) / "operator"
                home.mkdir()
                root = Path(directory) / ("tools" if name == "system" else "xdg")
                write_patterns(home, **{env: str(root)})
                self.assertTrue((Path(directory) / where / "privacy-patterns").is_file())
                self.assertFalse((home / ".config/system/privacy-patterns").exists())

    def test_a_dot_in_the_home_matches_only_a_dot(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory) / "a.b"
            home.mkdir()
            write_patterns(home)
            self.assertEqual(screened(home / ".config/system/privacy-patterns", f"see {directory}/aXb/repos\n"), 0)


class ShipCommandTests(unittest.TestCase):
    """Every `sd-ship` command the quick start prescribes runs as written (sd:11286 review).

    The page told a newcomer to merge without `--manual`, which `merge_authority` refuses on every hand merge
    (sd:3085), and the first prepare refuses without `--deliver` or `--associate-only`.
    """

    def commands(self) -> list[list[str]]:
        found = ship_commands()
        self.assertGreater(len(found), 0, "the quick start names no sd-ship command")
        return [shlex.split(re.sub(r"<[^>]*>", "PLACEHOLDER", command))[1:] for command in found]

    def test_each_command_parses(self) -> None:
        parser = ship_parser()
        for words in self.commands():
            with self.subTest(command=words):
                parsed = parser.parse_args([word if word != "N" else "1" for word in words])
                if parsed.command == "merge":
                    self.assertTrue(parsed.manual, "merge refuses without --manual (merge_authority, sd:3085)")
                if parsed.command == "prepare":
                    self.assertTrue(parsed.deliver or parsed.associate_only,
                                    "a first prepare refuses without --deliver or --associate-only")

    def test_the_prerequisites_name_what_shipping_needs(self) -> None:
        """The blocks run in a repository with no remote; shipping does not (sd:11286 review).

        `sd-ship` reads `remote.origin.url` and refuses one that is not github.com (`slug`); merge then asks
        whether you administer it (`owned`) and refuses an unprotected default branch (`gate`). The
        prerequisites, read before the ship step, must say so, and say the block runs without them.
        """
        section = quick_start()
        prerequisites = " ".join(section.split("`sd-ship prepare", 1)[0].split())
        for needed in ("`origin` on github.com", "administer", "branch protection", "through `sd-check`"):
            with self.subTest(prerequisite=needed):
                self.assertIn(needed, prerequisites)


class ShipRunTests(unittest.TestCase):
    """The quick start's `sd-ship` commands ship a two-commit branch as written (sd:11286 review).

    Parsing passed a prepare with no `--title`, which `default_title` refuses before review on any
    branch of two or more commits. This runs each documented command against the `test_sd_ship`
    fixture: a bare remote behind a GitHub double, a fixture reviewer and a protected `main`.
    """

    TITLE = "feat: my first task"

    def setUp(self) -> None:
        from tests import test_sd_ship as fixture

        self.fixture = fixture
        fixture.ShipCase.setUp(self)  # the fixture's setUp, not its hundreds of tests
        # A fresh home has no privacy-pattern file until `sd_install.py --repo` starts it (sd:15151).
        (self.home / ".config/system/privacy-patterns").unlink()
        from sd_db.jobs import cli
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}), contextlib.redirect_stdout(io.StringIO()):
            for name in ("SYSTEM_TOOLS_CONFIG", "XDG_CONFIG_HOME"):  # the fixture's home, never the operator's
                os.environ.pop(name, None)
            self.assertEqual(cli.command_init([]), 0)
        # The quick start files a task with `sd task add`; the fixture's branch gets a second commit.
        self.task = fixture.create_item(self.connection, kind="task", title="My first task",
                                        status="in_progress", repo=str(self.operator), branch="topic")
        fixture._git(self.root, "commit", "--allow-empty", "-qm", "second step\n\nAuthored-with: human")

    def run_documented(self, command: str) -> dict:
        values = {"N": str(self.task), "<sha>": self.fixture._git(self.root, "rev-parse", "HEAD"),
                  "<title>": self.TITLE}
        words = [values.get(word, word) for word in shlex.split(command)[1:]]
        self.assertFalse([word for word in words if word.startswith("<")], f"unfilled placeholder in {command}")
        ship = self.fixture.ship
        operation = ship.Ship(self.root, self.connection, self.database, ship.parser().parse_args(words))
        return getattr(operation, words[0])()

    def test_the_documented_commands_ship_a_two_commit_branch(self) -> None:
        commands = ship_commands()
        self.assertEqual([command.split()[1] for command in commands], ["prepare", "merge"])
        # Without the pattern file prepare publishes nothing.
        patterns = self.home / ".config/system/privacy-patterns"
        self.assertFalse(patterns.exists(), "`sd db init` writes no pattern file")
        with self.assertRaises(self.fixture.ship.Refusal) as refused:
            self.run_documented(commands[0])
        self.assertEqual(refused.exception.workflow["blocker"]["code"], "docs_lint_failed")
        self.assertEqual(self.remote.pull_requests, {})
        write_patterns(self.home)
        self.assertEqual(screened(patterns, f"see {self.home}/repos/project\n"), 1)
        prepared = self.run_documented(commands[0])
        self.assertEqual(self.remote.pull(prepared["pull_request"]["number"]).title, self.TITLE)
        self.assertEqual(self.run_documented(commands[1])["phase"], "merged")

    def test_it_stops_without_each_need_of_its_row(self) -> None:
        """sd:16459: the database, `gh` and branch protection, each taken away on its own."""
        named, spare = pieces()["`sd-ship`, with the lane"]
        self.assertEqual(named, {"What `sd-review` needs", "The database", "`gh`", "Branch protection"})
        write_patterns(self.home)
        prepare, merge = ship_commands()

        def ship(*argv: str, **env: str) -> str:
            done = subprocess.run([sys.executable, str(ROOT / "bin/sd-ship"), "-C", str(self.root), *argv], capture_output=True, text=True,
                                  env=clean_environment(**{**self.fixture.fixture_homes(self.environment), **env}), timeout=120, check=False)
            self.assertNotEqual(done.returncode, 0, done.stdout)
            return done.stdout + done.stderr

        words = [{"N": str(self.task), "<title>": self.TITLE}.get(word, word) for word in shlex.split(prepare)[1:]]
        kept = self.database.rename(self.database.with_suffix(".away"))
        self.assertIn("no database at", ship(*words))
        self.assertIn("no database at", ship("lane", "enqueue", "--item", str(self.task), "--title", self.TITLE,
                                            "--deliver", "--body-file", str(ROOT / "README.md")))
        kept.rename(self.database)
        (self.programs / "gh").unlink()
        self.assertIn("gh", ship(*words, PATH=f"{self.programs}:/usr/bin:/bin"))
        (self.programs / "gh").write_text(self.fixture.SHIM, encoding="utf-8")
        (self.programs / "gh").chmod(0o755)
        self.run_documented(prepare)
        self.remote.protection = None
        with self.assertRaisesRegex(self.fixture.ship.Refusal, "Branch not protected"):
            self.run_documented(merge)
        self.assertEqual([word for word in sorted(spare) if (self.home / TRACES[word]).exists()], [])


def pieces() -> dict[str, tuple[set[str], set[str]]]:
    """The quick start's table of what runs alone: each piece, what it needs, and what it does not need (sd:16459)."""
    page = (ROOT / "docs/quickstart.md").read_text(encoding="utf-8")
    section = page.split("## Use one piece alone\n", 1)[1].split("\n## ", 1)[0]
    rows = [[cell.strip() for cell in line.strip("|").split("|")] for line in section.splitlines() if line.startswith("| `")]
    return {piece: (set(needs.split("; ")), set(spare.split("; "))) for piece, needs, spare in rows}


#: What a piece that runs alone leaves no trace of, by the table's own words: the file it would make in the home.
TRACES = {"The install": ".local/bin", "The database": ".local/share/sd/sd.db", "`gh`": "gh.log",
          "A scheduled job": "Library/LaunchAgents"}


class PieceTests(unittest.TestCase):
    """Each piece runs in a fresh home with what its table row names, and stops without each of them (sd:16459)."""

    def setUp(self) -> None:
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.home, self.project, self.env = fresh_project(scratch.name)
        self.programs = Path(scratch.name) / "python"
        gh = self.programs / "gh"  # it answers nobody, and says that it was asked
        gh.write_text(f'#!/bin/sh\necho "$@" >> "{self.home}/gh.log"\nexit 1\n', encoding="utf-8")
        gh.chmod(0o755)

    def run_piece(self, name: str, *argv: str, project: Path | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run([str(self.programs / "python3"), str(ROOT / "bin" / name), "-C", str(project or self.project), *argv],
                              capture_output=True, text=True, stdin=subprocess.DEVNULL, env=clean_environment(**self.env), timeout=300, check=False)

    def assert_row(self, piece: str, needs: set[str], home: Path | None = None) -> None:
        """The row names exactly what this test took away, and the home holds no trace of what the row calls spare."""
        named, spare = pieces()[piece]
        self.assertEqual(named, needs)
        self.assertEqual([word for word in sorted(spare) if ((home or self.home) / TRACES[word]).exists()], [])

    def consent(self) -> None:
        """The `reviewers` line alone, as `sd_install.py --repo` writes it: that command also makes the database."""
        ship_parser()  # puts `lib/sd_pack` on the path
        registry = importlib.import_module("sd_registry")
        codex = registry.recipient(registry.read_file(ROOT / "providers.yaml").providers["codex"])
        (self.project / "CLAUDE.local.md").write_text(
            f"<!-- SD-AI-COMMAND-PACK:LOCAL:START -->\nreviewers: {codex}\n<!-- SD-AI-COMMAND-PACK:LOCAL:END -->\n", encoding="utf-8")

    def test_every_row_has_its_test(self) -> None:
        self.assertEqual(set(pieces()), {"`sd-check`", "`sd-review`", "`sd-ship`, with the lane"})

    def test_the_check_runs_alone(self) -> None:
        done = self.run_piece("sd-check")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("sd-check: pass", done.stdout)
        self.assert_row("`sd-check`", {"A check command"})
        (self.project / "Makefile").unlink()
        done = self.run_piece("sd-check")
        self.assertIn("sd-check: absent", done.stdout)  # it checked nothing, and says so

    def test_the_review_runs_alone(self) -> None:
        refused = self.run_piece("sd-review")
        self.assertEqual(refused.returncode, 5, refused.stdout + refused.stderr)
        self.assertIn("consent_missing", refused.stdout)
        self.consent()
        done = self.run_piece("sd-review")
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)  # the finding blocks
        self.assertIn("the total is wrong", done.stdout)
        self.assert_row("`sd-review`", {"Your consent", "A reviewer CLI"})
        (self.programs / "codex").unlink()
        missing = self.run_piece("sd-review")
        self.assertEqual(missing.returncode, 3, missing.stdout + missing.stderr)
        self.assertIn("executable_missing", missing.stdout)


class PythonVersionTests(unittest.TestCase):
    """Two Python versions, each said the same way everywhere: the floor and the version the tests run on.

    Raising the floor to the tested version rewrites the requirements headers (`test_requirements_target`), and
    `make` refuses a worktree whose requirements differ from the provisioned environment's: that move needs
    `make setup` on every machine, so it is not a documentation change (sd:11286 review).
    """

    def test_the_floor_is_one_version(self) -> None:
        pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        found = {
            "pyproject requires-python": pyproject["project"]["requires-python"].removeprefix(">="),
            "pyproject mypy": pyproject["tool"]["mypy"]["python_version"],
            "README badge": re.search(r"badge/Python-(\d+\.\d+)", README.read_text(encoding="utf-8")).group(1),
            "quick start": (re.findall(r"allows (\d+\.\d+) or later", quick_start()) or ["none"])[0],
            **{name: (re.findall(r"--python-version (\d+\.\d+)", (ROOT / name).read_text(encoding="utf-8")) or ["none"])[0]
               for name in ("requirements-dev.txt", "requirements-security.txt")},
            **{f"{name} requires-python": tomllib.loads((ROOT / name).read_text(encoding="utf-8"))
               ["project"]["requires-python"].removeprefix(">=")
               for name in ("lib/pyproject.toml", "dashboard/pyproject.toml")},
            **{name: (re.findall(r'^REQUIRES_PYTHON = ">=(\d+\.\d+)"$', (ROOT / name).read_text(encoding="utf-8"), re.M)
                      or ["none"])[0]
               for name in ("lib/_build.py", "dashboard/_build.py")},
            "version guard": ".".join(re.findall(r"sys\.version_info < \((\d+), (\d+)\)",
                                                 (ROOT / "lib/sd_pack/sd_python.py").read_text(encoding="utf-8"))[0]),
        }
        self.assertEqual(len(set(found.values())), 1, found)
        # The backup's snapshots are zstd, which the stdlib has from 3.14 (sd:13615).
        self.assertGreaterEqual(tuple(map(int, found["pyproject requires-python"].split("."))), (3, 14), found)

    def test_a_command_under_an_old_python_says_the_version_it_needs(self) -> None:
        """sd:16460: each ended in a traceback, or named a module. The version is made old, as no old Python is a given."""
        old = ("import runpy, sys; sys.version_info = (3, 9, 6, 'final', 0); sys.argv = sys.argv[1:]; "
               "runpy.run_path(sys.argv[0], run_name='__main__')")
        for name in ("sd", "sd-check", "sd-review", "sd-ship"):
            with self.subTest(name), tempfile.TemporaryDirectory() as home:
                done = subprocess.run([sys.executable, "-c", old, str(ROOT / "bin" / name), "--help"], capture_output=True, text=True,
                                      env=clean_environment(HOME=home), timeout=60, check=False)
                self.assertEqual(done.returncode, 2, done.stdout + done.stderr)  # 1 is a failed check, or a finding
                self.assertRegex(done.stderr, r"\Asd needs Python 3\.14 or newer as python3; \S+ is 3\.9\. .*\n\Z")

    def test_the_tested_version_is_one_version(self) -> None:
        found = {
            "Makefile": re.search(r"^BREW_PYTHON \?= \S*python(\d+\.\d+)$",
                                  (ROOT / "Makefile").read_text(encoding="utf-8"), re.M).group(1),
            "CONTRIBUTING": re.search(r"Python (\d+\.\d+)", (ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")).group(1),
            "quick start": (re.findall(r"Python (\d+\.\d+)", quick_start()) or ["none"])[0],
        }
        self.assertEqual(len(set(found.values())), 1, found)


if __name__ == "__main__":
    unittest.main()
