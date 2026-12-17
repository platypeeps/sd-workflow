"""Fixtures for bin/sd-check: real repositories, real subprocesses, real exits.

Every case here runs the executable the way a user would, so the exit code
under test is the exit code a caller sees. The checks the fixtures declare are
short `python3 -c` commands rather than `make` targets: the runner's contract
is about statuses and exit codes, not about which build tool happens to be
installed on the machine running the suite.
"""

from __future__ import annotations

import argparse
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import pathlib
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
from typing import Any

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
SD_CHECK = REPO_ROOT / "bin" / "sd-check"
if str(REPO_ROOT / "bin") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "bin"))
    sys.path.insert(1, str(REPO_ROOT / "lib" / "sd_pack"))

import sd_lib  # noqa: E402

from tests.clean_env import clean_environment  # noqa: E402

PY = shlex.quote(sys.executable)
_LOADER = importlib.machinery.SourceFileLoader("sd_check_module", str(SD_CHECK))
SD_CHECK_MODULE = importlib.util.module_from_spec(importlib.util.spec_from_loader(_LOADER.name, _LOADER))
_LOADER.exec_module(SD_CHECK_MODULE)


class CheckFixture(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = pathlib.Path(self._tmp.name).resolve()
        # A home of the fixture's own: `sd-check --base` reads the repository row (sd:5109),
        # and the operator's database is no place for a fixture to read or write.
        self.home = self.tmp / "home"
        self.home.mkdir()

    def make_repo(self, name: str = "repo") -> pathlib.Path:
        root = self.tmp / name
        root.mkdir(parents=True)
        # `core.excludesFile` is set per-repo to nowhere because the machine
        # running these tests may have the pack installed, and the one line the
        # installer puts in the user's global excludes is `CLAUDE.local.md` --
        # the very file the purity test expects `git status` to report as
        # untracked. Without this the fixture inherits the developer's global
        # excludes and the assertion below silently depends on machine state.
        for args in (
            ("init", "-b", "main"),
            ("config", "user.email", "test@example.com"),
            ("config", "user.name", "Test User"),
            ("config", "core.excludesFile", "/dev/null"),
        ):
            subprocess.run(
                ["git", *args], cwd=str(root), check=True, capture_output=True, text=True
            )
        return root

    def declare(self, root: pathlib.Path, **commands: str) -> None:
        body = "".join(f"{name}: {value}\n" for name, value in commands.items())
        (root / sd_lib.LOCAL_FILE_NAME).write_text(
            f"{sd_lib.LOCAL_BLOCK_START}\n{body}{sd_lib.LOCAL_BLOCK_END}\n",
            encoding="utf-8",
        )

    def run_check(
        self, root: pathlib.Path, *args: str
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(SD_CHECK), *args],
            cwd=str(root),
            capture_output=True,
            text=True,
            env={**os.environ, "HOME": str(self.home), "XDG_CONFIG_HOME": str(self.home / ".config")},
        )

    def run_json(self, root: pathlib.Path, *args: str) -> dict[str, Any]:
        completed = self.run_check(root, "--json", *args)
        self.assertNotEqual(completed.returncode, 2, completed.stderr)
        loaded = json.loads(completed.stdout)
        assert isinstance(loaded, dict)
        loaded["_exit"] = completed.returncode
        return loaded

    def statuses(self, result: dict[str, Any]) -> dict[str, str]:
        return {record["name"]: record["status"] for record in result["checks"]}


class ExitCodeTests(CheckFixture):
    def test_all_green_exits_zero(self) -> None:
        root = self.make_repo()
        self.declare(root, check=f"{PY} -c pass")
        completed = self.run_check(root)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("sd-check: pass", completed.stdout)

    def test_a_check_reads_its_tree_as_pwd_not_the_callers_folder(self) -> None:
        """sd:11072: the check ran with cwd set to the tree but PWD left at the caller's folder, so a
        Makefile reading $(PWD) mounted the caller's home and its make test failed."""
        root = self.make_repo()
        script = "import os; open('pwd.txt', 'w').write(os.environ.get('PWD', ''))"
        self.declare(root, check=f"{PY} -c {shlex.quote(script)}")
        completed = subprocess.run(
            [sys.executable, str(SD_CHECK), "-C", str(root)], cwd=str(self.tmp), capture_output=True,
            text=True, env=clean_environment(HOME=str(self.home), XDG_CONFIG_HOME=str(self.home / ".config"),
                                             PWD=str(self.tmp)))
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual((root / "pwd.txt").read_text(encoding="utf-8"), str(root))

    def test_a_failing_check_exits_one(self) -> None:
        root = self.make_repo()
        self.declare(root, check=f'{PY} -c "raise SystemExit(3)"')
        completed = self.run_check(root)
        self.assertEqual(completed.returncode, 1)
        self.assertIn("sd-check: fail", completed.stdout)

    def test_controlled_errors_exit_two_without_a_traceback(self) -> None:
        loose = self.tmp / "loose"
        loose.mkdir()
        repo = self.make_repo("declared")
        self.declare(repo, check=f"{PY} -c pass")
        broken = self.make_repo("broken")
        (broken / sd_lib.LOCAL_FILE_NAME).write_text(
            f"{sd_lib.LOCAL_BLOCK_START}\ncheck: true\n", encoding="utf-8"
        )
        bare = self.make_repo("bare")

        cases = [
            ("outside a repository", loose, ()),
            ("unknown --only name", repo, ("--only", "bogus")),
            ("--only an undetected check", repo, ("--only", "lint")),
            ("unterminated local block", broken, ()),
            ("non-positive timeout", repo, ("--timeout", "0")),
            ("--only with nothing detected", bare, ("--only", "check")),
        ]
        for label, root, args in cases:
            with self.subTest(label):
                completed = self.run_check(root, *args)
                self.assertEqual(completed.returncode, 2, completed.stdout)
                self.assertIn("sd-check: error:", completed.stderr)
                self.assertNotIn("Traceback", completed.stderr)


class HiddenBuildFileTests(CheckFixture):
    """sd:1894: the local block replaces build-file detection whole, so say what it hides."""

    def package(self, root: pathlib.Path, *names: str) -> None:
        scripts = {name: "exit 0" for name in names}
        (root / "package.json").write_text(json.dumps({"scripts": scripts}), encoding="utf-8")

    def test_a_block_without_check_names_the_check_script_it_hides(self) -> None:
        root = self.make_repo()
        self.package(root, "check", "test", "lint")
        self.declare(root, test=f"{PY} -c pass", lint=f"{PY} -c pass")
        result = self.run_json(root)
        self.assertEqual(result["source"], "local-block")
        [warning] = result["warnings"]
        self.assertIn("package.json defines check (npm run check)", warning)
        self.assertIn("warning: CLAUDE.local.md replaces package.json detection", self.run_check(root).stdout)

    def test_a_block_that_omits_a_makefile_target_names_it(self) -> None:
        root = self.make_repo()
        (root / "Makefile").write_text("test:\n\t@true\nlint:\n\t@true\n", encoding="utf-8")
        self.declare(root, test=f"{PY} -c pass")
        [warning] = self.run_json(root)["warnings"]
        self.assertIn("Makefile defines lint (make lint)", warning)

    def test_a_block_that_declares_check_hides_nothing(self) -> None:
        root = self.make_repo()
        self.package(root, "check", "test", "lint")
        self.declare(root, check=f"{PY} -c pass")
        self.assertEqual(self.run_json(root)["warnings"], [])

    def test_no_build_file_or_an_unreadable_one_warns_about_nothing(self) -> None:
        bare, broken = self.make_repo("bare"), self.make_repo("broken")
        (broken / "package.json").write_text("{not json", encoding="utf-8")
        for root in (bare, broken):
            with self.subTest(root=root.name):
                self.declare(root, test=f"{PY} -c pass")
                result = self.run_json(root)
                self.assertEqual((result["_exit"], result["warnings"]), (0, []))

    def test_a_build_file_answering_alone_carries_no_warning(self) -> None:
        root = self.make_repo()
        (root / "Makefile").write_text("check:\n\t@true\n", encoding="utf-8")
        result = self.run_json(root)
        self.assertEqual((result["source"], result["warnings"]), ("makefile", []))


