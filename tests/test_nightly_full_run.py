"""`.github/scripts/nightly-full-run.py`: the full gate at main, nightly (sd:11313).

A throwaway repository with three commits on `main`; the gate's `sd-check`
child is a stub, so each case says what the script does with a pass, a
failure and a ref that names nothing.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import pathlib
import subprocess
import tempfile
import types
import unittest

from tests.clean_env import clean_environment

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / ".github/scripts/nightly-full-run.py"


def load() -> types.ModuleType:
    spec = importlib.util.spec_from_file_location("nightly_full_run", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TheNightlyFullRun(unittest.TestCase):
    def setUp(self) -> None:
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = pathlib.Path(scratch.name).resolve() / "repo"
        self.root.mkdir()
        self.git("init", "-q", "-b", "main")
        # `one` landed long before the window; `two` and `three` inside it.
        for name, date in (("one", "2020-01-01T00:00:00Z"), ("two", None), ("three", None)):
            (self.root / f"{name}.txt").write_text(name)
            self.git("add", "-A")
            self.git("commit", "-q", "-m", name, **({"GIT_COMMITTER_DATE": date} if date else {}))
        self.head = self.git("rev-parse", "HEAD")
        self.first = self.git("rev-parse", "HEAD~1")
        self.module = load()
        self.argv: list[list[str]] = []

    def git(self, *args: str, **environ: str) -> str:
        return subprocess.run(["git", "-c", "user.name=operator", "-c", "user.email=operator@example.test", *args],
                              cwd=self.root, env=clean_environment(**environ), text=True, capture_output=True,
                              check=True, timeout=60).stdout.strip()

    def stub(self, code: int, status: str):
        def run(argv, env, cwd, timeout):
            self.argv.append(argv)
            return code, json.dumps({"status": status, "checks": [{"name": "check", "status": status}]}), ""
        return run

    def nightly(self, *argv: str, code: int = 0, status: str = "pass") -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            exit_code = self.module.main(["--ref", "main", *argv], root=self.root, run=self.stub(code, status))
        return exit_code, out.getvalue()

    def test_a_failing_full_run_exits_one_naming_the_commit_range(self) -> None:
        code, said = self.nightly(code=1, status="fail")
        self.assertEqual(code, 1, said)
        self.assertIn(f"nightly full run FAILED at {self.head[:12]}", said)
        self.assertIn(f"commits: {self.first[:12]}^..{self.head[:12]} (2 commits in the last 26 h)", said)

    def test_a_pass_exits_zero(self) -> None:
        code, said = self.nightly()
        self.assertEqual(code, 0, said)
        self.assertIn(f"nightly full run: pass at {self.head[:12]}", said)

    def test_the_run_is_the_full_check(self) -> None:
        """No `--base`, so `sd-check` exports no fork and the Makefile narrows nothing."""
        self.nightly()
        self.assertEqual(len(self.argv), 1)
        self.assertNotIn("--base", self.argv[0])
        self.assertNotIn("--only", self.argv[0])

    def test_a_ref_that_names_nothing_fails(self) -> None:
        code, said = self.nightly("--ref", "refs/remotes/origin/missing")
        self.assertEqual(code, 1, said)
        self.assertIn("names no commit", said)
        self.assertEqual(self.argv, [])

    def test_no_commit_in_the_window_still_names_the_head(self) -> None:
        self.git("reset", "-q", "--hard", "HEAD~2")
        head = self.git("rev-parse", "HEAD")
        code, said = self.nightly(code=1, status="fail")
        self.assertEqual(code, 1, said)
        self.assertIn(f"no commit in the last 26 h; head {head[:12]}", said)


if __name__ == "__main__":
    unittest.main()
