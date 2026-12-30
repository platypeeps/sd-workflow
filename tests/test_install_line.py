"""sd:15849: `install.sh`, the one pasted line. Each test pipes the script into `sh`, in a home of its own.

Git's `insteadOf` in that home sends the script's one address to a repository on disk, so no test reaches the network.
"""

from __future__ import annotations

import os
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.clean_env import clean_environment

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = (ROOT / "install.sh").read_text(encoding="utf-8")
URL = "https://github.com/platypeeps/sd-workflow"
GIT = ["git", "-c", "user.name=operator", "-c", "user.email=operator@example.test", "-c", "commit.gpgsign=false"]


class InstallCase(unittest.TestCase):
    def setUp(self) -> None:
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        base = Path(scratch.name).resolve()
        self.home, self.tools, self.temporary, self.origin = (base / name for name in ("home", "tools", "tmp", "origin"))
        for folder in (self.home, self.tools, self.temporary, self.origin):
            folder.mkdir()
        self.target = self.home / "sd-workflow"
        self.tool("python3", f'exec {shlex.quote(sys.executable)} "$@"')
        self.serve(self.origin)

    def tool(self, name: str, body: str) -> None:
        path = self.tools / name
        path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        path.chmod(0o755)

    def serve(self, origin: Path) -> None:
        (self.home / ".gitconfig").write_text(f'[url "file://{origin}"]\n\tinsteadOf = {URL}\n', encoding="utf-8")

    def stub(self) -> None:
        """An origin whose installer writes its arguments to ~/ran, and whose dashboard waits."""
        for name, body in (("bin/sd_install.py", "import pathlib, sys\nwith open(pathlib.Path.home() / 'ran', 'a') as f:\n"
                                                 "    print(*sys.argv[1:], file=f)\n"),
                           ("dashboard/dashboard.sh", '#!/bin/sh\necho "up $*"\nexec sleep 60\n')):
            path = self.origin / name
            path.parent.mkdir()
            path.write_text(body, encoding="utf-8")
            path.chmod(0o755)
        for args in (["init", "--quiet", "-b", "main"], ["add", "-A"], ["commit", "--quiet", "-m", "stub"]):
            subprocess.run([*GIT, *args], cwd=self.origin, check=True, env=clean_environment())

    def beside(self, *folders: Path) -> str:
        """The script with the folders it looks in for a newer Python replaced, so no test finds this machine's own."""
        fixed = "/opt/homebrew/bin:/usr/local/bin"
        self.assertEqual(SCRIPT.count(fixed), 1)
        return SCRIPT.replace(fixed, ":".join(map(str, folders)) or "/nonexistent")

    def environ(self) -> dict[str, str]:
        return {"HOME": str(self.home), "PATH": f"{self.tools}:/usr/bin:/bin", "TMPDIR": str(self.temporary)}

    def run_script(self, *args: str, script: str = SCRIPT) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["sh", "-s", "--", *args], input=script, env=self.environ(), cwd=self.temporary,
                              capture_output=True, text=True, timeout=300, check=False)

    def written(self) -> list[str]:
        """What the home and the temporary folder hold beside the test's own .gitconfig."""
        return sorted(str(path) for folder in (self.home, self.temporary) for path in folder.iterdir() if path.name != ".gitconfig")


