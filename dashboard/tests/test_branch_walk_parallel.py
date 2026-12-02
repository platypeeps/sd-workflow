"""The merged-branch walk reads each repository on its own thread inside one budget (sd:11201).

A fake `subprocess.run` stands in for git: no test runs git or touches a real checkout.
"""

from __future__ import annotations

import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from sd_dashboard import health_collectors


def fake_git(slow: float, hung: str = ""):
    def run(argv, *, timeout, **_):
        if hung and argv[2] == hung:
            time.sleep(timeout)
            raise subprocess.TimeoutExpired(argv, timeout)
        time.sleep(slow)
        out = "origin/main\n" if "symbolic-ref" in argv else ""
        return subprocess.CompletedProcess(argv, 0, out, "")
    return run


class ParallelWalk(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repos = []
        for number in range(40):
            (self.root / f"repo{number:02}").mkdir()
            self.repos.append(str(self.root / f"repo{number:02}"))

    def test_forty_repos_of_three_tenths_of_a_second_fit_eight_seconds(self):
        """Before: the serial walk spent 12 s and raised OverBudget. After: all 40 are read."""
        with patch.object(health_collectors.subprocess, "run", fake_git(0.15)):
            scan = health_collectors.branch_scan(None, within=8.0, repo_paths=self.repos)
        self.assertEqual((scan["repos"], scan["unread"]), (40, []))

    def test_one_repo_that_never_answers_is_the_only_one_unread(self):
        hung = self.repos[0]
        with patch.object(health_collectors.subprocess, "run", fake_git(0.01, hung)):
            scan = health_collectors.branch_scan(None, within=2.0, repo_paths=self.repos)
        self.assertEqual((scan["repos"], scan["unread"]), (39, [hung]))


class SharedWalk(unittest.TestCase):
    def test_attempt_returns_the_timeout_it_used_up(self):
        walk = health_collectors.Walk(8, "test")
        self.assertFalse(hasattr(walk, "expired"))
        with patch.object(health_collectors.subprocess, "run", fake_git(0, "/x")):
            done, expired = walk.attempt(["git", "-C", "/x", "status"], spare=True)
        self.assertIsNone(done)
        self.assertGreater(expired, 0)


if __name__ == "__main__":
    unittest.main()
