"""`make precheck` runs first under `sd-check`, and a failure there stops the gate (sd:2604).

Each case runs the real `bin/sd-check` over a throwaway tree holding the
repository's own `Makefile`, `run-precheck.py` and `run-tests.py`. The fixture
modules are the changed-files fixture's: eight that carry the always-run line
and eleven that do not, each recording that it ran. The linters, the audit and
`sd-docs-lint` are stubs behind the fixture venv's `python`, so the cases say
what runs and in which order, not whether this checkout lints clean.
"""

from __future__ import annotations

import json
import pathlib
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from typing import Any

from tests.clean_env import clean_environment
from tests.test_always_run_set import DASHBOARD_NAMES, SHAPE_NAMES
from tests.test_changed_files_fast_path import (
    ALWAYS_RUN_NAMES,
    FIXTURE_TEST,
    MARKER_LINE,
    OPTIONAL_TESTS,
    SCRIPTS,
    MakefileTree,
    ran_modules,
)

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
SD_CHECK = REPO_ROOT / "bin/sd-check"
if str(REPO_ROOT / "bin") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "bin"))
    sys.path.insert(1, str(REPO_ROOT / "lib" / "sd_pack"))

import sd_lib  # noqa: E402

#: The fixture venv's `python`: ruff fails while `LINT_FAILS` exists and
#: `sd-docs-lint` while `DOCS_FAIL` does; the other tools `make check` reaches
#: through it, lint's mypy ratchet among them (sd:11367), only say that they ran.
STUB_PYTHON = """#!/bin/sh
case "$1 $2" in
  "-m ruff")
    if [ -e LINT_FAILS ]; then printf '%s\\n' "bin/sd_beta.py:1:1: F401 unused import"; exit 1; fi
    exit 0 ;;
  "-m mypy") exit 0 ;;
esac
if [ "$1 $2 $3" = "-m unittest tests.test_code_health.MypyRatchet" ]; then exit 0; fi
if [ "$1 $2 $3" = "-m coverage combine" ]; then printf '%s\\n' "coverage combine ran"; exit 0; fi
if [ "$1" = "bin/sd-docs-lint" ]; then
  if [ -e DOCS_FAIL ]; then printf '%s\\n' "FAIL docs/work/x/design.md: no status line" >&2; exit 1; fi
  exit 0
fi
exec "{python}" "$@"
"""

FAILING_TEST = """import unittest


class Broken(unittest.TestCase):
    def test_it(self):
        self.fail("the always-run module fails")
"""


class PrecheckTree(MakefileTree):
    """The repository's gate files over a git tree, with every tool but the tests stubbed."""

    def setUp(self) -> None:
        super().setUp()
        scripts = self.root / ".github/scripts"
        shutil.copy2(SCRIPTS / "run-precheck.py", scripts / "run-precheck.py")
        venv_bin = self.root / "venv/bin"
        (venv_bin / "python").write_text(STUB_PYTHON.replace("{python}", sys.executable))
        (venv_bin / "bandit").write_text('#!/bin/sh\nif [ -e AUDIT_FAILS ]; then echo "B602: shell=True"; exit 1; fi\nexit 0\n')
        for tool in ("python", "bandit"):
            path = venv_bin / tool
            path.chmod(path.stat().st_mode | stat.S_IXUSR)
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=self.root, check=True,
                       env=clean_environment())

    def gate(self, *arguments: str, expect: int) -> tuple[dict[str, Any], set[str]]:
        """`sd-check --json` in the tree: its report and the fixture modules that ran."""

        shutil.rmtree(self.ran_dir, ignore_errors=True)
        self.ran_dir.mkdir()
        result = subprocess.run([sys.executable, str(SD_CHECK), "--json", *arguments], cwd=self.root, text=True,
                                capture_output=True, timeout=600,
                                env=clean_environment(RAN_DIR=str(self.ran_dir), VENV="venv", SD_GATE_SLOTS="0"))
        self.assertEqual(result.returncode, expect, result.stdout + result.stderr)
        return json.loads(result.stdout), ran_modules(self.ran_dir)

    def assert_stopped(self, report: dict[str, Any], ran: set[str], expected: set[str]) -> str:
        """The precheck failed and nothing after it ran; returns what the precheck printed."""

        self.assertEqual(ran, expected, "the full test run did not start")
        self.assertNotIn("gate_slot", report, "a failed precheck stops the gate before the slot wait")
        self.assertIn("precheck", report, "sd-check ran the precheck")
        self.assertEqual(report["precheck"]["status"], "fail")
        check = next(row for row in report["checks"] if row["name"] == "check")
        self.assertEqual((check["status"], check["exit_code"]), ("fail", None))
        self.assertEqual(check["reason"], "precheck failed, so this did not run")
        # sd:2608. Each failed record names a step; the unrun check names the precheck.
        self.assertEqual(check["failed_steps"], ["check: precheck failed, so this did not run"])
        self.assertTrue(report["precheck"]["failed_steps"])
        return report["precheck"]["stdout"] + report["precheck"]["stderr"]


