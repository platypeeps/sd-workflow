"""`sd_install.py --jobs on|off`: the dispatcher and the lane as launchd jobs (sd:15152).

Every test runs against `sd_db.testing.stubs`' launchctl in a temporary home;
`setUp` refuses to go on when another launchctl would answer.
"""

from __future__ import annotations

import io
import os
import pathlib
import plistlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
for folder in ("lib", "lib/sd_pack", "bin"):
    if str(REPO_ROOT / folder) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT / folder))

import sd_install  # noqa: E402 - after the path inserts that find it
import sd_unattended  # noqa: E402 - same
from sd_db.testing.stubs import Stubs  # noqa: E402 - same

from tests.clean_env import clean_environment  # noqa: E402 - same

LABELS = ["com.sd-workflow.build-dispatch", "com.sd-workflow.lane-run"]


class JobsCase(unittest.TestCase):
    def setUp(self) -> None:
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.home = pathlib.Path(scratch.name).resolve() / "home"
        self.agents = self.home / "Library" / "LaunchAgents"
        self.agents.mkdir(parents=True)
        self.stubs = Stubs(self.home.parent / "stubs", ("launchctl",))
        self.environ = clean_environment(
            HOME=str(self.home), SD_FIXTURE_STUBS=str(self.stubs.data), FIXTURE_TOKEN="not-for-a-job",
            PATH=f"{self.stubs.bin}{os.pathsep}{os.environ['PATH']}")
        for name in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "SYSTEM_TOOLS_CONFIG",
                     "SYSTEM_TOOLS_ROOT"):
            self.environ.pop(name, None)  # nothing of this home may lie outside it
        found = shutil.which("launchctl", path=self.environ["PATH"])
        self.assertEqual(found, str(self.stubs.bin / "launchctl"), "a real launchctl would load these jobs")
        for pinned in (mock.patch.dict(os.environ, {"HOME": str(self.home)}),
                       mock.patch.object(sd_unattended, "SHARED", ())):
            pinned.start()
            self.addCleanup(pinned.stop)

    def install(self, *argv: str) -> tuple[int, str]:
        out = io.StringIO()
        return sd_install.main(list(argv), dict(self.environ), out), out.getvalue()

    def loaded(self) -> list[str]:
        return sorted(self.stubs.read_state("launchctl").get("jobs", {}))

    def verbs(self) -> list[str]:
        return [call.argv[0] for call in self.stubs.calls("launchctl")]

    def plist(self, label: str) -> dict:
        return plistlib.loads((self.agents / f"{label}.plist").read_bytes())

    def command(self, label: str) -> list[str]:
        """What the job runs, past the shell line that reads env.sh."""
        argv = self.plist(label)["ProgramArguments"]
        return argv[argv.index(sys.executable):]

    def files(self) -> list[str]:
        return sorted(path.name for path in self.agents.iterdir())


