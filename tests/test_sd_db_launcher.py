"""`sd db` runs the database verbs from this checkout's `lib/` (sd:3285, sd:11278).

Two halves. A fixture tree holds a copy of `bin/` beside a fake `lib/`,
so each test can say what the library answered and with which exit code, and
a decoy `sd_db` on `PYTHONPATH` proves `lib/` answers first. One real run
drives the copied library end to end against a database under a temporary
`HOME`.

`bin/sd-db` is a shim that runs `sd db` until every caller moves (sd:11278):
`ThroughTheShim` proves each verb group answers the same both ways.
"""

from __future__ import annotations

import ast
import os
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.clean_env import clean_environment

REPO_ROOT = Path(__file__).resolve().parents[1]
SD = REPO_ROOT / "bin" / "sd"
SHIM = REPO_ROOT / "bin" / "sd-db"
CLI_VERBS = ("init", "migrate", "status", "restore", "repo", "item", "import",
             "verify", "usage", "judgments", "review", "credentials",
             "records", "telemetry")

FAKE_CLI = """\
import sys
def main(argv):
    print("lib cli", argv)
    return 7
"""

FAKE_BACKUP = """\
import os, sys, time
BROKEN_SOURCE = 3
def main(argv):
    print("lib backup", argv, flush=True)
    if os.environ.get("FAKE_BACKUP_HANG"):
        time.sleep(60)
    print("to stderr", file=sys.stderr)
    return int(os.environ["FAKE_BACKUP_EXIT"])
if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
"""

FAKE_SERVE = """\
def main(argv):
    print("lib serve", argv)
    return 0
"""


class LauncherTree(unittest.TestCase):
    """A copy of `bin/` beside a fake `lib/`; no tests of its own."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="sd-db-launcher-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        shutil.copytree(REPO_ROOT / "bin", self.root / "bin",
                        ignore=shutil.ignore_patterns("__pycache__", "fonts"))
        shutil.copytree(REPO_ROOT / "lib" / "sd_pack", self.root / "lib" / "sd_pack",
                        ignore=shutil.ignore_patterns("__pycache__"))
        self.write("lib/sd_db/__init__.py", "")
        self.write("lib/sd_db/jobs/__init__.py", "")
        self.write("lib/sd_db/jobs/cli.py", FAKE_CLI)
        self.write("lib/sd_db/jobs/backup.py", FAKE_BACKUP)
        self.write("lib/sd_db/serve.py", FAKE_SERVE)
        self.write("decoy/sd_db/__init__.py", "raise SystemExit('the decoy answered')\n")
        self.mail = self.root / "mail.txt"
        notify = self.write("notify", f"#!{sys.executable}\nimport sys\n"
                            f"open({str(self.mail)!r}, 'a').write(repr(sys.argv[1:]) + '\\n')\n")
        notify.chmod(0o755)
        self.notify = notify

    def write(self, relative: str, text: str) -> Path:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def run_sd_db(self, *argv: str, **extra: str) -> subprocess.CompletedProcess[str]:
        """`sd db ARGV`, the verbs' one home."""
        return self.run_bin(["sd", "db", *argv], **extra)

    def run_shim(self, *argv: str, **extra: str) -> subprocess.CompletedProcess[str]:
        """`sd-db ARGV`, the shim the callers not yet moved run."""
        return self.run_bin(["sd-db", *argv], **extra)

    def run_bin(self, argv: list[str], **extra: str) -> subprocess.CompletedProcess[str]:
        steer = {"PYTHONPATH": str(self.root / "decoy"), "SD_NOTIFY": str(self.notify), **extra}
        return subprocess.run([sys.executable, str(self.root / "bin" / argv[0]), *argv[1:]],
                              capture_output=True, text=True, env=clean_environment(**steer), timeout=60)

    def mails(self) -> list[str]:
        return self.mail.read_text(encoding="utf-8").splitlines() if self.mail.exists() else []


