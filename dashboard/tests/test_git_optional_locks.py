"""The dashboard's git reads take no optional lock (sd:11722).

A plain `git status` refreshes the index and writes it back under
`index.lock`. The dashboard SIGKILLs a read at its timeout, so a kill in
that write left a 0-byte lock that failed every later pull: 22 checkouts
had one. With GIT_OPTIONAL_LOCKS=0 a read never writes the index.
"""

import os
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest

import collectors

DASHBOARD = pathlib.Path(__file__).resolve().parents[1]


def _git(cwd, *args):
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True,
                   env={**os.environ, "GIT_OPTIONAL_LOCKS": "1"})


class GitReadsTakeNoOptionalLock(unittest.TestCase):
    def test_git_facts_leaves_the_index_unwritten(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp)
            _git(repo, "init", "-q")
            (repo / "a").write_text("one\n")
            _git(repo, "add", "a")
            _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "a")
            # Same content, new stat: a plain status refreshes and rewrites the index.
            later = time.time() + 5
            os.utime(repo / "a", (later, later))
            before = (repo / ".git/index").read_bytes()

            facts = collectors.git_facts(repo)

            self.assertIsNotNone(facts)
            self.assertEqual(before, (repo / ".git/index").read_bytes(),
                             "git_facts rewrote the index: its status took the optional lock")

    def test_every_entry_module_sets_the_switch_on_import(self):
        for module in ("collectors", "sd_dashboard"):
            env = {k: v for k, v in os.environ.items() if k != "GIT_OPTIONAL_LOCKS"}
            out = subprocess.run(
                [sys.executable, "-c",
                 f"import os, {module}; print(os.environ.get('GIT_OPTIONAL_LOCKS'))"],
                cwd=DASHBOARD, env=env, capture_output=True, text=True, check=True).stdout.strip()
            self.assertEqual("0", out, f"importing {module} left GIT_OPTIONAL_LOCKS unset")


if __name__ == "__main__":
    unittest.main()