class TheStep(JobsCase):
    def test_a_job_keeps_the_system_checkout_of_its_shell(self) -> None:
        """Lead review of build/sd-4818: without it a job read ~/repos/system, and its refresh and leak scan failed."""
        self.environ["SYSTEM_TOOLS_ROOT"] = str(self.home / "tools")
        code, said = self.install("--jobs", "on")
        self.assertEqual(code, 0, said)
        for label in LABELS:
            self.assertEqual(self.plist(label)["EnvironmentVariables"].get("SYSTEM_TOOLS_ROOT"), str(self.home / "tools"))

    def test_on_starts_both_jobs_and_off_removes_them(self) -> None:
        code, said = self.install("--jobs", "on")
        self.assertEqual((code, self.loaded()), (0, LABELS), said)
        self.assertEqual([self.command(label) for label in LABELS], [
            [sys.executable, str(REPO_ROOT / "bin" / "sd"), "builds", "dispatch"],
            [sys.executable, str(REPO_ROOT / "bin" / "sd-ship"), "lane", "run", "--hosted"]])
        self.assertNotIn("FIXTURE_TOKEN", self.plist(LABELS[0])["EnvironmentVariables"])

        code, said = self.install("--jobs", "on")
        self.assertEqual((code, said.count("already on")), (0, 2), said)
        self.assertEqual(self.verbs().count("bootstrap"), 2, "a job that is on keeps running")

        code, said = self.install("--jobs", "off")
        self.assertEqual((code, self.loaded(), self.files()), (0, [], []), said)
        self.assertEqual(self.install("--jobs", "off")[0], 0, "off twice is off")

    def test_a_job_reads_the_token_from_env_sh_and_its_plist_holds_none(self) -> None:
        """sd:15638: nothing gave the dispatcher the token, so a builder started without its login."""
        self.environ["CUSTOM_CLAUDE_CODE_OAUTH_TOKEN"] = "fixture-token"
        self.assertEqual(self.install("--jobs", "on")[0], 0)
        shell = self.home / ".config" / "shell" / "env.sh"
        shell.parent.mkdir(parents=True)
        tells = "import os; print(os.environ.get('CUSTOM_CLAUDE_CODE_OAUTH_TOKEN'))"
        for label in LABELS:
            self.assertNotIn(b"fixture-token", (self.agents / f"{label}.plist").read_bytes())
            job = self.plist(label)
            argv = job["ProgramArguments"][:job["ProgramArguments"].index(sys.executable)]
            for text, wanted in ((None, "None"), ("echo noise\nexport CUSTOM_CLAUDE_CODE_OAUTH_TOKEN=fixture-token\n", "fixture-token")):
                with self.subTest(label=label, env_sh=text is not None):
                    shell.unlink(missing_ok=True)
                    if text:
                        shell.write_text(text, encoding="utf-8")
                    done = subprocess.run([*argv, sys.executable, "-c", tells], env=job["EnvironmentVariables"],
                                          capture_output=True, text=True, check=False)
                    self.assertEqual((done.returncode, done.stdout, done.stderr), (0, f"{wanted}\n", ""))

    def test_on_keeps_a_file_it_did_not_make(self) -> None:
        theirs = self.agents / f"{LABELS[0]}.tmp"
        theirs.write_text("not the step's\n", encoding="utf-8")
        code, said = self.install("--jobs", "on")
        self.assertEqual((code, self.files()), (0, sorted([theirs.name, *(f"{label}.plist" for label in LABELS)])), said)
        self.assertEqual(theirs.read_text(encoding="utf-8"), "not the step's\n")

    def test_a_job_of_the_operator_at_our_label_stays(self) -> None:
        """Lane review of build/sd-4818: `on` replaced, and `off` and `--uninstall` deleted, whatever file held our name."""
        theirs = self.agents / f"{LABELS[1]}.plist"
        for body in (plistlib.dumps({"Label": LABELS[1], "ProgramArguments": ["/bin/bash", "mine.sh"]}), b"not a plist\n"):
            theirs.write_bytes(body)
            for argv, wanted in ((("--jobs", "on"), 1), (("--jobs", "off"), 0), (("--uninstall",), 0)):
                with self.subTest(argv=argv, body=body[:12]):
                    code, said = self.install(*argv)
                    self.assertEqual((code, self.loaded(), self.files()), (wanted, [], [theirs.name]), said)
                    self.assertEqual(theirs.read_bytes(), body)
                    self.assertIn(str(theirs), said)

    def test_a_job_the_operator_edited_stays(self) -> None:
        """Lane reviews of build/sd-4818: `on` replaced and `off` deleted an edited job, then `off` passed while it ran."""
        self.install("--jobs", "on")
        theirs = self.agents / f"{LABELS[1]}.plist"
        ours = theirs.read_bytes()
        for edited in (plistlib.dumps({**self.plist(LABELS[1]), "StartInterval": 900}),
                       ours.replace(b"<dict>", b"<!-- keep: my note -->\n<dict>", 1)):
            theirs.write_bytes(edited)
            self.stubs.state("launchctl", {"jobs": {LABELS[1]: {"pid": 1}}})
            for running, argv, wanted in ((True, ("--jobs", "on"), 1), (True, ("--jobs", "off"), 1),
                                          (True, ("--uninstall",), 1), (False, ("--jobs", "off"), 0)):
                with self.subTest(argv=argv, running=running, edited=edited[-300:]):
                    if not running:
                        self.stubs.state("launchctl", {"jobs": {}})
                    code, said = self.install(*argv)
                    self.assertEqual((code, theirs.exists() and theirs.read_bytes() == edited), (wanted, True), said)
                    self.assertEqual(self.loaded(), [LABELS[1]] if running else [])
                    self.assertIn(str(theirs), said)

    def test_a_link_at_our_label_stays(self) -> None:
        theirs, plist = self.home / "theirs.txt", self.agents / f"{LABELS[0]}.plist"
        theirs.write_text("not the step's\n", encoding="utf-8")
        plist.symlink_to(theirs)
        code, said = self.install("--jobs", "on")
        self.assertEqual((code, self.loaded(), plist.is_symlink()), (1, [], True), said)
        self.assertEqual(theirs.read_text(encoding="utf-8"), "not the step's\n")

    def test_another_job_that_runs_either_command_refuses_and_is_named(self) -> None:
        others = {
            "example.cron.build-dispatch": ["/bin/bash", "wrapper.sh", "run"],
            "example.dispatcher": ["/bin/bash", "-c", '"$HOME/pack/bin/sd" builds dispatch'],
            "example.elsewhere": ["/opt/pack/bin/sd", "-C", "/opt/my pack", "builds", "dispatch"],
            "example.merges": ["/opt/pack/bin/sd-ship", "-C", "/opt/pack", "lane", "run"],
        }
        for label, argv in others.items():
            with self.subTest(label=label):
                other = self.agents / f"{label}.plist"
                other.write_bytes(plistlib.dumps({"Label": label, "ProgramArguments": argv}))
                code, said = self.install("--jobs", "on")
                self.assertEqual((code, self.loaded(), self.files()), (1, [], [other.name]), said)
                self.assertIn(label, said)
                other.unlink()
        self.stubs.state("launchctl", {"jobs": {"example.cron.lane-run": {"pid": 1}}})
        code, said = self.install("--jobs", "on")
        self.assertEqual((code, self.loaded(), self.files()), (1, ["example.cron.lane-run"], []), said)
        self.assertIn("example.cron.lane-run (loaded)", said)

    def test_an_unrelated_job_does_not_refuse(self) -> None:
        (self.agents / "example.backup.plist").write_bytes(
            plistlib.dumps({"Label": "example.backup", "ProgramArguments": ["/opt/pack/bin/sd", "db", "backup"]}))
        (self.agents / "example.broken.plist").write_bytes(plistlib.dumps({"Label": ["not", "a", "name"]}))
        self.assertEqual(self.install("--jobs", "on")[0], 0)

    def test_a_job_launchd_refuses_leaves_neither_on(self) -> None:
        real = sd_unattended.launchctl

        def refuse(*arguments: str, environ):
            if arguments[0] == "bootstrap" and "lane-run" in arguments[-1]:
                return subprocess.CompletedProcess(arguments, 5, "", "Load failed: 5: Input/output error")
            return real(*arguments, environ=environ)

        with mock.patch.object(sd_unattended, "launchctl", refuse):
            code, said = self.install("--jobs", "on")
        self.assertEqual((code, self.loaded(), self.files()), (1, [], []), said)
        self.assertIn("launchd did not load com.sd-workflow.lane-run (exit 5)", said)

    def test_a_job_that_stays_loaded_keeps_its_plist(self) -> None:
        self.install("--jobs", "on")
        real = sd_unattended.launchctl

        def hold(*arguments: str, environ):
            if arguments[0] == "bootout":
                return subprocess.CompletedProcess(arguments, 5, "", "busy")
            return real(*arguments, environ=environ)

        with mock.patch.object(sd_unattended, "launchctl", hold), mock.patch.object(sd_unattended, "UNLOAD_SECONDS", 0):
            code, said = self.install("--jobs", "off")
        self.assertEqual((code, self.loaded(), len(self.files())), (1, LABELS, 2), said)

    def test_uninstall_turns_the_jobs_off(self) -> None:
        self.install("--jobs", "on")
        code, said = self.install("--uninstall")
        self.assertEqual((code, self.loaded(), self.files()), (0, [], []), said)

    def test_an_install_from_another_checkout_moves_the_jobs(self) -> None:
        """Review of build/sd-4818: after a move to the serving tree the jobs kept running the working checkout."""
        old, out = self.home / "old", io.StringIO()
        (old / "bin").mkdir(parents=True)
        for name in ("sd", "sd-ship"):
            (old / "bin" / name).touch()
        state = sd_install.state_home(self.home, self.environ)
        self.assertEqual(sd_unattended.turn_on(old, self.home, state, self.environ, out), 0, out.getvalue())
        for _ in range(2):  # the second install finds them moved and leaves them running
            code, said = self.install("--user")
            self.assertEqual((code, self.loaded()), (0, LABELS), said)
            self.assertEqual([self.command(label)[1] for label in LABELS],
                             [str(REPO_ROOT / "bin" / "sd"), str(REPO_ROOT / "bin" / "sd-ship")])
        self.assertNotIn("already on", said, "the second install turned them on again")
        self.assertEqual(self.verbs().count("bootstrap"), 4)

    def test_a_moved_job_keeps_the_environment_it_was_turned_on_with(self) -> None:
        """sd:15747: an install from another shell replaced the jobs' variables with its own, or with none."""
        old, out = self.home / "old", io.StringIO()
        (old / "bin").mkdir(parents=True)
        for name in ("sd", "sd-ship"):
            (old / "bin" / name).touch()
        chosen = {**self.environ, "SYSTEM_TOOLS_ROOT": str(self.home / "tools"), "XDG_STATE_HOME": str(self.home / "kept")}
        self.assertEqual(sd_unattended.turn_on(old, self.home, self.home / "kept", chosen, out), 0, out.getvalue())
        before = [self.plist(label) for label in LABELS]
        self.environ["SYSTEM_TOOLS_CONFIG"] = str(self.home / "of-the-installing-shell")
        code, said = self.install("--user")
        self.assertEqual(code, 0, said)
        for label, was in zip(LABELS, before, strict=True):
            now = self.plist(label)
            self.assertNotEqual(now["ProgramArguments"], was["ProgramArguments"], "the job did not move")
            for job in (now, was):
                del job["EnvironmentVariables"][sd_unattended.MARK]
            self.assertEqual((now["EnvironmentVariables"], now["StandardOutPath"]),
                             (was["EnvironmentVariables"], was["StandardOutPath"]))

    def test_an_install_turns_no_job_on(self) -> None:
        code, said = self.install("--user")
        self.assertEqual((code, self.loaded(), self.files()), (0, [], []), said)

    def test_a_dry_run_and_a_wrong_word_change_nothing(self) -> None:
        self.assertEqual(self.install("--jobs", "on", "--dry-run")[0], 0)
        for argv in (["--jobs"], ["--jobs", "maybe"], ["--jobs", "on", "--home", str(self.home.parent / "other")]):
            with self.subTest(argv=argv):
                self.assertEqual(self.install(*argv)[0], 2)
        self.assertEqual((self.loaded(), self.files()), ([], []))
        self.assertNotIn("bootstrap", self.verbs())


