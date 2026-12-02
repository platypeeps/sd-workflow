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
        # The run fetches main from `origin` first (sd:11313 review), so the clone has one.
        self.origin = self.root.parent / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", str(self.origin)], env=clean_environment(), check=True,
                       capture_output=True, timeout=60)
        self.git("remote", "add", "origin", str(self.origin))
        self.git("push", "-q", "origin", "HEAD:main")
        self.first = self.git("rev-parse", "HEAD~1")
        self.module = load()
        self.argv: list[list[str]] = []

    def git(self, *args: str, **environ: str) -> str:
        return subprocess.run(["git", "-c", "user.name=operator", "-c", "user.email=operator@example.test", *args],
                              cwd=self.root, env=clean_environment(**environ), text=True, capture_output=True,
                              check=True, timeout=60).stdout.strip()

    def stub(self, code: int, status: str, stderr: str = ""):
        def run(argv, env, cwd, timeout):
            self.argv.append(argv)
            return code, json.dumps({"status": status, "checks": [{"name": "check", "status": status}]}), stderr
        return run

    def nightly(self, *argv: str, code: int = 0, status: str = "pass", stderr: str = "") -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            exit_code = self.module.main(["--ref", "main", *argv], root=self.root, run=self.stub(code, status, stderr))
        return exit_code, out.getvalue()

    def test_a_refusal_keeps_sd_checks_reason(self) -> None:
        """sd:11511: a refusal (exit 2) says why only on stderr; the alert kept the summary alone."""
        code, said = self.nightly(code=2, status="error", stderr="noise\nsd-check: refused: no gate config\n")
        self.assertEqual(code, 1, said)
        self.assertIn("sd-check said: noise\n  sd-check: refused: no gate config\n", said)
        _, passed = self.nightly(stderr="a warning\n")
        self.assertNotIn("sd-check said", passed)

    def test_a_failing_full_run_exits_one_naming_the_commit_range(self) -> None:
        code, said = self.nightly(code=1, status="fail")
        self.assertEqual(code, 1, said)
        self.assertIn(f"nightly full run FAILED at {self.head[:12]}", said)
        self.assertIn(f"commits: {self.first[:12]}^..{self.head[:12]} (2 commits in the last 26 h)", said)

    def test_a_refusal_alert_carries_what_sd_check_said(self) -> None:
        """sd:11467: an exit-2 refusal said only `sd-check error (exit 2)`; its reason was on stderr."""
        def run(argv, env, cwd, timeout):
            return 2, "", "sd-check: unknown check 'lint'\n"
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = self.module.main(["--ref", "main"], root=self.root, run=run)
        self.assertEqual(code, 1, out.getvalue())
        self.assertIn("sd-check said: sd-check: unknown check 'lint'", out.getvalue())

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

    def record(self) -> dict:
        return json.loads((self.root / ".git/sd-nightly-full-run.json").read_text())

    def fresh(self) -> bool:
        return self.module.fresh(self.root)

    def test_each_verdict_is_recorded_for_the_gate(self) -> None:
        """sd:11313 review: the lane gate narrows only behind a recorded nightly pass."""
        self.assertFalse(self.fresh())
        self.nightly()
        self.assertEqual((self.record()["verdict"], self.record()["head"]), ("pass", self.head))
        self.assertTrue(self.fresh())
        self.nightly(code=1, status="fail")
        self.assertEqual(self.record()["verdict"], "fail")
        self.assertFalse(self.fresh())

    def test_a_run_that_did_not_happen_records_nothing(self) -> None:
        self.nightly()
        before = self.record()
        self.nightly("--ref", "refs/remotes/origin/missing")
        self.assertEqual(self.record(), before)

    def test_a_pass_on_a_topic_branch_records_nothing(self) -> None:
        """sd:11313 review: only a pass at origin/main may let the lane narrow."""
        self.git("checkout", "-q", "-b", "topic")
        (self.root / "topic.txt").write_text("topic")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "topic")
        code, said = self.nightly("--ref", "topic")
        self.assertEqual(code, 0, said)
        self.assertFalse((self.root / ".git/sd-nightly-full-run.json").exists())
        self.assertFalse(self.fresh())
        self.assertIn("not origin/main; nothing recorded", said)

    def test_a_failure_is_recorded_when_main_moves_during_the_run(self) -> None:
        """sd:11313 review: main moving mid-run must not hide a failed verdict."""
        self.nightly()
        (self.root / "four.txt").write_text("four")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "four")
        self.git("reset", "-q", "--hard", "HEAD~1")
        moved = self.git("rev-parse", "HEAD@{1}")

        def run(argv, env, cwd, timeout):
            self.git("update-ref", "refs/remotes/origin/main", moved)
            return 1, json.dumps({"status": "fail", "checks": [{"name": "check", "status": "fail"}]}), ""
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.module.main(["--ref", "main"], root=self.root, run=run)
        self.assertEqual(self.record()["verdict"], "fail")
        self.assertFalse(self.fresh())

    def test_a_pass_ages_out(self) -> None:
        self.nightly()
        record = self.record()
        record["ended"] -= 49 * 3600
        (self.root / ".git/sd-nightly-full-run.json").write_text(json.dumps(record))
        self.assertFalse(self.fresh())

    def test_the_fresh_flag_answers_the_makefile(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(self.module.main(["--fresh"], root=self.root), 0)
        self.assertEqual(out.getvalue(), "")
        self.nightly()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(self.module.main(["--fresh"], root=self.root), 0)
        self.assertEqual(out.getvalue(), "fresh\n")

    def test_a_lagging_tracking_ref_records_only_the_main_it_tested(self) -> None:
        """sd:11313 review: a stale `origin/main` must not renew the backstop for a main no run tested."""
        stale = self.head
        (self.root / "four.txt").write_text("four")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "four")
        self.git("push", "-q", "origin", "HEAD:main")
        tip = self.git("rev-parse", "HEAD")
        self.git("update-ref", "refs/remotes/origin/main", stale)
        tested: list[str] = []

        def run(argv, env, cwd, timeout):
            tested.append(subprocess.run(["git", "rev-parse", "HEAD"], cwd=cwd, env=clean_environment(), text=True,
                                         capture_output=True, check=True, timeout=60).stdout.strip())
            return 0, json.dumps({"status": "pass", "checks": [{"name": "check", "status": "pass"}]}), ""
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = self.module.main([], root=self.root, run=run)
        self.assertEqual(code, 0, out.getvalue())
        self.assertEqual(tested, [tip])
        self.assertEqual((self.record()["verdict"], self.record()["head"]), ("pass", tip))

    def test_a_failed_fetch_runs_nothing_and_records_nothing(self) -> None:
        """A fetch that fails leaves main unknown: no run, the old record stands to age out."""
        self.nightly()
        before = self.record()
        self.git("remote", "set-url", "origin", str(self.root.parent / "missing.git"))
        self.argv.clear()
        code, said = self.nightly()
        self.assertEqual(code, 1, said)
        self.assertIn("could not fetch", said)
        self.assertEqual(self.argv, [])
        self.assertEqual(self.record(), before)

    def test_no_commit_in_the_window_still_names_the_head(self) -> None:
        self.git("reset", "-q", "--hard", "HEAD~2")
        head = self.git("rev-parse", "HEAD")
        code, said = self.nightly(code=1, status="fail")
        self.assertEqual(code, 1, said)
        self.assertIn(f"no commit in the last 26 h; head {head[:12]}", said)


if __name__ == "__main__":
    unittest.main()
