"""Gate mode (sd:1918): under `SD_LOCAL_GATE=1` the Makefile provisions, never borrows.

`lib/sd_pack/sd_local_gate.py` exports the variable; `.github/scripts/provision-gate-env.py`
builds the in-tree environment, with no `sd_db`: the worktree's own `lib/` is the one copy (sd:3280). The dry runs here read what `make`
would do and build nothing; the script is driven only down its refusals.
"""

from __future__ import annotations

import importlib.util
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from tests.clean_env import GIT_ISOLATION, home

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / ".github" / "scripts" / "provision-gate-env.py"

spec = importlib.util.spec_from_file_location("provision_gate_env", SCRIPT)
assert spec and spec.loader
provision = importlib.util.module_from_spec(spec)
spec.loader.exec_module(provision)


def dry_run(target: str, **env: str) -> str:
    """`make -n target` with `env` alone: every variable is a make variable, and the gate's `make` exports its
    flags and its own to the suite (sd:11447), so only `PATH` and a clean home pass through."""
    environ = {"PATH": os.environ.get("PATH", os.defpath), **GIT_ISOLATION, "HOME": home()}
    done = subprocess.run(["make", "-n", "--no-print-directory", target], cwd=REPO_ROOT, capture_output=True,
                          text=True, check=True, env={**environ, **env})
    return done.stdout


class TheMakefile(unittest.TestCase):
    def test_gate_mode_provisions_first_and_uses_the_worktrees_own_venv(self) -> None:
        lines = dry_run("lint", SD_LOCAL_GATE="1", VENV="/elsewhere/.venv").splitlines()
        self.assertIn("provision-gate-env.py", lines[0])
        self.assertTrue(lines[1].startswith('".venv/bin/python" -m ruff check'), lines[1])

    def test_every_lane_waits_for_the_environment(self) -> None:
        for lane in ("lint", "audit", "docs-lint", "test"):
            with self.subTest(lane=lane):
                self.assertIn("provision-gate-env.py", dry_run(lane, SD_LOCAL_GATE="1").splitlines()[0])

    def test_a_fork_gate_keeps_its_notice_off_the_dry_run(self) -> None:
        """The nightly notice goes to stderr: `make -n` stdout is the recipe a parser reads (sd:11313)."""
        for lane in ("lint", "audit", "docs-lint", "test"):
            with self.subTest(lane=lane):
                lines = dry_run(lane, SD_LOCAL_GATE="1", SD_CHECK_FORK="0" * 40).splitlines()
                self.assertIn("provision-gate-env.py", lines[0])
                self.assertFalse([line for line in lines if "no passing nightly full run" in line], lines[:3])

    def test_the_dry_run_reads_nothing_from_the_make_that_runs_the_suite(self) -> None:
        """sd:11447: the gate's `make` exports its flags, level and variables to the suite; a dry run that inherits
        them reads another Makefile run, as `SD_CHECK_FORK` once did. Each run here starts from a clean one."""
        parent = {"MAKEFLAGS": "t -- SD_LOCAL_GATE=1 VENV=/parent/.venv", "MAKELEVEL": "1", "MFLAGS": "-t",
                  "GATE_ENV": "parent", "PYTHON": "/parent/python", "TEST_CHANGED_FILES": "parent"}
        clean = dry_run("lint", SD_LOCAL_GATE="1")
        with mock.patch.dict(os.environ, parent):
            self.assertEqual(dry_run("lint", SD_LOCAL_GATE="1"), clean)
            self.assertNotIn("provision-gate-env.py", dry_run("lint", VENV="/elsewhere/.venv"))

    def test_outside_the_gate_nothing_is_provisioned(self) -> None:
        self.assertNotIn("provision-gate-env.py", dry_run("lint", VENV="/elsewhere/.venv"))
        self.assertIn('"/elsewhere/.venv/bin/python" -m ruff', dry_run("lint", VENV="/elsewhere/.venv"))


class TheLibrary(unittest.TestCase):
    """sd:3280. The gate installs no `sd_db`; the suite reads the worktree's own `lib/`."""

    def test_the_gate_installs_no_sd_db(self) -> None:
        seen: list[list[str]] = []
        with tempfile.TemporaryDirectory() as tmp:
            venv = pathlib.Path(tmp) / ".venv"
            venv.mkdir()
            with mock.patch.object(provision, "VENV", venv), \
                    mock.patch.object(provision, "clear_venv"), \
                    mock.patch.object(provision, "run", side_effect=seen.append), \
                    mock.patch("sys.stdout"):
                self.assertEqual(provision.main(["provision-gate-env.py", sys.executable]), 0)
            marker = (venv / provision.MARKER).read_text(encoding="utf-8")
        self.assertEqual([argv for argv in seen if argv[-1] == str(REPO_ROOT / "lib") or "local-sd-db" in " ".join(argv)], [])
        self.assertEqual(len(seen), 2, seen)
        self.assertTrue(marker.startswith("requirements at "), marker)

    def test_the_pin_file_is_gone(self) -> None:
        self.assertFalse((REPO_ROOT / ".sd-system-rev").exists())


class NoLiveThirdPartyBinary(unittest.TestCase):
    """sd:3486. The gate never depends on which opencode the machine holds: a
    missing binary or a new major failed every pack gate through the skip check."""

    def test_the_gate_environment_builds_without_opencode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            venv = pathlib.Path(tmp) / ".venv"
            venv.mkdir()
            with mock.patch.object(provision, "VENV", venv), \
                    mock.patch.object(provision.shutil, "which", return_value=None), \
                    mock.patch.object(provision, "clear_venv"), \
                    mock.patch.object(provision, "run"), \
                    mock.patch("sys.stdout"), mock.patch("sys.stderr"):
                self.assertEqual(provision.main(["provision-gate-env.py", sys.executable]), 0)

    def test_no_gate_module_skips_on_an_installed_binary(self) -> None:
        """A test that needs a third-party binary is an opt-in probe outside
        `tests/test_*.py`, such as `tests/opencode_escape_probe.py`."""
        gated = re.compile(r"^\s*@unittest\.skipUnless\(shutil\.which\(", re.MULTILINE)
        modules = [*(REPO_ROOT / "tests").glob("test_*.py"), *(REPO_ROOT / "tests" / "sd_db").glob("test_*.py")]
        found = sorted(path.name for path in modules if gated.search(path.read_text(encoding="utf-8")))
        self.assertEqual(found, [])
        self.assertTrue(gated.search((REPO_ROOT / "tests" / "opencode_escape_probe.py").read_text(encoding="utf-8")))


class TheRefusals(unittest.TestCase):
    def test_a_linked_or_foreign_venv_is_refused_and_left_alone(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            (root / "real").mkdir()
            (root / "real" / "keep").write_text("operator's\n", encoding="utf-8")
            (root / "link").symlink_to(root / "real")
            for name, words in (("link", "is a link"), ("real", "not a gate environment")):
                with self.subTest(name=name), mock.patch.object(provision, "VENV", root / name):
                    with self.assertRaisesRegex(provision.GateError, words):
                        provision.clear_venv()
            self.assertTrue((root / "real" / "keep").is_file())

    def test_a_gate_environment_is_rebuilt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            venv = pathlib.Path(tmp) / ".venv"
            venv.mkdir()
            # The marker an older gate wrote, naming a system ref: still a gate environment.
            (venv / provision.MARKER).write_text("sd_db sd-db-v0.1.0\n", encoding="utf-8")
            with mock.patch.object(provision, "VENV", venv):
                provision.clear_venv()
            self.assertFalse(venv.exists())


if __name__ == "__main__":
    unittest.main()
