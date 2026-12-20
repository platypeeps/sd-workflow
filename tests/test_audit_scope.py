"""`make audit` runs bandit over every Python tree the pack ships (sd:13609).

The audit covered `bin/` and `lib/sd_pack/` only, so `lib/sd_db/` and the
dashboard package went unaudited. Bandit is a stub here that records each
call, so the case says what is audited, not whether this checkout is clean.
"""

from __future__ import annotations

import pathlib
import subprocess
import tempfile
import unittest

from tests.clean_env import clean_environment

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]

STUB_BANDIT = '#!/bin/sh\nprintf "%s\\n" "$*" >> "$(dirname "$0")/calls"\n'


class TheAuditScope(unittest.TestCase):
    def calls(self) -> list[str]:
        with tempfile.TemporaryDirectory() as venv:
            stub = pathlib.Path(venv, "bin", "bandit")
            stub.parent.mkdir()
            stub.write_text(STUB_BANDIT)
            stub.chmod(0o755)
            result = subprocess.run(["make", "--no-print-directory", "audit", f"VENV={venv}"], cwd=REPO_ROOT,
                                    text=True, capture_output=True, timeout=120, env=clean_environment())
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            return pathlib.Path(venv, "bin", "calls").read_text().splitlines()

    def test_lib_and_the_dashboard_package_are_audited(self) -> None:
        calls = [call.split() for call in self.calls()]
        audited = {path for call in calls for path in call if not path.startswith("-")}
        for tree in ("bin", "lib/sd_db", "dashboard/sd_dashboard"):
            self.assertIn(tree, audited, calls)
        self.assertTrue(any(path.startswith("lib/sd_pack/") for path in audited), calls)

    def test_only_lib_sd_db_skips_b608(self) -> None:
        """The SQL in `lib/sd_db/` is parameterized; B608 there is the one skip the ruling allows."""
        for call in self.calls():
            words = call.split()
            if "B608" in words:
                self.assertEqual([word for word in words if not word.startswith("-") and word != "B608"]
                                 [-1:], ["lib/sd_db"], call)
                self.assertNotIn("dashboard/sd_dashboard", words, call)


if __name__ == "__main__":
    unittest.main()