class TheLauncher(LauncherTree):
    def test_a_cli_verb_runs_lib_with_its_arguments_and_exit_code(self) -> None:
        run = self.run_sd_db("repo", "list", "--managed")
        self.assertEqual(run.returncode, 7, run.stderr)
        self.assertEqual(run.stdout, "lib cli ['repo', 'list', '--managed']\n")

    def test_every_verb_sd_db_sh_hands_the_cli_reaches_it(self) -> None:
        for verb in CLI_VERBS:
            with self.subTest(verb=verb):
                run = self.run_sd_db(verb, "x")
                self.assertEqual((run.returncode, run.stdout), (7, f"lib cli [{verb!r}, 'x']\n"), run.stderr)

    def test_help_anywhere_on_a_cli_verb_prints_usage_and_runs_nothing(self) -> None:
        for argv in (("init", "--help"), ("repo", "list", "-h")):
            with self.subTest(argv=argv):
                run = self.run_sd_db(*argv)
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertEqual(run.stdout, "")
                self.assertIn("Usage: sd db <verb>", run.stderr)

    def test_help_exits_zero_and_no_verb_or_an_unknown_one_exits_one(self) -> None:
        for argv, code in (((), 1), (("help",), 0), (("-h",), 0), (("--help",), 0), (("nope",), 1),
                           (("release",), 1), (("library",), 1)):
            with self.subTest(argv=argv):
                run = self.run_sd_db(*argv)
                self.assertEqual(run.returncode, code, run.stderr)
                self.assertIn("Usage: sd db <verb>", run.stderr)

    def test_serve_runs_lib_with_its_arguments(self) -> None:
        run = self.run_sd_db("serve", "--loopback", "--port", "0")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout, "lib serve ['--loopback', '--port', '0']\n")

    def test_a_passing_backup_prints_its_output_and_sends_no_mail(self) -> None:
        run = self.run_sd_db("backup", "--keep", "3", FAKE_BACKUP_EXIT="0")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual((run.stdout, run.stderr), ("lib backup ['--keep', '3']\n", "to stderr\n"))
        self.assertEqual(self.mails(), [])

    def test_a_failed_backup_mails_its_output_and_exits_one(self) -> None:
        run = self.run_sd_db("backup", FAKE_BACKUP_EXIT="5")
        self.assertEqual(run.returncode, 1)
        self.assertEqual((run.stdout, run.stderr), ("lib backup []\n", "to stderr\n"))
        # Two pipes: the body holds both streams in arrival order, which select may swap.
        [mail] = [ast.literal_eval(line) for line in self.mails()]
        self.assertEqual(mail[:-1], ["-t", "sd-db backup FAILED", "-k", "status", "-F", "-c", "ntfy,email", "-b"])
        self.assertEqual(sorted(mail[-1].splitlines()), ["lib backup []", "to stderr"])

    def test_a_line_the_backup_flushed_survives_a_stop(self) -> None:
        """pack sd:5552: a time bound TERMs the job's group, and the launcher held every line until exit.

        So a prune stopped after it removed copies left no `removed` line in the log.
        """

        steer = {"PYTHONPATH": str(self.root / "decoy"), "SD_NOTIFY": str(self.notify),
                 "FAKE_BACKUP_EXIT": "0", "FAKE_BACKUP_HANG": "1"}
        process = subprocess.Popen([sys.executable, str(self.root / "bin" / "sd"), "db", "backup", "--prune-only"],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                   env=clean_environment(**steer), start_new_session=True)
        try:
            select.select([process.stdout], [], [], 10)
        finally:
            os.killpg(process.pid, signal.SIGTERM)
            out, _ = process.communicate(timeout=60)
        self.assertEqual(out, "lib backup ['--prune-only']\n")

    def test_a_broken_source_mails_its_own_title_and_keeps_exit_three(self) -> None:
        run = self.run_sd_db("backup", FAKE_BACKUP_EXIT="3")
        self.assertEqual(run.returncode, 3)
        self.assertEqual(self.mails()[0].split(", ")[1], "'sd-db backup: the source is referentially broken'")

    def test_a_mail_that_cannot_leave_is_said_and_the_failure_stays(self) -> None:
        run = self.run_sd_db("backup", FAKE_BACKUP_EXIT="5", SD_NOTIFY=str(self.root / "absent"))
        self.assertEqual(run.returncode, 1)
        self.assertIn("sd-db backup: the failure mail did not leave", run.stderr)