class JsonShapeTests(CheckFixture):
    def test_one_object_naming_every_check(self) -> None:
        root = self.make_repo()
        self.declare(
            root,
            check=f'{PY} -c "print(\'hello\')"',
            lint=f"{PY} -c pass",
        )
        result = self.run_json(root)
        self.assertEqual(result["_exit"], 0)
        self.assertEqual(result["tool"], "sd-check")
        self.assertEqual(result["source"], "local-block")
        self.assertEqual(result["status"], "pass")
        self.assertFalse(result["dry_run"])
        self.assertEqual(
            [record["name"] for record in result["checks"]], list(sd_lib.CHECK_NAMES)
        )
        by_name = {record["name"]: record for record in result["checks"]}
        self.assertEqual(by_name["check"]["status"], "pass")
        self.assertEqual(by_name["check"]["exit_code"], 0)
        self.assertIn("hello", by_name["check"]["stdout"])
        self.assertGreaterEqual(by_name["check"]["duration_seconds"], 0.0)
        self.assertEqual(by_name["test"]["status"], "absent")
        self.assertIsNone(by_name["test"]["command"])
        self.assertEqual(by_name["lint"]["status"], "skipped")
        self.assertEqual(by_name["lint"]["reason"], "covered by the check entrypoint")
        for record in result["checks"]:
            self.assertEqual(
                set(record),
                {
                    "name",
                    "command",
                    "status",
                    "exit_code",
                    "duration_seconds",
                    "reason",
                    "stdout",
                    "stderr",
                    "output_truncated",
                    "output_path",
                    "failed_shards",
                    "failed_steps",
                    "failure",
                },
            )
            self.assertIn(record["status"], {"pass", "fail", "skipped", "absent"})

    def test_failure_is_attributed_to_the_check_that_failed(self) -> None:
        root = self.make_repo()
        self.declare(
            root,
            test=f'{PY} -c "import sys; sys.stderr.write(\'boom\'); raise SystemExit(2)"',
            lint=f"{PY} -c pass",
        )
        result = self.run_json(root)
        self.assertEqual(result["_exit"], 1)
        self.assertEqual(result["status"], "fail")
        by_name = {record["name"]: record for record in result["checks"]}
        self.assertEqual(by_name["test"]["status"], "fail")
        self.assertEqual(by_name["test"]["exit_code"], 2)
        self.assertIn("boom", by_name["test"]["stderr"])
        self.assertEqual(by_name["lint"]["status"], "pass")
        self.assertEqual(by_name["lint"]["stderr"], "")


class WholeOutputTests(CheckFixture):
    """sd:2558. The report keeps each stream's tail, so a shard that failed
    early in a long run was in neither; prepare named a failed gate without
    the test that failed it."""

    SHARD = "shard tests.test_middle: 4s exit=1"

    def long_failing_run(self, root: pathlib.Path) -> None:
        (root / "suite.py").write_text(
            "import sys\n"
            "print('first line of the run')\n"
            "for index in range(3000):\n"
            "    print(f'filler {index}')\n"
            "    if index == 1500:\n"
            f"        print('shard tests.test_fine: 2s exit=0')\n"
            f"        print({self.SHARD!r})\n"
            "print('last line of the run')\n"
            "sys.exit(1)\n",
            encoding="utf-8",
        )
        self.declare(root, check=f"{PY} suite.py")

    def test_a_failed_shard_in_the_middle_is_named_and_the_file_holds_everything(self) -> None:
        root = self.make_repo()
        self.long_failing_run(root)
        result = self.run_json(root)
        record = {row["name"]: row for row in result["checks"]}["check"]
        self.assertEqual(record["status"], "fail")
        self.assertTrue(record["output_truncated"])
        self.assertNotIn(self.SHARD, record["stdout"])
        self.assertEqual(record["failed_shards"], [self.SHARD])
        kept = pathlib.Path(record["output_path"])
        self.assertEqual(kept.parent, (root / ".git" / "sd-check-output").resolve())
        text = kept.read_text(encoding="utf-8")
        for line in ("first line of the run", "filler 0", self.SHARD, "filler 2999", "last line of the run"):
            self.assertIn(line, text)

    def test_the_human_report_names_the_failed_shard_and_the_file(self) -> None:
        root = self.make_repo()
        self.long_failing_run(root)
        completed = self.run_check(root)
        self.assertEqual(completed.returncode, 1)
        self.assertIn(f"failed {self.SHARD}", completed.stdout)
        self.assertIn("whole output: ", completed.stdout)

    def test_a_passing_check_keeps_no_file(self) -> None:
        root = self.make_repo()
        self.declare(root, check=f"{PY} -c pass")
        record = self.run_json(root)["checks"][0]
        self.assertIsNone(record["output_path"])
        self.assertFalse((root / ".git" / "sd-check-output").exists())


