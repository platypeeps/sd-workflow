"""The sample's walk (sd:16458): one change of the sample goes from task to merge, by the pack's own commands.

`Walk` puts one sample repository behind `sample_remote`'s stand-ins for GitHub and the reviewer, all in the throwaway
home. A press runs one step. The step number moves only when its step succeeded, and each step may run again: a commit
that is there is not made twice, and `sd-ship` finds its own pull request and its own merge. The walk is kept in memory,
since the home it describes goes with the process.

A command gets a short environment: its `PATH` is the stand-ins and the system's folders, so no `gh`, `codex` or other
reviewer of this machine is on it.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import threading
from pathlib import Path

from . import pack_bin, pack_module

#: The sample row that the walk moves, one of `sample.ROWS`, and the repository of it.
TITLE, REPO = "Add up the amounts in a recipe", "recipe-box"
SLUG, BRANCH = f"sample/{REPO}", "sample-change"
URL = f"https://github.com/{SLUG}.git"
#: The two commits of the change: the first is the one the stand-in reviewer refuses.
WRONG, RIGHT = "total = 1\n", "total = sum((1, 2, 3))\n"
ABOUT = ("This runs the real commands. The reviewer is a stand-in, so no model runs, and GitHub is a folder in the sample, "
         "so nothing leaves this machine.")
#: What each step does and the command it runs.
STEPS = (("Write the change", "git commit"), ("Run the checks", "sd-check"), ("Review the change", "sd-review"),
         ("Fix the finding and open the pull request", "sd-ship prepare"), ("Merge", "sd-ship merge"))
#: How long one command may run, how long it has to end once told to, and how much of its output a failure shows.
COMMAND_SECONDS, END_SECONDS, TAIL_CHARS = 180, 2, 600


class StepFailed(Exception):
    """A command of a step did not do what the step needs; the text is the command's own."""