class ThroughTheShim(LauncherTree):
    """sd:11278: `bin/sd-db` runs `sd db`; each verb group answers the same both ways."""

    def assert_same(self, *argv: str, **extra: str) -> subprocess.CompletedProcess[str]:
        new, old = self.run_sd_db(*argv, **extra), self.run_shim(*argv, **extra)
        self.assertEqual((old.returncode, old.stdout, old.stderr), (new.returncode, new.stdout, new.stderr))
        return new

    def test_every_cli_verb_answers_the_same_both_ways(self) -> None:
        for verb in CLI_VERBS:
            with self.subTest(verb=verb):
                run = self.assert_same(verb, "x")
                self.assertEqual((run.returncode, run.stdout), (7, f"lib cli [{verb!r}, 'x']\n"), run.stderr)

    def test_every_verb_help_answers_the_same_both_ways(self) -> None:
        for verb in (*CLI_VERBS, "fence"):
            with self.subTest(verb=verb):
                run = self.assert_same(verb, "--help")
                self.assertEqual(run.returncode, 0)
                self.assertIn("Usage: sd db <verb>", run.stderr)

    def test_help_and_unknown_verbs_answer_the_same_both_ways(self) -> None:
        for argv, code in (((), 1), (("help",), 0), (("--help",), 0), (("nope",), 1)):
            with self.subTest(argv=argv):
                self.assertEqual(self.assert_same(*argv).returncode, code)

    def test_backup_answers_the_same_both_ways(self) -> None:
        for code, want in (("0", 0), ("5", 1), ("3", 3)):
            with self.subTest(exit=code):
                self.assertEqual(self.assert_same("backup", FAKE_BACKUP_EXIT=code).returncode, want)

    def test_serve_answers_the_same_both_ways(self) -> None:
        run = self.assert_same("serve", "--port", "0")
        self.assertEqual((run.returncode, run.stdout), (0, "lib serve ['--port', '0']\n"), run.stderr)

    def test_the_shim_runs_sd_db_from_its_real_path_through_a_link(self) -> None:
        """machine-setup links `bin/` entrypoints onto PATH; the shim finds `sd` beside its target."""
        links = self.root / "links"
        links.mkdir()
        (links / "sd-db").symlink_to(self.root / "bin" / "sd-db")
        run = subprocess.run([sys.executable, str(links / "sd-db"), "repo", "list"], capture_output=True, text=True,
                             env=clean_environment(PYTHONPATH=str(self.root / "decoy")), timeout=60)
        self.assertEqual((run.returncode, run.stdout), (7, "lib cli ['repo', 'list']\n"), run.stderr)

    def test_sd_db_after_a_leading_directory_runs_there(self) -> None:
        (self.root / "here").mkdir()
        self.write("lib/sd_db/jobs/cli.py", "import os\ndef main(argv):\n    print(os.getcwd())\n    return 0\n")
        run = self.run_bin(["sd", "-C", str(self.root / "here"), "db", "status"])
        self.assertEqual((run.returncode, run.stdout.strip()), (0, str((self.root / "here").resolve())), run.stderr)