class FailedStepTests(CheckFixture):
    """sd:2608. A failed gate read `failed_shards: []` on every row a reader
    looked at when the step that failed was no shard: a make target, a suite
    of another runner, or a command that names nothing. A failed check now
    always names its step and carries the failing part of its output."""

    def run_failing(self, root: pathlib.Path, script: str, *args: str) -> dict[str, Any]:
        (root / "run.py").write_text(script, encoding="utf-8")
        self.declare(root, check=f"{PY} run.py")
        result = self.run_json(root, *args)
        self.assertEqual(result["status"], "fail")
        return {row["name"]: row for row in result["checks"]}["check"]

    def test_a_make_target_that_fails_outside_a_shard_is_the_step(self) -> None:
        root = self.make_repo()
        (root / "Makefile").write_text(
            "check: docs-lint test\n"
            "docs-lint:\n\t@echo 'docs-lint: README.md cites a missing anchor' && exit 3\n"
            "test:\n\t@echo 'shard tests.test_fine: 1s exit=0'\n",
            encoding="utf-8",
        )
        record = {row["name"]: row for row in self.run_json(root)["checks"]}["check"]
        self.assertEqual(record["status"], "fail")
        self.assertEqual(record["failed_shards"], [])
        self.assertEqual(record["failed_steps"], ["make target docs-lint"])
        self.assertIn("README.md cites a missing anchor", record["failure"])

    def test_a_suite_another_runner_names_as_failed_is_the_step(self) -> None:
        record = self.run_failing(self.make_repo(), (
            "import sys\n"
            "print('== shared')\nprint('FAIL: test_one (tests.test_shared.Case.test_one)')\n"
            "print('AssertionError: 2 != 3')\n"
            "sys.stderr.write('check.sh: failed: shared macos; logs kept in /tmp/example\\n')\n"
            "sys.exit(1)\n"))
        self.assertEqual(record["failed_steps"], ["suite shared", "suite macos"])
        self.assertIn("FAIL: test_one (tests.test_shared.Case.test_one)", record["failure"])
        self.assertIn("AssertionError: 2 != 3", record["failure"])

    def test_a_disk_error_in_the_output_never_becomes_a_step_even_on_a_low_volume(self) -> None:
        """Review of sd:11070, round 3: a test can print a disk error, and the gate's rerun reads the steps,
        so no step comes from that text, however full the volume is; the gate's summary says the volume is low."""
        root = self.make_repo()
        quote = ("import sys\n"
                 "print(\"AssertionError: 'ENOSPC' != '[Errno 28] No space left on device'\")\n"
                 "sys.stderr.write('npm ERR! code ENOSPC\\n')\nsys.exit(1)\n")
        record: dict[str, object] = {"name": "check"}
        usage = shutil._ntuple_diskusage  # type: ignore[attr-defined]
        with unittest.mock.patch.object(shutil, "disk_usage", return_value=usage(10, 9, 1)):
            SD_CHECK_MODULE.record_run(record, [sys.executable, "-c", quote], root, 60, None)
        self.assertEqual(record["failed_steps"], ["check exit 1"])

    def test_a_failure_that_names_no_step_names_the_check_and_its_exit(self) -> None:
        record = self.run_failing(self.make_repo(), "import sys\nprint('boom at the end')\nsys.exit(4)\n")
        self.assertEqual(record["failed_steps"], ["check exit 4"])
        self.assertIn("boom at the end", record["failure"])

    def test_a_check_that_timed_out_names_the_timeout(self) -> None:
        record = self.run_failing(self.make_repo(), "import time\ntime.sleep(30)\n", "--timeout", "2")
        self.assertEqual(record["failed_steps"], ["check: timed out after 2s"])

    def test_a_check_that_timed_out_keeps_its_output_and_names_the_shard_that_hung(self) -> None:
        """sd:3414: three gates timed out and kept no output, so nobody could tell which shard hung."""
        record = self.run_failing(self.make_repo(), (
            "import time\n"
            "print('shard tests.test_done: start')\nprint('shard tests.test_done: 0s exit=0')\n"
            "print('shard tests.test_hang: start', flush=True)\n"
            "time.sleep(30)\n"), "--timeout", "2")
        self.assertEqual(record["reason"], "timed out after 2s")
        self.assertIn("shard tests.test_hang: start", record["stdout"])
        self.assertEqual(record["failed_shards"], ["shard tests.test_hang: unfinished"])
        self.assertEqual(record["failed_steps"], ["shard tests.test_hang: unfinished"])
        self.assertIn("shard tests.test_hang: start", record["failure"])
        self.assertIn("shard tests.test_hang: start", pathlib.Path(record["output_path"]).read_text(encoding="utf-8"))

    def test_a_failed_shard_carries_its_own_failure_though_the_tail_misses_it(self) -> None:
        record = self.run_failing(self.make_repo(), (
            "import sys\n"
            "print('shard tests.test_before: start')\nprint('ValueError: logged by a passing shard')\n"
            "print('shard tests.test_before: 0s exit=0')\n"
            "print('shard tests.test_early: start')\n"
            "print('FAIL: test_cap (tests.test_early.Budget.test_cap)')\n"
            "print('AssertionError: 4689 not less than or equal to 4683')\n"
            "for index in range(40):\n"
            "    print(f'  traceback frame {index} of the failing test')\n"
            "print('FAILED (failures=1)')\n"
            "print('shard tests.test_early: 0s exit=1')\n"
            "for index in range(3000):\n"
            "    print(f'shard tests.test_late_{index}: 0s exit=0')\n"
            "sys.stderr.write('make: *** [test] Error 1\\n')\n"
            "sys.exit(2)\n"))
        self.assertNotIn("AssertionError: 4689", record["stdout"])
        self.assertEqual(record["failed_steps"], ["shard tests.test_early: 0s exit=1", "make target test"])
        self.assertIn("FAIL: test_cap (tests.test_early.Budget.test_cap)", record["failure"])
        self.assertIn("AssertionError: 4689 not less than or equal to 4683", record["failure"])
        self.assertNotIn("test_late_2999", record["failure"])
        self.assertNotIn("logged by a passing shard", record["failure"])

    def test_the_human_report_names_the_step_and_the_failure(self) -> None:
        root = self.make_repo()
        self.declare(root, check=f"{PY} -c \"import sys; print('it broke'); sys.exit(5)\"")
        completed = self.run_check(root)
        self.assertEqual(completed.returncode, 1)
        self.assertIn("failed step: check exit 5", completed.stdout)
        self.assertIn("[failure]\nit broke", completed.stdout)

    def test_a_passing_or_skipped_check_names_no_step(self) -> None:
        root = self.make_repo()
        self.declare(root, check=f"{PY} -c pass", lint=f"{PY} -c pass")
        for record in self.run_json(root)["checks"]:
            self.assertEqual((record["failed_steps"], record["failure"]), ([], ""), record["name"])


class AbsentTests(CheckFixture):
    def test_a_repository_with_no_entrypoints_is_absent_not_failed(self) -> None:
        root = self.make_repo()
        result = self.run_json(root)
        self.assertEqual(result["_exit"], 0)
        self.assertEqual(result["status"], "absent")
        self.assertIsNone(result["source"])
        self.assertEqual(
            self.statuses(result), {"check": "absent", "test": "absent", "lint": "absent"}
        )

    def test_absent_is_distinct_from_skipped(self) -> None:
        root = self.make_repo()
        self.declare(root, check=f"{PY} -c pass", test=f"{PY} -c pass")
        self.assertEqual(
            self.statuses(self.run_json(root)),
            {"check": "pass", "test": "skipped", "lint": "absent"},
        )


def witness_snippet(witness: pathlib.Path) -> str:
    """A Python snippet that creates `witness`, as one shell word.

    The two quoting layers are separate and must stay that way: `!r` produces
    the Python string literal, and the caller wraps the whole snippet in
    `shlex.quote` for the shell. Quoting for the shell first and then taking
    `!r` would bake the shell quotes into the Python string, so a path that
    needed quoting would be created under a different name -- and every
    assertion below that the command did NOT run would pass for the wrong
    reason.
    """
    return f"open({str(witness)!r}, 'w').close()"


