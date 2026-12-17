"""The README's one-machine quick start runs as written (sd:11286).

No page said to run `sd db init`, so a newcomer's first `sd task add` failed.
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


def commands(section: str) -> str:
    """The section's first `bash` block, which the quick start says to run in one shell."""
    found = re.search(r"```bash\n(.*?)```", section, re.S)
    return found.group(1) if found else ""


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
        for needed in ("Python 3.15", "Git 2.31", "`gh`", "Codex CLI", "OPENAI_API_KEY", "macOS",
                       "Tailscale", "`make check`"):
            with self.subTest(prerequisite=needed):
                self.assertIn(needed, section)

    def test_the_commands_run_in_a_fresh_home(self) -> None:
        script = commands(quick_start())
        clones = CLONE.findall(script)
        self.assertEqual(len(clones), 1, "the quick start clones the pack exactly once")
        with tempfile.TemporaryDirectory() as scratch:
            home = Path(scratch) / "home"
            project = home / "repos" / "my-project"
            project.mkdir(parents=True)
            (project / "Makefile").write_text("check:\n\t@echo checked\n", encoding="utf-8")
            git = ["git", "-C", str(project), "-c", "user.name=operator", "-c", "user.email=operator@example.test"]
            env = clean_environment(HOME=str(home), XDG_CONFIG_HOME="", XDG_DATA_HOME="", XDG_STATE_HOME="",
                                    SD_GATE_SLOTS="0")
            for step in (["init", "-q", "-b", "main"], ["add", "Makefile"], ["commit", "-q", "-m", "seed"]):
                subprocess.run([*git, *step], check=True, env=env)
            interpreter = Path(scratch) / "python"
            interpreter.mkdir()
            (interpreter / "python3").symlink_to(sys.executable)
            env["PATH"] = os.pathsep.join([str(interpreter), "/usr/bin", "/bin"])
            script = CLONE.sub(lambda m: f'ln -s "{ROOT}" {m.group(1)}', script)
            done = subprocess.run(["bash", "-euo", "pipefail", "-c", script], capture_output=True, text=True,
                                  stdin=subprocess.DEVNULL, env=env, timeout=300, check=False)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            self.assertIn("sd-check: pass", done.stdout)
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
    """Run the quick start's second `bash` block, the operator's step that starts the pattern file, in `home`."""
    block = re.findall(r"```bash\n(.*?)```", quick_start(), re.S)[1]
    assert "privacy-patterns" in block, block
    subprocess.run(["bash", "-euo", "pipefail", "-c", block], check=True, capture_output=True, timeout=30,
                   env={"HOME": str(home), "PATH": os.environ["PATH"], **env})


def screened(patterns: Path, body: str) -> int:
    """How many lines of `body` the file's rules match, read as `sd-docs-lint` reads them: `grep -E`."""
    rules = [line for line in patterns.read_text(encoding="utf-8").splitlines() if line.strip()]
    done = subprocess.run(["grep", "-c", "-E", *(arg for rule in rules for arg in ("-e", rule))],
                          input=body, capture_output=True, text=True, timeout=30, check=False)
    assert done.returncode in (0, 1), done.stderr
    return int(done.stdout.strip())


class PatternBlockTests(unittest.TestCase):
    """The quick start's pattern block screens the home directory it runs in, whatever its name holds."""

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

    def test_an_existing_rule_with_no_final_newline_still_screens(self) -> None:
        """Review of sd:11407: the block appended the home to a last rule with no final newline,
        so both rules became one that matched neither. Each stays its own line."""
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory) / "operator"
            patterns = home / ".config/system/privacy-patterns"
            patterns.parent.mkdir(parents=True)
            patterns.write_text("private-host\\.example", encoding="utf-8")
            write_patterns(home)
            self.assertEqual(screened(patterns, f"see {home}/repos/project\n"), 1, patterns.read_text())
            self.assertEqual(screened(patterns, "see private-host.example\n"), 1, patterns.read_text())

    def test_the_block_writes_where_prepare_reads(self) -> None:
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
        """The block runs in a repository with no remote; shipping does not (sd:11286 review).

        `sd-ship` reads `remote.origin.url` and refuses one that is not github.com (`slug`); merge then asks
        whether you administer it (`owned`) and refuses an unprotected default branch (`gate`). The
        prerequisites, read before the ship step, must say so, and say the block runs without them.
        """
        section = quick_start()
        prerequisites = " ".join(section.split("```bash", 1)[0].split())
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
        # A fresh home has no privacy-pattern file, and setup writes none (sd:11407 and its review): the
        # operator writes it, with the block the quick start gives, before the first ship.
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
        # Setup alone publishes nothing: prepare refuses until the operator's own step wrote the patterns.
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
            "sd-db version guard": ".".join(re.findall(r"sys\.version_info < \((\d+), (\d+)\)",
                                                       (ROOT / "lib/sd_pack/sd_db_verbs.py").read_text(encoding="utf-8"))[0]),
        }
        self.assertEqual(len(set(found.values())), 1, found)
        # The backup's snapshots are zstd, which the stdlib has from 3.14 (sd:13615).
        self.assertGreaterEqual(tuple(map(int, found["pyproject requires-python"].split("."))), (3, 14), found)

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