class Walk:
    def __init__(self, connection, home: Path, item: int) -> None:
        """`item` is the sample row of `TITLE`, as `sample.seed` made it in `home`."""
        from sd_db import paths, upsert_repo
        from sd_db.testing.remote import FixtureRemote, _git

        from . import sample_remote

        self.item, self.said, self.step, self.closing = item, "", 1, False
        self.process: subprocess.Popen | None = None
        self.pressed, self.starting = threading.Lock(), threading.Lock()
        self.work, programs = home / "repos" / REPO, home / "programs"
        self.git = lambda *words: _git(self.work, *words)

        self.remote = FixtureRemote(home / "remote", slug=SLUG)
        self.remote.commit_on("main", "Add the check\n\nAuthored-with: human", files={
            "Makefile": "check:\n\t@python3 -m py_compile sum.py\n", "sum.py": "total = 0\n", ".gitignore": "__pycache__/\nCLAUDE.local.md\n"})
        self.remote.protection = {
            "enforce_admins": {"enabled": True}, "required_pull_request_reviews": {"required_approving_review_count": 0},
            "required_status_checks": {"strict": True, "contexts": ["check"], "checks": [{"context": "check", "app_id": 7}]}}
        for words in (("remote", "add", "origin", str(self.remote.path)), ("fetch", "-q", "origin"),
                      ("checkout", "-q", "-B", "main", "origin/main"), ("remote", "set-head", "origin", "main"),
                      ("remote", "set-url", "origin", URL),
                      ("config", "user.name", "Sample"), ("config", "user.email", "sample@example.test")):
            self.git(*words)
        upsert_repo(connection, paths.store(self.work), remote=URL, managed=1)
        connection.commit()

        programs.mkdir()
        git = shutil.which("git")
        assert git is not None  # `sample.seed` ran it
        for name, text in (("gh", sample_remote.SHIM), ("codex", sample_remote.CODEX.format(python=sys.executable)),
                           ("git", sample_remote.git_transport(git, self.remote.path, URL))):
            (programs / name).write_text(text, encoding="utf-8")
            (programs / name).chmod(0o755)
        (programs / "python3").symlink_to(sys.executable)
        (home / ".codex").mkdir()
        (home / ".codex" / "auth.json").write_text('{"auth_mode": "chatgpt"}', encoding="utf-8")  # no key: a stand-in's
        patterns = home / ".config/system/privacy-patterns"  # `sd-ship prepare` refuses a public body with no such file
        patterns.parent.mkdir(parents=True)
        patterns.write_text("a-private-host\\.example\\.test\n", encoding="utf-8")
        registry = pack_module("sd_registry")
        reviewer = registry.recipient(registry.read_file(pack_bin().parent / "providers.yaml").providers["codex"])
        (self.work / "CLAUDE.local.md").write_text(
            f"<!-- SD-AI-COMMAND-PACK:LOCAL:START -->\nreviewers: {reviewer}\n<!-- SD-AI-COMMAND-PACK:LOCAL:END -->\n",
            encoding="utf-8")
        # A gate start removes what dead runs left in `/tmp` and in its temp dir, but only in the latter when that is named
        # as a live run's (`sd_tmpdisk.reap_places`). So the walk's gate cleans up in this folder and nowhere else.
        temporary = home / f"sd-tests-{os.getpid()}-walk"
        temporary.mkdir()
        self.double = sample_remote.ShipDouble(self.remote)
        self.double.__enter__()
        self.environment = {
            **{name: os.environ[name] for name in ("LANG", "SYSTEM_TOOLS_LABEL_PREFIX") if name in os.environ},
            "HOME": str(home), "TMPDIR": str(temporary), "PATH": f"{programs}:/usr/bin:/bin", "SHIP_DOUBLE": self.double.base_url,
            "SD_GATE_SLOTS": "0", "SD_REVIEW_SLOTS": "0"}

    def state(self) -> dict:
        title, command = STEPS[self.step - 1] if self.step <= len(STEPS) else ("", "")
        return {"about": ABOUT, "item": self.item, "step": self.step, "of": len(STEPS), "title": title, "command": command,
                "said": self.said, "running": self.pressed.locked()}

    def press(self, connection, step: int) -> tuple[int, dict]:
        """Run `step` if it is the next one and none runs. The page names it, so a second press runs nothing twice."""
        from sd_db import workflow

        if not self.pressed.acquire(blocking=False):
            return 409, {"error": "A step runs now. Wait for it to end."}
        try:
            if step != self.step or step > len(STEPS):
                return 409, {"error": f"Step {step} is not the next step."}
            try:
                said = (self._write, self._check, self._review, self._prepare, self._merge)[step - 1](connection)
            except (StepFailed, RuntimeError, subprocess.SubprocessError) as problem:  # RuntimeError is `_git`'s
                return 500, {"error": f"Step {step} did not finish; you can run it again. {problem}"}
            workflow.add_item_note(connection, self.item, body=said, who="sample")
            self.said, self.step = said, step + 1
        finally:
            self.pressed.release()
        return 200, self.state()

    def _write(self, connection) -> str:
        from sd_db import workflow

        self.git("checkout", "-q", "-f", "-B", BRANCH, "main")
        self._commit(WRONG, "Add up the amounts")
        if workflow.item_state(connection, self.item)["item"]["status"] != "in_progress":
            workflow.change_status(connection, self.item, "in_progress", who="sample")
        return f"The change to sum.py is committed on the branch {BRANCH}, and the task is in progress."

    def _check(self, connection) -> str:
        self._run("sd-check")
        return "sd-check ran the repository's `make check`, and it passed."

    def _review(self, connection) -> str:
        if "the total is wrong" not in self._run("sd-review", "--scope", "branch", ends=1):
            raise StepFailed("The stand-in reviewer did not answer.")
        return "The stand-in reviewer blocks the change: the total is wrong, sum.py:1. No model ran."

    def _prepare(self, connection) -> str:
        self._commit(RIGHT, "Add every amount")
        self._run("sd-ship", "prepare", "--item", str(self.item), "--deliver", "--title", "feat: add up the amounts")
        return (f"The total is right now, and the stand-in reviewer finds nothing. Pull request {max(self.remote.pull_requests)} "
                "is open on the sample's own GitHub.")

    def _merge(self, connection) -> str:
        self._run("sd-ship", "merge", "--item", str(self.item), "--manual", "--expected-head", self.git("rev-parse", "HEAD"))
        return "The pull request is merged, and sd-ship closed the task."

    def _commit(self, text: str, subject: str) -> None:
        (self.work / "sum.py").write_text(text, encoding="utf-8")
        if self.git("status", "--porcelain", "--untracked-files=no"):  # nothing, when an earlier press made this commit
            self.git("commit", "-q", "-a", "-m", f"{subject}\n\nAuthored-with: human")

    def _run(self, name: str, *words: str, ends: int = 0) -> str:
        """What a pack command prints. It must exit `ends`: a review that blocks exits 1."""
        with self.starting:  # `stop` sees this process, or this sees `stop`
            if self.closing:
                raise StepFailed("The sample is closing.")
            process = self.process = subprocess.Popen(
                [sys.executable, str(pack_bin() / name), "-C", str(self.work), *words], env=self.environment, cwd=self.work,
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                errors="replace", start_new_session=True)
        try:
            said, _ = process.communicate(timeout=COMMAND_SECONDS)
        except subprocess.TimeoutExpired:
            end(process)
            raise StepFailed(f"{name} ran for more than {COMMAND_SECONDS} seconds.") from None
        if process.returncode != ends:
            raise StepFailed(f"{name} ended with exit {process.returncode}: {said.strip()[-TAIL_CHARS:]}")
        return said

    def stop(self) -> None:
        """End the command that runs, with what it started, and start no more."""
        with self.starting:
            self.closing = True
        if self.process is not None and self.process.poll() is None:
            end(self.process)
        self.double.close()


def end(process: subprocess.Popen) -> None:
    """End the group `process` leads (`start_new_session`): asked first, so a command ends its own children."""
    for number in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(process.pid, number)
        except (ProcessLookupError, PermissionError):  # macOS answers the second for a group that only waits to be read
            return
        try:
            process.wait(END_SECONDS)
        except subprocess.TimeoutExpired:
            continue


#: The walk of this process, which `sample.child` sets; None on every other server.
current: Walk | None = None


def read() -> tuple[int, dict]:
    return (200, current.state()) if current else (404, {"error": "Only a sample has a walk."})


def request(values: dict):
    """The action of a press, `{"step": n}`."""
    if set(values) != {"step"} or type(values["step"]) is not int:
        raise ValueError("Provide the step number.")
    return lambda connection: current.press(connection, values["step"]) if current else read()