class DryRunTests(CheckFixture):
    def test_prints_the_plan_and_runs_nothing(self) -> None:
        root = self.make_repo()
        witness = root / "witness"
        self.declare(
            root,
            check=f"{PY} -c {shlex.quote(witness_snippet(witness))}",
        )
        completed = self.run_check(root, "--dry-run")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("dry run", completed.stdout)
        self.assertFalse(witness.exists())

    def test_dry_run_json_reports_the_command_it_would_run(self) -> None:
        root = self.make_repo()
        self.declare(root, check=f"{PY} -c pass")
        result = self.run_json(root, "--dry-run")
        self.assertEqual(result["_exit"], 0)
        self.assertTrue(result["dry_run"])
        by_name = {record["name"]: record for record in result["checks"]}
        self.assertEqual(by_name["check"]["status"], "skipped")
        self.assertEqual(by_name["check"]["reason"], "dry run")
        self.assertEqual(by_name["check"]["command"][:2], [sys.executable, "-c"])

    def test_a_dry_run_of_a_failing_check_still_exits_zero(self) -> None:
        root = self.make_repo()
        self.declare(root, check=f'{PY} -c "raise SystemExit(1)"')
        self.assertEqual(self.run_check(root, "--dry-run").returncode, 0)


class OnlyTests(CheckFixture):
    def test_only_runs_one_and_skips_the_rest(self) -> None:
        root = self.make_repo()
        witness = root / "witness"
        self.declare(
            root,
            check=f"{PY} -c {shlex.quote(witness_snippet(witness))}",
            lint=f"{PY} -c pass",
        )
        result = self.run_json(root, "--only", "lint")
        self.assertEqual(result["_exit"], 0)
        self.assertEqual(
            self.statuses(result), {"check": "skipped", "test": "absent", "lint": "pass"}
        )
        self.assertFalse(witness.exists())


class TimeoutTests(CheckFixture):
    def test_a_check_past_its_timeout_fails_with_a_reason(self) -> None:
        root = self.make_repo()
        self.declare(root, check=f'{PY} -c "import time; time.sleep(30)"')
        result = self.run_json(root, "--timeout", "1")
        self.assertEqual(result["_exit"], 1)
        record = result["checks"][0]
        self.assertEqual(record["status"], "fail")
        self.assertIsNone(record["exit_code"])
        self.assertIn("timed out", record["reason"])


#: A check that records its own pid and a background sleeper's, then waits.
ORPHAN_CHECK = 'sleep 60 &\necho "$$ $!" > pids\nwait\n'


#: The group spawn argv[2] names, in a process whose spawn is slowed after the fork, as a loaded
#: machine deschedules it: `run_group`, `sd-ship`'s `review_process` (sd:5792), `sd writing`'s codex,
#: `sd gate run` and `sd`'s follow (sd:5801). Each runs `orphan.sh`; the codex stub execs it.
SLOW_SPAWN = """import os, pathlib, subprocess, sys, time
sys.path.insert(0, sys.argv[1])
sys.path.insert(0, str(pathlib.Path(sys.argv[1]).parent / "lib"))
sys.path.insert(1, str(pathlib.Path(sys.argv[1]).parent / "lib" / "sd_pack"))
import sd_lib
if sys.argv[2] == "review_process":
    import sd_ship_cli as ship
real = subprocess.Popen._execute_child
def slow(self, *args, **kwargs):
    real(self, *args, **kwargs)
    time.sleep(3)
subprocess.Popen._execute_child = slow
if sys.argv[2] == "review_process":
    ship.review_process(pathlib.Path.cwd(), ["sh", "orphan.sh"], timeout=60)
elif sys.argv[2] == "codex":
    import sd_writing
    os.environ["PATH"] = os.getcwd() + os.pathsep + os.environ["PATH"]
    sd_writing._codex(os.getcwd(), "prompt", model=None, timeout=60)
elif sys.argv[2] == "run_gated":
    import sd_gate_slots
    sys.exit(sd_gate_slots.run_gated(["sh", "orphan.sh"], dict(os.environ), slots=0,
                                     rule=sd_gate_slots.LoadRule(0, 0, "off"), stream=sys.stderr))
elif sys.argv[2] == "follow":
    from sd_db import follow
    follow._run_follow(pathlib.Path("orphan.sh"), dict(os.environ), 60)
else:
    sd_lib.run_group(["sh", "orphan.sh"], cwd=pathlib.Path("."), env=dict(os.environ), timeout=60)
"""

#: How a spawner's process ends on SIGTERM: `sd gate run` forwards it to the command and exits 128 + 15.
SPAWN_TERM_EXIT = {"run_gated": 128 + signal.SIGTERM}

#: How long a test waits for a check to start or an ended group to go: a bound for a loaded machine.
PROCESS_BOUND_SECONDS = 30


def group_exists(pgid: int) -> bool:
    """Whether any process, a zombie included, is still in group `pgid`."""
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def running(pid: int) -> bool:
    """Alive and not a zombie waiting for its parent to reap it."""
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(state) and not state.startswith("Z")


def default_interrupt() -> None:
    """A child of a runner that ignores SIGINT inherits that; the test needs Python's own handler."""
    signal.signal(signal.SIGINT, signal.SIG_DFL)