class NoVenvCopyAnswers(LauncherTree):
    """sd:3280: `lib/` ahead of the database still answers; a `.venv` copy built for the database never does."""

    def setUp(self) -> None:
        super().setUp()
        schema = ("import os, pathlib\nSCHEMA_VERSION = {built}\n"
                  "def default_path():\n    return pathlib.Path(os.environ['FAKE_DB'])\n"
                  "class Connection:\n    def close(self):\n        pass\n"
                  "def connect(path, write=True):\n    return Connection()\n"
                  "def schema_version(connection):\n    return 27\n")
        venv = ".venv/lib/python3.13/site-packages"
        self.write("lib/sd_db/__init__.py", schema.format(built=28))
        self.write("lib/sd_db/schema.py", "SCHEMA_VERSION = 28\n")
        self.write(f"{venv}/sd_db/__init__.py", schema.format(built=27))
        self.write(f"{venv}/sd_db/schema.py", "SCHEMA_VERSION = 27\n")
        self.write(f"{venv}/sd_db/jobs/__init__.py", "")
        self.write(f"{venv}/sd_db/jobs/cli.py", FAKE_CLI.replace("lib cli", "venv cli"))
        self.write(f"{venv}/sd_db/jobs/backup.py", FAKE_BACKUP.replace("lib backup", "venv backup"))
        self.write(f"{venv}/sd_db/serve.py", FAKE_SERVE.replace("lib serve", "venv serve"))
        self.write("sd.db", "")

    def run_sd_db(self, *argv: str, **extra: str) -> subprocess.CompletedProcess[str]:
        return super().run_sd_db(*argv, **{"FAKE_DB": str(self.root / "sd.db"), **extra})

    def test_every_cli_verb_runs_lib(self) -> None:
        for verb in CLI_VERBS:
            with self.subTest(verb=verb):
                run = self.run_sd_db(verb, "x")
                self.assertEqual((run.returncode, run.stdout), (7, f"lib cli [{verb!r}, 'x']\n"), run.stderr)

    def test_serve_runs_lib(self) -> None:
        run = self.run_sd_db("serve", "--port", "0")
        self.assertEqual((run.returncode, run.stdout), (0, "lib serve ['--port', '0']\n"), run.stderr)

    def test_backup_runs_lib(self) -> None:
        run = self.run_sd_db("backup", FAKE_BACKUP_EXIT="0")
        self.assertEqual((run.returncode, run.stdout, run.stderr), (0, "lib backup []\n", "to stderr\n"))


class TheRealLibrary(unittest.TestCase):
    def test_init_status_and_an_empty_repo_list_answer_from_the_copied_library(self) -> None:
        home = tempfile.mkdtemp(prefix="sd-db-home-")
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)

        def sd_db(*argv: str, entry: tuple[Path, ...] = (SD, Path("db"))) -> subprocess.CompletedProcess[str]:
            return subprocess.run([sys.executable, *map(str, entry), *argv], capture_output=True, text=True,
                                  env=clean_environment(HOME=home, XDG_CONFIG_HOME=home), timeout=120)

        self.assertEqual(sd_db("init").returncode, 0)
        listed = sd_db("repo", "list")
        self.assertEqual((listed.returncode, listed.stdout),
                         (1, "sd-db: the `repo` table is empty; run `bin/sd db repo seed`\n"))
        shimmed = sd_db("repo", "list", entry=(SHIM,))
        self.assertEqual((shimmed.returncode, shimmed.stdout, shimmed.stderr),
                         (listed.returncode, listed.stdout, listed.stderr))
        status = sd_db("status")
        self.assertEqual(status.returncode, 0, status.stderr)
        schema = (REPO_ROOT / "lib" / "sd_db" / "schema.py").read_text(encoding="utf-8")
        version = next(line.split("=")[1].strip() for line in schema.splitlines()
                       if line.startswith("SCHEMA_VERSION ="))
        self.assertIn(version, status.stdout)
        self.assertIn(str(Path(home) / ".local" / "share" / "sd" / "sd.db"), status.stdout)


class NoRetiredEntrypoint(unittest.TestCase):
    """sd:3370: no message names `sd-db.sh`, which sd:3281 retired with `local-sd-db`."""

    def test_no_string_in_bin_or_lib_names_sd_db_sh(self) -> None:
        sources = [path for path in (REPO_ROOT / "bin").iterdir()
                   if path.is_file() and (path.suffix == ".py" or path.read_bytes().startswith(b"#!/usr/bin/env python3"))]
        sources += sorted((REPO_ROOT / "lib" / "sd_db").rglob("*.py"))
        sources += sorted((REPO_ROOT / "lib" / "sd_pack").glob("*.py"))
        found = []
        for path in sources:
            tree = ast.parse(path.read_text(encoding="utf-8"))
            docstrings = {id(node.body[0].value) for node in ast.walk(tree)
                          if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
                          and node.body and isinstance(node.body[0], ast.Expr)
                          and isinstance(node.body[0].value, ast.Constant)}
            found += [f"{path.relative_to(REPO_ROOT)}:{node.lineno}" for node in ast.walk(tree)
                      if isinstance(node, ast.Constant) and isinstance(node.value, str)
                      and "sd-db.sh" in node.value and id(node) not in docstrings]
        self.assertGreater(len(sources), 50)
        self.assertEqual(found, [])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