class TheLine(InstallCase):
    def test_a_first_run_clones_and_a_second_run_finishes_the_install(self) -> None:
        self.stub()
        first = self.run_script()
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(self.written(), [str(self.home / "ran"), str(self.target)], "a spare folder stayed")
        second = self.run_script()
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertIn("already cloned", second.stdout)
        self.assertEqual((self.home / "ran").read_text(encoding="utf-8"), "--solo\n--solo\n")

    def test_a_cut_script_runs_nothing(self) -> None:
        self.stub()
        last = SCRIPT.rindex("{ main")
        for cut in (*range(0, last, 397), *range(last - 3, len(SCRIPT.rstrip()))):
            with self.subTest(cut=cut):
                self.run_script(script=SCRIPT[:cut])
                self.assertEqual(self.written(), [])

    def test_a_missing_tool_writes_nothing(self) -> None:
        self.stub()
        for name, fix in (("python3", "python.org"), ("git", "xcode-select --install")):
            with self.subTest(name=name):
                kept = (self.tools / name).read_text(encoding="utf-8") if (self.tools / name).exists() else None
                self.tool(name, "exit 1")
                refused = self.run_script(script=self.beside())
                self.assertEqual(refused.returncode, 2, refused.stderr)
                self.assertIn(fix, refused.stderr)
                self.assertEqual(self.written(), [])
                (self.tools / name).unlink()
                if kept is not None:
                    (self.tools / name).write_text(kept, encoding="utf-8")
                    (self.tools / name).chmod(0o755)

    OLD = 'case "$*" in *version_info*) exit 1;; esac; echo "Python 3.9.6"'

    def test_an_old_python_names_the_fastest_fix_first(self) -> None:
        """sd:16460: `brew install python`, then python.org. A `python3.15` that does not run is none."""
        self.stub()
        self.tool("python3", self.OLD)
        self.tool("python3.15", "exit 1")
        refused = self.run_script(script=self.beside())
        self.assertEqual(refused.returncode, 2, refused.stderr)
        self.assertIn("brew install python", refused.stderr)
        self.assertLess(refused.stderr.index("brew install python"), refused.stderr.index("python.org"))
        self.assertEqual(self.written(), [])

    def test_an_old_python_beside_a_newer_one_names_the_line_that_makes_it_python3(self) -> None:
        """sd:16460: found on PATH or in a Homebrew folder, and run before it is named. The folder the line puts on PATH
        holds a `python3`, which the folder that holds `python3.15` may not. The line then makes the install pass."""
        self.stub()
        self.tool("python3", self.OLD)
        brew = self.tools.parent / "brew"
        brew.mkdir()
        for folder in (self.tools, brew):
            with self.subTest(folder=folder.name):
                newer = folder / "python3.15"
                newer.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n', encoding="utf-8")
                newer.chmod(0o755)
                script = self.beside(brew)
                refused = self.run_script(script=script)
                self.assertEqual(refused.returncode, 2, refused.stderr)
                self.assertIn(str(newer), refused.stderr)
                self.assertNotIn("brew install", refused.stderr)
                self.assertEqual(self.written(), [])
                lines = [line.strip() for line in refused.stderr.splitlines() if line.strip().startswith("export PATH=")]
                self.assertEqual(len(lines), 1, refused.stderr)
                said = subprocess.run(["sh", "-c", f"{lines[0]}\npython3 -I -c 'import sys; print(sys.version_info >= (3, 14))'"],
                                      env=self.environ(), capture_output=True, text=True, timeout=60, check=False)
                self.assertEqual(said.stdout, "True\n", said.stderr)
                newer.unlink()

    def test_an_existing_install_is_left_alone(self) -> None:
        self.stub()
        other = self.temporary / "other"
        subprocess.run([*GIT, "clone", "--quiet", str(self.origin), str(other)], check=True, env=clean_environment())
        (other / "bin" / "sd").write_text("", encoding="utf-8")
        (other / "bin" / "sd").chmod(0o755)
        for link in (self.home / ".local" / "bin" / "sd", self.tools / "sd"):
            with self.subTest(link=link):
                link.parent.mkdir(parents=True, exist_ok=True)
                link.symlink_to(other / "bin" / "sd")
                refused = self.run_script()
                self.assertEqual(refused.returncode, 1, refused.stderr)
                self.assertIn(f"already installed from {other}", refused.stderr)
                self.assertIn("--pull", refused.stderr)
                self.assertFalse(self.target.exists())
                link.unlink()

    def test_another_tool_called_sd_is_no_install(self) -> None:
        self.stub()
        self.tool("sd", "exit 0")
        self.assertEqual(self.run_script().returncode, 0)
        self.assertTrue(self.target.is_dir())

    def test_a_failed_clone_leaves_no_target(self) -> None:
        for args in ((), ("--sample",)):  # the origin is an empty folder, no repository
            with self.subTest(args=args):
                failed = self.run_script(*args)
                self.assertEqual(failed.returncode, 1, failed.stderr)
                self.assertIn("nothing was kept", failed.stderr)
                self.assertEqual(self.written(), [])

    def test_a_foreign_folder_is_refused(self) -> None:
        self.stub()
        self.target.mkdir()
        (self.target / "mine.txt").write_text("mine\n", encoding="utf-8")
        refused = self.run_script()
        self.assertEqual(refused.returncode, 1, refused.stderr)
        self.assertIn("is no clone of sd", refused.stderr)
        self.assertEqual([path.name for path in self.target.iterdir()], ["mine.txt"])
        self.assertEqual(self.written(), [str(self.target)])

    def test_an_unknown_argument_is_refused(self) -> None:
        for args in (("--solo",), ("--sample", "x"), ("",)):
            with self.subTest(args=args):
                self.assertEqual(self.run_script(*args).returncode, 2)
        self.assertEqual(self.written(), [])

    def test_the_sample_leaves_nothing_after_an_interrupt(self) -> None:
        self.stub()
        process = subprocess.Popen(["sh", "-c", SCRIPT, "sh", "--sample"], env=self.environ(), stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, text=True, start_new_session=True)
        self.addCleanup(process.stdout.close)
        self.assertEqual(process.stdout.readline(), "up serve --sample\n")
        os.killpg(process.pid, signal.SIGINT)  # its own session: what Ctrl-C sends to a terminal's group
        process.wait(60)
        self.assertEqual(self.written(), [])


class TheRealInstall(InstallCase):
    def test_a_fresh_home_ends_with_the_first_tasks_and_an_update_that_works(self) -> None:
        """This checkout's own commit, served as `main`."""
        for args in (["init", "--quiet", "--bare", "-b", "main"],
                     ["fetch", "--quiet", "--update-shallow", str(ROOT), "HEAD:refs/heads/main"]):
            subprocess.run([*GIT, *args], cwd=self.origin, check=True, env=clean_environment())
        first = self.run_script()
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)

        def ran(*args: str) -> str:
            done = subprocess.run(args, env=self.environ(), cwd=self.home, capture_output=True, text=True, timeout=120, check=False)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            return done.stdout

        def titles() -> list[str]:
            shown = ran(str(self.home / ".local" / "bin" / "sd"), "today", "--all")
            return re.findall(r"Read the quick start|Register a repository|Open Settings, Plugins", shown)

        listed = titles()
        self.assertEqual(len(listed), 3, listed)
        second = self.run_script()
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        self.assertEqual(titles(), listed)
        ran("python3", str(self.target / "bin" / "sd_install.py"), "--pull", "--dry-run")


if __name__ == "__main__":
    unittest.main()
