"""The merged-branch walk reads each repository on its own thread inside one budget (sd:11201).

A fake `subprocess.run` stands in for git: no test runs git or touches a real checkout.
"""

from __future__ import annotations

import os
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

    def test_the_build_output_walk_reads_forty_repos_inside_its_budget_in_their_order(self):
        """sd:15865. Before: one repository after another, 6.4 s here, and OverBudget. After: the same document."""
        def run(argv, *, timeout, **_):
            time.sleep(0.04)
            if "symbolic-ref" in argv:
                return subprocess.CompletedProcess(argv, 0, "origin/main\n", "")
            if "worktree" in argv:
                tree = Path(argv[2]) / "linked"
                (tree / "target").mkdir(parents=True, exist_ok=True)
                return subprocess.CompletedProcess(argv, 0, f"worktree {argv[2]}\nHEAD a\n\nworktree {tree}\nHEAD b\n", "")
            return subprocess.CompletedProcess(argv, 0, "", "")  # merged into origin/HEAD, and clean

        with patch.object(health_collectors.subprocess, "run", run):
            build = health_collectors.build_output(health_collectors.Walk(4.0, "test"), self.repos)
        self.assertEqual((build["checked"], [tree["repo"] for tree in build["merged"]], build["unread"]), (40, self.repos, []))
        self.assertEqual(build["merged"][0], {"path": f"{self.repos[0]}/linked", "head": "b", "branch": "", "main": self.repos[0],
                                              "repo": self.repos[0], "dirs": ["target"], "status": ""})
        self.assertEqual(build["revision"], health_collectors.build_revision(build["merged"]))

    def test_a_repository_git_does_not_answer_for_is_unread_and_one_with_no_default_branch_is_silent(self):
        """Outside review (sd:15862): a default-branch read that failed gave the answer of a repository with nothing
        to check, and Health said "No merged worktree keeps build output" of one nobody read."""
        failed, timed, plain = self.repos[:3]

        def run(argv, *, timeout, **_):
            if "symbolic-ref" not in argv:
                return subprocess.CompletedProcess(argv, 0, f"worktree {argv[2]}\nHEAD a\n", "")
            if argv[2] == timed:
                raise subprocess.TimeoutExpired(argv, timeout)
            code = {failed: 128, plain: 1}.get(argv[2], 0)  # 1: no origin/HEAD, which is no fault
            return subprocess.CompletedProcess(argv, code, "" if code else "origin/main\n", "")

        with patch.object(health_collectors.subprocess, "run", run):
            build = health_collectors.build_output(health_collectors.Walk(4.0, "test"), self.repos[:4])
        self.assertEqual((build["merged"], build["unread"], build["unread_repos"]), ([], [], [failed, timed]))

    def test_a_registered_path_with_no_folder_here_is_neither_checked_nor_unread(self):
        """Closing review (sd:15862): a repository registered for another machine has no folder here. Git fails for
        it, which read as unread: 96 of the hub's 212 rows were "worktrees with build output: merge not read"."""
        elsewhere, asked = str(self.root / "elsewhere"), []

        def run(argv, *, timeout, **_):
            asked.append(argv[2])
            if argv[2] == elsewhere:
                return subprocess.CompletedProcess(argv, 128, "", f"fatal: cannot change to '{elsewhere}'")
            return subprocess.CompletedProcess(argv, 0, "origin/main\n" if "symbolic-ref" in argv else f"worktree {argv[2]}\nHEAD a\n", "")

        with patch.object(health_collectors.subprocess, "run", run):
            build = health_collectors.build_output(health_collectors.Walk(4.0, "test"), [elsewhere, self.repos[0]])
        self.assertEqual((build["checked"], build["merged"], build["unread"], build["unread_repos"]), (0, [], [], []))
        self.assertNotIn(elsewhere, asked, "git is not asked about a folder that is not here")

    def test_a_registered_path_whose_lookup_failed_is_a_repository_not_read(self):
        """sd:15893: a permission error and a mount that is gone read as "no folder here", so the repository was neither
        checked nor unread."""
        barred, real = self.repos[0], os.stat

        def lookup(path, *args, **kwargs):
            if str(path) == barred:
                raise PermissionError(13, "Permission denied", barred)
            return real(path, *args, **kwargs)

        with patch.object(health_collectors.subprocess, "run", fake_git(0)), patch.object(health_collectors.os, "stat", lookup):
            build = health_collectors.build_output(health_collectors.Walk(4.0, "test"), [barred])
        self.assertEqual((build["checked"], build["unread"], build["unread_repos"]), (0, [], [barred]))

    def test_a_repository_whose_worktrees_git_did_not_list_is_unread(self):
        """Closing review (sd:15862): a `git worktree list` that failed read as a repository with no linked worktree,
        and Health said "No merged worktree keeps build output" of one whose worktrees nobody read."""
        failed, timed = self.repos[:2]

        def run(argv, *, timeout, **_):
            if "symbolic-ref" in argv:
                return subprocess.CompletedProcess(argv, 0, "origin/main\n", "")
            if "worktree" in argv and argv[2] == timed:
                raise subprocess.TimeoutExpired(argv, timeout)
            failing = "worktree" in argv and argv[2] == failed
            return subprocess.CompletedProcess(argv, 128 if failing else 0, "" if failing else f"worktree {argv[2]}\nHEAD a\n", "")

        with patch.object(health_collectors.subprocess, "run", run):
            build = health_collectors.build_output(health_collectors.Walk(4.0, "test"), self.repos[:3])
        self.assertEqual((build["merged"], build["unread"], build["unread_repos"]), ([], [], [failed, timed]))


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