class ThePrecheckGate(PrecheckTree):
    def test_a_lint_error_stops_the_gate_before_any_test_and_is_named(self) -> None:
        (self.root / "LINT_FAILS").touch()

        report, ran = self.gate(expect=1)

        said = self.assert_stopped(report, ran, set())
        self.assertIn("F401 unused import", said)
        self.assertRegex(said, r"\*\*\* \[[^]]*\blint\] Error")
        self.assertIn("make target lint", report["precheck"]["failed_steps"])

    def test_a_docs_lint_failure_stops_the_gate_before_any_test_and_is_named(self) -> None:
        """Pack sd:13824: the precheck holds every fast leg of `check`, so a build run's review gate, which
        runs the precheck alone, refuses what the lane's gate would."""
        (self.root / "DOCS_FAIL").touch()

        report, ran = self.gate(expect=1)

        said = self.assert_stopped(report, ran, set())
        self.assertIn("FAIL docs/work/x/design.md: no status line", said)
        self.assertIn("make target docs-lint", report["precheck"]["failed_steps"])

    def test_an_audit_failure_stops_the_gate_before_any_test_and_is_named(self) -> None:
        """Pack sd:13824: as for `docs-lint`, the audit runs in the precheck."""
        (self.root / "AUDIT_FAILS").touch()

        report, ran = self.gate(expect=1)

        said = self.assert_stopped(report, ran, set())
        self.assertIn("B602: shell=True", said)
        self.assertIn("make target audit", report["precheck"]["failed_steps"])

    def test_a_failing_always_run_module_stops_the_gate_and_is_named(self) -> None:
        (self.root / "tests/test_ls_files_form.py").write_text(MARKER_LINE + "\n" + FAILING_TEST)

        report, ran = self.gate(expect=1)

        said = self.assert_stopped(report, ran, set(ALWAYS_RUN_NAMES) - {"test_ls_files_form"})
        self.assertIn("precheck: tests.test_ls_files_form FAIL", said)
        self.assertIn("precheck failed: tests.test_ls_files_form\n", said)

    def test_a_clean_precheck_proceeds_to_the_full_run(self) -> None:
        report, ran = self.gate(expect=0)

        self.assertIn("precheck", report, "sd-check ran the precheck")
        self.assertEqual(report["precheck"]["status"], "pass")
        self.assertIn(f"precheck: {len(ALWAYS_RUN_NAMES)} always-run modules pass", report["precheck"]["stdout"])
        self.assertEqual(report["status"], "pass")
        self.assertIn("gate_slot", report)
        self.assertEqual(ran, set(ALWAYS_RUN_NAMES) | set(OPTIONAL_TESTS))
        self.assertIn("coverage combine ran", report["checks"][0]["stdout"])

    def test_a_dashboard_module_gets_the_import_path_of_its_shard(self) -> None:
        """sd:16200: a dashboard module imports `sd_dashboard` and `support` by bare name, as in the full suite."""
        tests = self.root / "dashboard/tests"
        tests.mkdir(exist_ok=True)
        (self.root / "dashboard/sd_dashboard.py").touch()
        (tests / "support.py").touch()
        (tests / "test_rule.py").write_text(MARKER_LINE + "\nimport sd_dashboard\nimport support\n" + FIXTURE_TEST)

        report, ran = self.gate("--only", "precheck", expect=0)

        self.assertIn("precheck: dashboard.tests.test_rule pass", report["precheck"]["stdout"])
        self.assertEqual(ran, set(ALWAYS_RUN_NAMES) | {"test_rule"})

    def test_a_declared_module_the_list_does_not_name_fails_the_precheck_and_is_named(self) -> None:
        """sd:16540: a build declared one, its precheck passed, and the lane's full gate failed 33 minutes later."""
        (self.root / "tests/sd_db").mkdir()
        (self.root / "dashboard/tests").mkdir()
        for name in [*(f"tests/{name.replace('.', '/')}" for name in SHAPE_NAMES),
                     *(f"dashboard/tests/{name}" for name in DASHBOARD_NAMES)]:
            (self.root / f"{name}.py").write_text(MARKER_LINE + "\n" + FIXTURE_TEST)
        shutil.copy2(REPO_ROOT / "tests/test_always_run_set.py", self.root / "tests")
        self.gate("--only", "precheck", expect=0)
        (self.root / "tests/test_joins.py").write_text(MARKER_LINE + "\n" + FIXTURE_TEST)

        report, _ = self.gate("--only", "precheck", expect=1)

        said = report["precheck"]["stdout"]
        self.assertIn("precheck failed: tests.test_always_run_set\n", said)
        self.assertRegex(said, r"Items in the first set but not the second:\n'tests\.test_joins'\n")

    def test_only_runs_one_check_without_the_precheck(self) -> None:
        (self.root / "tests/test_ls_files_form.py").write_text(MARKER_LINE + "\n" + FAILING_TEST)

        report, ran = self.gate("--only", "lint", expect=0)

        self.assertNotIn("precheck", report)
        self.assertEqual(ran, set())

    def test_only_precheck_runs_the_precheck_alone_without_a_slot(self) -> None:
        """A builder's review gate runs the precheck and no suite (sd:11147)."""
        report, ran = self.gate("--only", "precheck", expect=0)

        self.assertEqual((report["status"], report["precheck"]["status"]), ("pass", "pass"))
        self.assertEqual(ran, set(ALWAYS_RUN_NAMES), "the full suite did not run")
        self.assertNotIn("gate_slot", report, "the precheck takes no gate slot")
        self.assertEqual({row["status"] for row in report["checks"]}, {"skipped"})

    def test_only_precheck_fails_when_the_precheck_fails(self) -> None:
        (self.root / "LINT_FAILS").touch()

        report, ran = self.gate("--only", "precheck", expect=1)

        self.assertEqual((report["status"], report["precheck"]["status"]), ("fail", "fail"))
        self.assertEqual(ran, set())

    def test_a_tree_with_no_always_run_module_fails_the_precheck(self) -> None:
        for name in ALWAYS_RUN_NAMES:
            path = self.root / "tests" / f"{name}.py"
            path.write_text(path.read_text().replace(MARKER_LINE + "\n", ""))

        said = self.run_in_tree(["make", "--no-print-directory", "precheck", "VENV=venv"], expect=2).stdout

        self.assertIn("precheck failed: no test module carries the always-run line", said)