class ProcessGroupTests(CheckFixture):
    """A stopped or timed-out `sd-check` ends every process its check started (sd:1815).

    `subprocess.run(timeout=)` kills the one process it started, and a signal
    to `sd-check` alone reached no child at all: `make check` and its test
    workers ran on with ppid 1. Real processes, because the defect is in
    which processes a signal reaches.
    """

    def orphan_repo(self, name: str = "repo") -> pathlib.Path:
        root = self.make_repo(name)
        (root / "orphan.sh").write_text(ORPHAN_CHECK, encoding="utf-8")
        self.declare(root, check="sh orphan.sh")
        return root

    @staticmethod
    def kill(pid: int) -> None:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def started(self, pids: pathlib.Path) -> list[int]:
        deadline = time.monotonic() + PROCESS_BOUND_SECONDS
        while not (pids.is_file() and pids.read_text().strip()):
            self.assertLess(time.monotonic(), deadline, "the check never recorded its pids")
            time.sleep(0.05)
        found = [int(word) for word in pids.read_text().split()]
        for pid in found:
            self.addCleanup(self.kill, pid)
        return found

    def survivors(self, pids: list[int]) -> list[int]:
        """What still runs once the check's group is gone, or at `PROCESS_BOUND_SECONDS` if it never goes.

        The first pid leads the group. A killed process can take seconds to
        die on a loaded machine, and a fixed 5 s wait read two dying ones as
        left running (sd:5792); an orphan never dies, so it still fails.
        """
        deadline = time.monotonic() + PROCESS_BOUND_SECONDS
        while group_exists(pids[0]) and time.monotonic() < deadline:
            time.sleep(0.1)
        return [pid for pid in pids if running(pid)]

    def stopped(self, number: int) -> tuple[int, str, list[int]]:
        """Start `sd-check` on the orphan check, send `number` to it alone, as `pkill` does."""
        root = self.orphan_repo()
        # No gate slot: with the operator's home the check queued behind real gates, and under load
        # never wrote its pids (sd:5792). A slot is no part of which processes a signal reaches.
        runner = subprocess.Popen([sys.executable, str(SD_CHECK)], cwd=str(root), stdout=subprocess.DEVNULL,
                                  stderr=subprocess.PIPE, text=True, preexec_fn=default_interrupt,
                                  env=clean_environment(HOME=str(self.home), SD_GATE_SLOTS="0"))
        self.addCleanup(self.kill, runner.pid)
        pids = self.started(root / "pids")
        runner.send_signal(number)
        _, errors = runner.communicate(timeout=30)
        return runner.returncode, errors, self.survivors(pids)

    def test_a_timed_out_check_leaves_nothing_running(self) -> None:
        root = self.orphan_repo()
        # No gate slot, as `stopped` (sd:5792): `--timeout` also bounds the wait for one. 5 s, not 1:
        # at load 38 a 1 s bound ended the check before its shell wrote the pids.
        with unittest.mock.patch.dict(os.environ, {"SD_GATE_SLOTS": "0"}):
            result = self.run_json(root, "--timeout", "5")
        self.assertIn("timed out after", result["checks"][0]["reason"])
        pids = self.started(root / "pids")
        self.assertEqual(self.survivors(pids), [], f"left running after the timeout: {pids}")

    def test_a_terminated_run_takes_its_check_with_it(self) -> None:
        code, _, alive = self.stopped(signal.SIGTERM)
        self.assertEqual(code, -signal.SIGTERM)
        self.assertEqual(alive, [], "left running after sd-check was terminated")

    def test_a_term_during_the_spawn_takes_the_check_with_it(self) -> None:
        """sd:5792: SIGTERM landed while `Popen` was still returning, so no `finally` held the process.

        Under load the check had started and written its pids before the
        parent left `Popen`; `_Terminated` left the group running. sd:5801:
        `sd writing`'s codex, `sd gate run` and `sd`'s follow spawned their
        groups outside `spawn_group`, with no handler yet to end them.
        """
        for spawner in ("run_group", "review_process", "codex", "run_gated", "follow"):
            with self.subTest(spawner=spawner):
                root = self.orphan_repo(spawner)
                (root / "codex").write_text("#!/bin/sh\nexec sh orphan.sh\n", encoding="utf-8")
                (root / "codex").chmod(0o755)
                runner = subprocess.Popen([sys.executable, "-c", SLOW_SPAWN, str(REPO_ROOT / "bin"), spawner],
                                          cwd=str(root), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                          env=clean_environment())
                self.addCleanup(self.kill, runner.pid)
                pids = self.started(root / "pids")
                runner.send_signal(signal.SIGTERM)
                # Not `communicate`: a group `sd gate run` leaves behind holds its streams open.
                runner.wait(timeout=PROCESS_BOUND_SECONDS)
                self.assertEqual(self.survivors(pids), [], "left running after a SIGTERM during the spawn")
                self.assertEqual(runner.returncode, SPAWN_TERM_EXIT.get(spawner, -signal.SIGTERM))

    def test_an_interrupted_run_takes_its_check_with_it(self) -> None:
        code, errors, alive = self.stopped(signal.SIGINT)
        self.assertEqual(code, -signal.SIGINT)
        self.assertNotIn("Traceback", errors)
        self.assertEqual(alive, [], "left running after sd-check was interrupted")

    def test_a_finished_check_leaves_nothing_behind_either(self) -> None:
        root = self.make_repo()
        (root / "leave.sh").write_text('sleep 60 > /dev/null 2>&1 &\necho "$!" > pids\n', encoding="utf-8")
        self.declare(root, check="sh leave.sh")
        result = self.run_json(root)
        pids = self.started(root / "pids")
        self.assertEqual(result["_exit"], 0)
        self.assertEqual(self.survivors(pids), [], f"left running after the check passed: {pids}")


class PurityTests(CheckFixture):
    def test_the_runner_leaves_the_repository_alone(self) -> None:
        root = self.make_repo()
        (root / "README.md").write_text("seed\n", encoding="utf-8")
        subprocess.run(["git", "add", "-A"], cwd=str(root), check=True, capture_output=True)
        subprocess.run(
            ["git", "commit", "-m", "seed"], cwd=str(root), check=True, capture_output=True
        )
        self.declare(root, check=f"{PY} -c pass")
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(root),
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        self.assertEqual(self.run_check(root).returncode, 0)
        after = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(root),
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        self.assertEqual(after.split(), ["??", sd_lib.LOCAL_FILE_NAME])
        self.assertEqual(
            head,
            subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=str(root),
                check=True,
                capture_output=True,
                text=True,
            ).stdout,
        )


#: A fake eslint: any argument file with a line past 80 columns fails, as `max-len` does.
FAKE_ESLINT = """import os, sys
if not os.path.isdir("node_modules"):
    sys.exit("eslint: no node_modules to resolve its config from")
long = [f"{path}:{number}" for path in sys.argv[1:]
        for number, line in enumerate(open(path, encoding="utf-8"), 1) if len(line.rstrip("\\n")) > 80]
print("max-len", *long) if long else None
sys.exit(1 if long else 0)
"""
#: A fake commitlint: a commit after `--from` with no body fails, as `body-empty` does.
FAKE_COMMITLINT = """import subprocess, sys
base = sys.argv[sys.argv.index("--from") + 1]
bodies = subprocess.run(["git", "log", "--format=%b%x00", f"{base}..HEAD"], capture_output=True, text=True,
                        check=True).stdout.split("\\0")[:-1]
empty = [body for body in bodies if not body.strip()]
print("body-empty") if empty else None
sys.exit(1 if empty else 0)
"""
#: `sd-check` on a scratch install whose eslint ignores SIGTERM and records its pid beside the install (sd:14004).
DEAF_LINT = """import importlib.machinery, importlib.util, os, pathlib, sys
loader = importlib.machinery.SourceFileLoader("sd_check_module", sys.argv[1])
check = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
loader.exec_module(check)
def install(scratch, packages, timeout):
    tools = scratch / "node_modules" / ".bin"
    tools.mkdir(parents=True)
    pid = pathlib.Path(os.environ["TMPDIR"]) / "eslint.pid"
    for name in ("eslint", "commitlint"):
        (tools / name).write_text(f'#!/bin/sh\\ntrap "" TERM\\necho $$ > "{pid}"\\nexec sleep 60\\n', encoding="utf-8")
        (tools / name).chmod(0o755)
    return ""
check.install_node_packages = install
check.node_policy = lambda root: {"ci": {"provider": "github"}}
sys.exit(check.main(["--base", "main"]))
"""


def linted(result: dict[str, Any]) -> bool:
    """Whether the run reported a scratch-lint row (sd:13223)."""
    return any(record["name"] == "node-lint" for record in result["checks"])