class TheTick(JobsCase):
    def test_the_installed_job_claims_a_queued_item(self) -> None:
        """The job's own command and variables, in a home with no system checkout; only its supervisor is not started."""
        import sd_db
        import sd_main
        import sd_operations
        from sd_db import build, build_run

        self.assertEqual(self.install("--jobs", "on")[0], 0)
        job = self.plist(LABELS[0])
        repo = self.home / "checkout"
        subprocess.run(["git", "init", "-q", str(repo)], check=True, env=clean_environment(HOME=str(self.home)))
        with mock.patch.dict(os.environ, job["EnvironmentVariables"], clear=True):
            sd_db.initialise(home=self.home)
            with sd_db.connect(sd_db.default_path(self.home), write=True) as connection:
                key = sd_db.paths.key(repo)
                sd_db.writes.upsert_repo(connection, key, remote="https://example.test/o/r.git", managed=1)
                item = sd_db.writes.create_item(connection, kind="task", title="Build me", repo=key,
                                                status="ready")
                build.queue(connection, [item], who="operator")
            out = io.StringIO()
            with mock.patch.object(sd_operations, "gate_load", return_value=(1.0, 40.0)), \
                    mock.patch.object(build_run, "spawn") as spawn, mock.patch("sys.stdout", out):
                code = sd_main.main(self.command(LABELS[0])[2:])
        self.assertEqual(code, 0, out.getvalue())
        self.assertIn("claimed 1,", out.getvalue())
        spawn.assert_called_once()


if __name__ == "__main__":
    unittest.main()