class TheDetection(unittest.TestCase):
    """`sd-check` runs a precheck only where the Makefile defines the target."""

    def detected(self, makefile: str) -> list[str] | None:
        with tempfile.TemporaryDirectory() as scratch:
            root = pathlib.Path(scratch)
            (root / "Makefile").write_text(makefile)
            return sd_lib.detect_entrypoints(root).precheck

    def test_a_precheck_target_is_detected(self) -> None:
        self.assertEqual(self.detected("precheck:\n\ttrue\ncheck: precheck\n\ttrue\n"), ["make", "precheck"])

    def test_without_the_target_there_is_none(self) -> None:
        self.assertIsNone(self.detected("check:\n\ttrue\n"))

    def test_only_precheck_without_the_target_runs_nothing_and_passes(self) -> None:
        """A repository with no precheck target: the builder gate runs nothing; the lane runs the check."""
        with tempfile.TemporaryDirectory() as scratch:
            root = pathlib.Path(scratch)
            (root / "Makefile").write_text("check:\n\tfalse\n")
            subprocess.run(["git", "init", "-q", "-b", "main"], cwd=root, check=True, env=clean_environment())
            result = subprocess.run([sys.executable, str(SD_CHECK), "--json", "--only", "precheck"], cwd=root,
                                    text=True, capture_output=True, timeout=60,
                                    env=clean_environment(SD_GATE_SLOTS="0"))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual((report["status"], report["precheck"]["status"]), ("absent", "absent"))
        self.assertEqual({row["status"] for row in report["checks"]}, {"skipped", "absent"})


if __name__ == "__main__":
    unittest.main()