class NodeLintTests(CheckFixture):
    """sd:13223. A repository whose CI is GitHub's, with no node_modules, ran no lint before a push."""

    def node_repo(self, line: str, body: str, seeded: str = "") -> pathlib.Path:
        """`seeded` names a source the base commit already holds: the branch's own diff never lists it."""
        root = self.make_repo()
        if seeded:
            (root / seeded).write_text("const seeded = 1;\n", encoding="utf-8")
        (root / "package.json").write_text(json.dumps({"devDependencies": {
            "eslint": "^10.16.0", "eslint-config-example": "^8.0.1", "@private/commitlint-config": "^1.1.1",
            "@example/commitlint-config": "^1.0.0", "eslint-plugin-local": "file:../plugin", "left-pad": "^1"}}),
            encoding="utf-8")
        (root / ".npmrc").write_text("@private:registry=https://npm.example.test/\n", encoding="utf-8")
        for args in (("add", "-A"), ("commit", "-q", "-m", "seed\n\nbody"), ("checkout", "-q", "-b", "topic")):
            subprocess.run(["git", *args], cwd=root, check=True, capture_output=True,
                           env=clean_environment())
        (root / "app.js").write_text(line + "\n", encoding="utf-8")
        for args in (("add", "app.js"), ("commit", "-q", "-m", body)):
            subprocess.run(["git", *args], cwd=root, check=True, capture_output=True,
                           env=clean_environment())
        return root

    def check(self, root: pathlib.Path, *extra: str, policy: dict | None = None, tools: tuple[str, ...] = (
            "eslint", "commitlint"), environ: dict[str, str] | None = None,
              install_error: str = "") -> tuple[dict[str, Any], list[list[str]]]:
        installed: list[list[str]] = []
        fakes = {"eslint": FAKE_ESLINT, "commitlint": FAKE_COMMITLINT}

        def install(scratch: pathlib.Path, packages: list[str], timeout: int) -> str:
            installed.append(packages)
            if install_error:
                return install_error
            bin_dir = scratch / "node_modules" / ".bin"
            bin_dir.mkdir(parents=True)
            for name, text in ((name, fakes[name]) for name in tools):
                (bin_dir / name).write_text(f"#!{sys.executable}\n{text}", encoding="utf-8")
                (bin_dir / name).chmod(0o755)
            return ""

        out, here, rendered = io.StringIO(), os.getcwd(), []
        self.addCleanup(os.chdir, here)
        declared = policy if policy is not None else {"ci": {"provider": "github"}}
        with unittest.mock.patch.object(SD_CHECK_MODULE, "node_policy", lambda root: declared), \
                unittest.mock.patch.object(SD_CHECK_MODULE, "install_node_packages", install), \
                unittest.mock.patch.dict(os.environ, {"SD_GATE_SLOTS": "0", "SD_LOCAL_GATE": "0",
                                                      **(environ or {})}), \
                unittest.mock.patch.object(SD_CHECK_MODULE, "render",
                                           lambda result, stream: rendered.append(result)), \
                contextlib.redirect_stdout(out):
            SD_CHECK_MODULE.main(["-C", str(root), *(extra or ("--base", "main"))])
        return (rendered[0] if rendered else json.loads(out.getvalue())), installed

    def test_a_long_line_and_an_empty_body_fail_the_scratch_lint(self) -> None:
        root = self.node_repo("const value = '" + "x" * 80 + "';", "fix: the change")
        result, installed = self.check(root)
        self.assertEqual(result["status"], "fail", result)
        [check] = [record for record in result["checks"] if record["name"] == "node-lint"]
        self.assertIn("max-len ./app.js:1", check["stdout"])
        self.assertIn("body-empty", check["stdout"])
        # Public packages only: the private scope, a file: spec and a non-lint package are left out.
        self.assertEqual(installed, [["eslint@^10.16.0", "eslint-config-example@^8.0.1",
                                      "@example/commitlint-config@^1.0.0"]])
        self.assertFalse(os.path.lexists(root / "node_modules"), "the scratch link outlived the run")
        self.assertIn(SD_CHECK_MODULE.NODE_LINT_WARNING, result["warnings"])

    def test_the_lint_tests_run_the_lint_inside_the_local_gate(self) -> None:
        """sd:14024. The gate exports SD_LOCAL_GATE=1, which turns the scratch lint off; `check` read it from
        the suite's own environment, so every lint test failed, or tested nothing, where the gate passed it on."""
        root = self.node_repo("const value = 1;", "fix: the change\n\nWhy it changed.")
        with unittest.mock.patch.dict(os.environ, {"SD_LOCAL_GATE": "1"}):
            result, installed = self.check(root)
        self.assertEqual((len(installed), linted(result)), (1, True), result)

    def test_a_terminated_lint_leaves_no_scratch_link(self) -> None:
        """sd:14004. An eslint that ignores SIGTERM outlives the group's grace, so the SIGKILL takes the
        lint's shell before its trap ran; `sd-check` then ended itself before its own removal ran."""
        root = self.node_repo("const value = 1;", "fix: the change\n\nWhy it changed.")
        scratch = root.parent / "scratch"
        scratch.mkdir()
        runner = subprocess.Popen(
            [sys.executable, "-c", DEAF_LINT, str(SD_CHECK)], cwd=str(root), stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE, text=True,
            env=clean_environment(SD_GATE_SLOTS="0", SD_LOCAL_GATE="0", TMPDIR=str(scratch)))
        self.addCleanup(ProcessGroupTests.kill, runner.pid)
        started = scratch / "eslint.pid"
        deadline = time.monotonic() + PROCESS_BOUND_SECONDS
        while not (started.is_file() and started.read_text(encoding="utf-8").endswith("\n")):
            self.assertLess(time.monotonic(), deadline, "the lint never started")
            time.sleep(0.05)
        eslint = int(started.read_text(encoding="utf-8"))
        self.addCleanup(ProcessGroupTests.kill, eslint)
        self.assertTrue((root / "node_modules").is_symlink(), "the lint ran without its link")
        runner.send_signal(signal.SIGTERM)
        _, errors = runner.communicate(timeout=PROCESS_BOUND_SECONDS)
        self.assertEqual(runner.returncode, -signal.SIGTERM, errors)
        self.assertFalse(os.path.lexists(root / "node_modules"), "the scratch link outlived the SIGTERM")
        self.assertEqual(list(scratch.glob("sd-check-node-*")), [], "the scratch install outlived the SIGTERM")

    def test_the_local_gate_and_a_receipt_never_take_the_scratch_lint(self) -> None:
        """Review of sd:13223: the gate's clean worktree has no node_modules, so the lint replaced the
        whole suite and a failing repository passed its gate."""
        root = self.node_repo("const value = 1;", "fix: the change\n\nWhy it changed.")
        result, installed = self.check(root, environ={"SD_LOCAL_GATE": "1"})
        self.assertEqual((installed, linted(result)), ([], False))
        args = argparse.Namespace(only=None, scope=None, record_receipt=True, json=False)
        with unittest.mock.patch.object(SD_CHECK_MODULE, "node_policy", lambda root: {"ci": {"provider": "github"}}):
            self.assertEqual(SD_CHECK_MODULE.node_lint_applies(root, args), ([], {}))

    def test_no_machine_caller_takes_the_scratch_lint(self) -> None:
        """Review of sd:13223, round 3. Every tool that runs sd-check reads `--json`: the gate, the
        receipt, the runner, and sd-review's worktree check, whose argv this is (no --base, no
        SD_LOCAL_GATE). Each got the lint as its pass; only a hand run that reads the text takes it."""
        root = self.node_repo("const value = 1;", "fix: the change\n\nWhy it changed.")
        for argv in (("--timeout", "300", "--slot-timeout", "5", "--json"), ("--json", "--base", "main"),
                     ("--json", "--dry-run")):
            with self.subTest(argv=argv):
                result, installed = self.check(root, *argv)
                self.assertEqual((installed, linted(result), result["warnings"]), ([], False, []))

    def test_a_named_tool_the_install_did_not_provide_fails(self) -> None:
        """Review of sd:13223: an install that gave no commitlint ran eslint alone and passed."""
        root = self.node_repo("const value = 1;", "fix: the change\n\nWhy it changed.")
        result, _ = self.check(root, tools=("eslint",))
        self.assertEqual(result["status"], "fail", result)
        [check] = [record for record in result["checks"] if record["name"] == "node-lint"]
        self.assertIn("gave no commitlint command", check["stderr"])

    def test_a_dry_run_plans_the_lint_beside_the_repository_check(self) -> None:
        root = self.node_repo("const value = 1;", "fix: the change\n\nWhy it changed.")
        (root / "Makefile").write_text("check:\n\t@true\ntest:\n\t@true\n", encoding="utf-8")
        result, installed = self.check(root, "--dry-run")
        self.assertEqual(installed, [])
        self.assertIn(SD_CHECK_MODULE.NODE_LINT_WARNING, result["warnings"])
        planned = {record["name"]: record["command"] for record in result["checks"]}
        self.assertEqual((planned["check"], planned["test"], planned["node-lint"][:2]),
                         (["make", "check"], ["make", "test"], ["npm", "install"]), planned)

    def test_with_no_base_and_no_origin_head_the_lint_reads_local_main(self) -> None:
        """Review of sd:13223, round 4: a clone with a local main and no `origin/HEAD`, no --base and no
        policy.base failed with "no merge base", though `sd_lib.branch_base` would name main."""
        root = self.node_repo("const value = '" + "x" * 80 + "';", "fix: the change\n\nWhy it changed.")
        result, _ = self.check(root, "--timeout", "300")
        [check] = [record for record in result["checks"] if record["name"] == "node-lint"]
        self.assertIn("max-len ./app.js:1", check["stdout"], check["stderr"])

    def test_the_fallback_never_takes_the_current_branch_as_its_base(self) -> None:
        """Review of sd:13223, round 7: on main with no --base, no policy.base and no origin/HEAD the
        fallback named main itself, so the fork was HEAD, nothing was linted and the run passed."""
        root = self.node_repo("const value = '" + "x" * 80 + "';", "fix: the change")
        for args in (("checkout", "-q", "main"), ("merge", "-q", "--ff-only", "topic"), ("branch", "-q", "-D", "topic")):
            subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, env=clean_environment())
        result, _ = self.check(root, "--timeout", "300")
        self.assertEqual(result["status"], "fail", result)

    def test_with_no_base_given_the_lint_reads_the_declared_base(self) -> None:
        """Review of sd:13223: with no --base the lint read `origin/HEAD`, which this clone lacks; the
        row's policy.base names the branch."""
        root = self.node_repo("const value = '" + "x" * 80 + "';", "fix: the change\n\nWhy it changed.")
        result, _ = self.check(root, "--timeout", "300", policy={"ci": {"provider": "github"}, "base": "main"})
        [check] = [record for record in result["checks"] if record["name"] == "node-lint"]
        self.assertIn("max-len ./app.js:1", check["stdout"], check)

    def uncommitted_long_line(self, edited: str, stage: bool) -> None:
        root = self.node_repo("const value = 1;", "fix: the change\n\nWhy it changed.", seeded="seeded.js")
        (root / edited).write_text("const value = '" + "x" * 80 + "';\n", encoding="utf-8")
        if stage:
            subprocess.run(["git", "add", edited], cwd=root, check=True, capture_output=True,
                           env=clean_environment())
        result, _ = self.check(root)
        self.assertEqual(result["status"], "fail", result)
        [check] = [record for record in result["checks"] if record["name"] == "node-lint"]
        self.assertIn(f"max-len ./{edited}:1", check["stdout"], check)

    def test_a_staged_edit_is_linted(self) -> None:
        """Review of sd:13223, ruling on the scratch check: its source diff compared two commits, so an
        edit not yet committed was never linted and the check passed where the configured one failed."""
        self.uncommitted_long_line("seeded.js", stage=True)

    def test_an_unstaged_edit_is_linted(self) -> None:
        self.uncommitted_long_line("seeded.js", stage=False)

    def test_an_untracked_source_is_linted(self) -> None:
        self.uncommitted_long_line("new.js", stage=False)

    def test_a_file_deleted_in_the_working_tree_is_not_linted(self) -> None:
        root = self.node_repo("const value = 1;", "fix: the change\n\nWhy it changed.")
        (root / "app.js").unlink()
        result, _ = self.check(root)
        self.assertEqual(result["status"], "pass", result)

    def test_a_failed_change_listing_fails_the_check(self) -> None:
        """A failed git read is an unknown result, never a pass."""
        root = self.node_repo("const value = 1;", "fix: the change\n\nWhy it changed.")
        real = SD_CHECK_MODULE.sd_lib.git_output
        broken = lambda args, where: None if args[:1] == ["diff"] else real(args, where)  # noqa: E731
        with unittest.mock.patch.object(SD_CHECK_MODULE.sd_lib, "git_output", broken):
            result, _ = self.check(root)
        self.assertEqual(result["status"], "fail", result)
        [check] = [record for record in result["checks"] if record["name"] == "node-lint"]
        self.assertIn("could not list", check["stderr"])

    def test_the_repository_check_keeps_its_verdict_beside_the_lint(self) -> None:
        """Review of sd:13223, round 5, and the lane review at d15c929263b1. Class: the lint answering
        for an entrypoint the repository owns. It replaced `check`, so a failing repository check
        passed on a clean lint. It runs beside the check, and the precheck still runs first."""
        root = self.node_repo("const value = 1;", "fix: the change\n\nWhy it changed.")
        (root / "Makefile").write_text(
            "precheck:\n\t@touch prechecked\ncheck:\n\t@exit 1\ntest:\n\t@true\n", encoding="utf-8")
        result, _ = self.check(root, "--timeout", "300")
        by_name = {record["name"]: record for record in result["checks"]}
        self.assertEqual((result["status"], by_name["check"]["command"], by_name["check"]["status"],
                          by_name["node-lint"]["status"]), ("fail", ["make", "check"], "fail", "pass"), by_name)
        self.assertTrue((root / "prechecked").exists(), "the precheck never ran")

    def test_the_lint_takes_no_slot_the_repository_owns(self) -> None:
        """Review of sd:13223, round 6. The lint sat in `lint`, then in `check`; each time a slot the
        repository owns answered with the lint. Every slot now plans as it would with no lint."""
        root = self.node_repo("const value = 1;", "fix: the change\n\nWhy it changed.")
        (root / "Makefile").write_text("test:\n\t@true\nlint:\n\t@exit 1\n", encoding="utf-8")
        result, _ = self.check(root, "--timeout", "300")
        by_name = {record["name"]: record for record in result["checks"]}
        self.assertEqual((result["status"], by_name["check"]["status"], by_name["test"]["status"],
                          by_name["lint"]["command"], by_name["lint"]["status"], by_name["node-lint"]["status"]),
                         ("fail", "absent", "pass", ["make", "lint"], "fail", "pass"), by_name)
        for name, status in (("lint", "fail"), ("test", "pass")):
            with self.subTest(only=name):
                result, installed = self.check(root, "--only", name)
                [named] = [record for record in result["checks"] if record["name"] == name]
                self.assertEqual((installed, linted(result), named["command"], named["status"]),
                                 ([], False, ["make", name], status), result)

    def test_the_repository_checks_never_see_the_scratch_install(self) -> None:
        """Lead review of sd:13223 at 4e62d4c4d: the scratch link stood for the whole run, so a
        repository check `test -d node_modules` passed on an install it never made. The link stands
        for the lint alone; the fake eslint fails without it."""
        root = self.node_repo("const value = 1;", "fix: the change\n\nWhy it changed.")
        (root / "Makefile").write_text("check:\n\t@test -d node_modules\n", encoding="utf-8")
        result, _ = self.check(root, "--timeout", "300")
        by_name = {record["name"]: record for record in result["checks"]}
        self.assertEqual((result["status"], by_name["check"]["status"], by_name["node-lint"]["status"]),
                         ("fail", "fail", "pass"), by_name)
        self.assertFalse(os.path.lexists(root / "node_modules"), "the scratch link outlived the run")

    def test_the_lint_refuses_a_node_modules_that_appeared(self) -> None:
        """An entry made after the run began is never replaced or removed by the lint."""
        root = self.node_repo("const value = 1;", "fix: the change\n\nWhy it changed.")
        (root / "Makefile").write_text("check:\n\t@mkdir node_modules\n", encoding="utf-8")
        result, _ = self.check(root, "--timeout", "300")
        by_name = {record["name"]: record for record in result["checks"]}
        self.assertEqual((result["status"], by_name["node-lint"]["status"]), ("fail", "fail"), by_name)
        self.assertIn("node_modules", by_name["node-lint"]["stderr"])
        self.assertTrue((root / "node_modules").is_dir() and not (root / "node_modules").is_symlink())

    def test_a_failed_install_fails_the_lint_and_the_check_still_runs(self) -> None:
        root = self.node_repo("const value = 1;", "fix: the change\n\nWhy it changed.")
        (root / "Makefile").write_text("check:\n\t@touch checked\n", encoding="utf-8")
        result, _ = self.check(root, "--timeout", "300", install_error="npm install exited 1: E404")
        by_name = {record["name"]: record for record in result["checks"]}
        self.assertEqual((result["status"], by_name["check"]["status"], by_name["node-lint"]["status"]),
                         ("fail", "pass", "fail"), by_name)
        self.assertIn("E404", by_name["node-lint"]["stderr"])
        self.assertTrue((root / "checked").exists(), "the repository check never ran")

    def test_no_merge_base_fails_the_lint(self) -> None:
        root = self.node_repo("const value = 1;", "fix: the change\n\nWhy it changed.")
        result, _ = self.check(root, "--timeout", "300", policy={"ci": {"provider": "github"}, "base": "nowhere"})
        [check] = [record for record in result["checks"] if record["name"] == "node-lint"]
        self.assertEqual((result["status"], check["status"]), ("fail", "fail"), check)
        self.assertIn("no merge base", check["stderr"])

    def test_no_lint_package_or_another_provider_runs_no_lint(self) -> None:
        root = self.node_repo("const value = 1;", "fix: the change\n\nWhy it changed.")
        (root / "Makefile").write_text("check:\n\t@exit 1\n", encoding="utf-8")
        result, installed = self.check(root, "--timeout", "300", policy={"ci": {"provider": "local"}})
        self.assertEqual((installed, linted(result), result["status"]), ([], False, "fail"), result)
        (root / "package.json").write_text(json.dumps({"devDependencies": {"left-pad": "^1"}}), encoding="utf-8")
        result, installed = self.check(root, "--timeout", "300")
        self.assertEqual((installed, linted(result), result["status"]), ([], False, "fail"), result)

    def test_a_clean_branch_passes_and_a_present_node_modules_runs_the_repository_check(self) -> None:
        root = self.node_repo("const value = 1;", "fix: the change\n\nWhy it changed.")
        result, _ = self.check(root)
        self.assertEqual(result["status"], "pass", result)
        (root / "node_modules").mkdir()
        result, installed = self.check(root)
        self.assertEqual(installed, [])
        self.assertFalse(linted(result), result)


    def test_an_existing_node_modules_link_is_never_replaced(self) -> None:
        """Ruling #129933, blocker 2: a link to a shared install that is absent for now dangles; the scratch
        lint unlinked it and the checkout lost its target. It is kept, and a line says why no lint ran."""
        root = self.node_repo("const value = 1;", "fix: the change\n\nWhy it changed.")
        shared = root.parent / "shared-install" / "node_modules"
        (root / "node_modules").symlink_to(shared, target_is_directory=True)
        result, installed = self.check(root)
        self.assertEqual(os.readlink(root / "node_modules"), str(shared), "the operator's link was replaced")
        self.assertEqual(installed, [])
        self.assertFalse(linted(result), result)
        self.assertTrue(any("node_modules" in line and "scratch lint skipped" in line for line in result["warnings"]),
                        result["warnings"])

    def json_only_repo(self, makefile: str) -> pathlib.Path:
        """A branch that changes only a JSON file, under eslint alone: no source and no commitlint."""
        root = self.make_repo()
        (root / "package.json").write_text(json.dumps({"devDependencies": {"eslint": "^10.16.0"}}), encoding="utf-8")
        (root / "Makefile").write_text(makefile, encoding="utf-8")
        for args in (("add", "-A"), ("commit", "-q", "-m", "seed\n\nbody"), ("checkout", "-q", "-b", "topic")):
            subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, env=clean_environment())
        (root / "data.json").write_text("{}\n", encoding="utf-8")
        for args in (("add", "data.json"), ("commit", "-q", "-m", "fix: data\n\nWhy.")):
            subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, env=clean_environment())
        return root

    def test_a_lint_that_runs_no_tool_never_passes_a_failing_repository_check(self) -> None:
        """Lane review of sd:13223 at d15c929263b1: eslint only, no changed source, no commitlint;
        the lint replaced the repository's failing check, ran nothing and passed."""
        root = self.json_only_repo("check:\n\t@exit 1\n")
        result, installed = self.check(root, "--timeout", "300", tools=("eslint",))
        by_name = {record["name"]: record for record in result["checks"]}
        self.assertEqual((result["status"], by_name["check"]["command"], by_name["check"]["status"]),
                         ("fail", ["make", "check"], "fail"), by_name)
        self.assertEqual(installed, [["eslint@^10.16.0"]])
        self.assertNotIn(SD_CHECK_MODULE.NODE_LINT_SOURCE, by_name, "a lint that ran no tool reported a row")
        self.assertTrue(any("ran no tool" in line for line in result["warnings"]), result["warnings"])

if __name__ == "__main__":
    unittest.main()
