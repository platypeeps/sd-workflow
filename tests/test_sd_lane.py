"""`sd-ship lane` (sd:2524): a serial ship queue per repository that outlives its session.

The acceptance test is the first: an entry one process enqueued is there for
the next process to read. The runner tests replace `sd-ship` with a recorder,
so nothing reaches GitHub or a review.
"""

from __future__ import annotations

import argparse
import calendar
import contextlib
import fcntl
import importlib.util
import io
import json
import math
import os
import pathlib
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections.abc import Callable, Iterator
from typing import Any
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "bin"))
sys.path.insert(1, str(REPO_ROOT / "lib" / "sd_pack"))

import sd_lane  # noqa: E402
from sd_db.testing.family import patch_family  # noqa: E402

#: The real writer, before a fixture replaces it: the round trip below runs it.
REAL_NOTE = sd_lane.default_note
#: The real ownership question, before `Lane.setUp` replaces it: the tests of whom it asks run it.
REAL_OWNERSHIP = sd_lane.default_ownership
#: A `gh api` for that question, answering from the files beside it. The fixture's origin is `example/pack`;
#: any other repository path, such as the placeholder `gh` fills from `GH_REPO` or another remote, is `ambient`.
OWNERSHIP_GH = """#!/bin/sh
here=$(dirname "$0")
case "$2" in
  user) echo '{"login": "operator"}' ;;
  repos/example/pack/collaborators*page=2*) cat "$here/origin-later" ;;
  repos/example/pack/collaborators*) cat "$here/origin-people" ;;
  */collaborators*) cat "$here/ambient-people" ;;
  repos/example/pack) cat "$here/origin" ;;
  *) cat "$here/ambient" ;;
esac
"""
real_scratch_git = sd_lane.scratch_git
import sd_lib  # noqa: E402
import sd_ship_body  # noqa: E402

from tests import git_template  # noqa: E402
from tests.clean_env import clean_environment  # noqa: E402
from tests.row_seed import seed_declaration  # noqa: E402


def git(root: pathlib.Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True).stdout.strip()


def fetched_history(tmp: pathlib.Path, tree: pathlib.Path, *messages: str) -> str:
    """A new repository's `main` holding `messages`, unrelated to `tree`'s, fetched into it; its tip (sd:11941)."""
    other = tmp / f"imported-{len(list(tmp.glob('imported-*')))}"
    git(tmp, "init", "-q", "-b", "main", str(other))
    for message in messages:
        git(other, "commit", "-q", "--allow-empty", "-m", message)
    git(tree, "fetch", "-q", str(other), "main")
    return git(tree, "rev-parse", "FETCH_HEAD")


#: An `sd-ship` that prints `sd_ship_workflow.failure` of prepare's incomplete-review `Refusal`, as `main` does,
#: and passes `--retry-review` (sd:3482).
FAKE_PREPARE = """import json, sys
sys.path.insert(0, {bin!r})
sys.path.insert(1, {pack!r})
from sd_ship_remote import Refusal
from sd_ship_workflow import failure
if "--retry-review" in sys.argv:
    print(json.dumps({{"ok": True, "phase": "ready_to_send", "head": "head-1"}}))
    raise SystemExit(0)
refused = Refusal("the preceding review did not complete its requested depth; use --retry-review for a "
                  "full-branch retry", code="review_incomplete", boundary="review", state="operator_decision",
                  next_action="Prepare again with --retry-review; it spends one automatic pass.")
print(json.dumps(failure("prepare", refused), indent=2, sort_keys=True))
raise SystemExit(3)
"""


#: A lane runner TERMed mid-prepare while its speculative gate runs (sd:5776). Every signal the runner sends a
#: gate's group goes to `sent`, and prepare's end to `prepare-ended`, both on this process's monotonic clock.
TERMED_RUNNER = """import json, os, pathlib, sys, time
from unittest import mock
sys.path.insert(0, {bin!r})
sys.path.insert(1, {pack!r})
import sd_lane, sd_lib
sys.path.append(str(pathlib.Path({pack!r}).parent))
from sd_db.testing.family import patch_family
patch_family(sd_lane, "TRAIN", 1).start()  # the lane before trains (sd:9899), as `Lane` patches it
repo, environ, marks = pathlib.Path(sys.argv[1]), json.loads(sys.argv[2]), pathlib.Path(sys.argv[3])
CHILD = "import os, pathlib, sys, time; pathlib.Path(sys.argv[1]).write_text(str(os.getpid())); time.sleep(60)"
end_group = sd_lane.end_group

def noted(group, number):
    with (marks / "sent").open("a") as handle:
        handle.write(f"{{group}} {{number}} {{time.monotonic()}}\\n")
    end_group(group, number)

def gate(root, head, base):
    mark = marks / f"gate-{{pathlib.Path(root).name}}.pid"
    code, _, _ = sd_lane.gate_run()([sys.executable, "-c", CHILD, str(mark)], dict(os.environ), root, 120)
    return {{"status": "failure", "summary": f"exit {{code}}"}}

def ship(argv, log):
    for _ in range(1200):  # every gate's child runs before prepare starts
        if sum(1 for mark in marks.glob("gate-*.pid") if mark.read_text()) >= int(sys.argv[4]):
            break
        time.sleep(0.05)
    try:
        sd_lib.run_group([sys.executable, "-c", CHILD, str(marks / "prepare.pid")], cwd=repo, env=dict(os.environ),
                         timeout=120)
    finally:
        (marks / "prepare-ended").write_text(str(time.monotonic()))
    return {{"ok": False, "error": "not reached"}}

with patch_family(sd_lane, "end_group", noted), \\
        patch_family(sd_lane, "default_note", lambda *args, **kwargs: "written"), \\
        patch_family(sd_lane, "default_runner_merge", lambda root: "manual"), \\
        mock.patch("sd_db.database.served_by", lambda target, home=None: None, create=True):
    sd_lane.run_lane(repo, environ, ship, gate)
"""


#: A child that ignores TERM and starts a session below it (pack sd:9392).
DEAF_CHILD = ('CHILD = "import os, pathlib, signal, subprocess, sys, time; '
              'signal.signal(signal.SIGTERM, signal.SIG_IGN); '
              "below = subprocess.Popen(['sleep', '60'], start_new_session=True); "
              "pathlib.Path(sys.argv[1] + '.below').write_text(str(below.pid)); "
              'pathlib.Path(sys.argv[1]).write_text(str(os.getpid())); time.sleep(60)"')
#: A child that starts `sleep 60` in a session below it, holding no pipe, and dies on TERM at once (pack sd:9392).
QUITTER_CHILD = ('CHILD = "import os, pathlib, subprocess, sys, time; '
                 "below = subprocess.Popen(['sleep', '60'], start_new_session=True, stdout=subprocess.DEVNULL, "
                 "stderr=subprocess.DEVNULL); "
                 "pathlib.Path(sys.argv[1] + '.below').write_text(str(below.pid)); "
                 'pathlib.Path(sys.argv[1]).write_text(str(os.getpid())); time.sleep(60)"')


def interrupt_first(real: Any) -> Any:
    """A stand-in for `real` whose first call raises KeyboardInterrupt and whose later calls pass through."""
    calls = [0]

    def read() -> Any:
        calls[0] += 1
        if calls[0] == 1:
            raise KeyboardInterrupt
        return real()
    return read


def end_group(group: int) -> None:
    """Kill a group a failed test left running; one already gone is fine."""
    with contextlib.suppress(OSError):
        os.killpg(group, signal.SIGKILL)


def build_lane_repositories(directory: pathlib.Path, name: str) -> None:
    """`name`, a checkout on `main` with one empty commit; `origin.git`, its bare origin; `feature`, a worktree.

    A lane needs a GitHub origin; Git resolves this one to the bare repository.
    """
    repo = directory / name
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.email", "t@example.test")
    git(repo, "config", "user.name", "t")
    git(repo, "commit", "-q", "--allow-empty", "-m", "a")
    origin = directory / "origin.git"
    git(directory, "init", "-q", "--bare", "-b", "main", str(origin))
    git(repo, "remote", "add", "origin", "https://github.com/example/pack.git")
    git(repo, "config", f"url.{origin}.insteadOf", "https://github.com/example/pack.git")
    git(repo, "push", "-q", "origin", "main")
    git(repo, "worktree", "add", "-q", "-b", "feature", str(directory / "feature"))


def lane_template(name: str) -> pathlib.Path:
    """`build_lane_repositories` for `name`, built once per process (pack sd:13611)."""
    return git_template.template(f"lane-{name}", lambda directory: build_lane_repositories(directory, name))


class Lane(unittest.TestCase):
    #: `repo.runner_merge` for a suite with no database (sd:3132); None reads the suite's own database.
    runner_merge: str | None = "manual"
    #: Whether enqueue and retry read the item in the suite's database (sd:3473); most suites queue items it lacks.
    checks_item = False
    #: Whether enqueue runs prepare's docs lint (sd:5989); most suites queue trees the lint never sees.
    lints_docs = False
    #: `sd_lane.TRAIN` for the suite: most suites test the lane one entry at a time.
    train = 1
    #: The checkout's folder name, its repository's short name: a hotfix mark needs the pack's (sd:12792).
    repo_name = "pack"

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = pathlib.Path(tmp.name).resolve()
        # The checkout, its origin and the `feature` worktree come from one
        # template per process and repository name, copied (pack sd:13611):
        # `build_lane_repositories` makes them as this setUp did, ten git children.
        git_template.copy_template(lane_template(self.repo_name), self.tmp)
        self.repo = self.tmp / self.repo_name
        # The queue is in the hub database (sd:3282): a scratch one under this `HOME`, never the operator's.
        self.origin = self.tmp / "origin.git"
        # The lane publishes and prepares a feature branch only; `self.repo` stays the main checkout on main.
        self.feature = self.tmp / "feature"
        import sd_db
        sd_db.initialise(home=self.tmp)
        self.root = self.tmp / "lanes"
        self.environ = {sd_lane.ROOT_VARIABLE: str(self.root), "HOME": str(self.tmp)}
        self.body = self.tmp / "body.md"
        self.body.write_text("Item: sd:1\n", encoding="utf-8")
        self.calls: list[list[str]] = []
        self.answers: dict[tuple[int, str], dict] = {}
        # A landing notes its item (sd:2568); no test writes to a real workflow database.
        self.notes: list[tuple[int, str, pathlib.Path]] = []
        self.note_kinds: list[str] = []
        patcher = patch_family(sd_lane, "default_note", self.note)
        patcher.start()
        self.addCleanup(patcher.stop)
        # No test asks GitHub who owns the fixture's origin; the ownership tests set their own answer.
        patcher = patch_family(sd_lane, "default_ownership", lambda root: None)
        patcher.start()
        self.addCleanup(patcher.stop)
        if self.runner_merge is not None:
            patcher = patch_family(sd_lane, "default_runner_merge", lambda root: self.runner_merge)
            patcher.start()
            self.addCleanup(patcher.stop)
        if not self.checks_item:
            patcher = patch_family(sd_lane, "check_item", lambda *args: None)
            patcher.start()
            self.addCleanup(patcher.stop)
        if not self.lints_docs:
            patcher = patch_family(sd_lane, "check_docs", lambda *args: None)
            patcher.start()
            self.addCleanup(patcher.stop)
        # A train of one is the lane before trains (sd:9899); the Train suite sets its own size.
        patcher = patch_family(sd_lane, "TRAIN", self.train)
        patcher.start()
        self.addCleanup(patcher.stop)
        # And each runs as the hub would, which hosts every lane whose `repo.lane_host` is NULL (sd:3003).
        if importlib.util.find_spec("sd_db") is not None:
            patcher = mock.patch("sd_db.database.served_by", lambda target, home=None: None, create=True)
            patcher.start()
            self.addCleanup(patcher.stop)

    @contextlib.contextmanager
    def asked_gh(self, *, origin: tuple[str, ...] = (), ambient: tuple[str, ...] = (),
                 later: tuple[str, ...] = ()) -> Iterator[None]:
        """The real ownership question, put to `OWNERSHIP_GH` first on PATH. `operator` administers both
        repositories; `origin` and `ambient` name who else may push to each, `later` who else may push to
        origin on the second page of its list, behind a first page of 99 readers."""
        def people(pushers: tuple[str, ...], readers: int = 0) -> str:
            return json.dumps([{"login": name, "permissions": {"admin": name == "operator", "push": True}}
                               for name in pushers]
                              + [{"login": f"reader-{number}", "permissions": {"admin": False, "push": False}}
                                 for number in range(readers)])
        programs = self.tmp / "ownership-bin"
        programs.mkdir(exist_ok=True)
        for name, full_name in (("origin", "example/pack"), ("ambient", "other/project")):
            (programs / name).write_text(json.dumps(
                {"full_name": full_name, "fork": False, "permissions": {"admin": True, "push": True}}), encoding="utf-8")
        (programs / "origin-people").write_text(people(("operator", *origin), 99 if later else 0), encoding="utf-8")
        (programs / "origin-later").write_text(people(later), encoding="utf-8")
        (programs / "ambient-people").write_text(people(("operator", *ambient)), encoding="utf-8")
        (programs / "gh").write_text(OWNERSHIP_GH, encoding="utf-8")
        (programs / "gh").chmod(0o755)
        with patch_family(sd_lane, "default_ownership", REAL_OWNERSHIP), \
                mock.patch.dict(os.environ, {"PATH": f"{programs}{os.pathsep}{os.environ.get('PATH', '')}"}):
            yield

    def register_items(self, count: int, remote: str = "https://github.com/example/pack.git") -> list[int]:
        """This checkout as a repository with `remote`, and `count` items of it, as prepare reads them (sd:3473)."""
        import sd_db
        connection = sd_db.connect(home=self.tmp)
        try:
            sd_db.upsert_repo(connection, str(self.repo), remote=remote, managed=1)
            return [sd_db.create_item(connection, kind="task", title=f"item {number}", status="in_progress",
                                      repo=str(self.repo)) for number in range(count)]
        finally:
            connection.close()

    def note(self, item: int, body: str, main: pathlib.Path, kind: str = "comment") -> str:
        self.notes.append((item, body, main))
        self.note_kinds.append(kind)
        return "written"

    def worktree(self, name: str) -> pathlib.Path:
        path = self.tmp / name
        git(self.repo, "worktree", "add", "-q", "-b", name, str(path))
        return path

    def ship(self, argv: list[str], log: pathlib.Path) -> dict:
        """The recorder: `(item, verb)` answers, ready and merged by default."""
        self.calls.append(argv)
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("whole output " * 1000, encoding="utf-8")
        verb, item = argv[2], int(argv[argv.index("--item") + 1])
        default = ({"ok": True, "phase": "ready_to_send", "head": f"head-{item}"} if verb == "prepare"
                   else {"ok": True, "phase": "merged", "merge_commit": f"merged-{item}"})
        return self.answers.get((item, verb), default)

    def store(self) -> sd_lane.Queue:
        return sd_lane.queue_for(self.repo, self.environ)

    def entries(self) -> list[dict]:
        return sd_lane.read_queue(self.store())


#: An `sd-ship` merge answer whose delivery is pending (review of sd:9923).
DELIVERY_HELD = {"ok": True, "phase": "merged", "merge_commit": "c" * 40, "delivery_pending": True,
                "workflow": {"blocker": {"code": "base_advanced_at_merge"},
                             "next_action": "Verify the combined tree at main (default-branch CI)."}}


class QueueOutlivesTheProcess(Lane):
    checks_item = True  # the verbs run in a child process, which no patch here reaches
    lints_docs = True

    def setUp(self) -> None:
        super().setUp()
        self.register_items(7)
        # The docs lint reads the privacy patterns (sd:5989): this fixture's, never the operator's. The child
        # gets them in `sd_ship`; `enqueue_entry` lints in this process, so `os.environ` names them too (sd:6445).
        self.config = self.tmp / "config"
        self.config.mkdir()
        (self.config / "privacy-patterns").write_text("secret-host\\.example\\.test\n", encoding="utf-8")
        patcher = mock.patch.dict(os.environ, {"SYSTEM_TOOLS_CONFIG": str(self.config)})
        patcher.start()
        self.addCleanup(patcher.stop)
        # Nor does `default_ownership`'s patch reach the child: its `gh` is this stub, first on its PATH. It knows
        # no login, so the ownership question goes unanswered and refuses nothing (lane review of sd:14073).
        self.programs = self.tmp / "stub-bin"
        self.programs.mkdir()
        (self.programs / "gh").write_text("#!/bin/sh\necho 'gh stub: not logged in' >&2\nexit 1\n", encoding="utf-8")
        (self.programs / "gh").chmod(0o755)

    def sd_ship(self, cwd: pathlib.Path, *args: str, chdir: str | None = None) -> subprocess.CompletedProcess:
        env = {**os.environ, **self.environ, "XDG_CONFIG_HOME": str(self.tmp / "xdg"),
               "SYSTEM_TOOLS_CONFIG": str(self.config), "JEV_SD_DOCS_LINT": "0",
               "PATH": f"{self.programs}{os.pathsep}{os.environ.get('PATH', '')}"}
        return subprocess.run([sys.executable, str(REPO_ROOT / "bin/sd-ship"), *(["-C", chdir] if chdir else []),
                               "lane", *args], cwd=cwd, env=env, capture_output=True, text=True, timeout=120)

    def test_a_child_asks_no_gh_but_the_fixtures(self) -> None:
        """Lane review of sd:14073. No patch of this process reaches a child `sd-ship`, so `retry --manual`
        asked the caller's `gh` who owns the fixture's origin, and refused where it answered push-only."""
        sd_lane.enqueue_entry(self.feature, 7, "fix: Topic", self.body, self.environ, claim="deliver")
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        callers, ran = self.tmp / "callers-bin", self.tmp / "callers-gh-ran"
        callers.mkdir()
        (callers / "gh").write_text(
            f"#!/bin/sh\ntouch '{ran}'\n[ \"$2\" = user ] && echo '{{\"login\": \"operator\"}}' && exit 0\n"
            "echo '{\"full_name\": \"example/pack\", \"fork\": false, "
            "\"permissions\": {\"admin\": false, \"push\": true}}'\n", encoding="utf-8")
        (callers / "gh").chmod(0o755)
        with mock.patch.dict(os.environ, {"PATH": f"{callers}{os.pathsep}{os.environ.get('PATH', '')}"}):
            done = self.sd_ship(self.repo, "retry", "7", "--manual")
        self.assertEqual(done.returncode, 0, done.stderr + done.stdout)
        self.assertFalse(ran.exists(), "a child sd-ship ran the caller's gh")

    def test_a_c_that_names_a_file_refuses_each_lane_verb_without_a_traceback(self) -> None:
        """sd:5773. `sd-ship -C <file> lane list` raised AttributeError: lane verbs take no --json."""
        for verb in (["list"], ["cancel", "7"], ["retry", "7"], ["move", "7", "top"], ["hold", "7"], ["release", "7"],
                     ["run"], ["prune"], ["prune", "--json"], ["watch", "--item", "7"],
                     ["enqueue", "--item", "7", "--title", "fix: t", "--body-file", str(self.body), "--deliver"]):
            done = self.sd_ship(self.repo, *verb, chdir=str(self.body))
            self.assertEqual((done.returncode, done.stderr), (3, ""), verb)
            answer = json.loads(done.stdout)
            self.assertEqual((answer["ok"], answer["error"]), (False, f"-C {self.body}: not a directory"), verb)

    def test_an_entry_one_process_enqueued_is_read_by_the_next(self) -> None:
        tree = self.worktree("topic")
        head = git(tree, "rev-parse", "HEAD")
        done = self.sd_ship(tree, "enqueue", "--item", "7", "--title", "fix: Topic", "--body-file", str(self.body), "--deliver")
        self.assertEqual(done.returncode, 0, done.stderr + done.stdout)
        listed = self.sd_ship(self.repo, "list")
        self.assertEqual(listed.returncode, 0, listed.stderr + listed.stdout)
        answer = json.loads(listed.stdout)
        self.assertEqual(answer["queue"], str(self.root / "pack/lane/queue/queue.json"))
        [entry] = answer["entries"]
        self.assertEqual({key: entry[key] for key in ("worktree", "item", "expected_head", "title", "status", "branch")},
                         {"worktree": str(tree), "item": 7, "expected_head": head, "title": "fix: Topic", "status": "pending",
                          "branch": "topic"})
        # The entry holds the body's text, and `list` prints its size (sd:3282); nothing goes to `bodies/`.
        self.assertEqual((entry["body_bytes"], "body" in entry), (len(self.body.read_bytes()), False))
        self.assertFalse((self.root / "pack/lane/bodies").exists())
        # sd:11541: the reads an agent drives take --json, so `list` takes it and prints the same.
        flagged = self.sd_ship(self.repo, "list", "--json")
        self.assertEqual((flagged.returncode, flagged.stdout), (0, listed.stdout), flagged.stderr)

    def test_retry_prints_json_as_the_other_verbs_do(self) -> None:
        """sd:3254. The system Queue page calls `lane retry`; it reads the same JSON shape."""
        sd_lane.enqueue_entry(self.feature, 7, "fix: Topic", self.body, self.environ, claim="deliver")
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        done = self.sd_ship(self.repo, "retry", "7", "--manual")
        self.assertEqual(done.returncode, 0, done.stderr + done.stdout)
        answer = json.loads(done.stdout)
        self.assertEqual((answer["ok"], answer["item"], answer["authority"], answer["status"]), (True, 7, "manual", "pending"))
        again = self.sd_ship(self.repo, "retry", "7")
        self.assertEqual((again.returncode, json.loads(again.stdout)["ok"]), (3, False))

    def test_retry_expected_head_refuses_another_head_and_names_both(self) -> None:
        """sd:3268. The Queue page sends the head it showed; another blocked head is refused with `stale_head`."""
        sd_lane.enqueue_entry(self.feature, 7, "fix: Topic", self.body, self.environ, claim="deliver")
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        head = self.entries()[0]["expected_head"]
        done = self.sd_ship(self.repo, "retry", "7", "--expected-head", "0" * 40)
        answer = json.loads(done.stdout)
        self.assertEqual((done.returncode, answer["ok"], answer["code"]), (3, False, sd_lane.STALE_HEAD), done.stdout)
        self.assertIn(head, answer["error"])
        self.assertIn("0" * 40, answer["error"])
        self.assertEqual([row["status"] for row in self.entries()], ["prepared"])
        done = self.sd_ship(self.repo, "retry", "7", "--manual", "--expected-head", head)
        self.assertEqual(done.returncode, 0, done.stderr + done.stdout)
        self.assertEqual(json.loads(done.stdout)["expected_head"], head)

    def test_retry_expected_branch_refuses_another_branch(self) -> None:
        """sd:10897. The open-PR sweep reads a PR's branch, then retries an item; an entry on another branch,
        such as one a second writer queued between the read and the write, is refused with `stale_head`."""
        sd_lane.enqueue_entry(self.feature, 7, "fix: Topic", self.body, self.environ, claim="deliver")
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        branch = self.entries()[0]["branch"]
        done = self.sd_ship(self.repo, "retry", "7", "--expected-branch", "build/sd-0")
        answer = json.loads(done.stdout)
        self.assertEqual((done.returncode, answer["ok"], answer["code"]), (3, False, sd_lane.STALE_HEAD), done.stdout)
        self.assertIn(branch, answer["error"])
        self.assertEqual([row["status"] for row in self.entries()], ["prepared"])
        done = self.sd_ship(self.repo, "retry", "7", "--manual", "--expected-branch", branch)
        self.assertEqual(done.returncode, 0, done.stderr + done.stdout)

    def test_retry_takes_a_cancelled_entry_and_its_help_says_so(self) -> None:
        """sd:3389. The system Queue page re-queues a cancelled row; it reads `cancelled` in the help to offer it."""
        sd_lane.enqueue_entry(self.feature, 7, "fix: Topic", self.body, self.environ, claim="deliver")
        sd_lane.cancel(self.repo, 7, self.environ)
        head = self.entries()[0]["expected_head"]
        done = self.sd_ship(self.repo, "retry", "7", "--expected-head", head)
        self.assertEqual(done.returncode, 0, done.stderr + done.stdout)
        self.assertEqual((json.loads(done.stdout)["status"], json.loads(done.stdout)["retried"]["status"]),
                         ("pending", "cancelled"))
        helped = self.sd_ship(self.repo, "retry", "--help")
        self.assertIn("cancelled", " ".join(helped.stdout.split()))

    def test_an_entry_without_a_delivery_claim_is_refused_with_exit_3(self) -> None:
        done = self.sd_ship(self.feature, "enqueue", "--item", "7", "--title", "fix: Topic", "--body-file", str(self.body))
        self.assertEqual(done.returncode, 3, done.stderr + done.stdout)
        self.assertIn("--associate-only", json.loads(done.stdout)["error"])
        self.assertEqual(self.entries(), [])


class TemplateCopy(Lane):
    """pack sd:13611: a test's copied repositories reach each other, never the template they came from."""

    def test_the_copy_pushes_to_its_own_origin_through_its_own_worktree(self) -> None:
        template = lane_template(self.repo_name)
        self.assertEqual(git(self.repo, "config", "--get", f"url.{self.origin}.insteadOf"),
                         "https://github.com/example/pack.git")
        self.assertEqual(git(self.feature, "rev-parse", "--path-format=absolute", "--git-common-dir"),
                         str(self.repo / ".git"))
        self.assertIn(f"worktree {self.feature}\n", git(self.repo, "worktree", "list", "--porcelain") + "\n")
        git(self.feature, "commit", "-q", "--allow-empty", "-m", "b")
        git(self.feature, "push", "-q", "origin", "feature")
        self.assertEqual(git(self.origin, "rev-parse", "feature"), git(self.feature, "rev-parse", "HEAD"))
        self.assertEqual(git(template / "origin.git", "branch", "--list", "feature"), "")
        self.assertEqual(git(template / self.repo_name, "worktree", "list", "--porcelain").count("worktree "), 2)


class Enqueue(Lane):
    repo_name = "sd-workflow"

    def test_the_lane_root_comes_from_the_setting_when_no_variable_names_it(self) -> None:
        config = self.tmp / "config"
        (config / "sd-ai-command-pack").mkdir(parents=True)
        (config / "sd-ai-command-pack/config.json").write_text(
            json.dumps({"config": {"sd": {"lane_root": str(self.tmp / "storage")}}}), encoding="utf-8")
        environ = {"XDG_CONFIG_HOME": str(config), "HOME": str(self.tmp)}
        self.assertEqual(sd_lane.queue_path(self.repo, environ), self.tmp / "storage" / self.repo_name / "lane/queue/queue.json")

    def test_a_manual_enqueue_on_a_coowned_repository_refuses_before_any_push(self) -> None:
        """sd:13125. A `--manual` entry on a repository others may push to ran a full prepare, then its
        merge refused as ownership_refused. Enqueue now asks the same question and refuses first."""
        others = sd_lib.RemoteAnswer(False, True, "operator-two may push to example/pack",
                                     sd_lib.COOWNED_QUESTION, ("operator-two",))
        with patch_family(sd_lane, "default_ownership", lambda root: others):
            with self.assertRaises(sd_lane.LaneError) as caught:
                sd_lane.enqueue_entry(self.feature, 3, "fix: t", self.body, self.environ, manual=True,
                                      claim="deliver")
            self.assertEqual(caught.exception.code, "ownership_refused")
            self.assertIn("operator-two may push", str(caught.exception))
            self.assertEqual(self.entries(), [])
            # A row that says auto lets the co-owned merge go (`merge_ownership`), so it queues.
            with patch_family(sd_lane, "default_runner_merge", lambda root: "auto"):
                sd_lane.enqueue_entry(self.feature, 3, "fix: t", self.body, self.environ, manual=True,
                                      claim="deliver")
        self.assertEqual([row["item"] for row in self.entries()], [3])

    def test_an_unanswered_ownership_question_queues_a_manual_entry(self) -> None:
        """sd:13125: a remote nobody could ask is not a no; merge asks again."""
        unasked = sd_lib.RemoteAnswer(False, False, "the remote did not say who you are")
        with patch_family(sd_lane, "default_ownership", lambda root: unasked):
            sd_lane.enqueue_entry(self.feature, 3, "fix: t", self.body, self.environ, manual=True, claim="deliver")
        self.assertEqual([row["item"] for row in self.entries()], [3])

    def test_the_ownership_question_is_put_about_origin(self) -> None:
        """Review of sd:14073. `gh` filled the repository placeholder from `GH_REPO` or another remote, so a
        `--manual` entry on a repository this account alone owns refused on another repository's rights."""
        with self.asked_gh(ambient=("operator-two",)):
            sd_lane.enqueue_entry(self.feature, 3, "fix: t", self.body, self.environ, manual=True, claim="deliver")
        self.assertEqual([row["item"] for row in self.entries()], [3])

    def manual_refused_for(self, **asked: tuple[str, ...]) -> str:
        """The ownership refusal of `enqueue --manual` under `asked_gh(**asked)`, which queued nothing."""
        with self.asked_gh(**asked), self.assertRaises(sd_lane.LaneError) as caught:
            sd_lane.enqueue_entry(self.feature, 3, "fix: t", self.body, self.environ, manual=True, claim="deliver")
        self.assertEqual((caught.exception.code, self.entries()), ("ownership_refused", []))
        return str(caught.exception)

    def test_origins_no_refuses_whatever_another_repository_grants(self) -> None:
        """The same class, the other way: another repository's yes passed an entry origin's merge refuses."""
        self.assertIn("example/pack lets operator-two push too", self.manual_refused_for(origin=("operator-two",)))

    def test_every_page_of_who_may_push_to_origin_is_read(self) -> None:
        """The same class: merge reads the whole list, and the question read its first page only."""
        self.assertIn("example/pack lets operator-two push too", self.manual_refused_for(later=("operator-two",)))

    def test_an_origin_that_is_no_github_repository_puts_no_question(self) -> None:
        """The same class at its edge: with no GitHub repository to name, `gh` answered for one of its own.
        No caller gets here, since such an origin has no lane; the question still names nothing but origin."""
        git(self.feature, "remote", "set-url", "origin", "https://example.test/pack.git")
        with self.asked_gh(ambient=("operator-two",)):
            self.assertIsNone(sd_lane.default_ownership(self.feature))

    def test_a_repository_reply_that_is_no_object_is_no_answer(self) -> None:
        """Review of sd:14073: `gh` answered the repository read with `null` or `[]`; `GitHub.owned`
        called `.get` on it and the manual enqueue ended in an AttributeError. It is no answer now."""
        for reply in ("null", "[]"):
            with self.subTest(reply=reply), self.asked_gh():
                (self.tmp / "ownership-bin" / "origin").write_text(reply, encoding="utf-8")
                answer = sd_lane.default_ownership(self.feature)
                self.assertEqual((answer.full, answer.answered), (False, False))
                sd_lane.enqueue_entry(self.feature, 3, "fix: t", self.body, self.environ, manual=True,
                                      claim="deliver")
                self.assertEqual((self.entries()[-1]["item"], self.entries()[-1]["status"]), (3, "pending"))
                sd_lane.cancel(self.repo, 3, self.environ)

    def test_a_written_guest_mode_does_not_answer_for_the_remote(self) -> None:
        """The same class: a `mode: guest` line put no question at all, and merge's check asks whatever it says."""
        (self.repo / sd_lib.LOCAL_FILE_NAME).write_text(
            f"{sd_lib.LOCAL_BLOCK_START}\nmode: guest\n{sd_lib.LOCAL_BLOCK_END}\n", encoding="utf-8")
        self.assertEqual(sd_lib.written_mode(self.feature), "guest")
        self.manual_refused_for(origin=("operator-two",))

    def manual_on_a_coowned_repository(self, row_read: sd_lane.LaneError) -> sd_lane.LaneError:
        """The refusal of `enqueue --manual` where another login may push and the row read raised `row_read`."""
        others = sd_lib.RemoteAnswer(False, True, "example/pack lets operator-two push too",
                                     sd_lib.COOWNED_QUESTION, ("operator-two",))

        def unread(root: pathlib.Path) -> str:
            raise row_read
        with patch_family(sd_lane, "default_ownership", lambda root: others), \
                patch_family(sd_lane, "default_runner_merge", unread), \
                self.assertRaises(sd_lane.LaneError) as caught:
            sd_lane.enqueue_entry(self.feature, 3, "fix: t", self.body, self.environ, manual=True, claim="deliver")
        self.assertEqual(self.entries(), [])
        return caught.exception

    def test_a_hub_that_did_not_answer_the_row_read_keeps_its_error(self) -> None:
        """Lane review of sd:14073. The row may say `auto`; a hub fault in its read was dropped, and the
        enqueue refused as ownership_refused where main reported the hub."""
        hub = sd_lane.LaneError("the database did not answer: the hub is away", code=sd_lane.HUB_UNAVAILABLE)
        self.assertIs(self.manual_on_a_coowned_repository(hub), hub)

    def test_a_row_nobody_could_read_is_named_in_the_ownership_refusal(self) -> None:
        """Lane review of sd:14073, the class: no row, and a read that failed, grant nothing, so the
        ownership answer refuses; the refusal says why the row did not read as `auto`."""
        refused = self.manual_on_a_coowned_repository(
            sd_lane.LaneError("the database did not answer: disk I/O error", code="runner_merge_unknown"))
        self.assertEqual(refused.code, "ownership_refused")
        self.assertIn("the database did not answer: disk I/O error", str(refused))

    def test_an_item_already_queued_is_refused(self) -> None:
        sd_lane.enqueue_entry(self.feature, 3, "fix: t", self.body, self.environ, claim="deliver")
        with self.assertRaisesRegex(sd_lane.LaneError, "already queued"):
            sd_lane.enqueue_entry(self.feature, 3, "fix: t", self.body, self.environ, claim="deliver")

    def test_a_branch_already_live_under_another_item_is_refused_and_names_the_entry(self) -> None:
        """sd:11087. Two leads queued one bundle branch a minute apart as two primary items; both ran
        prepare and raced. A live entry on the branch refuses the second, named, and nothing is added."""
        first = sd_lane.enqueue_entry(self.feature, 3, "fix: t", self.body, self.environ, claim="deliver")
        with self.assertRaises(sd_lane.LaneError) as caught:
            sd_lane.enqueue_entry(self.feature, 4, "fix: t", self.body, self.environ, claim="deliver")
        for part in (first["id"], "sd:3", first["enqueued_at"], "feature", "lane watch --item 3"):
            self.assertIn(part, str(caught.exception))
        self.assertEqual([row["item"] for row in self.entries()], [3])

    def test_an_item_or_close_already_live_on_another_branch_is_refused(self) -> None:
        """sd:11087. A bundle member is the live entry's close: queued again as a primary item, or as a
        close of another entry, it would run twice."""
        sd_lane.enqueue_entry(self.feature, 3, "fix: t", self.body, self.environ, claim="deliver", closes=(5,))
        other = self.worktree("other")
        for item, closes, shared in ((5, (), "sd:5"), (6, (5,), "sd:5"), (6, (3,), "sd:3")):
            with self.subTest(item=item, closes=closes):
                with self.assertRaisesRegex(sd_lane.LaneError, f"{shared} .*already live in this lane"):
                    sd_lane.enqueue_entry(other, item, "fix: t", self.body, self.environ, claim="deliver",
                                          closes=closes)
        self.assertEqual([row["item"] for row in self.entries()], [3])

    def test_the_live_check_holds_in_the_write_transaction(self) -> None:
        """sd:11087. Both leads passed the pre-read; the append re-reads the entries and refuses too."""
        first = sd_lane.enqueue_entry(self.feature, 3, "fix: t", self.body, self.environ, claim="deliver")
        for entry in ({"item": 4, "branch": "feature", "closes": []},
                      {"item": 4, "branch": "other", "closes": [3]}):
            with self.subTest(entry=entry):
                with self.assertRaisesRegex(sd_lane.LaneError, first["id"]):
                    sd_lane.add_entry(self.store(), {"id": "x", "status": "pending", **entry})
        self.assertEqual([row["item"] for row in self.entries()], [3])

    def pushed(self, branch: str) -> bool:
        return f"refs/heads/{branch}" in git(self.origin, "for-each-ref", "--format=%(refname)")

    def test_a_cited_close_already_live_refuses_before_the_push(self) -> None:
        """sd:11087 review: a cited close joined the entry after the pre-read, so only the append
        refused it, once the branch was on origin. It refuses before anything is pushed."""
        sd_lane.enqueue_entry(self.feature, 3, "fix: t", self.body, self.environ, claim="deliver", closes=(5,))
        other = self.worktree("other")
        git(other, "commit", "-q", "--allow-empty", "-m", "fix: cites sd:5")
        cited = [{"item": 5, "source": "commit"}]
        with patch_family(sd_lane, "cited_closes", lambda *args: cited), \
                self.assertRaisesRegex(sd_lane.LaneError, "sd:5 already live"):
            sd_lane.enqueue_entry(other, 6, "fix: t", self.body, self.environ, claim="deliver")
        self.assertFalse(self.pushed("other"))

    def test_an_entry_queued_after_the_pre_read_refuses_before_the_push(self) -> None:
        """sd:11087 review: a second lead's entry landed between the pre-read and the push."""
        sd_lane.enqueue_entry(self.feature, 3, "fix: t", self.body, self.environ, claim="deliver")
        other = self.worktree("other")
        git(other, "commit", "-q", "--allow-empty", "-m", "fix: other")
        real, reads = sd_lane.read_queue, [0]

        def stale_first(queue: sd_lane.Queue) -> list[dict]:
            reads[0] += 1
            return [] if reads[0] == 1 else real(queue)
        with patch_family(sd_lane, "read_queue", stale_first), \
                self.assertRaisesRegex(sd_lane.LaneError, "sd:3 already live"):
            sd_lane.enqueue_entry(other, 4, "fix: t", self.body, self.environ, claim="deliver", closes=(3,))
        self.assertFalse(self.pushed("other"))

    def test_a_retry_refuses_a_live_branch_or_close_before_the_push(self) -> None:
        """sd:11087 review: retry checked only its own item before `require_published`."""
        self.answers[(3, "prepare")] = {"ok": False, "phase": "reviewed", "error": "red"}
        sd_lane.enqueue_entry(self.feature, 3, "fix: t", self.body, self.environ, claim="deliver")
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        sd_lane.enqueue_entry(self.feature, 4, "fix: t", self.body, self.environ, claim="deliver")
        with patch_family(sd_lane, "require_published", side_effect=AssertionError("pushed")), \
                self.assertRaisesRegex(sd_lane.LaneError, "feature is already live"):
            sd_lane.retry(self.repo, 3, self.environ)
        self.assertEqual([row["status"] for row in self.entries()], ["failed", "pending"])

    def test_a_retry_checks_a_contribution_policy_before_the_push(self) -> None:
        """sd:12016 review: retry pushes the entry's head again; a fork-only policy declared since
        refuses before `require_published`, as enqueue does."""
        self.answers[(3, "prepare")] = {"ok": False, "phase": "reviewed", "error": "red"}
        sd_lane.enqueue_entry(self.feature, 3, "fix: t", self.body, self.environ, claim="deliver")
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        import sd_db
        from sd_db.repos import set_declaration
        self.register_items(0)
        connection = sd_db.connect(home=self.tmp)
        try:
            set_declaration(connection, str(self.repo), "policy", {"contribution": {"via": "fork"}})
        finally:
            connection.close()
        with patch_family(sd_lane, "require_published", side_effect=AssertionError("pushed")), \
                self.assertRaises(sd_lane.LaneError) as refused:
            sd_lane.retry(self.repo, 3, self.environ)
        self.assertEqual(refused.exception.code, "fork_unsupported")
        self.assertEqual([row["status"] for row in self.entries()], ["failed"])

    def test_the_live_check_reads_stored_closes_of_any_shape(self) -> None:
        """sd:11087 gate: a stored entry's `closes` is JSON of any shape. One that is no list names no
        item and raises nothing; a number kept as text still names its item."""
        live = [{"id": "e1", "status": "pending", "item": 3, "branch": "feature", "closes": ["5"],
                 "enqueued_at": "2026-11-29T09:00:00Z"}]
        for closes in (5, "5", None, {"5": 1}, [None, True, "x", 2.5, [5]]):
            with self.subTest(closes=closes):
                sd_lane.refuse_live(live, 6, "other", closes)  # names no item: no refusal, no TypeError
        for closes in (["5"], (5,), [5]):
            with self.subTest(closes=closes), self.assertRaisesRegex(sd_lane.LaneError, "sd:5 already live"):
                sd_lane.refuse_live(live, 6, "other", closes)
        with self.assertRaisesRegex(sd_lane.LaneError, "sd:3 already live"):
            sd_lane.refuse_live([{**live[0], "closes": 7}], 6, "other", ["3"])
        added = sd_lane.add_entry(self.store(), {"id": "x", "status": "pending", "item": 8, "branch": "b",
                                                 "closes": 5})
        self.assertEqual(added["position"], 1)

    def mark_hot(self, *items: int, mark: str = "hot") -> None:
        import sd_db
        from sd_db import workflow
        connection = sd_db.connect(home=self.tmp)
        try:
            for item in items:
                workflow.edit_item(connection, item, {"hotfix": mark}, who="t")
        finally:
            connection.close()

    def test_an_entry_whose_hotfix_was_turned_off_no_longer_leads(self) -> None:
        """Review of sd:12719, class pass: the lane read an earlier entry's saved mark, so after Off it still led
        and a later hot entry queued behind it. The marks are read when the entry is placed."""
        items = self.register_items(3)
        self.mark_hot(items[0])
        queue = self.store()
        for number, item in enumerate(items[:2]):
            sd_lane.add_entry(queue, {"id": f"p{number}", "status": "pending", "item": item, "branch": f"b{item}"})
        self.mark_hot(items[0], mark="off")
        self.mark_hot(items[2])
        sd_lane.add_entry(queue, {"id": "p2", "status": "pending", "item": items[2], "branch": f"b{items[2]}"})
        rows = [row for row in self.entries() if row["status"] == "pending"]
        self.assertEqual([row["item"] for row in rows], [items[2], items[0], items[1]])
        self.assertEqual([row.get("hotfix") for row in rows], ["hot", None, None])

    def pending(self) -> list[tuple[int, str | None]]:
        return [(row["item"], row.get("hotfix")) for row in self.entries() if row["status"] == "pending"]

    def test_marking_an_item_whose_entry_is_pending_places_that_entry(self) -> None:
        """Review of sd:12719 round 2: Hot on an item already in the lane confirmed the mark, but its entry stayed
        behind ordinary work until the next enqueue. The edit places it as `add_entry` does: behind the hot
        entries that lead; Off moves a leading entry behind the hot ones still marked."""
        items = self.register_items(4)
        queue = self.store()
        sd_lane.add_entry(queue, {"id": "r", "status": "running", "item": items[3], "branch": "run"})
        for number, item in enumerate(items[:3]):
            sd_lane.add_entry(queue, {"id": f"p{number}", "status": "pending", "item": item, "branch": f"b{item}"})
        self.mark_hot(items[2])
        self.assertEqual(self.pending(), [(items[2], "hot"), (items[0], None), (items[1], None)])
        self.mark_hot(items[1])
        self.assertEqual(self.pending(), [(items[2], "hot"), (items[1], "hot"), (items[0], None)])
        self.mark_hot(items[2], mark="off")
        # Round 3: an entry Off unmarks goes back among the ordinary entries by the order the hub took them.
        self.assertEqual(self.pending(), [(items[1], "hot"), (items[0], None), (items[2], None)])
        self.assertEqual(next(row for row in self.entries() if row["id"] == "r")["status"], "running")

    def test_undoing_hot_puts_the_entry_back_among_ordinary_work(self) -> None:
        """Review of sd:12719 round 3: Undo of a Hot mark (an Off edit) reported success, but the entry kept its
        place ahead of the ordinary entries enqueued before it. Off places it by the hub's enqueue order."""
        items = self.register_items(3)
        queue = self.store()
        for number, item in enumerate(items):
            sd_lane.add_entry(queue, {"id": f"p{number}", "status": "pending", "item": item, "branch": f"b{item}"})
        self.mark_hot(items[1])
        self.assertEqual(self.pending(), [(items[1], "hot"), (items[0], None), (items[2], None)])
        self.mark_hot(items[1], mark="off")
        self.assertEqual(self.pending(), [(items[0], None), (items[1], None), (items[2], None)])

    def test_undoing_hot_puts_the_entry_back_at_the_slot_it_left(self) -> None:
        """Review of sd:12719 round 5: A, B and C wait; C was moved to the top; B was marked Hot, then Undo. Off
        placed B by enqueue order, ahead of C, so it undid the operator's move: [B, C, A]. B goes back to the
        slot it held before the mark: [C, A, B]."""
        items = self.register_items(3)
        queue = self.store()
        for number, item in enumerate(items):
            sd_lane.add_entry(queue, {"id": f"p{number}", "status": "pending", "item": item, "branch": f"b{item}"})
        sd_lane.move(self.repo, items[2], "top", self.environ)
        self.mark_hot(items[1])
        self.assertEqual(self.pending(), [(items[1], "hot"), (items[2], None), (items[0], None)])
        self.mark_hot(items[1], mark="off")
        self.assertEqual(self.pending(), [(items[2], None), (items[0], None), (items[1], None)])
        self.assertNotIn("hotfix_slot", next(row for row in self.entries() if row["item"] == items[1]))

    def test_clearing_two_overlapping_marks_in_reverse_order_restores_the_queue(self) -> None:
        """sd:12771: A, B, C and D wait; D is marked Hot, then C; D is cleared, then C. The slot was an index, so
        C went back to a stale one: [A, B, D, C]. Each mark keeps the ordinary entries ahead of it instead."""
        items = self.register_items(4)
        queue = self.store()
        for number, item in enumerate(items):
            sd_lane.add_entry(queue, {"id": f"p{number}", "status": "pending", "item": item, "branch": f"b{item}"})
        self.mark_hot(items[3])
        self.mark_hot(items[2])
        self.assertEqual(self.pending(), [(items[3], "hot"), (items[2], "hot"), (items[0], None), (items[1], None)])
        self.mark_hot(items[3], mark="off")
        self.mark_hot(items[2], mark="off")
        self.assertEqual(self.pending(), [(item, None) for item in items])

    def test_clearing_a_leading_mark_then_the_one_behind_it_restores_the_queue(self) -> None:
        """Review of sd:12771: A, B and C wait; A is marked Hot, then B; A is cleared, then B. B's anchor left out
        A, which was hot, so B went back to the top: [B, A, C]. The anchor counts a hot entry at its own anchor."""
        items = self.register_items(3)
        queue = self.store()
        for number, item in enumerate(items):
            sd_lane.add_entry(queue, {"id": f"p{number}", "status": "pending", "item": item, "branch": f"b{item}"})
        self.mark_hot(items[0])
        self.mark_hot(items[1])
        self.mark_hot(items[0], mark="off")
        self.assertEqual(self.pending(), [(items[1], "hot"), (items[0], None), (items[2], None)])
        self.mark_hot(items[1], mark="off")
        self.assertEqual(self.pending(), [(item, None) for item in items])

    def test_off_with_a_slot_saved_as_an_index_keeps_a_manual_move(self) -> None:
        """Review of sd:12771: a mark saved before the anchor kept its index; Off read it as no anchor and placed
        the entry by enqueue order, undoing the operator's move: [B, C, A]. The index still holds: [C, A, B]."""
        items = self.register_items(3)
        queue = self.store()
        for number, item in enumerate(items):
            sd_lane.add_entry(queue, {"id": f"p{number}", "status": "pending", "item": item, "branch": f"b{item}"})
        sd_lane.move(self.repo, items[2], "top", self.environ)
        self.mark_hot(items[1])
        self.index_slot(queue, items[1], 2)
        self.mark_hot(items[1], mark="off")
        self.assertEqual(self.pending(), [(items[2], None), (items[0], None), (items[1], None)])

    def test_off_with_an_index_slot_keeps_the_operators_move_of_the_entry_itself(self) -> None:
        """Round 6 of sd:12771's review: C was moved to the top, then marked Hot before the anchor, so its slot is
        the index 0. Off read the enqueue order and put C behind A and B, undoing the operator's priority:
        [A, B, C]. The index is read once, while it still counts the queue, into an anchor: [C, A, B]."""
        items = self.register_items(3)
        queue = self.store()
        for number, item in enumerate(items):
            sd_lane.add_entry(queue, {"id": f"p{number}", "status": "pending", "item": item, "branch": f"b{item}"})
        sd_lane.move(self.repo, items[2], "top", self.environ)
        self.mark_hot(items[2])
        self.index_slot(queue, items[2], 0)
        self.mark_hot(items[2], mark="off")
        self.assertEqual(self.pending(), [(items[2], None), (items[0], None), (items[1], None)])

    def test_an_index_slot_becomes_an_anchor_at_the_next_placement(self) -> None:
        """Round 6: a slot saved as an index is read once, against the queue it counted, and saved as an anchor,
        so a later mark that changes the hot lead cannot make it stale: C at index 0 after a move names none."""
        items = self.register_items(3)
        queue = self.store()
        for number, item in enumerate(items):
            sd_lane.add_entry(queue, {"id": f"p{number}", "status": "pending", "item": item, "branch": f"b{item}"})
        sd_lane.move(self.repo, items[2], "top", self.environ)
        self.mark_hot(items[2])
        self.index_slot(queue, items[2], 0)
        self.mark_hot(items[0])
        slot = next(row for row in self.entries() if row["item"] == items[2])["hotfix_slot"]
        self.assertEqual(slot, [])
        self.mark_hot(items[2], mark="off")
        self.mark_hot(items[0], mark="off")
        self.assertEqual(self.pending(), [(items[2], None), (items[0], None), (items[1], None)])

    def test_two_index_slots_are_read_together_in_the_order_their_marks_were_saved(self) -> None:
        """Round 7 of sd:12771's review: before the anchor, B was marked Hot, then A; both saved the index 1 and
        the queue stood [B, A, C]. The conversion read B's index against the ordinary rows only, and A, hot since,
        was not one: B's anchor named C, and A then B cleared gave [A, C, B]. The marks are undone newest first."""
        self.assertEqual(self.mixed_marks(3, "+1 +0 1=1 0=1 -0 -1"), [(number, None) for number in range(3)])
        self.setUp()
        self.assertEqual(self.mixed_marks(4, "+3 +1 +2 3=3 1=2 2=3 -1 -3 -2"), [(number, None) for number in range(4)])

    def test_an_index_slot_never_names_the_entry_being_added(self) -> None:
        """Round 7, the same class: B holds the index 1; A, ahead of it then, left the queue. The conversion ran
        with the entry being added, C, already in the list and named it in B's anchor: Off gave [C, B]."""
        items = self.register_items(3)
        queue = self.store()
        for number, item in enumerate(items[:2]):
            sd_lane.add_entry(queue, {"id": f"p{number}", "status": "pending", "item": item, "branch": f"b{item}"})
        self.mark_hot(items[1])
        self.index_slot(queue, items[1], 1)
        sd_lane.update(queue, lambda entries: [row.update(status="cancelled") for row in entries
                                               if row["item"] == items[0]])
        sd_lane.add_entry(queue, {"id": "p2", "status": "pending", "item": items[2], "branch": f"b{items[2]}"})
        self.mark_hot(items[1], mark="off")
        self.assertEqual(self.pending(), [(items[1], None), (items[2], None)])

    def index_slot(self, queue: Any, item: int, slot: int) -> None:
        """Give `item`'s entry the slot a mark saved before the anchor: its index among the pending entries."""
        sd_lane.update(queue, lambda entries: [row.update(hotfix_slot=slot) for row in entries
                                               if row["item"] == item])

    def test_off_with_an_index_slot_stays_behind_ordinary_work_when_a_later_hot_entry_leads(self) -> None:
        """Round 3 of sd:12771's review: A, B and C wait; B is marked Hot with an index slot (1); hot D is
        enqueued: [B, D, A, C]. Off on B read the index against the queue with D leading: [D, B, A, C], B ahead
        of A. The index counts ordinary entries ahead once the hot entries then leading are taken off."""
        items = self.register_items(4)
        queue = self.store()
        for number, item in enumerate(items[:3]):
            sd_lane.add_entry(queue, {"id": f"p{number}", "status": "pending", "item": item, "branch": f"b{item}"})
        self.mark_hot(items[1])
        self.index_slot(queue, items[1], 1)
        self.mark_hot(items[3])
        sd_lane.add_entry(queue, {"id": "p3", "status": "pending", "item": items[3], "branch": f"b{items[3]}"})
        self.assertEqual([item for item, _ in self.pending()], [items[1], items[3], items[0], items[2]])
        self.mark_hot(items[1], mark="off")
        self.assertEqual(self.pending(), [(items[3], "hot"), (items[0], None), (items[1], None), (items[2], None)])

    def test_an_anchor_counts_a_leading_hot_entry_that_holds_an_index_slot(self) -> None:
        """Round 3, the same class: A leads hot with an index slot (0); B is marked Hot, then A is cleared, then
        B. B's anchor left A out, as it holds no anchor of its own: [B, A, C]. A stands at its index."""
        items = self.register_items(3)
        queue = self.store()
        for number, item in enumerate(items):
            sd_lane.add_entry(queue, {"id": f"p{number}", "status": "pending", "item": item, "branch": f"b{item}"})
        self.mark_hot(items[0])
        self.index_slot(queue, items[0], 0)
        self.mark_hot(items[1])
        self.mark_hot(items[0], mark="off")
        self.mark_hot(items[1], mark="off")
        self.assertEqual(self.pending(), [(item, None) for item in items])

    def mixed_marks(self, count: int, steps: str) -> list[tuple[int, str | None]]:
        """`count` entries wait, then `steps` run: `+2` marks the third Hot, `-2` clears it, `2=1` gives it the
        index slot 1 a mark saved before the anchor. The pending rows after the last step."""
        items = self.register_items(count)
        queue = self.store()
        for number, item in enumerate(items):
            sd_lane.add_entry(queue, {"id": f"p{number}", "status": "pending", "item": item, "branch": f"b{item}"})
        for step in steps.split():
            if "=" in step:
                self.index_slot(queue, items[int(step[0])], int(step[2:]))
            else:
                self.mark_hot(items[int(step[1:])], mark="hot" if step[0] == "+" else "off")
        self.assertEqual(sorted(item for item, _ in self.pending()), items)
        return [(items.index(item), mark) for item, mark in self.pending()]

    def test_an_index_slot_does_not_count_an_entry_marked_hot_since(self) -> None:
        """Round 4 of sd:12771's review: B holds an index slot; A, ahead of it, is marked Hot after; B is cleared,
        then A. The index still counted A, which leads now, as ordinary: [A, C, B, D]."""
        self.assertEqual(self.mixed_marks(4, "+1 1=1 +0 -1 -0"), [(number, None) for number in range(4)])

    def test_an_anchor_counts_only_ordinary_entries_ahead_of_an_index_slot(self) -> None:
        """Round 4: A and D hold index slots; C, between them, is marked Hot after. The unmarked order counted A,
        put back ahead, as one of D's ordinary entries, so C's anchor named D, which followed it: [A, B, D, C]."""
        self.assertEqual(self.mixed_marks(4, "+0 +3 0=0 3=3 +2 -0 -3 -2"), [(number, None) for number in range(4)])

    def test_an_anchor_places_an_index_slot_behind_a_later_anchor_ahead_of_it(self) -> None:
        """Round 4: B holds an index slot, A an anchor saved after; C is marked last. C's anchor read B ahead of
        A; cleared in the order B, A, C the queue is the one before the marks."""
        self.assertEqual(self.mixed_marks(3, "+1 1=1 +0 +2 -1 -0 -2"), [(number, None) for number in range(3)])

    def test_marks_saved_as_an_index_or_an_anchor_clear_back_to_the_queue(self) -> None:
        """Round 5 of sd:12771's review: an index slot read as a position misplaced an entry whenever another mark
        changed the hot lead since it was saved; mixed with a new mark, cleared in reverse order: [A, B, D, C].
        An index is not read now; the entry comes back behind the entries the hub took before it."""
        for steps in ("+3 3=3 +2 2=3 -3 -2", "+3 +2 2=3 -3 -2", "+3 +1 1=2 -3 -1", "+3 3=3 +1 +2 2=3 -3 -2 -1",
                      "+3 3=3 +2 -3 -2", "+2 2=2 +3 -2 -3", "+1 1=1 +3 -1 -3", "+3 3=3 +1 -3 -1", "+1 1=1 +2 -1 -2",
                      "+2 +1 1=2 -2 -1", "+3 3=3 +0 -3 -0", "+2 2=2 +0 -2 -0", "+0 +2 2=2 -0 -2",
                      "+3 +2 2=3 -2 -3", "+2 2=2 +3 -3 -2", "+1 1=1 +3 3=3 +2 -3 -1 -2"):
            with self.subTest(steps):
                self.setUp()
                self.assertEqual(self.mixed_marks(4, steps), [(number, None) for number in range(4)])

    def test_off_with_no_recorded_slot_places_the_entry_by_enqueue_order(self) -> None:
        """Round 5 of sd:12719: an entry marked before slots were recorded has none; Off keeps the earlier rule,
        behind the leading hot entries among ordinary work by the order the hub took the entries."""
        items = self.register_items(3)
        queue = self.store()
        for number, item in enumerate(items):
            sd_lane.add_entry(queue, {"id": f"p{number}", "status": "pending", "item": item, "branch": f"b{item}"})
        self.mark_hot(items[2])
        self.assertEqual(self.pending(), [(items[2], "hot"), (items[0], None), (items[1], None)])
        sd_lane.update(queue, lambda entries: [row.pop("hotfix_slot", None) for row in entries])
        self.mark_hot(items[2], mark="off")
        self.assertEqual(self.pending(), [(items[0], None), (items[1], None), (items[2], None)])

    def requeue_claimed(self, queue: Any, claimed: dict[str, Any], how: str) -> None:
        """Put the claimed entry back to pending the way `how` names: a put-back (gate-slot timeout), a
        host handoff's move off, a reclaim of a dead holder, or a hub-stop record."""
        def change(entries: list[dict[str, Any]]) -> None:
            row = sd_lane.held(entries, claimed, "mine")
            if how == "put_back":
                sd_lane.back_to_pending(row, "h", requeue_reason="gate_slot_timeout")
            elif how == "handoff":
                sd_lane.back_to_pending(row, "h", moved_off={"host": "example.test", "at": "2026-12-06T00:00:00Z"})
            elif how == "reclaim":
                sd_lane.reclaim(row, released=True)
            else:
                sd_lane.resume_stopped(row, {"reason": "hub stopped", "at": "2026-12-06T00:00:00Z",
                                             "expected_head": "h"})
        sd_lane.runner_write(queue, change)

    def test_an_entry_set_off_while_running_is_requeued_by_the_current_mark(self) -> None:
        """sd:12767: Off on a running entry skips it, as the entry is not pending; a requeue then put it back at
        its promoted slot with its stale mark, so it ran next ahead of the ordinary entry enqueued before it."""
        for how in ("put_back", "handoff", "reclaim", "hub_stop"):
            with self.subTest(how=how):
                items = self.register_items(3)
                queue = self.store()
                for number, item in enumerate(items[:2]):
                    sd_lane.add_entry(queue, {"id": f"{how}{number}", "status": "pending", "item": item,
                                              "branch": f"b{item}", "expected_head": "h"})
                self.mark_hot(items[2])
                sd_lane.add_entry(queue, {"id": f"{how}2", "status": "pending", "item": items[2],
                                          "branch": f"b{items[2]}", "expected_head": "h"})
                claimed = sd_lane.claim_entry(queue, "mine")
                self.assertEqual(claimed["item"], items[2])
                self.mark_hot(items[2], mark="off")
                self.requeue_claimed(queue, claimed, how)
                mine = [(item, mark) for item, mark in self.pending() if item in items]
                self.assertEqual(mine, [(items[0], None), (items[1], None), (items[2], None)])
                self.assertNotIn("hotfix_slot", next(row for row in self.entries() if row["item"] == items[2]))
                self.assertEqual(sd_lane.claim_entry(queue, "next")["item"], items[0])
                sd_lane.update(queue, lambda entries: [row.update(status="cancelled") for row in entries])

    def test_an_entry_set_off_while_running_keeps_enqueue_order_after_a_cancel(self) -> None:
        """sd:12767 lane round: enqueue B, A, C; A goes hot and runs; B is cancelled; A is set Off and requeued.
        A's saved slot (1) no longer names its place once B left, so it went behind C. Every requeue path puts
        A back by enqueue order among the ordinary entries, ahead of the newer C."""
        for how in ("put_back", "handoff", "reclaim", "hub_stop"):
            with self.subTest(how=how):
                items = self.register_items(3)
                b, a, c = items
                queue = self.store()
                for number, item in enumerate(items):
                    if item == a:
                        self.mark_hot(a)
                    sd_lane.add_entry(queue, {"id": f"c{how}{number}", "status": "pending", "item": item,
                                              "branch": f"b{item}", "expected_head": "h"})
                claimed = sd_lane.claim_entry(queue, "mine")
                self.assertEqual(claimed["item"], a)
                sd_lane.cancel(self.repo, b, self.environ)
                self.mark_hot(a, mark="off")
                self.requeue_claimed(queue, claimed, how)
                mine = [(item, mark) for item, mark in self.pending() if item in items]
                self.assertEqual(mine, [(a, None), (c, None)])
                self.assertEqual(sd_lane.claim_entry(queue, "next")["item"], a)
                sd_lane.update(queue, lambda entries: [row.update(status="cancelled") for row in entries])

    def test_an_entry_set_off_while_running_keeps_a_move_made_before_its_mark(self) -> None:
        """sd:13008: enqueue A, B, C; C moved to top; A goes hot and runs; A is set Off and requeued. The
        requeue dropped A's anchor and read enqueue order, which put A ahead of C again: [A, C, B]."""
        for how in ("put_back", "handoff", "reclaim", "hub_stop"):
            with self.subTest(how=how):
                items = self.register_items(3)
                a, b, c = items
                queue = self.store()
                for number, item in enumerate(items):
                    sd_lane.add_entry(queue, {"id": f"m{how}{number}", "status": "pending", "item": item,
                                              "branch": f"b{item}", "expected_head": "h"})
                sd_lane.move(self.repo, c, "top", self.environ)
                self.mark_hot(a)
                claimed = sd_lane.claim_entry(queue, "mine")
                self.assertEqual(claimed["item"], a)
                self.mark_hot(a, mark="off")
                self.requeue_claimed(queue, claimed, how)
                mine = [(item, mark) for item, mark in self.pending() if item in items]
                self.assertEqual(mine, [(c, None), (a, None), (b, None)])
                sd_lane.update(queue, lambda entries: [row.update(status="cancelled") for row in entries])

    def test_a_move_after_a_mark_drops_the_moved_entry_from_the_anchor_it_passes(self) -> None:
        """sd:13120: queue A B C, mark B Hot, move A last, clear B. B's anchor still named A, so B went back
        behind it: [C, A, B]. A moved past B's slot, so it leaves B's anchor: [B, C, A]."""
        items = self.register_items(3)
        a, b, c = items
        queue = self.store()
        for number, item in enumerate(items):
            sd_lane.add_entry(queue, {"id": f"v{number}", "status": "pending", "item": item, "branch": f"b{item}"})
        self.mark_hot(b)
        sd_lane.move(self.repo, a, "3", self.environ)
        self.mark_hot(b, mark="off")
        self.assertEqual(self.pending(), [(b, None), (c, None), (a, None)])

    def test_a_move_short_of_a_hot_slot_keeps_the_moved_entry_in_its_anchor(self) -> None:
        """sd:13120, the other side: queue A C B D, mark B Hot, move A down one, past C but not B's slot
        behind C; clear B: A still stands ahead of it: [C, A, B, D]."""
        items = self.register_items(4)
        a, c, b, d = items
        queue = self.store()
        for number, item in enumerate(items):
            sd_lane.add_entry(queue, {"id": f"w{number}", "status": "pending", "item": item, "branch": f"b{item}"})
        self.mark_hot(b)
        sd_lane.move(self.repo, a, "down", self.environ)
        self.mark_hot(b, mark="off")
        self.assertEqual(self.pending(), [(c, None), (a, None), (b, None), (d, None)])

    def test_an_entry_marked_hot_while_running_leads_once_requeued(self) -> None:
        """sd:12767, the other way: Hot on a running entry is read when a requeue puts it back."""
        items = self.register_items(3)
        queue = self.store()
        for number, item in enumerate(items):
            sd_lane.add_entry(queue, {"id": f"p{number}", "status": "pending", "item": item,
                                      "branch": f"b{item}", "expected_head": "h"})
        claimed = sd_lane.claim_entry(queue, "mine")
        self.assertEqual(claimed["item"], items[0])
        self.mark_hot(items[0], items[1])
        self.assertEqual(self.pending(), [(items[1], "hot"), (items[2], None)])
        self.requeue_claimed(queue, claimed, "put_back")
        self.assertEqual(self.pending(), [(items[1], "hot"), (items[0], "hot"), (items[2], None)])

    def test_a_requeued_ordinary_entry_goes_behind_a_hotfix_marked_while_it_ran(self) -> None:
        """sd:13215: A runs; B is marked Hot meanwhile and leads the pending ones; A is requeued. A's mark held,
        so nothing moved it, and its old position put it ahead of hot B: [A, B, C]."""
        for how in ("put_back", "handoff", "reclaim", "hub_stop"):
            with self.subTest(how=how):
                items = self.register_items(3)
                a, b, c = items
                queue = self.store()
                for number, item in enumerate(items):
                    sd_lane.add_entry(queue, {"id": f"h{how}{number}", "status": "pending", "item": item,
                                              "branch": f"b{item}", "expected_head": "h"})
                claimed = sd_lane.claim_entry(queue, "mine")
                self.assertEqual(claimed["item"], a)
                self.mark_hot(b)
                self.requeue_claimed(queue, claimed, how)
                mine = [(item, mark) for item, mark in self.pending() if item in items]
                self.assertEqual(mine, [(b, "hot"), (a, None), (c, None)])
                sd_lane.update(queue, lambda entries: [row.update(status="cancelled") for row in entries])

    def test_a_requeued_ordinary_entry_keeps_an_explicit_move_ahead_of_a_hotfix(self) -> None:
        """sd:13215 review: B was hot before A ran, and an operator moved A ahead of it; A runs and is requeued.
        B was not marked while A ran, so A keeps the move: [A, B, C]. A second instance: A requeued behind a
        hotfix marked while it ran, then moved ahead again, runs and is requeued: the move holds again."""
        for how in ("put_back", "handoff", "reclaim", "hub_stop"):
            with self.subTest(how=how):
                items = self.register_items(3)
                a, b, c = items
                queue = self.store()
                for number, item in enumerate((b, c, a)):
                    sd_lane.add_entry(queue, {"id": f"m{how}{number}", "status": "pending", "item": item,
                                              "branch": f"b{item}", "expected_head": "h"})
                self.mark_hot(b)
                sd_lane.move(self.repo, a, "top", self.environ)
                claimed = sd_lane.claim_entry(queue, "mine")
                self.assertEqual(claimed["item"], a)
                self.requeue_claimed(queue, claimed, how)
                mine = [(item, mark) for item, mark in self.pending() if item in items]
                self.assertEqual(mine, [(a, None), (b, "hot"), (c, None)], "a move before the run holds")
                sd_lane.update(queue, lambda entries: [row.update(status="cancelled") for row in entries])

        for how in ("put_back", "handoff", "reclaim", "hub_stop"):
            with self.subTest(how=how, second="run"):
                items = self.register_items(3)
                a, b, c = items
                queue = self.store()
                for number, item in enumerate(items):
                    sd_lane.add_entry(queue, {"id": f"r{how}{number}", "status": "pending", "item": item,
                                              "branch": f"b{item}", "expected_head": "h"})
                claimed = sd_lane.claim_entry(queue, "mine")
                self.mark_hot(b)
                self.requeue_claimed(queue, claimed, how)
                sd_lane.move(self.repo, a, "top", self.environ)
                claimed = sd_lane.claim_entry(queue, "mine")
                self.assertEqual(claimed["item"], a)
                self.requeue_claimed(queue, claimed, how)
                mine = [(item, mark) for item, mark in self.pending() if item in items]
                self.assertEqual(mine, [(a, None), (b, "hot"), (c, None)], "a move after a requeue holds")
                sd_lane.update(queue, lambda entries: [row.update(status="cancelled") for row in entries])

    def test_a_requeued_entry_moved_ahead_of_a_hotfix_keeps_the_move_past_a_newer_one(self) -> None:
        """sd:13593: B is hot, an operator moves A ahead of it, A runs and D is marked Hot meanwhile; A is
        requeued. D was marked while A ran, so it goes ahead of A; B was not, so A keeps the move:
        [D, A, B, C], not [B, D, A, C]."""
        for how in ("put_back", "handoff", "reclaim", "hub_stop"):
            with self.subTest(how=how):
                items = self.register_items(4)
                a, b, c, d = items
                queue = self.store()
                for number, item in enumerate((b, c, a, d)):
                    sd_lane.add_entry(queue, {"id": f"n{how}{number}", "status": "pending", "item": item,
                                              "branch": f"b{item}", "expected_head": "h"})
                self.mark_hot(b)
                sd_lane.move(self.repo, a, "top", self.environ)
                claimed = sd_lane.claim_entry(queue, "mine")
                self.assertEqual(claimed["item"], a)
                self.mark_hot(d)
                self.requeue_claimed(queue, claimed, how)
                mine = [(item, mark) for item, mark in self.pending() if item in items]
                self.assertEqual(mine, [(d, "hot"), (a, None), (b, "hot"), (c, None)])
                sd_lane.update(queue, lambda entries: [row.update(status="cancelled") for row in entries])

    def hot_ran_ahead(self, how: str, tag: str, count: int = 4) -> tuple[Any, dict[str, Any], list[int]]:
        """sd:13593's queue: B hot, an operator moves A ahead of it, A runs, D is marked Hot meanwhile.
        Items [A, B, C, D, ...]; the pending order is then [B, D, C, ...]."""
        items = self.register_items(count)
        a, b, c, d, *more = items
        queue = self.store()
        for number, item in enumerate((b, c, a, d, *more)):
            sd_lane.add_entry(queue, {"id": f"{tag}{how}{number}", "status": "pending", "item": item,
                                      "branch": f"b{item}", "expected_head": "h"})
        self.mark_hot(b)
        sd_lane.move(self.repo, a, "top", self.environ)
        claimed = sd_lane.claim_entry(queue, "mine")
        self.assertEqual(claimed["item"], a)
        self.mark_hot(d)
        return queue, claimed, items

    def test_a_requeue_keeps_the_operators_later_order_of_the_hotfixes(self) -> None:
        """Review of sd:13593 (requeue path): while A runs an operator moves D to the top, then B to the top:
        B before D is their latest order. The requeue placed D ahead of A and B again, [D, A, B, C]; it now
        places only A, behind D: [B, D, A, C]."""
        for how in ("put_back", "handoff", "reclaim", "hub_stop"):
            with self.subTest(how=how):
                queue, claimed, items = self.hot_ran_ahead(how, "o")
                a, b, c, d = items
                sd_lane.move(self.repo, d, "top", self.environ)
                sd_lane.move(self.repo, b, "top", self.environ)
                self.requeue_claimed(queue, claimed, how)
                mine = [(item, mark) for item, mark in self.pending() if item in items]
                self.assertEqual(mine, [(b, "hot"), (d, "hot"), (a, None), (c, None)])
                sd_lane.update(queue, lambda entries: [row.update(status="cancelled") for row in entries])

    def test_a_requeue_keeps_the_operators_order_past_a_newer_hotfix(self) -> None:
        """Review of sd:13593 (new hotfix path): the operator set B before D while A ran, then E was marked Hot
        and went behind them. A requeue keeps B before D and goes behind E: [B, D, E, A, C]."""
        queue, claimed, items = self.hot_ran_ahead("put_back", "e", 5)
        a, b, c, d, e = items
        sd_lane.move(self.repo, d, "top", self.environ)
        sd_lane.move(self.repo, b, "top", self.environ)
        self.mark_hot(e)
        self.requeue_claimed(queue, claimed, "put_back")
        self.assertEqual(self.pending(), [(b, "hot"), (d, "hot"), (e, "hot"), (a, None), (c, None)])

    def test_a_requeue_keeps_an_operators_move_of_the_newer_hotfix_to_the_top(self) -> None:
        """Review of sd:13593 (move path): D moved to the top while A ran stays there, and A keeps its move
        ahead of B: [D, A, B, C]."""
        queue, claimed, items = self.hot_ran_ahead("put_back", "t")
        a, b, c, d = items
        sd_lane.move(self.repo, d, "top", self.environ)
        self.requeue_claimed(queue, claimed, "put_back")
        self.assertEqual(self.pending(), [(d, "hot"), (a, None), (b, "hot"), (c, None)])

    def test_a_move_below_the_hotfixes_keeps_the_requeue_ahead_of_the_older_one(self) -> None:
        """Review of sd:13593 (move path): a move among the ordinary entries leaves the hotfixes' order as
        placed, so the requeue still puts D ahead of A and keeps A ahead of B: [D, A, B, F, C]."""
        queue, claimed, items = self.hot_ran_ahead("put_back", "f", 5)
        a, b, c, d, f = items
        sd_lane.move(self.repo, f, "up", self.environ)
        self.requeue_claimed(queue, claimed, "put_back")
        self.assertEqual(self.pending(), [(d, "hot"), (a, None), (b, "hot"), (f, None), (c, None)])

    def cancel_all(self) -> None:
        sd_lane.update(self.store(), lambda entries: [row.update(status="cancelled") for row in entries])

    def test_a_hotfix_marked_again_after_a_move_is_placed_anew_for_the_requeue(self) -> None:
        """Review of sd:13593 (new hotfix path, a re-mark): the operator moved D to the top while A ran, then D
        was set Off and Hot again, which places it anew behind B. No move set that order, so the requeue moves
        D ahead of A again and A keeps its move ahead of B: [D, A, B, C]. With B moved too, A stays behind B,
        which the operator moved while it ran (review at 1f27e52f8): [B, D, A, C]."""
        for moved, expected in (("d", "dabc"), ("db", "bdac")):
            self.cancel_all()  # a failed subtest leaves its entries
            with self.subTest(moved=moved):
                queue, claimed, items = self.hot_ran_ahead("put_back", f"m{moved}")
                a, b, c, d = items
                names = {"a": a, "b": b, "c": c, "d": d}
                for name in moved:
                    sd_lane.move(self.repo, names[name], "top", self.environ)
                self.mark_hot(d, mark="off")
                self.mark_hot(d)
                self.assertEqual(self.pending(), [(b, "hot"), (d, "hot"), (c, None)])
                self.requeue_claimed(queue, claimed, "put_back")
                self.assertEqual([item for item, _mark in self.pending()], [names[name] for name in expected])

    def test_a_requeue_never_passes_a_hotfix_moved_while_it_ran_whenever_marked(self) -> None:
        """Review of sd:13593 at 1f27e52f8: B was Hot before A ran and A was moved ahead of it. While A runs, the
        operator moves B to the top, then D is marked Hot and goes behind B: [B, D, C]. The move's record
        skipped B, as it was marked before A ran, so the requeue gave [D, A, B, C] and passed B. It keeps the
        operator's move: [B, D, A, C]. B moved once (C to the top, then B), or twice (down, then the top)."""
        for moves in (("c", "top"), ("b", "down")):
            self.cancel_all()  # a failed subtest leaves its entries
            with self.subTest(first=moves):
                items = self.register_items(4)
                a, b, c, d = items
                queue = self.store()
                for number, item in enumerate((b, c, a, d)):
                    sd_lane.add_entry(queue, {"id": f"w{moves[0]}{number}", "status": "pending", "item": item,
                                              "branch": f"b{item}", "expected_head": "h"})
                self.mark_hot(b)
                sd_lane.move(self.repo, a, "top", self.environ)
                claimed = sd_lane.claim_entry(queue, "mine")
                self.assertEqual(claimed["item"], a)
                sd_lane.move(self.repo, {"c": c, "b": b}[moves[0]], moves[1], self.environ)
                self.assertEqual(self.pending(), [(c, None), (b, "hot"), (d, None)])
                sd_lane.move(self.repo, b, "top", self.environ)
                self.mark_hot(d)
                self.assertEqual(self.pending(), [(b, "hot"), (d, "hot"), (c, None)])
                self.requeue_claimed(queue, claimed, "put_back")
                self.assertEqual(self.pending(), [(b, "hot"), (d, "hot"), (a, None), (c, None)])

    def test_a_hotfix_moved_while_the_entry_ran_then_marked_again_stays_ahead(self) -> None:
        """Review of sd:13593 at 1f27e52f8 (re-marked after a move): B, Hot before A ran, is moved below D while
        A runs, then set Off and Hot again, which places it anew: the requeue still puts A behind both, in the
        order they stand: [D, B, A, C]."""
        queue, claimed, items = self.hot_ran_ahead("put_back", "x")
        a, b, c, d = items
        sd_lane.move(self.repo, b, "down", self.environ)
        self.assertEqual(self.pending(), [(d, "hot"), (b, "hot"), (c, None)])
        self.mark_hot(b, mark="off")
        self.mark_hot(b)
        self.assertEqual(self.pending(), [(d, "hot"), (b, "hot"), (c, None)])
        self.requeue_claimed(queue, claimed, "put_back")
        self.assertEqual(self.pending(), [(d, "hot"), (b, "hot"), (a, None), (c, None)])

    def test_a_hotfix_moved_down_while_the_entry_ran_stays_behind_it(self) -> None:
        """sd:14050: A was moved ahead of hot B and runs; D is marked Hot meanwhile, and the operator moves B down,
        below D. The move recorded B as set ahead of A, so the requeue gave [D, B, A, C]: a move down promoted B.
        A keeps its move ahead of B and goes behind D alone: [D, A, B, C]. A move to the top taken back by a
        move down ends the same way."""
        for how in ("put_back", "handoff", "reclaim", "hub_stop"):
            for moves in (("down",), ("down", "top", "down")):
                self.cancel_all()  # a failed subtest leaves its entries
                with self.subTest(how=how, moves=moves):
                    queue, claimed, items = self.hot_ran_ahead(how, f"d{len(moves)}")
                    a, b, c, d = items
                    for where in moves:
                        sd_lane.move(self.repo, b, where, self.environ)
                    self.assertEqual(self.pending(), [(d, "hot"), (b, "hot"), (c, None)])
                    self.requeue_claimed(queue, claimed, how)
                    self.assertEqual(self.pending(), [(d, "hot"), (a, None), (b, "hot"), (c, None)])

    def test_a_hotfix_marked_while_the_entry_ran_then_moved_down_keeps_the_operators_order(self) -> None:
        """sd:14050: D was marked Hot while A ran, so it goes ahead of A whatever its move. Moved to the top and
        back down behind B, it stays behind B: [B, D, A, C]."""
        queue, claimed, items = self.hot_ran_ahead("put_back", "k")
        a, b, c, d = items
        sd_lane.move(self.repo, d, "top", self.environ)
        sd_lane.move(self.repo, d, "down", self.environ)
        self.assertEqual(self.pending(), [(b, "hot"), (d, "hot"), (c, None)])
        self.requeue_claimed(queue, claimed, "put_back")
        self.assertEqual(self.pending(), [(b, "hot"), (d, "hot"), (a, None), (c, None)])

    def test_a_requeue_marked_hot_while_it_ran_keeps_the_operators_order(self) -> None:
        """Review of sd:13593 (requeue with a mark change): A marked Hot while it ran goes behind the leading
        hot entries in the order the operator set: [B, D, A, C]."""
        queue, claimed, items = self.hot_ran_ahead("put_back", "h")
        a, b, c, d = items
        sd_lane.move(self.repo, d, "top", self.environ)
        sd_lane.move(self.repo, b, "top", self.environ)
        self.mark_hot(a)
        self.requeue_claimed(queue, claimed, "put_back")
        self.assertEqual(self.pending(), [(b, "hot"), (d, "hot"), (a, "hot"), (c, None)])

    def test_a_retried_entry_keeps_the_operators_order_of_the_hotfixes(self) -> None:
        """Review of sd:13593 (retry path): A failed after the operator set B before D; its retry is a new entry,
        which `retry` appends through `add_entry`, so it goes last and the order holds: [B, D, C, A]."""
        queue, claimed, items = self.hot_ran_ahead("put_back", "r")
        a, b, c, d = items
        sd_lane.move(self.repo, d, "top", self.environ)
        sd_lane.move(self.repo, b, "top", self.environ)
        sd_lane.update(queue, lambda entries: [row.update(status="failed") for row in entries
                                               if row["id"] == claimed["id"]])
        sd_lane.add_entry(queue, {"id": "rretry", "status": "pending", "item": a, "branch": f"b{a}",
                                  "expected_head": "h"})
        self.assertEqual(self.pending(), [(b, "hot"), (d, "hot"), (c, None), (a, None)])

    def test_a_requeued_entry_whose_mark_held_keeps_its_place(self) -> None:
        """sd:12767: a requeue with no mark change moves nothing, an operator's move included."""
        items = self.register_items(3)
        queue = self.store()
        for number, item in enumerate(items):
            sd_lane.add_entry(queue, {"id": f"p{number}", "status": "pending", "item": item,
                                      "branch": f"b{item}", "expected_head": "h"})
        sd_lane.move(self.repo, items[2], "top", self.environ)
        claimed = sd_lane.claim_entry(queue, "mine")
        self.requeue_claimed(queue, claimed, "put_back")
        self.assertEqual(self.pending(), [(items[2], None), (items[0], None), (items[1], None)])

    def test_hot_entries_go_first_behind_a_running_one_in_enqueue_order(self) -> None:
        """Failure table, enqueue to top: two hot entries keep their enqueue order, ahead of the plain pending
        ones and behind the running one, which keeps its claim and position."""
        items = self.register_items(6)
        self.mark_hot(items[3], items[4])
        queue = self.store()
        running = sd_lane.add_entry(queue, {"id": "r", "status": "running", "item": items[0], "branch": "b0"})
        for number, item in enumerate((items[1], items[2], items[3], items[5], items[4]), start=1):
            sd_lane.add_entry(queue, {"id": f"p{number}", "status": "pending", "item": item, "branch": f"b{item}"})
        rows = self.entries()
        self.assertEqual([row["item"] for row in rows if row["status"] == "pending"],
                         [items[3], items[4], items[1], items[2], items[5]])
        self.assertEqual(next(row for row in rows if row["id"] == "r")["position"], running["position"])
        self.assertEqual([row.get("hotfix") for row in rows if row["status"] == "pending"],
                         ["hot", "hot", None, None, None])

    def test_a_retried_hot_entry_runs_next_behind_three_pending(self) -> None:
        """Acceptance: a hot entry retried behind three pending entries is the next the runner takes."""
        items = self.register_items(4)
        self.answers[(items[0], "prepare")] = {"ok": False, "phase": "reviewed", "error": "red"}
        sd_lane.enqueue_entry(self.feature, items[0], "fix: t", self.body, self.environ, claim="deliver")
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        for item in items[1:]:
            other = self.worktree(f"other{item}")
            git(other, "commit", "-q", "--allow-empty", "-m", f"fix: other {item}")
            sd_lane.enqueue_entry(other, item, "fix: t", self.body, self.environ, claim="deliver")
        self.mark_hot(items[0])
        sd_lane.retry(self.repo, items[0], self.environ)
        self.assertEqual([row["item"] for row in self.entries() if row["status"] == "pending"],
                         [items[0], *items[1:]])

    def test_a_hot_entry_enqueued_behind_three_pending_is_claimed_next(self) -> None:
        """Acceptance: a hot item's first enqueue, behind three pending entries, is the entry the runner claims."""
        items = self.register_items(4)
        for item in items[:3]:
            other = self.worktree(f"other{item}")
            git(other, "commit", "-q", "--allow-empty", "-m", f"fix: other {item}")
            sd_lane.enqueue_entry(other, item, "fix: t", self.body, self.environ, claim="deliver")
        self.mark_hot(items[3])
        sd_lane.enqueue_entry(self.feature, items[3], "fix: t", self.body, self.environ, claim="deliver")
        claimed = sd_lane.claim_entry(self.store(), "mine")
        self.assertEqual((claimed["item"], claimed.get("hotfix")), (items[3], "hot"))
        self.assertEqual([row["item"] for row in self.entries() if row["status"] == "pending"], items[:3])

    def test_an_ended_entry_on_the_branch_does_not_refuse(self) -> None:
        """sd:11087. Only a pending or running entry is live: a failed one leaves the branch free."""
        self.answers[(3, "prepare")] = {"ok": False, "phase": "reviewed", "error": "red"}
        sd_lane.enqueue_entry(self.feature, 3, "fix: t", self.body, self.environ, claim="deliver", closes=(4,))
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual([row["status"] for row in self.entries()], ["failed"])
        sd_lane.enqueue_entry(self.feature, 4, "fix: t", self.body, self.environ, claim="deliver", closes=(3,))
        self.assertEqual([row["item"] for row in self.entries()], [3, 4])

    def test_a_branch_stacked_on_another_open_entry_is_refused_and_names_it(self) -> None:
        """sd:6493. A squash merge of the base leaves the stacked branch carrying its pre-squash commits."""
        git(self.feature, "commit", "-q", "--allow-empty", "-m", "fix: base")
        sd_lane.enqueue_entry(self.feature, 1, "fix: base", self.body, self.environ, claim="deliver")
        stacked = self.tmp / "stacked"
        git(self.repo, "worktree", "add", "-q", "-b", "stacked", str(stacked), "feature")
        git(stacked, "commit", "-q", "--allow-empty", "-m", "fix: on top")
        with self.assertRaises(sd_lane.LaneError) as caught:
            sd_lane.enqueue_entry(stacked, 2, "fix: on top", self.body, self.environ, claim="deliver")
        self.assertEqual(caught.exception.code, sd_lane.STACKED)
        self.assertIn("sd:1", str(caught.exception))
        self.assertIn("feature", str(caught.exception))
        self.assertEqual([row["item"] for row in self.entries()], [1])
        self.assertNotIn("refs/heads/stacked", git(self.origin, "for-each-ref", "--format=%(refname)"))
        sd_lane.cancel(self.repo, 1, self.environ)  # no longer open: the stacked branch queues
        sd_lane.enqueue_entry(stacked, 2, "fix: on top", self.body, self.environ, claim="deliver")

    def test_the_stacked_refusal_names_the_rebase_onto_that_keeps_its_deletions(self) -> None:
        """sd:11505. After the base squash-merges, `git merge origin/main` silently restores a line the
        stacked branch deleted (the merge base holds neither side); the refusal names the step that keeps
        the deletion: `git rebase --onto origin/main <old base head>`."""
        (self.repo / "rules.txt").write_text("keep\n", encoding="utf-8")
        git(self.repo, "add", "rules.txt")
        git(self.repo, "commit", "-q", "-m", "rules")
        git(self.repo, "push", "-q", "origin", "main")
        git(self.feature, "merge", "-q", "--ff-only", "main")
        (self.feature / "rules.txt").write_text("keep\nexempt\n", encoding="utf-8")
        git(self.feature, "commit", "-q", "-am", "fix: base adds an exemption")
        base_head = git(self.feature, "rev-parse", "HEAD")
        sd_lane.enqueue_entry(self.feature, 1, "fix: base", self.body, self.environ, claim="deliver")
        stacked = self.tmp / "stacked"
        git(self.repo, "worktree", "add", "-q", "-b", "stacked", str(stacked), "feature")
        (stacked / "rules.txt").write_text("keep\n", encoding="utf-8")
        git(stacked, "commit", "-q", "-am", "fix: stacked drops the exemption")
        with self.assertRaises(sd_lane.LaneError) as caught:
            sd_lane.enqueue_entry(stacked, 2, "fix: on top", self.body, self.environ, claim="deliver")
        step = f"git rebase --onto origin/main {base_head}"
        self.assertIn(step, str(caught.exception))
        # The base lands as one squash commit on main.
        git(self.repo, "merge", "-q", "--squash", "feature")
        git(self.repo, "commit", "-q", "-m", "fix: base (#1)")
        git(self.repo, "push", "-q", "origin", "main")
        git(stacked, "fetch", "-q", "origin")
        merged = self.tmp / "merged"
        git(self.repo, "worktree", "add", "-q", "--detach", str(merged), "stacked")
        git(merged, "merge", "-q", "--no-edit", "origin/main")
        self.assertIn("exempt", (merged / "rules.txt").read_text(encoding="utf-8"))  # the hazard
        git(stacked, *step.split()[1:])
        self.assertEqual((stacked / "rules.txt").read_text(encoding="utf-8"), "keep\n")
        self.assertEqual(git(stacked, "rev-list", "--count", "origin/main..HEAD"), "1")

    def test_a_cancelled_entry_is_not_run(self) -> None:
        sd_lane.enqueue_entry(self.feature, 3, "fix: t", self.body, self.environ, claim="deliver")
        sd_lane.cancel(self.repo, 3, self.environ)
        self.assertEqual(sd_lane.run_lane(self.repo, self.environ, self.ship), {"ran": []})
        self.assertEqual(self.calls, [])


class RoundCap(Lane):
    """sd:10287. Past 3 counted review rounds of an item, a re-prepare of the head a lane review blocked is
    refused until the lead rules each blocker with `sd-ship adjudicate`; the next prepare then runs the gate
    alone against those rulings. A fix, a new head, is no re-prepare and queues."""

    def blocked(self, passes: int, catch_up: bool = False) -> tuple[str, str]:
        """Item 7's lane entry, failed `review_blocking`, and a ship receipt of `passes` lane passes, the last
        at the entry's head, or with `catch_up` at prepare's merge of main onto it in the worktree: the
        receipt's key and the reviewed head."""
        self.answers[(7, "prepare")] = {"ok": False, "phase": "reviewed", "error": "blocking findings",
                                        "workflow": {"blocker": {"code": "review_blocking"}}}
        sd_lane.enqueue_entry(self.feature, 7, "fix: Topic", self.body, self.environ, claim="deliver")
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        [entry] = self.entries()
        self.assertEqual((entry["status"], entry.get("code")), ("failed", "review_blocking"))
        reviewed = None
        if catch_up:
            git(self.feature, "commit", "-q", "--allow-empty", "-m", "Merge origin/main")
            reviewed = git(self.feature, "rev-parse", "HEAD")
        import sd_db
        from sd_db import ship
        connection = sd_db.connect(home=self.tmp)
        try:
            key = "ship:example/pack:feature:7"
            ship.save(connection, key, 0, {"item": 7, "repository": "example/pack", "branch": "feature",
                                           "passes": [{"head": "a" * 40}] * (passes - 1)
                                           + [{"head": reviewed or entry["expected_head"]}]})
        finally:
            connection.close()
        return key, reviewed or entry["expected_head"]

    def receipt(self, key: str) -> dict:
        import sd_db
        from sd_db import ship
        connection = sd_db.connect(home=self.tmp)
        try:
            return ship.read(connection, key)[1]
        finally:
            connection.close()

    def add_pass(self, key: str, head: str) -> None:
        """A new lane review at `head`: another report, which an earlier ruling did not see."""
        import sd_db
        from sd_db import ship
        connection = sd_db.connect(home=self.tmp)
        try:
            revision, value = ship.read(connection, key)
            ship.save(connection, key, revision, {**value, "passes": [*value["passes"], {"head": head}]})
        finally:
            connection.close()

    def rule(self, key: str, head: str) -> None:
        """An accepted adjudication bound, as `sd-ship adjudicate` binds one, to `head` and the receipt's passes."""
        import sd_db
        import sd_ship_dispositions
        from sd_db import ship
        passes = self.receipt(key)["passes"]
        connection = sd_db.connect(home=self.tmp)
        try:
            where = "ship-adjudication:" + key.removeprefix("ship:")
            ship.save(connection, where, ship.read(connection, where)[0],
                      {"decision": "accepted", "proposal": {"bindings": {
                          "head": head, "passes_digest": sd_ship_dispositions.digest(passes)}}})
        finally:
            connection.close()

    def test_retry_past_round_three_refuses_until_each_blocker_is_ruled(self) -> None:
        key, head = self.blocked(4)
        with self.assertRaises(sd_lane.LaneError) as caught:
            sd_lane.retry(self.repo, 7, self.environ)
        self.assertEqual(caught.exception.code, sd_lane.UNRULED)
        self.assertIn(f"sd-ship adjudicate --item 7 --expected-head {head}", str(caught.exception))
        self.assertEqual([row["status"] for row in self.entries()], ["failed"])
        self.rule(key, "b" * 40)  # a ruling of another head is not this review's
        with self.assertRaises(sd_lane.LaneError):
            sd_lane.retry(self.repo, 7, self.environ)
        self.rule(key, head)
        self.assertEqual(sd_lane.retry(self.repo, 7, self.environ)["status"], "pending")

    def test_enqueue_of_the_blocked_head_refuses_and_a_fix_queues(self) -> None:
        self.blocked(4)
        with self.assertRaises(sd_lane.LaneError) as caught:
            sd_lane.enqueue_entry(self.feature, 7, "fix: Topic", self.body, self.environ, claim="deliver")
        self.assertEqual(caught.exception.code, sd_lane.UNRULED)
        git(self.feature, "commit", "-q", "--allow-empty", "-m", "fix: the blocker")
        self.assertEqual(sd_lane.enqueue_entry(self.feature, 7, "fix: Topic", self.body, self.environ,
                                               claim="deliver")["status"], "pending")

    def test_enqueue_of_the_blocked_catch_up_head_refuses(self) -> None:
        """Review of build/sd-2260: prepare reviewed its catch-up of the entry's head; enqueueing that catch-up
        is the same blocked review again, not a fix."""
        _, caught_up = self.blocked(4, catch_up=True)
        with self.assertRaises(sd_lane.LaneError) as caught:
            sd_lane.enqueue_entry(self.feature, 7, "fix: Topic", self.body, self.environ, claim="deliver")
        self.assertEqual(caught.exception.code, sd_lane.UNRULED)
        self.assertIn(caught_up, str(caught.exception))

    def test_a_ruling_of_an_older_report_at_the_same_head_is_no_ruling(self) -> None:
        """Review of build/sd-2260: a later review blocked the same head again; the ruling bound the passes it
        saw, so it rules nothing of the new report."""
        key, head = self.blocked(4)
        self.rule(key, head)
        self.add_pass(key, head)
        with self.assertRaises(sd_lane.LaneError) as caught:
            sd_lane.retry(self.repo, 7, self.environ)
        self.assertEqual(caught.exception.code, sd_lane.UNRULED)
        self.rule(key, head)
        self.assertEqual(sd_lane.retry(self.repo, 7, self.environ)["status"], "pending")

    def test_three_rounds_retry_as_before(self) -> None:
        self.blocked(3)
        self.assertEqual(sd_lane.retry(self.repo, 7, self.environ)["status"], "pending")


class NoFailureTableAfterBlocking(Lane):
    """sd:14520, operator ruling (fleet sd:14514): the failure-table refusal from an item's 2nd blocking
    review round (sd:12832) is gone; enqueue and retry queue a body with no table."""

    def lane_rounds(self, *statuses: str) -> None:
        """Item 7's ship receipt with one lane pass per status, each with its report."""
        import sd_db
        from sd_db import ship
        connection = sd_db.connect(home=self.tmp)
        try:
            ship.save(connection, "ship:example/pack:feature:7", 0, {
                "item": 7, "repository": "example/pack", "branch": "feature",
                "passes": [{"head": "a" * 40, "report": {"status": status}} for status in statuses]})
        finally:
            connection.close()

    def test_two_blocking_rounds_queue_a_body_with_no_table(self) -> None:
        self.lane_rounds("blocking", "blocking")
        self.assertEqual(sd_lane.enqueue_entry(self.feature, 7, "fix: Topic", self.body, self.environ,
                                               claim="deliver")["status"], "pending")


class CircuitBreaker(Lane):
    """pack sd:13602, ruling #125202. An item's 6th lane entry and every later one, its round as `lane list`
    prints it, is added tripped, a status of its own that no reader of pending or live entries counts: it runs
    only once the lead splits the item or releases it (`lane release`), which makes it pending once."""

    FAILED = {"ok": False, "phase": "review_blocked", "error": "a blocking finding"}
    repo_name = "sd-workflow"  # a repository that takes a hotfix mark (`workflow.HOTFIX_REPOS`)

    def setUp(self) -> None:
        super().setUp()
        [self.item] = self.register_items(1)
        self.answers[(self.item, "prepare")] = self.FAILED

    def fail_rounds(self, count: int, *, by_retry: bool) -> None:
        """`count` entries of the item, each run and failed: the first enqueued, the rest by retry or enqueue."""
        for round_ in range(1, count + 1):
            if round_ == 1 or not by_retry:
                added = sd_lane.enqueue_entry(self.feature, self.item, "fix: one", self.body, self.environ,
                                              claim="deliver")
            else:
                added = sd_lane.retry(self.repo, self.item, self.environ)
            self.assertEqual(added["status"], "pending", f"round {round_} was tripped")
            sd_lane.run_lane(self.repo, self.environ, self.ship)
            self.assertEqual(self.entries()[-1]["status"], "failed")

    def breaker_notes(self) -> list[str]:
        import sd_db
        connection = sd_db.connect(home=self.tmp)
        try:
            return [row[0] for row in connection.execute(
                "SELECT body FROM note WHERE item = ? AND kind = 'comment' AND body LIKE '%circuit breaker%'",
                (self.item,))]
        finally:
            connection.close()

    def test_the_sixth_retry_is_held_and_runs_only_once_released(self) -> None:
        self.fail_rounds(5, by_retry=True)
        self.assertEqual(self.breaker_notes(), [])
        held = sd_lane.retry(self.repo, self.item, self.environ)
        self.assertEqual((held["status"], held.get("held"), (held.get("breaker") or {}).get("round")),
                         ("tripped", None, 6))
        self.assertIn(f"sd-ship lane release {self.item}", held["breaker"]["held"])
        [note] = self.breaker_notes()
        self.assertIn("round 6", note)
        prepares = len(self.calls)
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual((len(self.calls), self.entries()[-1]["status"]), (prepares, "tripped"))
        del self.answers[(self.item, "prepare")]
        sd_lane.set_hold(self.repo, self.item, self.environ, held=False)  # the explicit override
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual(self.entries()[-1]["status"], "prepared")  # prepared: this suite's merge is manual

    def test_the_sixth_enqueue_is_held_and_so_is_the_seventh(self) -> None:
        self.fail_rounds(5, by_retry=False)
        sixth = sd_lane.enqueue_entry(self.feature, self.item, "fix: one", self.body, self.environ, claim="deliver")
        self.assertEqual((sixth["status"], (sixth.get("breaker") or {}).get("round")), ("tripped", 6))
        sd_lane.set_hold(self.repo, self.item, self.environ, held=False)
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual(self.entries()[-1]["status"], "failed")
        seventh = sd_lane.retry(self.repo, self.item, self.environ)
        self.assertEqual((seventh["status"], (seventh.get("breaker") or {}).get("round")), ("tripped", 7))
        self.assertEqual(len(self.breaker_notes()), 2)

    def test_a_note_that_fails_queues_nothing(self) -> None:
        """The hold and its note are one hub write: a failed note leaves no entry held unsaid."""
        from sd_db import writes
        self.fail_rounds(5, by_retry=True)
        with mock.patch.object(writes, "add_note", side_effect=sqlite3.OperationalError("disk I/O error")), \
                self.assertRaises((sqlite3.Error, sd_lane.LaneError)):
            sd_lane.retry(self.repo, self.item, self.environ)
        self.assertEqual([row["status"] for row in self.entries()], ["failed"] * 5)
        self.assertEqual(self.breaker_notes(), [])
        self.assertEqual(sd_lane.retry(self.repo, self.item, self.environ)["status"], "tripped")

    def test_another_items_entry_is_not_held(self) -> None:
        self.fail_rounds(5, by_retry=True)
        other = self.worktree("other")
        added = sd_lane.enqueue_entry(other, 99, "fix: two", self.body, self.environ, claim="deliver")
        self.assertEqual((added["status"], added.get("held")), ("pending", None))

    def test_a_watch_ends_on_a_breaker_hold_and_names_the_override(self) -> None:
        """The lead's `lane watch --item` would wait on a held entry for ever; the breaker's hold is an end."""
        self.fail_rounds(5, by_retry=True)
        sd_lane.retry(self.repo, self.item, self.environ)
        lines: list[str] = []
        with patch_family(sd_lane, "watch_pause", lambda: self.fail("the watch waited on a breaker hold")):
            self.assertEqual(sd_lane.watch_items(self.store(), [self.item], write=lines.append), 1)
        [line] = lines
        self.assertIn("held by the lane circuit breaker at round 6", line)
        self.assertIn(f"sd-ship lane release {self.item}", line)

    def test_a_mine_watch_ends_on_a_breaker_hold_and_names_the_override(self) -> None:
        """Lane review of pack sd:13602: `lane watch --mine` read the held entry as still running, so it polled
        for ever; the breaker's hold ends it, exit 1, as `--item` ends."""
        self.fail_rounds(5, by_retry=True)
        sd_lane.retry(self.repo, self.item, {**self.environ, "CLAUDE_CODE_SESSION_ID": "session-one"})
        lines: list[str] = []
        with patch_family(sd_lane, "watch_pause", side_effect=AssertionError("the watch waited on a breaker hold")):
            self.assertEqual(sd_lane.watch_mine(self.store(), self.repo, "session-one", lines.append), 1, lines)
        [line] = lines
        self.assertIn("held by the lane circuit breaker at round 6", line)
        self.assertIn(f"sd-ship lane release {self.item}", line)

    def cancel_build(self) -> None:
        """The item's build this session queued, cancelled by the operator after its entry tripped."""
        import sd_db
        from sd_db.writes import add_note
        connection = sd_db.connect(home=self.tmp)
        try:
            with connection:
                ident = connection.execute(
                    "INSERT INTO build (item, role, status, scope, result, ended) VALUES "
                    "(?, 'build', 'cancelled', 'build', 'operator cancelled', ?)",
                    (self.item, "2999-01-01T00:00:00+00:00")).lastrowid
            add_note(connection, self.item, "comment", f"Build {ident} queued by operator",
                     harness_session="session-one")
        finally:
            connection.close()

    def test_a_watch_reports_a_trip_over_a_build_cancelled_after_it(self) -> None:
        """Lead review round 8 of pack sd:13602: sd:13179's hand enqueue then build cancel, on the sixth entry.
        A cancelled build spoke over every entry but a pending or running one, so `--item` printed
        "build cancelled" and `--mine` read it as finished, exit 0, while the tripped entry waited on the
        lead. The trip speaks in both, exit 1, naming the release."""
        self.fail_rounds(5, by_retry=True)
        session = {**self.environ, "CLAUDE_CODE_SESSION_ID": "session-one"}
        sd_lane.enqueue_entry(self.feature, self.item, "fix: one", self.body, session, claim="deliver")
        self.assertEqual(self.entries()[-1]["status"], "tripped")
        self.cancel_build()
        for name, watch in (("item", lambda write: sd_lane.watch_items(self.store(), [self.item], write=write)),
                            ("mine", lambda write: sd_lane.watch_mine(self.store(), self.repo, "session-one",
                                                                       write))):
            with self.subTest(watch=name):
                lines: list[str] = []
                with patch_family(sd_lane, "watch_pause", side_effect=AssertionError("the watch waited")):
                    self.assertEqual(watch(lines.append), 1, lines)
                [line] = lines
                self.assertIn("held by the lane circuit breaker at round 6", line)
                self.assertIn(f"sd-ship lane release {self.item}", line)

    def test_a_release_clears_the_breaker_so_a_later_hold_is_the_operators(self) -> None:
        """Lead review of pack sd:13602: a release kept `breaker`, so a later manual hold of the same pending
        entry read as the breaker's, and a watch ended on it. The release clears it; a manual hold then waits."""
        self.fail_rounds(5, by_retry=True)
        sd_lane.retry(self.repo, self.item, {**self.environ, "CLAUDE_CODE_SESSION_ID": "session-one"})
        sd_lane.set_hold(self.repo, self.item, self.environ, held=False)
        sd_lane.set_hold(self.repo, self.item, self.environ, held=True)
        [entry] = [row for row in self.entries() if row["status"] == "pending"]
        self.assertEqual((entry.get("held"), entry.get("breaker"), sd_lane.breaker_holds(entry)), (True, None, None))
        self.assertEqual(entry["released_trip"]["round"], 6)  # the trip it ended stays on record
        # sd:14254: with its span, which Metrics counts apart from lane wait.
        trip = entry["released_trip"]
        self.assertTrue(trip["tripped_at"] and trip["released_at"] and trip["tripped_at"] <= trip["released_at"], trip)
        self.assertNotIn("tripped_at", entry)
        self.assertTrue(sd_lane.still_runs(entry, None))

    def test_a_release_reattaches_the_build_run_its_trip_ended_in_its_write(self) -> None:
        """sd:14558: the trip ended the item's build run `lane_failed`, released, and no tick reads a released run,
        so a merge after the release got no health check. The release reopens that run in its own write."""
        from sd_db import build
        self.fail_rounds(5, by_retry=True)
        sd_lane.retry(self.repo, self.item, self.environ)
        seen: list[tuple[str, str, bool]] = []
        with mock.patch.object(build, "reattach", side_effect=lambda connection, entry: seen.append(
                (entry["status"], entry["id"], connection.in_transaction))):
            sd_lane.set_hold(self.repo, self.item, self.environ, held=False)
        [released] = [row for row in self.entries() if row["status"] == "pending"]
        self.assertEqual(seen, [("pending", released["id"], True)])

    def test_a_held_entrys_branch_refuses_new_work_naming_the_way_out(self) -> None:
        """Lead review of pack sd:13602: a split that reuses the held entry's branch was refused with a watch,
        which ends at once on the hold. The refusal names the release and the cancel that free the branch,
        and a cancel lets the split's entry in."""
        self.fail_rounds(5, by_retry=True)
        sd_lane.retry(self.repo, self.item, self.environ)
        with self.assertRaises(sd_lane.LaneError) as caught:
            sd_lane.enqueue_entry(self.feature, 99, "fix: split", self.body, self.environ, claim="deliver")
        said = str(caught.exception)
        self.assertIn("circuit breaker", said)
        self.assertIn(f"sd-ship lane release {self.item}", said)
        self.assertIn(f"sd-ship lane cancel {self.item}", said)
        self.assertNotIn("lane watch", said)
        with self.assertRaises(sd_lane.LaneError) as again:
            sd_lane.retry(self.repo, self.item, self.environ)
        self.assertIn(f"sd-ship lane release {self.item}", str(again.exception))
        sd_lane.cancel(self.repo, self.item, self.environ)
        added = sd_lane.enqueue_entry(self.feature, 99, "fix: split", self.body, self.environ, claim="deliver")
        self.assertEqual((added["item"], added["status"], added.get("held")), (99, "pending", None))
        self.assertEqual([row["status"] for row in self.entries() if row["item"] == self.item][-1], "cancelled")

    def test_a_tripped_entry_is_counted_live_by_no_reader_of_pending_or_live(self) -> None:
        """Lane review of pack sd:13602: the trip was a held pending entry, so every reader of `pending`,
        `LANE_LIVE` or `today.LIVE_LANE` that did not ask `breaker_hold` counted it live. Its own status
        fails safe in each: the runner's order, the queue revision, live, landing and stranded."""
        from sd_db import reads, today
        self.fail_rounds(5, by_retry=True)
        tripped = sd_lane.retry(self.repo, self.item, self.environ)
        self.assertNotIn(tripped["status"], ("pending", *reads.LANE_LIVE, *today.LANDING_LANE))
        entries = self.entries()
        self.assertFalse(sd_lane.runnable(tripped))
        # The revision names it by id and head (lead review): a Release read on it binds to it.
        self.assertNotEqual(sd_lane.queue_revision(entries), sd_lane.queue_revision(entries[:-1]))

    def test_a_hold_of_a_tripped_entry_is_refused_and_a_second_release_finds_none(self) -> None:
        """A hold of a tripped entry names the breaker; the release makes it pending once, and a second
        release reads it as an operator's entry that is not held."""
        self.fail_rounds(5, by_retry=True)
        sd_lane.retry(self.repo, self.item, self.environ)
        with self.assertRaises(sd_lane.LaneError) as caught:
            sd_lane.set_hold(self.repo, self.item, self.environ, held=True)
        self.assertIn("circuit breaker", str(caught.exception))
        released = sd_lane.set_hold(self.repo, self.item, self.environ, held=False)
        self.assertEqual((released["status"], released.get("breaker")), ("pending", None))
        with self.assertRaises(sd_lane.LaneError) as again:
            sd_lane.set_hold(self.repo, self.item, self.environ, held=False)
        self.assertIn("is not held", str(again.exception))

    def test_a_released_hotfix_is_placed_by_its_mark_as_a_pending_entry_is(self) -> None:
        """Lead review of pack sd:13602: the trip skipped `place_marked`, and the release changed only the status,
        so a hot item's released entry stayed behind ordinary work, unmarked. The release places it as an
        enqueue places a pending one: by its item's mark, read now."""
        import sd_db
        from sd_db import workflow
        self.fail_rounds(5, by_retry=True)
        other = self.worktree("other")
        sd_lane.enqueue_entry(other, 99, "fix: two", self.body, self.environ, claim="deliver")
        connection = sd_db.connect(home=self.tmp)
        try:
            workflow.edit_item(connection, self.item, {"hotfix": "hot"}, who="t")
        finally:
            connection.close()
        sd_lane.retry(self.repo, self.item, self.environ)
        sd_lane.set_hold(self.repo, self.item, self.environ, held=False)
        pending = [(row["item"], row.get("hotfix")) for row in sorted(self.entries(), key=lambda row: row["position"])
                   if row["status"] == "pending"]
        self.assertEqual(pending, [(self.item, "hot"), (99, None)])

    def test_a_release_or_cancel_read_against_an_earlier_trip_is_refused(self) -> None:
        """Lead review of pack sd:13602: the revision left tripped entries out, and a release picks the trip by
        item, so a Release read on trip six released trip seven at another head. The revision names each
        tripped entry's id and head: the stale write is refused and changes nothing."""
        self.fail_rounds(5, by_retry=True)
        sd_lane.retry(self.repo, self.item, self.environ)
        seen = sd_lane.queue_revision(self.entries())
        sd_lane.cancel(self.repo, self.item, self.environ)
        git(self.feature, "commit", "-q", "--allow-empty", "-m", "fix: again")
        sd_lane.enqueue_entry(self.feature, self.item, "fix: one", self.body, self.environ, claim="deliver")
        self.assertEqual(self.entries()[-1]["status"], "tripped")
        for write in (lambda: sd_lane.set_hold(self.repo, self.item, self.environ, held=False,
                                               expected_revision=seen),
                      lambda: sd_lane.cancel(self.repo, self.item, self.environ, expected_revision=seen)):
            with self.assertRaises(sd_lane.LaneError) as caught:
                write()
            self.assertEqual(caught.exception.code, sd_lane.STALE_REVISION)
        self.assertEqual(self.entries()[-1]["status"], "tripped")
        self.assertEqual(sd_lane.queue_revision([row for row in self.entries() if row["status"] != "tripped"]),
                         sd_lane.queue_revision([row for row in self.entries() if row["status"] == "pending"]),
                         "with no tripped entry the digest is the one older readers hold")

    def test_a_cancel_of_a_tripped_entry_waits_on_its_unsettled_train(self) -> None:
        """The class pass: a tripped entry takes its item's unsettled train at enqueue, as a pending one does,
        and a cancel refused for the pending one is refused for it too."""
        self.fail_rounds(5, by_retry=True)
        sd_lane.retry(self.repo, self.item, self.environ)
        sd_lane.update(self.store(), lambda rows: rows[-1].update({sd_lane.TRAIN_SENT: "sd-train/abc"}))
        with self.assertRaises(sd_lane.LaneError) as caught:
            sd_lane.cancel(self.repo, self.item, self.environ)
        self.assertEqual(caught.exception.code, sd_lane.TRAIN_MERGING)
        self.assertEqual(self.entries()[-1]["status"], "tripped")

    def test_a_move_of_a_tripped_entry_is_refused_and_moves_nothing(self) -> None:
        """`lane move` reorders pending entries; a tripped one has no place in that order until released."""
        self.fail_rounds(5, by_retry=True)
        sd_lane.retry(self.repo, self.item, self.environ)
        before = [(row["id"], row.get("position")) for row in self.entries()]
        with self.assertRaises(sd_lane.LaneError) as caught:
            sd_lane.move(self.repo, self.item, "top", self.environ)
        self.assertIn("no pending entry", str(caught.exception))
        self.assertEqual([(row["id"], row.get("position")) for row in self.entries()], before)

    def test_a_branch_stacked_on_a_tripped_entry_is_refused_naming_the_release(self) -> None:
        """A tripped entry's head is still open: a branch stacked on it would land its commits past the
        breaker. The refusal names the release it waits on."""
        git(self.feature, "commit", "-q", "--allow-empty", "-m", "fix: base")
        self.fail_rounds(5, by_retry=False)
        sd_lane.enqueue_entry(self.feature, self.item, "fix: one", self.body, self.environ, claim="deliver")
        stacked = self.tmp / "stacked"
        git(self.repo, "worktree", "add", "-q", "-b", "stacked", str(stacked), "feature")
        git(stacked, "commit", "-q", "--allow-empty", "-m", "fix: on top")
        with self.assertRaises(sd_lane.LaneError) as caught:
            sd_lane.enqueue_entry(stacked, 99, "fix: on top", self.body, self.environ, claim="deliver")
        self.assertEqual(caught.exception.code, sd_lane.STACKED)
        self.assertIn(f"sd-ship lane release {self.item}", str(caught.exception))
        self.assertNotIn(99, [row["item"] for row in self.entries()])

    def test_an_entry_held_in_the_earlier_encoding_reads_as_a_held_pending_entry(self) -> None:
        """Older state: a trip the branch's earlier rounds wrote was pending, held, with `breaker`. It reaches no
        lane host (it never merged), and it still reads safely: not tripped, not runnable, and a release runs
        it as any held entry."""
        self.fail_rounds(5, by_retry=True)
        sd_lane.retry(self.repo, self.item, self.environ)

        def old_encoding(entries: list[dict]) -> None:
            row = entries[-1]
            row.update(status="pending", held=True, held_at=row.pop("tripped_at"))
        sd_lane.update(self.store(), old_encoding)
        entry = self.entries()[-1]
        self.assertEqual((sd_lane.breaker_holds(entry), sd_lane.runnable(entry)), (None, False))
        del self.answers[(self.item, "prepare")]
        sd_lane.set_hold(self.repo, self.item, self.environ, held=False)
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual(self.entries()[-1]["status"], "prepared")

    def test_a_cancel_takes_the_tripped_entry_and_keeps_its_history(self) -> None:
        """`lane cancel` frees a tripped entry's branch for a split: it cancels that entry, and an older
        entry of the item stays as it was."""
        self.fail_rounds(5, by_retry=True)
        sd_lane.retry(self.repo, self.item, self.environ)
        cancelled = sd_lane.cancel(self.repo, self.item, self.environ)
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertIn("it was tripped", cancelled["reason"])
        self.assertEqual([row["status"] for row in self.entries()], ["failed"] * 5 + ["cancelled"])

    def test_a_released_entry_runs_again_for_each_watch(self) -> None:
        """The release ends the hold: both watches wait on the released entry again, as on any pending one."""
        self.fail_rounds(5, by_retry=True)
        sd_lane.retry(self.repo, self.item, {**self.environ, "CLAUDE_CODE_SESSION_ID": "session-one"})
        sd_lane.set_hold(self.repo, self.item, self.environ, held=False)
        [entry] = [row for row in self.entries() if row["status"] == "pending"]
        self.assertTrue(sd_lane.still_runs(entry, None))
        for name, run in (("--item", lambda write: sd_lane.watch_items(self.store(), [self.item], write=write)),
                          ("--mine", lambda write: sd_lane.watch_mine(self.store(), self.repo, "session-one", write))):
            lines: list[str] = []
            with patch_family(sd_lane, "watch_pause", side_effect=TimeoutError), self.assertRaises(TimeoutError):
                run(lines.append)
            self.assertEqual(lines, [], name)


class Runner(Lane):
    def test_entries_run_in_order_and_a_failure_does_not_stop_the_next(self) -> None:
        first, second = self.worktree("first"), self.worktree("second")
        sd_lane.enqueue_entry(first, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        sd_lane.enqueue_entry(second, 2, "fix: two", self.body, self.environ, manual=True, claim="deliver")
        self.answers[(1, "prepare")] = {"ok": False, "phase": "review_blocked", "error": "a blocking finding"}
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual([(int(c[c.index("--item") + 1]), c[2]) for c in self.calls],
                         [(1, "prepare"), (2, "prepare"), (2, "merge")])
        one, two = self.entries()
        self.assertEqual((one["status"], one["step"], one["reason"]), ("failed", "prepare", "a blocking finding"))
        self.assertEqual((two["status"], two["merge_commit"]), ("merged", "merged-2"))

    def test_prepare_reads_the_lanes_copy_of_the_body_once_the_original_is_gone(self) -> None:
        """sd:3170: a reboot that clears /tmp left entries naming a lost body; the lane keeps its own copy."""
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        self.body.unlink()
        read: list[tuple[str, str]] = []

        def ship(argv: list[str], log: pathlib.Path) -> dict:
            if argv[2] == "prepare":
                named = argv[argv.index("--body-file") + 1]
                read.append((named, pathlib.Path(named).read_text(encoding="utf-8")))
            return self.ship(argv, log)

        sd_lane.run_lane(self.repo, self.environ, ship)
        [entry] = self.entries()
        self.assertEqual(entry["status"], "merged", entry.get("reason"))
        [(named, text)] = read
        self.assertEqual(text, "Item: sd:1\n")
        self.assertFalse(pathlib.Path(named).exists(), "the private body file outlived its prepare")

    def test_an_entry_holds_its_texts_and_enqueue_copies_no_file(self) -> None:
        """sd:3282: the body and acceptance texts live in the entry, so any host can run it and `retry` needs no file."""
        acceptance = self.tmp / "acceptance.md"
        acceptance.write_text("accepted\n", encoding="utf-8")
        sd_lane.enqueue_entry(self.feature, 1, "fix: t", self.body, self.environ, claim="deliver", acceptance_file=acceptance)
        [entry] = self.entries()
        self.assertEqual((entry["body"], entry["acceptance"], "body_file" in entry), ("Item: sd:1\n", "accepted\n", False))
        self.assertFalse(sd_lane.lane_dir(self.repo, self.environ).joinpath("bodies").exists())

    def test_a_blocked_entry_is_retried_at_its_head_with_its_kept_body(self) -> None:
        """sd:3254. A failed entry could not be queued again without its body file; retry needs none."""
        tree, acceptance = self.worktree("topic"), self.tmp / "acceptance.md"
        acceptance.write_text("accepted\n", encoding="utf-8")
        sd_lane.enqueue_entry(tree, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver",
                              acceptance_file=acceptance)
        self.answers[(1, "prepare")] = {"ok": False, "phase": "review_blocked", "error": "a blocking finding"}
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        failed = self.entries()[0]
        self.body.unlink()
        retried = sd_lane.retry(self.repo, 1, self.environ)
        self.assertEqual({key: retried[key] for key in ("item", "expected_head", "title", "authority", "claim",
                                                        "acceptance", "body", "status")},
                         {"item": 1, "expected_head": failed["expected_head"], "title": "fix: one", "authority": "manual",
                          "claim": "deliver", "acceptance": "accepted\n", "body": "Item: sd:1\n", "status": "pending"})
        self.assertEqual(retried["retried"], {"status": "failed", "finished_at": failed["finished_at"]})
        with self.assertRaisesRegex(sd_lane.LaneError, "already queued"):
            sd_lane.retry(self.repo, 1, self.environ)
        del self.answers[(1, "prepare")]
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual([row["status"] for row in self.entries()], ["failed", "merged"])

    def test_a_retry_that_inherits_manual_authority_asks_who_owns_the_repository(self) -> None:
        """sd:14073. A retry without --manual kept the last entry's manual grant and skipped the
        ownership question enqueue --manual asks, so its merge refused only after a full prepare."""
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        self.answers[(1, "prepare")] = {"ok": False, "phase": "review_blocked", "error": "a blocking finding"}
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        others = sd_lib.RemoteAnswer(False, True, "operator-two may push to example/pack",
                                     sd_lib.COOWNED_QUESTION, ("operator-two",))
        with patch_family(sd_lane, "default_ownership", lambda root: others):
            with self.assertRaises(sd_lane.LaneError) as caught:
                sd_lane.retry(self.repo, 1, self.environ)
        self.assertEqual(caught.exception.code, "ownership_refused")
        self.assertEqual([row["status"] for row in self.entries()], ["failed"])

    def test_a_retry_puts_the_ownership_question_about_origin(self) -> None:
        """Review of sd:14073. A retry that kept its manual grant refused on the rights of the repository
        `gh` filled the placeholder with, where this account alone owns origin."""
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        self.answers[(1, "prepare")] = {"ok": False, "phase": "review_blocked", "error": "a blocking finding"}
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        with self.asked_gh(ambient=("operator-two",)):
            retried = sd_lane.retry(self.repo, 1, self.environ)
        self.assertEqual((retried["authority"], [row["status"] for row in self.entries()]),
                         ("manual", ["failed", "pending"]))
        sd_lane.cancel(self.repo, 1, self.environ)
        with self.asked_gh(origin=("operator-two",)), self.assertRaises(sd_lane.LaneError) as caught:
            sd_lane.retry(self.repo, 1, self.environ, expected_head=self.entries()[-1]["expected_head"])
        self.assertEqual(caught.exception.code, "ownership_refused")
        self.assertIn("example/pack lets operator-two push too", str(caught.exception))

    def test_a_retry_whose_repository_reply_is_no_object_is_no_answer(self) -> None:
        """Review of sd:14073: a retry that kept its manual grant met a repository reply of `null`, and
        `GitHub.owned` raised AttributeError; merge asks again, so the retry queues."""
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        self.answers[(1, "prepare")] = {"ok": False, "phase": "review_blocked", "error": "a blocking finding"}
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        with self.asked_gh():
            (self.tmp / "ownership-bin" / "origin").write_text("null", encoding="utf-8")
            retried = sd_lane.retry(self.repo, 1, self.environ)
        self.assertEqual((retried["authority"], [row["status"] for row in self.entries()]),
                         ("manual", ["failed", "pending"]))

    def test_a_retry_keeps_the_hub_error_its_row_read_met(self) -> None:
        """Lane review of sd:14073. A hub fault in the row read was dropped, so a retry that kept its
        manual grant refused as ownership_refused on a repository whose row may say `auto`."""
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        self.answers[(1, "prepare")] = {"ok": False, "phase": "review_blocked", "error": "a blocking finding"}
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        others = sd_lib.RemoteAnswer(False, True, "example/pack lets operator-two push too",
                                     sd_lib.COOWNED_QUESTION, ("operator-two",))

        def unread(root: pathlib.Path) -> str:
            raise sd_lane.LaneError("the database did not answer: the hub is away", code=sd_lane.HUB_UNAVAILABLE)
        with patch_family(sd_lane, "default_ownership", lambda root: others), \
                patch_family(sd_lane, "default_runner_merge", unread), \
                self.assertRaises(sd_lane.LaneError) as caught:
            sd_lane.retry(self.repo, 1, self.environ)
        self.assertEqual(caught.exception.code, sd_lane.HUB_UNAVAILABLE)
        self.assertEqual([row["status"] for row in self.entries()], ["failed"])

    def test_retry_manual_approves_an_entry_that_stopped_prepared(self) -> None:
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, claim="deliver")
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual(self.entries()[0]["code"], sd_lane.RUNNER_MERGE_MANUAL)
        self.assertEqual(sd_lane.retry(self.repo, 1, self.environ, manual=True)["authority"], "manual")
        self.calls.clear()
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual(([c[2] for c in self.calls], self.entries()[-1]["status"]), (["prepare", "merge"], "merged"))

    def test_a_retry_records_the_session_that_ran_it(self) -> None:
        """Review of sd:11249: `lane watch --mine` follows a retry its session ran, as it follows an enqueue."""
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, claim="deliver")
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        environ = {**self.environ, "CLAUDE_CODE_SESSION_ID": "session-one"}
        self.assertEqual(sd_lane.retry(self.repo, 1, environ, manual=True).get("session"), "session-one")
        self.assertEqual(self.entries()[-1].get("session"), "session-one")

    def test_retry_starts_from_prepares_catch_up_merge(self) -> None:
        tree = self.worktree("topic")
        sd_lane.enqueue_entry(tree, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "base moved")
        git(self.repo, "push", "-q", "origin", "main")  # prepare merges `origin/<default>`

        def catch_up_then_block(argv: list[str], log: pathlib.Path) -> dict:
            git(tree, "merge", "-q", "--no-ff", "-m", "Merge origin/main", "main")
            self.ship(argv, log)
            return {"ok": False, "phase": "review_blocked", "error": "a blocking finding"}
        sd_lane.run_lane(self.repo, self.environ, catch_up_then_block)
        self.assertEqual(sd_lane.retry(self.repo, 1, self.environ)["expected_head"], git(tree, "rev-parse", "HEAD"))

    def test_retry_refuses_what_it_cannot_retry(self) -> None:
        with self.assertRaisesRegex(sd_lane.LaneError, "no entry"):
            sd_lane.retry(self.repo, 1, self.environ)
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        with self.assertRaisesRegex(sd_lane.LaneError, "already queued"):
            sd_lane.retry(self.repo, 1, self.environ)
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        with self.assertRaisesRegex(sd_lane.LaneError, "last entry is merged"):
            sd_lane.retry(self.repo, 1, self.environ)
        sd_lane.enqueue_entry(self.feature, 2, "fix: two", self.body, self.environ, manual=True, claim="deliver")
        sd_lane.cancel(self.repo, 2, self.environ)
        with self.assertRaisesRegex(sd_lane.LaneError, "cancelled.*--expected-head"):
            sd_lane.retry(self.repo, 2, self.environ)
        # An entry that ended before its copy was kept has none to queue again.
        sd_lane.enqueue_entry(self.feature, 3, "fix: three", self.body, self.environ, manual=True, claim="deliver")
        self.answers[(3, "prepare")] = {"ok": False, "phase": "review_blocked", "error": "a blocking finding"}
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        # A saved branch that is no text names no branch either (review round 6 of pack sd:9222).
        kept = self.entries()[-1]["branch"]
        sd_lane.update(self.store(), lambda rows: rows[-1].update(branch=[kept]))
        with self.assertRaisesRegex(sd_lane.LaneError, "names no branch"):
            sd_lane.retry(self.repo, 3, self.environ)
        sd_lane.update(self.store(), lambda rows: rows[-1].update(branch=kept, body=None))
        with self.assertRaisesRegex(sd_lane.LaneError, "--body-file"):
            sd_lane.retry(self.repo, 3, self.environ)
        self.assertEqual([row["status"] for row in self.entries()], ["merged", "cancelled", "failed"])

    def test_retry_expected_head_is_checked_under_the_queue_lock(self) -> None:
        """sd:3268. An entry that ends at another head between retry's read and its write is refused, not retried."""
        tree = self.worktree("topic")
        sd_lane.enqueue_entry(tree, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        self.answers[(1, "prepare")] = {"ok": False, "phase": "review_blocked", "error": "a blocking finding"}
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        shown = self.entries()[0]["expected_head"]
        # Another head the worktree is not at yet, so only the write's read refuses (sd:6057).
        moved = git(tree, "commit-tree", f"{shown}^{{tree}}", "-p", shown, "-m", "fix")
        caught_up = sd_lane.caught_up

        def another_run_ends_first(worktree: pathlib.Path, expected: str) -> str:
            # A queue read leaves an ended entry's body out (sd:14319); an enqueue gives the new entry its own.
            sd_lane.update(self.store(), lambda entries: entries.append(
                {**entries[0], "id": "later", "position": 2, "expected_head": moved,
                 "body": self.body.read_text(encoding="utf-8")}))
            return caught_up(worktree, expected)
        with patch_family(sd_lane, "caught_up", another_run_ends_first):
            with self.assertRaises(sd_lane.LaneError) as refused:
                sd_lane.retry(self.repo, 1, self.environ, manual=True, expected_head=shown)
        self.assertEqual(refused.exception.code, sd_lane.STALE_HEAD)
        self.assertIn(moved, str(refused.exception))
        self.assertEqual([(row["status"], row["expected_head"]) for row in self.entries()],
                         [("failed", shown), ("failed", moved)])
        git(tree, "reset", "-q", "--hard", moved)
        self.assertEqual(sd_lane.retry(self.repo, 1, self.environ, expected_head=moved)["expected_head"], moved)

    def moved_above(self, item: int) -> tuple[str, str]:
        """`item` fails at one head, then again at a newer one that `move top` put above it; both heads."""
        tree = self.worktree(f"topic{item}")
        heads = []
        for message in ("first", "second"):
            git(tree, "commit", "-q", "--allow-empty", "-m", message)
            heads.append(git(tree, "rev-parse", "HEAD"))
            sd_lane.enqueue_entry(tree, item, "fix: t", self.body, self.environ, claim="deliver")
            if message == "second":
                sd_lane.move(self.repo, item, "top", self.environ)
            self.answers[(item, "prepare")] = {"ok": False, "error": f"{message} failure"}
            sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual([row["expected_head"] for row in self.entries() if row["item"] == item], heads[::-1])
        return heads[0], heads[1]

    def test_retry_takes_the_newest_entry_when_a_move_put_it_above_older_ones(self) -> None:
        """sd:3412. After a hold and `move top`, the newest entry sits above an older finished one."""
        sd_lane.enqueue_entry(self.feature, 1, "fix: held", self.body, self.environ, claim="deliver")
        sd_lane.set_hold(self.repo, 1, self.environ, held=True)
        old, new = self.moved_above(2)
        with self.assertRaises(sd_lane.LaneError) as refused:
            sd_lane.retry(self.repo, 2, self.environ, expected_head=old)
        self.assertEqual(refused.exception.code, sd_lane.STALE_HEAD)
        self.assertEqual(sd_lane.retry(self.repo, 2, self.environ, expected_head=new)["expected_head"], new)
        _, new = self.moved_above(3)
        self.assertEqual(sd_lane.retry(self.repo, 3, self.environ)["expected_head"], new)

    def test_a_cancel_records_who_cancelled_it(self) -> None:
        """sd:3483. Thirteen cancelled entries carried an empty reason, while a release says who released it."""
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, claim="deliver")
        sd_lane.cancel(self.repo, 1, self.environ)
        self.assertEqual(self.entries()[0]["reason"], f"cancelled by the operator on {sd_lane.this_host()}")

    def test_lane_list_gives_each_entry_its_enqueue_order(self) -> None:
        """sd:3419. A reader of `lane list` takes an item's newest entry by `enqueue_seq`, not by its place after a move."""
        import argparse  # noqa: PLC0415
        sd_lane.enqueue_entry(self.feature, 1, "fix: held", self.body, self.environ, claim="deliver")
        sd_lane.set_hold(self.repo, 1, self.environ, held=True)
        _, new = self.moved_above(2)
        parser = argparse.ArgumentParser()
        sd_lane.add_lane_verbs(parser.add_subparsers(dest="command"))
        with contextlib.chdir(self.repo), mock.patch.dict(os.environ, self.environ), \
                contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(sd_lane.lane_main(parser.parse_args(["lane", "list"])), 0)
        listed = json.loads(said.getvalue())["entries"]
        self.assertTrue(all(type(row.get("enqueue_seq")) is int for row in listed), listed)
        self.assertEqual([row["item"] for row in sorted(listed, key=lambda row: row["enqueue_seq"])], [1, 2, 2])
        # sd:3483: each entry's round among its item's entries, so three blocking rounds need no counting by hand.
        self.assertEqual([(row["item"], row.get("round")) for row in sorted(listed, key=lambda row: row["enqueue_seq"])],
                         [(1, 1), (2, 1), (2, 2)])
        newest = max((row for row in listed if row["item"] == 2), key=lambda row: row["enqueue_seq"])
        self.assertEqual(newest["expected_head"], new)
        self.assertNotEqual([row for row in listed if row["item"] == 2][-1]["expected_head"], new)

    def test_lane_list_drops_the_failed_rows_of_a_delivered_item(self) -> None:
        """sd:13889. An item that failed twice and then landed still listed both failures, as work to fix. The
        merged row stays, its round counted over the rows that are gone."""
        import argparse  # noqa: PLC0415

        import sd_db  # noqa: PLC0415
        sd_lane.enqueue_entry(self.feature, 1, "fix: held", self.body, self.environ, claim="deliver")
        sd_lane.set_hold(self.repo, 1, self.environ, held=True)
        self.moved_above(2)
        del self.answers[(2, "prepare")]
        sd_lane.retry(self.repo, 2, self.environ, manual=True)
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        parser = argparse.ArgumentParser()
        sd_lane.add_lane_verbs(parser.add_subparsers(dest="command"))

        def listed() -> list[tuple[int, str]]:
            with contextlib.chdir(self.repo), mock.patch.dict(os.environ, self.environ), \
                    contextlib.redirect_stdout(io.StringIO()) as said:
                self.assertEqual(sd_lane.lane_main(parser.parse_args(["lane", "list"])), 0)
            rows = json.loads(said.getvalue())["entries"]
            return sorted((row["round"], row["status"]) for row in rows if row["item"] == 2)

        connection = sd_db.connect(home=self.tmp)
        self.addCleanup(connection.close)
        self.assertEqual(self.register_items(2), [1, 2])
        self.assertEqual(listed(), [(1, "failed"), (2, "failed"), (3, "merged")])
        connection.execute("UPDATE item SET status = 'done' WHERE id = 2")
        connection.commit()
        self.assertEqual(listed(), [(3, "merged")])

    def test_retry_refuses_a_newer_entry_written_between_its_read_and_its_write(self) -> None:
        """sd:3412. With no expected head, the write still finds the entry it read is no longer the item's newest."""
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, claim="deliver")
        self.answers[(1, "prepare")] = {"ok": False, "error": "a failure"}
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        real = sd_lane.require_published

        def another_entry_ends_first(*args: Any) -> None:
            real(*args)
            sd_lane.update(self.store(), lambda rows: rows.insert(
                0, {**rows[0], "id": "later", "position": 0, "status": "skipped"}))
        with patch_family(sd_lane, "require_published", another_entry_ends_first):
            with self.assertRaises(sd_lane.LaneError) as refused:
                sd_lane.retry(self.repo, 1, self.environ)
        self.assertEqual(refused.exception.code, sd_lane.SUPERSEDED)
        self.assertEqual([row["status"] for row in self.entries()], ["skipped", "failed"])

    def test_a_queue_write_that_fails_changes_nothing_and_says_hub_unavailable(self) -> None:
        """sd:3282: a write is one hub transaction; a fault in it leaves the entry as it was."""
        sd_lane.enqueue_entry(self.feature, 1, "fix: t", self.body, self.environ, manual=True, claim="deliver")
        with patch_family(sd_lane, "store", side_effect=sqlite3.OperationalError("disk I/O error")):
            with self.assertRaises(sd_lane.LaneError) as refused:
                sd_lane.cancel(self.repo, 1, self.environ)
        self.assertEqual((refused.exception.code, self.entries()[0]["status"]), (sd_lane.HUB_UNAVAILABLE, "pending"))

    def test_an_associate_only_entry_prepares_with_associate_only(self) -> None:
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, claim="associate-only")
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertIn("--associate-only", self.calls[0])
        self.assertNotIn("--deliver", self.calls[0])

    def test_an_acceptance_file_is_forwarded_to_prepare(self) -> None:
        acceptance = self.tmp / "acceptance.json"
        acceptance.write_text("{}", encoding="utf-8")
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, claim="deliver", acceptance_file=acceptance)
        acceptance.unlink()  # the entry holds the text (sd:3282)
        read: list[str] = []

        def ship(argv: list[str], log: pathlib.Path) -> dict:
            if argv[2] == "prepare":
                read.append(pathlib.Path(argv[argv.index("--acceptance-file") + 1]).read_text(encoding="utf-8"))
            return self.ship(argv, log)
        sd_lane.run_lane(self.repo, self.environ, ship)
        self.assertEqual((read, "--deliver" in self.calls[0]), (["{}"], True))

    def test_each_item_the_enqueue_names_reaches_prepare(self) -> None:
        """sd:3704: the enqueue's --item list is the closing set; prepare gets every one, the claimed item first."""
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, claim="deliver", closes=(2, 3, 1, 2))
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        items = [self.calls[0][index + 1] for index, part in enumerate(self.calls[0]) if part == "--item"]
        self.assertEqual(items, ["1", "2", "3"])

    def test_prepare_catches_up_with_the_base_inside_the_runner(self) -> None:
        """The catch-up merge runs under the lane lock, never before it."""
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertIn("--catch-up", self.calls[0])

    def test_the_merge_names_the_prepared_head(self) -> None:
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        merge = self.calls[1]
        self.assertEqual((merge[merge.index("--expected-head") + 1], "--manual" in merge), ("head-1", True))

    def test_without_manual_authority_the_runner_stops_at_a_prepared_head(self) -> None:
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, claim="deliver")
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual([c[2] for c in self.calls], ["prepare"])
        self.assertEqual(self.entries()[0]["status"], "prepared")

    def test_a_worktree_that_moved_is_skipped_without_a_prepare(self) -> None:
        tree = self.worktree("topic")
        sd_lane.enqueue_entry(tree, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        git(tree, "commit", "-q", "--allow-empty", "-m", "moved")
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual((self.calls, self.entries()[0]["status"]), ([], "skipped"))

    def incomplete_review(self, retried: bool):
        """A recorder whose prepare refuses for an incomplete review, also on its retry when `retried`."""
        refused = {"ok": False, "phase": "prepare",
                   "error": "the preceding review did not complete its requested depth; use --retry-review",
                   "workflow": {"blocker": {"code": "review_incomplete"}}}
        def ship(argv: list[str], log: pathlib.Path) -> dict:
            answer = self.ship(argv, log)
            return refused if argv[2] == "prepare" and (retried or "--retry-review" not in argv) else answer
        return ship

    def test_an_incomplete_review_spends_the_one_automatic_retry(self) -> None:
        """sd:3037. The lane retries as an operator would, with prepare --retry-review."""
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        sd_lane.run_lane(self.repo, self.environ, self.incomplete_review(retried=False))
        self.assertEqual([(c[2], "--retry-review" in c) for c in self.calls],
                         [("prepare", False), ("prepare", True), ("merge", False)])
        self.assertEqual(self.entries()[0]["status"], "merged")

    def test_sd_ships_own_review_incomplete_refusal_reaches_the_retry(self) -> None:
        """sd:3482. Two entries kept this refusal with no -retry.log; sd-ship's real refusal, printed, still retries.

        The fake `sd-ship` prints what `sd_ship_workflow.failure` makes of the
        `Refusal` prepare raises, exits 3 as `sd-ship` does, and runs under
        the runner's own `default_ship`.
        """
        fake = self.tmp / "fake-bin"
        fake.mkdir()
        (fake / "sd-ship").write_text(FAKE_PREPARE.format(bin=str(REPO_ROOT / "bin"), pack=str(REPO_ROOT / "lib" / "sd_pack")), encoding="utf-8")
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, claim="deliver")
        with patch_family(sd_lane, "BIN", fake), mock.patch.dict(os.environ, self.environ):
            sd_lane.run_lane(self.repo, self.environ)
        entry = self.entries()[0]
        self.assertEqual((entry["status"], entry["head"]), ("prepared", "head-1"), entry.get("reason"))
        self.assertTrue(entry["prepare_log"].endswith("-retry.log"), entry["prepare_log"])
        self.assertIn("--retry-review", pathlib.Path(entry["prepare_log"]).read_text(encoding="utf-8"))

    def test_a_prepare_that_reconciles_a_landed_merge_records_it_merged(self) -> None:
        """sd:3482. A retry after a death at merge: prepare answered `merged`, and the entry failed 'not ready'."""
        head = sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, claim="deliver")["expected_head"]
        self.answers[(1, "prepare")] = {"ok": True, "phase": "merged", "head": head, "merge_commit": "landed-1"}
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        entry = self.entries()[0]
        self.assertEqual((entry["status"], entry.get("merge_commit"), entry.get("reconciled")),
                         ("merged", "landed-1", True), entry.get("reason"))
        self.assertEqual([c[2] for c in self.calls], ["prepare"])  # no second merge
        self.assertIn("Landed: merged at landed-1", self.notes[0][1])

    def test_a_reconciled_merge_whose_delivery_is_pending_says_so(self) -> None:
        """Review of sd:9923: prepare answered `merged` with `delivery_pending`, and the lane recorded a
        completed merge with no word of the delivery blocker."""
        head = sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, claim="deliver")["expected_head"]
        self.answers[(1, "prepare")] = {**DELIVERY_HELD, "head": head}
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        entry = self.entries()[0]
        self.assertEqual((entry["status"], entry.get("delivery_pending"), entry.get("code")),
                         ("merged", True, "base_advanced_at_merge"))
        self.assertTrue(any("delivery pending" in body for _, body, _ in self.notes), self.notes)

    def test_a_lone_merge_whose_delivery_is_pending_says_so(self) -> None:
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        self.answers[(1, "merge")] = DELIVERY_HELD
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        entry = self.entries()[0]
        self.assertEqual((entry["status"], entry.get("delivery_pending")), ("merged", True), entry.get("reason"))
        self.assertIn("Verify the combined tree", entry["reason"])

    def test_a_merged_entry_whose_delivery_is_pending_resolves_no_followup(self) -> None:
        store = self.store()
        with mock.patch.object(sd_lane.sd_lib, "import_sd_db", side_effect=AssertionError("read")):
            self.assertEqual(sd_lane.resolve_ended({"item": 1, "status": "merged", "delivery_pending": True},
                                                   store), {})

    def caught_up_topic(self) -> tuple[pathlib.Path, str, str]:
        """A worktree whose branch has a commit, then prepare's catch-up merge of a moved `origin/main` on it."""
        tree = self.worktree("topic")
        git(tree, "commit", "-q", "--allow-empty", "-m", "work")
        work = git(tree, "rev-parse", "HEAD")
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "base moved")
        git(self.repo, "push", "-q", "origin", "main")
        git(tree, "merge", "-q", "--no-ff", "-m", "Merge origin/main", "main")
        return tree, work, git(tree, "rev-parse", "HEAD")

    def test_a_reconciled_merge_of_the_entrys_catch_up_records_it_merged(self) -> None:
        """sd:3482: the merge that landed was of prepare's catch-up of the queued head."""
        tree, work, caught = self.caught_up_topic()
        git(tree, "reset", "-q", "--hard", work)
        sd_lane.enqueue_entry(tree, 1, "fix: one", self.body, self.environ, claim="deliver")
        git(tree, "reset", "-q", "--hard", caught)
        self.answers[(1, "prepare")] = {"ok": True, "phase": "merged", "head": caught, "merge_commit": "landed-1"}
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual(self.entries()[0]["status"], "merged", self.entries()[0].get("reason"))

    def test_a_reconciled_merge_of_an_earlier_head_is_not_a_catch_up_of_it(self) -> None:
        """Codex round 1: the queued head is a catch-up of the merged one; that merge is not this entry's."""
        tree, work, caught = self.caught_up_topic()
        sd_lane.enqueue_entry(tree, 1, "fix: one", self.body, self.environ, claim="deliver")
        self.answers[(1, "prepare")] = {"ok": True, "phase": "merged", "head": work, "merge_commit": "landed-0"}
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        entry = self.entries()[0]
        landings = [body for _, body, _ in self.notes if body.startswith("Landed")]
        self.assertEqual((entry["status"], landings), ("failed", []))
        self.assertIn(f"merge of {work}, not this entry's head {caught}", entry["reason"])

    def test_a_reconciled_merge_whose_claim_was_released_lands_nothing(self) -> None:
        """Codex round 1: the claim must still hold before the landing deletes the branch and notes the item."""
        head = sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, claim="deliver")["expected_head"]

        def released_meanwhile(argv: list[str], log: pathlib.Path) -> dict:
            sd_lane.update(self.store(), lambda rows: rows[0]["holder"].update(token="released"))
            self.ship(argv, log)
            return {"ok": True, "phase": "merged", "head": head, "merge_commit": "landed-1"}
        answer = sd_lane.run_lane(self.repo, self.environ, released_meanwhile)
        self.assertEqual((self.notes, self.entries()[0]["status"]), ([], "running"))
        self.assertIn("reclaimed or released", answer["stopped"])

    def test_a_reconciled_merge_of_another_head_is_not_this_entrys(self) -> None:
        """sd:3482, evidence: the receipt's merge must be of the entry's head; an earlier pull request's is not."""
        tree = self.worktree("topic")
        git(tree, "commit", "-q", "--allow-empty", "-m", "follow-up")
        sd_lane.enqueue_entry(tree, 1, "fix: one", self.body, self.environ, claim="deliver")
        earlier = git(self.repo, "rev-parse", "main")
        self.answers[(1, "prepare")] = {"ok": True, "phase": "merged", "head": earlier, "merge_commit": "landed-0"}
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        entry = self.entries()[0]
        landings = [body for _, body, _ in self.notes if body.startswith("Landed")]
        self.assertEqual((entry["status"], entry.get("merge_commit"), landings), ("failed", None, []))
        self.assertIn(f"merge of {earlier}, not this entry's head", entry["reason"])

    def test_the_lane_retries_an_incomplete_review_only_once(self) -> None:
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        sd_lane.run_lane(self.repo, self.environ, self.incomplete_review(retried=True))
        self.assertEqual([(c[2], "--retry-review" in c) for c in self.calls], [("prepare", False), ("prepare", True)])
        entry = self.entries()[0]
        self.assertEqual((entry["status"], entry["step"]), ("failed", "prepare"))
        self.assertIn("did not complete", entry["reason"])

    #: `sd-ship`'s answer when the hub dropped its session or refused its build (sd:3239).
    HUB_FAULT = {"ok": False, "phase": "prepare", "error": "the sd hub at hub.example.test:8769 is unreachable: "
                 "[Errno 32] Broken pipe", "workflow": {"blocker": {"code": "hub_unavailable", "retryable": True}}}

    #: `sd-ship`'s answer to a prepare whose review planning failed before it reserved a pass (sd:3478).
    NO_PLAN = {"ok": False, "phase": "prepare", "passes_spent": 0,
               "error": "local review emitted no valid timing plan; no provider pass was reserved",
               "workflow": {"blocker": {"code": "timing_plan_invalid", "retryable": True}}}

    def test_a_retryable_refusal_that_spent_no_pass_is_put_back_and_the_next_run_ships_it(self) -> None:
        """sd:3478. Five entries failed on this refusal in 10 to 13 s each; seven retries by hand shipped them."""
        sd_lane.enqueue_entry(self.worktree("topic"), 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        sd_lane.enqueue_entry(self.worktree("second"), 2, "fix: two", self.body, self.environ, manual=True, claim="deliver")
        self.answers[(1, "prepare")] = self.NO_PLAN
        answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual([(c[2], c[4]) for c in self.calls], [("prepare", "1")])
        self.assertIn("sd:1", answer["stopped"])
        one, two = self.entries()
        self.assertEqual((one["status"], one["retryable_retries"], one["retryable_fault"]["step"], two["status"]),
                         ("pending", 1, "prepare", "pending"))
        self.assertIn("timing plan", one["retryable_fault"]["reason"])
        self.assertNotIn("hub_retries", one)
        del self.answers[(1, "prepare")]
        self.calls.clear()
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual([(c[2], c[4]) for c in self.calls],
                         [("prepare", "1"), ("merge", "1"), ("prepare", "2"), ("merge", "2")])
        self.assertEqual([entry["status"] for entry in self.entries()], ["merged", "merged"])

    def test_a_retryable_refusal_fails_the_entry_on_its_second_time(self) -> None:
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        self.answers[(1, "prepare")] = self.NO_PLAN
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        entry = self.entries()[0]
        self.assertEqual((entry["status"], entry["step"], entry["retryable_retries"], len(self.calls)),
                         ("failed", "prepare", sd_lane.RETRYABLE_RETRIES, sd_lane.RETRYABLE_RETRIES + 1))
        self.assertIn("timing plan", entry["reason"])

    def test_a_landed_train_refusal_past_its_retries_is_held_not_failed(self) -> None:
        """Lane review of sd:9923: prepare's `train_landed` refusal spent the one retry and failed a member
        whose train main already holds; it waits held until GitHub confirms or an operator releases it."""
        for item, code in enumerate(("train_landed", "train_unread"), start=1):  # unread: review of sd:9923
            with self.subTest(code=code):
                # The held entry stays live, so each subtest queues its own branch (sd:11087).
                tree = self.feature if item == 1 else self.worktree(f"feature-{item}")
                sd_lane.enqueue_entry(tree, item, "fix: one", self.body, self.environ, manual=True,
                                      claim="deliver")
                self.answers[(item, "prepare")] = {"ok": False, "phase": "prepare", "passes_spent": 0,
                                                   "error": "this member's train may be in origin/main",
                                                   "workflow": {"blocker": {"code": code, "retryable": True}}}
                self.calls.clear()
                sd_lane.run_lane(self.repo, self.environ, self.ship)
                sd_lane.run_lane(self.repo, self.environ, self.ship)
                entry = self.entries()[-1]
                self.assertEqual((entry["status"], entry.get("held"), entry["retryable_fault"]["step"]),
                                 ("pending", True, "prepare"))
                sd_lane.run_lane(self.repo, self.environ, self.ship)
                self.assertEqual(len(self.calls), sd_lane.RETRYABLE_RETRIES + 1)  # held: no run claims it again

    def test_a_refusal_that_spent_a_pass_or_does_not_say_or_is_not_retryable_fails_at_once(self) -> None:
        """sd:3478. An unknown spend is not "none"; a failed gate is not run again unasked."""
        blocker = self.NO_PLAN["workflow"]["blocker"]
        cases = {"spent": {"passes_spent": 1}, "unsaid": {"passes_spent": None}, "true": {"passes_spent": True},
                 "text": {"passes_spent": "0"},
                 "not retryable": {"workflow": {"blocker": {**blocker, "retryable": False}}},
                 "gate": {"workflow": {"blocker": {**blocker, "code": "gate_failed"}}}}
        for item, (case, change) in enumerate(cases.items(), start=1):
            with self.subTest(case=case):
                answer = {key: value for key, value in {**self.NO_PLAN, **change}.items() if value is not None}
                sd_lane.enqueue_entry(self.feature, item, "fix: one", self.body, self.environ, manual=True, claim="deliver")
                self.answers[(item, "prepare")] = answer
                self.calls.clear()
                sd_lane.run_lane(self.repo, self.environ, self.ship)
                entry = self.entries()[-1]
                self.assertEqual((entry["status"], "retryable_retries" in entry, len(self.calls)), ("failed", False, 1))

    def test_a_hub_fault_puts_the_entry_back_and_the_next_run_ships_it(self) -> None:
        """sd:3239. A hub upgrade broke prepare's session; the entry failed as a policy block and was lost."""
        tree = self.worktree("topic")
        sd_lane.enqueue_entry(tree, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        sd_lane.enqueue_entry(self.worktree("second"), 2, "fix: two", self.body, self.environ, manual=True, claim="deliver")
        self.answers[(1, "prepare")] = self.HUB_FAULT
        answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        # The run stops: the hub is mid-upgrade, and the next entry would meet it too.
        self.assertEqual([(c[2], c[4]) for c in self.calls], [("prepare", "1")])
        self.assertIn("sd:1", answer["stopped"])
        one, two = self.entries()
        self.assertEqual((one["status"], one["hub_retries"], one["hub_fault"]["step"], two["status"]),
                         ("pending", 1, "prepare", "pending"))
        self.assertIn("Broken pipe", one["hub_fault"]["reason"])
        self.assertNotIn("step", one)
        self.assertNotIn("holder", one)
        del self.answers[(1, "prepare")]
        self.calls.clear()
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        # No --retry-review: a review that cleared before the fault is the receipt prepare reuses at this head.
        self.assertEqual([(c[2], c[4], "--retry-review" in c) for c in self.calls],
                         [("prepare", "1", False), ("merge", "1", False), ("prepare", "2", False), ("merge", "2", False)])
        self.assertEqual([entry["status"] for entry in self.entries()], ["merged", "merged"])

    def test_a_failed_entry_keeps_the_failing_test_its_refusal_names(self) -> None:
        """sd:3476. The reason was cut at 600 characters, before the gate refusal's failing lines."""
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        error = ("the repository gate failed after the review cleared: sd-check fail (check fail: suite leg-shared)\n"
                 "check (exit 2): whole output: " + "/tmp/" + "o" * 700 + ".log\nfailing: FAIL: test_sd3476_marker")
        self.answers[(1, "prepare")] = {"ok": False, "phase": "reviewed", "error": error}
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        entry = self.entries()[0]
        self.assertEqual(entry["status"], "failed")
        self.assertIn("failing: FAIL: test_sd3476_marker", entry["reason"])

    def test_a_database_older_than_the_library_stops_the_run_and_fails_nothing(self) -> None:
        """sd:3475. On 2026-10-10 a pack landing built the library for schema 25 over a database at 24,
        and the runner failed four entries in turn, each in no time, before anyone migrated."""
        from sd_db.errors import SchemaTooOld
        sd_lane.enqueue_entry(self.worktree("topic"), 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        sd_lane.enqueue_entry(self.worktree("second"), 2, "fix: two", self.body, self.environ, manual=True, claim="deliver")
        self.answers[(1, "prepare")] = sd_lane.sd_ship_workflow.failure("prepare", SchemaTooOld(24, 25))
        answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual([(c[2], c[4]) for c in self.calls], [("prepare", "1")])
        self.assertIn("sd:1", answer["stopped"])
        one, two = self.entries()
        self.assertEqual((one["status"], one["hub_retries"], two["status"]), ("pending", 1, "pending"))
        self.assertIn("migrate", one["hub_fault"]["reason"])

    def test_a_hub_fault_in_the_merge_is_retried_too(self) -> None:
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        self.answers[(1, "merge")] = {**self.HUB_FAULT, "phase": "merge"}
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        entry = self.entries()[0]
        self.assertEqual((entry["status"], entry["hub_fault"]["step"], entry["hub_retries"]), ("pending", "merge", 1))
        del self.answers[(1, "merge")]
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual((self.entries()[0]["status"], [c[2] for c in self.calls]),
                         ("merged", ["prepare", "merge", "prepare", "merge"]))

    def test_the_retry_starts_from_prepares_catch_up_merge_and_not_from_a_builder_commit(self) -> None:
        """The catch-up moved HEAD past the queued head; a commit of the builder's still skips the entry.

        Failure table, put-back (sd:3283): the catch-up is only in the worktree, so `expected_head` stays at
        the published head, and this host's worktree rule accepts the catch-up. Pushed, the entry moves to it.
        A retryable refusal's put-back takes the same path (sd:3478).
        """
        for builder, pushed, fault in ((False, False, "hub"), (True, False, "hub"), (False, True, "hub"),
                                       (False, False, "retryable"), (False, True, "retryable")):
            with self.subTest(builder=builder, pushed=pushed, fault=fault):
                name = f"topic-{builder}-{pushed}-{fault}"
                tree = self.worktree(name)
                queued = sd_lane.enqueue_entry(tree, 1, "fix: one", self.body, self.environ, manual=True,
                                               claim="deliver")["expected_head"]
                git(self.repo, "commit", "-q", "--allow-empty", "-m", "base moved")
                git(self.repo, "push", "-q", "origin", "main")  # prepare merges `origin/<default>`

                def catch_up_then_fault(argv: list[str], log: pathlib.Path, tree: pathlib.Path = tree,
                                        name: str = name, pushed: bool = pushed, fault: str = fault) -> dict:
                    git(tree, "merge", "-q", "--no-ff", "-m", "Merge origin/main", "main")
                    if pushed:
                        git(tree, "push", "-q", "origin", f"HEAD:refs/heads/{name}")
                    self.ship(argv, log)
                    return self.HUB_FAULT if fault == "hub" else self.NO_PLAN
                sd_lane.run_lane(self.repo, self.environ, catch_up_then_fault)
                caught_up = git(tree, "rev-parse", "HEAD")
                self.assertEqual((self.entries()[-1]["status"], self.entries()[-1]["expected_head"]),
                                 ("pending", caught_up if pushed else queued))
                if builder:
                    git(tree, "commit", "-q", "--allow-empty", "-m", "the builder's")
                sd_lane.run_lane(self.repo, self.environ, self.ship)
                self.assertEqual(self.entries()[-1]["status"], "skipped" if builder else "merged")

    def test_a_hub_that_keeps_failing_holds_the_entry_after_its_retries(self) -> None:
        """sd:4184. A hub fault is never the entry's: past its retries it waits, held, instead of failing."""
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        self.answers[(1, "prepare")] = self.HUB_FAULT
        for _ in range(sd_lane.HUB_RETRIES):
            sd_lane.run_lane(self.repo, self.environ, self.ship)
            self.assertEqual((self.entries()[0]["status"], self.entries()[0].get("held")), ("pending", None))
        answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertIn("held", answer["stopped"])
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        entry = self.entries()[0]
        self.assertEqual((entry["status"], entry["held"], entry["hub_retries"], len(self.calls)),
                         ("pending", True, sd_lane.HUB_RETRIES + 1, sd_lane.HUB_RETRIES + 1))
        self.assertIn("Broken pipe", entry["hub_fault"]["reason"])
        del self.answers[(1, "prepare")]
        sd_lane.set_hold(self.repo, 1, self.environ, held=False)
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual(self.entries()[0]["status"], "merged")

    def test_the_whole_prepare_output_is_kept(self) -> None:
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, claim="deliver")
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        log = pathlib.Path(self.entries()[0]["prepare_log"])
        self.assertEqual(log.read_text(encoding="utf-8"), "whole output " * 1000)
        self.assertEqual(log.parent, self.root / "pack/lane/logs")

    def test_a_second_runner_exits_at_once_instead_of_waiting(self) -> None:
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, claim="deliver")
        lock = self.store().lock_file
        lock.parent.mkdir(parents=True, exist_ok=True)
        with open(lock, "a", encoding="utf-8") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            started = time.monotonic()
            answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertLess(time.monotonic() - started, 5)
        self.assertIn("another runner holds", answer["busy"])
        self.assertEqual((self.calls, self.entries()[0]["status"]), ([], "pending"))

    def test_a_lane_that_starts_after_the_scan_runs_nothing_until_the_move_ends(self) -> None:
        """sd:3273 review 1: a lane queued after `other_lanes_idle` scanned, with no runner lock yet, waits."""
        with sd_lane.other_lanes_idle(self.root) as busy:
            self.assertIsNone(busy)
            sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, claim="deliver")
            lock = sd_lane.queue_path(self.repo, self.environ).parent / "runner.lock"
            self.assertFalse(lock.exists(), "the lane already had a runner lock for the scan to find")
            started = time.monotonic()
            answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertLess(time.monotonic() - started, 5)
        self.assertIn("the tools this lane runs are moving", answer.get("busy", ""))
        self.assertEqual((self.calls, self.entries()[0]["status"]), ([], "pending"))
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual(([call[4] for call in self.calls], self.entries()[0]["status"]), (["1"], "prepared"))

    def test_a_run_past_its_budget_starts_no_new_entry_and_leaves_the_rest_pending(self) -> None:
        """sd:3287: the job limit TERMed a runner mid `make check`; an entry started in budget still finishes."""
        for item in (1, 2, 3):
            sd_lane.enqueue_entry(self.worktree(f"b{item}"), item, f"fix: {item}", self.body, self.environ, claim="deliver")
        now = [0.0]

        def slow(argv: list[str], log: pathlib.Path) -> dict:
            now[0] += 30 * 60  # one entry on a busy lane
            return self.ship(argv, log)

        with patch_family(sd_lane, "clock", lambda: now[0]):
            answer = sd_lane.run_lane(self.repo, self.environ, slow)
            self.assertEqual([call[4] for call in self.calls], ["1", "2"])
            self.assertEqual([row["status"] for row in self.entries()], ["prepared", "prepared", "pending"])
            self.assertIn("budget", answer["stopped"])
            spent = sd_lane.run_lane(self.repo, self.environ, slow, deadline=now[0])
        self.assertEqual((spent["ran"], len(self.calls)), ([], 2), "a hosted run's later lane started an entry")
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual([row["status"] for row in self.entries()], ["prepared"] * 3)

    def test_a_run_reads_its_budget_from_the_environment_it_was_given(self) -> None:
        """Lead review of sd:12683: `run_lane` read `sd.gate_check_seconds` from the process's own config, not the
        environment it was given. At 9000 s there the budget is 600 s, so a 30-minute entry leaves room for one."""
        config = sd_lane.sd_lib.machine_config_path(self.environ)
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(json.dumps({"config": {"sd": {"gate_check_seconds": "9000"}}}))
        for item in (1, 2):
            sd_lane.enqueue_entry(self.worktree(f"b{item}"), item, f"fix: {item}", self.body, self.environ, claim="deliver")
        now = [0.0]

        def slow(argv: list[str], log: pathlib.Path) -> dict:
            now[0] += 30 * 60
            return self.ship(argv, log)

        with patch_family(sd_lane, "clock", lambda: now[0]):
            sd_lane.run_lane(self.repo, self.environ, slow)
        self.assertEqual([call[4] for call in self.calls], ["1"])

    def test_a_refresh_waiting_during_an_entry_gets_the_lock_before_the_next(self) -> None:
        """sd:11207: a busy lane kept runner.lock across entries, so a waiting refresh timed out twice."""
        for item in (1, 2):
            sd_lane.enqueue_entry(self.worktree(f"b{item}"), item, f"fix: {item}", self.body, self.environ, claim="deliver")
        self.root.mkdir(parents=True, exist_ok=True)
        refresh = open(self.root / "refresh.lock", "a", encoding="utf-8")
        self.addCleanup(refresh.close)

        def refresh_starts(argv: list[str], log: pathlib.Path) -> dict:
            fcntl.flock(refresh, fcntl.LOCK_EX | fcntl.LOCK_NB)  # the drain holds it, then waits for runner locks
            return self.ship(argv, log)

        answer = sd_lane.run_lane(self.repo, self.environ, refresh_starts)
        self.assertEqual([row["status"] for row in self.entries()], ["prepared", "pending"])
        self.assertIn("a refresh waits for the lanes", answer["stopped"])
        with open(self.store().lock_file, "a", encoding="utf-8") as runner:  # the drain's next step
            fcntl.flock(runner, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(refresh, fcntl.LOCK_UN)
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual([row["status"] for row in self.entries()], ["prepared", "prepared"])

    def test_a_claim_leases_one_prepare_and_renews_it_before_the_retry(self) -> None:
        """sd:3481. A claim leased two prepares, 14 hours, so a dead satellite runner held its lane most of a day."""
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, claim="deliver")
        leases: list[float] = []

        def incomplete_once(argv: list[str], log: pathlib.Path) -> dict:
            [row] = self.entries()
            leases.append(calendar.timegm(time.strptime(row["lease_until"], "%Y-%m-%dT%H:%M:%SZ")) - time.time())
            sd_lane.update(self.store(), lambda rows: rows[0].update(lease_until="2020-01-01T00:00:00Z"))
            self.ship(argv, log)
            if "--retry-review" in argv:
                return {"ok": True, "phase": "ready_to_send", "head": "head-1"}
            return {"ok": False, "error": "incomplete", "workflow": {"blocker": {"code": "review_incomplete"}}}
        sd_lane.run_lane(self.repo, self.environ, incomplete_once)
        self.assertEqual(len(leases), 2)
        for lease in leases:  # the retry's prepare runs under a renewed lease, not the old one
            self.assertGreater(lease, sd_lane.sd_lib.GATE_SLOT_SECONDS)
            self.assertLess(lease, 8 * 3600)

    def test_a_claim_released_before_the_retry_starts_no_second_prepare(self) -> None:
        """sd:3481, the renew step: a claim lost before the --retry-review prepare stops the run there."""
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, claim="deliver")

        def released_then_incomplete(argv: list[str], log: pathlib.Path) -> dict:
            sd_lane.update(self.store(), lambda rows: rows[0]["holder"].update(token="released"))
            self.ship(argv, log)
            return {"ok": False, "error": "incomplete", "workflow": {"blocker": {"code": "review_incomplete"}}}
        answer = sd_lane.run_lane(self.repo, self.environ, released_then_incomplete)
        self.assertEqual([("--retry-review" in call) for call in self.calls], [False])
        self.assertIn("reclaimed or released", answer["stopped"])

    def test_a_loaded_machine_claims_and_its_gate_waits_in_the_slot_queue(self) -> None:
        """pack sd:7412. The claim-time load stop idled the pack lane 25.6 h in a week while builders took the slots;
        the gate queue's own load rule, in ticket order, is the one bound now."""
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, claim="deliver")
        environ = {**self.environ, "SD_GATE_LOAD_MAX": "8"}
        with mock.patch.object(sd_lane.os, "getloadavg", lambda: (99.0, 99.0, 99.0)):
            answer = sd_lane.run_lane(self.repo, environ, self.ship)
        self.assertEqual(([c[2] for c in self.calls], [row["status"] for row in self.entries()]),
                         (["prepare"], ["prepared"]), answer.get("stopped"))
        with mock.patch.object(sd_lane.os, "getloadavg", side_effect=OSError("no load")):
            sd_lane.enqueue_entry(self.worktree("second"), 2, "fix: two", self.body, self.environ, claim="deliver")
            sd_lane.run_lane(self.repo, environ, self.ship)
        self.assertEqual([row["status"] for row in self.entries()], ["prepared", "prepared"])

    def test_a_second_lane_starts_under_a_load_the_cpu_does_not_carry(self) -> None:
        """sd:9946: load5 277-458 with the CPU 37% idle stopped every lane start."""
        import sd_gate_slots  # noqa: PLC0415 -- as load_stop imports it
        environ = {**self.environ, "SD_GATE_LOAD_MAX": "24"}
        with mock.patch.object(sd_lane.os, "getloadavg", lambda: (300.0, 300.0, 300.0)), \
                mock.patch.object(sd_gate_slots.os, "cpu_count", lambda: 16):
            now = [1_000_000.0]
            idle = [lambda: int(now[0] * 37)]  # 63% busy
            with mock.patch.object(sd_gate_slots, "cpu_ticks", lambda: (idle[0](), int(now[0] * 100))), \
                    mock.patch.object(sd_lane.time, "time", lambda: now[0]):
                self.assertIn("load5 300.0", sd_lane.load_stop(environ) or "", "one probe")
                now[0] += 300
                self.assertIsNone(sd_lane.load_stop(environ), "a probe five minutes later")
                since, base = now[0], idle[0]()
                idle[0] = lambda: base + int((now[0] - since) * 5)  # 95% busy from here
                now[0] += 300
                self.assertIn("load5 300.0", sd_lane.load_stop(environ) or "", "95% busy")
            with mock.patch.object(sd_gate_slots, "cpu_ticks", lambda: None):
                self.assertIn("load5 300.0", sd_lane.load_stop(environ) or "", "unread ticks")

    def test_prepare_waits_for_a_slot_no_longer_than_the_runs_budget(self) -> None:
        """pack sd:7412, failure table row 2: an unbounded slot wait ran into the job's TERM, which spends a reclaim."""
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, claim="deliver")
        now = [1000.0]
        with patch_family(sd_lane, "clock", lambda: now[0]):
            sd_lane.run_lane(self.repo, self.environ, self.ship, deadline=1000.0 + 600.5)
        prepare = self.calls[0]
        self.assertEqual(prepare[prepare.index("--slot-timeout") + 1], "600")
        self.calls.clear()
        sd_lane.enqueue_entry(self.worktree("second"), 2, "fix: two", self.body, self.environ, claim="deliver")
        sd_lane.run_lane(self.repo, self.environ, self.ship, deadline=float("inf"))
        prepare = self.calls[0]
        self.assertEqual(prepare[prepare.index("--slot-timeout") + 1], str(sd_lane.sd_lib.GATE_SLOT_SECONDS))

    #: `sd-ship`'s answer when the gate's slot wait ran out at the bound the lane gave it (pack sd:7412): the review
    #: cleared and its pass is kept, so the answer says one pass was spent.
    SLOT_WAIT = {"ok": False, "phase": "prepare", "passes_spent": 1,
                 "error": "the repository gate failed after the review cleared; the review pass is kept: "
                          "no gate slot came free within 600s",
                 "workflow": {"blocker": {"code": "gate_slot_wait", "retryable": True}}}

    def test_a_slot_wait_that_ran_out_puts_the_entry_back_and_spends_no_retry_or_reclaim(self) -> None:
        """pack sd:7412, failure table row 2: no gate ran, so the entry is not failed; the kept review serves the
        next prepare, and every run under load puts it back again, in its place."""
        sd_lane.enqueue_entry(self.worktree("topic"), 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        sd_lane.enqueue_entry(self.worktree("second"), 2, "fix: two", self.body, self.environ, manual=True, claim="deliver")
        self.answers[(1, "prepare")] = self.SLOT_WAIT
        for waits in (1, 2):
            answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
            self.assertIn("sd:1", answer["stopped"])
            self.assertIn("gate slot", answer["stopped"])
            one, two = self.entries()
            self.assertEqual((one["status"], one["slot_waits"], one["slot_wait"]["step"], two["status"]),
                             ("pending", waits, "prepare", "pending"))
            for spent in ("reclaims", "retryable_retries", "hub_retries"):
                self.assertNotIn(spent, one)
        self.assertEqual([(c[2], c[4]) for c in self.calls], [("prepare", "1"), ("prepare", "1")])
        del self.answers[(1, "prepare")]
        self.calls.clear()
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual([(c[2], c[4]) for c in self.calls],
                         [("prepare", "1"), ("merge", "1"), ("prepare", "2"), ("merge", "2")])
        self.assertEqual([entry["status"] for entry in self.entries()], ["merged", "merged"])

    def test_a_row_with_slot_waits_claims_and_merges(self) -> None:
        """pack sd:7412, failure table row 5: a row this version put back carries `slot_waits`; a runner of either
        version, a rollback included, claims it as any pending row (this test passes on the older runner too)."""
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        sd_lane.update(self.store(), lambda rows: rows[0].update(
            slot_waits=3, slot_wait={"step": "prepare", "reason": "no gate slot came free within 600s",
                                     "at": "2026-11-03T00:00:00Z"}))
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual(self.entries()[0]["status"], "merged")

    def test_a_frozen_repository_claims_no_entry_until_the_window_ends(self) -> None:
        """sd:6879. A freeze window holds the lane: every entry stays pending, and a lift lets the run take them."""
        import sd_db
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, claim="deliver")
        connection = sd_db.connect(home=self.tmp)
        try:
            sd_db.set_freeze(connection, self.store().repository, "2099-01-01T00:00:00Z", "release",
                         now="2098-12-31T00:00:00Z")
        finally:
            connection.close()
        answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual((self.calls, [row["status"] for row in self.entries()]), ([], ["pending"]))
        self.assertIn("is frozen until 2099-01-01T00:00:00+00:00: release", answer["stopped"])
        connection = sd_db.connect(home=self.tmp)
        try:
            sd_db.set_freeze(connection, self.store().repository, None)
        finally:
            connection.close()
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual([row["status"] for row in self.entries()], ["prepared"])

    def test_a_freeze_except_one_item_claims_that_item_alone_until_it_merges(self) -> None:
        """sd:13166: frozen except item 1, the runner claims 1 alone, though 2 was queued first and 3 comes after;
        with 1 not pending it claims nothing. Once 1 merges the window ends, and 2 then 3 run in order. The
        verified merge ends it, as `sd-ship merge` does; the lane's merged row alone ends nothing."""
        import sd_db
        from sd_db.ship import delivery_key
        from sd_db.writes import end_freeze_after_merge, now

        def lifting(argv: list[str], log: pathlib.Path) -> dict:
            answer = self.ship(argv, log)
            if (argv[2], argv[argv.index("--item") + 1]) == ("merge", "1"):
                connection = sd_db.connect(home=self.tmp)
                try:
                    sd_db.record_state(connection, "verified", key=delivery_key(1, answer["merge_commit"]), body={})
                    end_freeze_after_merge(connection, self.store().repository, 1, answer["merge_commit"], now())
                finally:
                    connection.close()
            return answer
        sd_lane.enqueue_entry(self.worktree("second"), 2, "fix: two", self.body, self.environ, manual=True,
                              claim="deliver")
        connection = sd_db.connect(home=self.tmp)
        try:
            sd_db.set_freeze(connection, self.store().repository, "2099-01-01T00:00:00Z", "paid round",
                             now="2098-12-31T00:00:00Z", except_item=1)
        finally:
            connection.close()
        answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual((self.calls, [row["status"] for row in self.entries()]), ([], ["pending"]))
        self.assertIn("except sd:1", answer["stopped"])
        sd_lane.enqueue_entry(self.worktree("topic"), 1, "fix: one", self.body, self.environ, manual=True,
                              claim="deliver")
        sd_lane.enqueue_entry(self.worktree("third"), 3, "fix: three", self.body, self.environ, manual=True,
                              claim="deliver")
        sd_lane.run_lane(self.repo, self.environ, lifting)
        self.assertEqual([(c[2], c[4]) for c in self.calls],
                         [("prepare", "1"), ("merge", "1"), ("prepare", "2"), ("merge", "2"),
                          ("prepare", "3"), ("merge", "3")])

    def test_a_merged_lane_row_alone_ends_no_freeze(self) -> None:
        """Review advisory of sd:12628. The lane writes its merged row when it finishes, which can be after a
        window that excepts the item was set over a merge verified before it. No verified merge inside the
        window lifted it here, so the row ends nothing: 2 stays pending."""
        import sd_db
        sd_lane.enqueue_entry(self.worktree("topic"), 1, "fix: one", self.body, self.environ, manual=True,
                              claim="deliver")
        sd_lane.enqueue_entry(self.worktree("second"), 2, "fix: two", self.body, self.environ, manual=True,
                              claim="deliver")
        connection = sd_db.connect(home=self.tmp)
        try:
            sd_db.set_freeze(connection, self.store().repository, "2099-01-01T00:00:00Z", "paid round",
                             now="2098-12-31T00:00:00Z", except_item=1)
        finally:
            connection.close()
        answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual(([(c[2], c[4]) for c in self.calls], [row["status"] for row in self.entries()]),
                         ([("prepare", "1"), ("merge", "1")], ["merged", "pending"]))
        self.assertIn("except sd:1", answer["stopped"])

    def test_a_later_row_of_an_entry_merged_before_the_freeze_releases_nothing(self) -> None:
        """Lane review of sd:13166. Item 1's first slice merged, then a freeze excepts 1 for its next slice. A later
        row of the merged entry (its release, its post-merge) must not end the window: 2 stays pending."""
        import sd_db
        sd_lane.enqueue_entry(self.worktree("topic"), 1, "fix: one", self.body, self.environ, manual=True,
                              claim="deliver")
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual([row["status"] for row in self.entries()], ["merged"])
        connection = sd_db.connect(home=self.tmp)
        try:
            sd_db.set_freeze(connection, self.store().repository, "2099-01-01T00:00:00Z", "next slice",
                             now="2098-12-31T00:00:00Z", except_item=1)
        finally:
            connection.close()
        sd_lane.update(self.store(), lambda rows: rows[0].update(release="done"))
        sd_lane.enqueue_entry(self.worktree("second"), 2, "fix: two", self.body, self.environ, manual=True,
                              claim="deliver")
        calls = len(self.calls)
        answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual((self.calls[calls:], [row["status"] for row in self.entries()]), ([], ["merged", "pending"]))
        self.assertIn("except sd:1", answer["stopped"])

    def left_running(self, pid: int | None, step: str = "prepare") -> None:
        """Item 1 claimed by the runner `pid` and never finished, as a killed runner leaves it (sd:2821)."""
        if not self.entries():
            sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, claim="deliver")

        def claimed(entries: list[dict]) -> None:
            entries[0].update(status="running", step=step, holder={"host": sd_lane.this_host(), "pid": pid, "token": "t"})
        sd_lane.update(self.store(), claimed)

    def dead_pid(self) -> int:
        runner = subprocess.Popen([sys.executable, "-c", ""])
        runner.wait()
        return runner.pid

    def test_a_running_entry_whose_runner_died_mid_merge_is_failed_and_the_queue_goes_on(self) -> None:
        """Failure table, merge: the runner dies mid-merge; a merge may have landed, so reclaim fails it (sd:3282)."""
        pid = self.dead_pid()
        self.left_running(pid, step="merge")
        sd_lane.enqueue_entry(self.worktree("second"), 2, "fix: two", self.body, self.environ, claim="deliver")
        answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual(answer["reclaimed"], [{"item": 1, "runner_pid": pid, "step": "merge", "status": "failed"}])
        first, second = self.entries()
        self.assertEqual((first["status"], first["step"], first["reclaimed_by"]), ("failed", "runner", os.getpid()))
        self.assertIn(f"runner pid {pid} died", first["reason"])
        self.assertEqual(([call[4] for call in self.calls], second["status"]), (["2"], "prepared"))
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, claim="deliver")  # no longer refused

    def test_a_running_entry_whose_runner_may_live_is_kept(self) -> None:
        for pid in (os.getpid(), None, 1):  # alive, unreadable, and a pid this user may not signal
            with self.subTest(pid=pid):
                self.left_running(pid)
                answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
                self.assertNotIn("reclaimed", answer)
                self.assertEqual((self.calls, self.entries()[0]["status"]), ([], "running"))

    def test_a_running_entry_is_kept_while_another_runner_holds_the_lock(self) -> None:
        self.left_running(self.dead_pid())
        lock = self.store().lock_file
        lock.parent.mkdir(parents=True, exist_ok=True)
        with open(lock, "a", encoding="utf-8") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertIn("another runner holds", answer["busy"])
        self.assertEqual(self.entries()[0]["status"], "running")

    def test_an_entry_queued_while_the_runner_works_is_run_too(self) -> None:
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, claim="deliver")
        second = self.worktree("second")
        ship = self.ship

        def enqueue_during(argv: list[str], log: pathlib.Path) -> dict:
            if not any(entry["item"] == 2 for entry in self.entries()):
                sd_lane.enqueue_entry(second, 2, "fix: two", self.body, self.environ, claim="deliver")
            return ship(argv, log)
        sd_lane.run_lane(self.repo, self.environ, enqueue_during)
        self.assertEqual([entry["status"] for entry in self.entries()], ["prepared", "prepared"])


class Reorder(Lane):
    """sd:2584: the runner reads the queue's top before each item, and the verbs reorder it."""

    def queue(self, *items: int, manual: bool = False) -> None:
        for item in items:
            sd_lane.enqueue_entry(self.worktree(f"t{item}"), item, f"fix: t{item}", self.body, self.environ,
                                  manual=manual, claim="deliver")

    def items_run(self) -> list[int]:
        return [int(c[c.index("--item") + 1]) for c in self.calls if c[2] == "prepare"]

    def pending(self) -> list[int]:
        return [row["item"] for row in self.entries() if row["status"] == "pending"]

    def test_a_move_while_the_first_merges_runs_the_moved_item_second_and_a_hold_skips(self) -> None:
        self.queue(1, 2, 3, 4, manual=True)
        sd_lane.set_hold(self.repo, 2, self.environ, held=True)
        ship = self.ship

        def move_during_the_first_merge(argv: list[str], log: pathlib.Path) -> dict:
            if argv[2] == "merge" and argv[argv.index("--item") + 1] == "1":
                sd_lane.move(self.repo, 4, "top", self.environ)
            return ship(argv, log)
        sd_lane.run_lane(self.repo, self.environ, move_during_the_first_merge)
        self.assertEqual((self.items_run(), self.pending()), ([1, 4, 3], [2]))
        sd_lane.set_hold(self.repo, 2, self.environ, held=False)
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual(self.items_run(), [1, 4, 3, 2])

    def test_up_down_and_a_position_move_among_pending_entries_only(self) -> None:
        self.queue(1, 2, 3, 4)
        sd_lane.cancel(self.repo, 1, self.environ)
        self.assertEqual(sd_lane.move(self.repo, 4, "up", self.environ)["pending"], [2, 4, 3])
        self.assertEqual(sd_lane.move(self.repo, 2, "down", self.environ)["pending"], [4, 2, 3])
        self.assertEqual(sd_lane.move(self.repo, 3, "1", self.environ)["pending"], [3, 4, 2])
        self.assertEqual(sd_lane.move(self.repo, 3, "9", self.environ)["pending"], [4, 2, 3])
        self.assertEqual(sd_lane.move(self.repo, 4, "up", self.environ)["pending"], [4, 2, 3])
        # The cancelled entry keeps its place in the history at the front.
        self.assertEqual([row["item"] for row in self.entries()], [1, 4, 2, 3])

    def test_a_running_entry_is_not_edited_and_an_absent_or_unheld_one_is_refused(self) -> None:
        self.queue(1)
        sd_lane.update(self.store(), lambda rows: rows[0].update(status="running"))
        for verb in (lambda: sd_lane.move(self.repo, 1, "top", self.environ),
                     lambda: sd_lane.set_hold(self.repo, 1, self.environ, held=True)):
            with self.assertRaisesRegex(sd_lane.LaneError, "between items"):
                verb()
        with self.assertRaisesRegex(sd_lane.LaneError, "no pending entry"):
            sd_lane.move(self.repo, 5, "top", self.environ)
        self.queue(2)
        with self.assertRaisesRegex(sd_lane.LaneError, "not held"):
            sd_lane.set_hold(self.repo, 2, self.environ, held=False)

    def test_a_position_must_be_up_down_top_or_a_positive_number(self) -> None:
        for where in ("0", "-1", "sideways"):
            with self.assertRaises(ValueError):
                sd_lane.position(where)

    def test_the_speculative_gate_skips_a_held_entry(self) -> None:
        self.queue(1, 2, 3, manual=True)
        sd_lane.set_hold(self.repo, 2, self.environ, held=True)
        sd_lane.update(self.store(), lambda rows: rows[0].update(status="running"))
        followers: list[int] = []
        with patch_family(sd_lane, "predict", lambda entry, following, deadline: followers.append(following["item"]) or
                               {"skipped": "recorded"}):
            sd_lane.speculate(self.entries()[0], self.store(), lambda *a: {})
        self.assertEqual(followers, [3])

    def test_the_verbs_reorder_through_sd_ship(self) -> None:
        self.queue(1, 2)
        env = {**os.environ, **self.environ}

        def lane(*args: str) -> dict:
            done = subprocess.run([sys.executable, str(REPO_ROOT / "bin/sd-ship"), "-C", str(self.repo), "lane", *args],
                                  env=env, capture_output=True, text=True, timeout=120)
            self.assertEqual(done.returncode, 0, done.stderr + done.stdout)
            return json.loads(done.stdout)
        self.assertEqual(lane("move", "2", "top")["pending"], [2, 1])
        self.assertTrue(lane("hold", "1")["held"])
        self.assertEqual([(row["item"], bool(row.get("held"))) for row in lane("list")["entries"]], [(2, False), (1, True)])
        self.assertFalse(lane("release", "1")["held"])

    def test_an_expected_revision_refuses_a_queue_that_changed_and_writes_nothing(self) -> None:
        """sd:2717. A caller that read the queue names its revision; a move between its read and its edit is caught."""
        self.queue(1, 2, 3)
        read = sd_lane.queue_revision(self.entries())
        self.assertEqual(sd_lane.move(self.repo, 3, "top", self.environ, expected_revision=read)["pending"], [3, 1, 2])
        before = self.entries()
        for verb in (lambda: sd_lane.move(self.repo, 2, "top", self.environ, expected_revision=read),
                     lambda: sd_lane.set_hold(self.repo, 2, self.environ, held=True, expected_revision=read)):
            with self.assertRaises(sd_lane.LaneError) as caught:
                verb()
            self.assertEqual(caught.exception.code, sd_lane.STALE_REVISION)
        self.assertEqual(self.entries(), before)
        held = sd_lane.set_hold(self.repo, 2, self.environ, held=True, expected_revision=sd_lane.queue_revision(before))
        self.assertTrue(held["held"])
        with self.assertRaises(sd_lane.LaneError) as caught:
            sd_lane.set_hold(self.repo, 2, self.environ, held=False, expected_revision=sd_lane.queue_revision(before))
        self.assertEqual((caught.exception.code, self.pending()), (sd_lane.STALE_REVISION, [3, 1, 2]))

    def test_cancel_takes_an_expected_revision_as_the_other_editors_do(self) -> None:
        """sd:3137. A cancel against a queue that changed since its read is refused with the same code."""
        self.queue(1, 2, 3)
        read = sd_lane.queue_revision(self.entries())
        sd_lane.move(self.repo, 3, "top", self.environ)
        before = self.entries()
        with self.assertRaises(sd_lane.LaneError) as caught:
            sd_lane.cancel(self.repo, 2, self.environ, expected_revision=read)
        self.assertEqual((caught.exception.code, self.entries()), (sd_lane.STALE_REVISION, before))
        cancelled = sd_lane.cancel(self.repo, 2, self.environ, expected_revision=sd_lane.queue_revision(before))
        self.assertEqual((cancelled["status"], self.pending()), ("cancelled", [3, 1]))

    def test_the_revision_is_compared_under_the_queue_lock(self) -> None:
        """A write that lands while the verb waits for the hub's write lock is caught; a check before it would miss it."""
        self.queue(1, 2)
        read = sd_lane.queue_revision(self.entries())
        refused: list[str | None] = []

        def stale_move() -> None:
            try:
                sd_lane.move(self.repo, 2, "top", self.environ, expected_revision=read)
            except sd_lane.LaneError as error:
                refused.append(error.code)
        import sd_db
        writer = sd_db.connect(home=self.tmp)
        self.addCleanup(writer.close)
        with sd_db.database.transaction(writer):  # BEGIN IMMEDIATE: the mover waits for it
            mover = threading.Thread(target=stale_move)
            mover.start()
            time.sleep(0.5)
            entries = sd_lane.stored(writer, "example/pack")
            entries[0]["position"], entries[1]["position"] = entries[1]["position"], entries[0]["position"]
            for row in entries:
                sd_lane.store(writer, "example/pack", row)
        mover.join(30)
        self.assertEqual((refused, self.pending()), ([sd_lane.STALE_REVISION], [2, 1]))

    def test_list_prints_the_revision_and_a_stale_one_exits_3_with_its_code(self) -> None:
        self.queue(1, 2)
        env = {**os.environ, **self.environ}

        def lane(*args: str) -> tuple[int, dict]:
            done = subprocess.run([sys.executable, str(REPO_ROOT / "bin/sd-ship"), "-C", str(self.repo), "lane", *args],
                                  env=env, capture_output=True, text=True, timeout=120)
            return done.returncode, json.loads(done.stdout)
        _, listed = lane("list")
        self.assertEqual(listed["revision"], sd_lane.queue_revision(listed["entries"]))
        self.assertEqual(lane("hold", "2", "--expected-revision", listed["revision"])[0], 0)
        code, refused = lane("release", "2", "--expected-revision", listed["revision"])
        self.assertEqual((code, refused["code"]), (3, sd_lane.STALE_REVISION))
        self.assertEqual(lane("move", "2", "top")[1]["pending"], [2, 1])  # unset keeps today's behaviour
        code, refused = lane("cancel", "1", "--expected-revision", listed["revision"])
        self.assertEqual((code, refused["code"]), (3, sd_lane.STALE_REVISION))
        self.assertEqual(lane("cancel", "1")[1]["status"], "cancelled")  # unset keeps today's behaviour


class Trees(Lane):
    """A bare `origin` holds main; two worktrees each add a file, and main moves after they fork."""

    def setUp(self) -> None:
        super().setUp()
        home = mock.patch.dict(os.environ, {"HOME": str(self.tmp), "XDG_CONFIG_HOME": str(self.tmp / ".config")})
        home.start()
        self.addCleanup(home.stop)
        # The tree key is the repo row's `gate_reuse` declaration (sd:5109), read in this process too. Seeded
        # under this `HOME`, so the row holds the `~/` key the lane reads: none reads the absolute form (sd:12178).
        seed_declaration(self.tmp, self.repo, "gate_reuse",
                         {"schema_version": 1, "key": "tree", "reason": "the check reads no history"})
        # The commits, pushes and two worktrees below come from one template per process, copied over the
        # `Lane` copy (pack sd:14252): `build_trees` makes them as this setUp did, sixteen git children.
        template = git_template.template(f"trees-{self.repo_name}", self.build_trees)
        for entry in template.iterdir():
            shutil.rmtree(self.tmp / entry.name, ignore_errors=True)
        git_template.copy_template(template, self.tmp)
        self.first, self.second = self.tmp / "first", self.tmp / "second"
        for tree in (self.repo, self.first, self.second):  # a copy's new inodes and times; see `copy_template`
            git(tree, "update-index", "-q", "--refresh")
        self.gates: list[tuple[pathlib.Path, str, str]] = []
        self.events = {name: threading.Event() for name in ("landed", "gated")}
        self.seen: dict[str, bool] = {}

    def build_trees(self, directory: pathlib.Path) -> None:
        """`build_lane_repositories`, then main declared and pushed, `first` and `second` forked from it, and
        main moved past them."""
        build_lane_repositories(directory, self.repo_name)
        repo = directory / self.repo_name
        self.commit_files(repo, {"declared.txt": "d\n"}, "declare")
        git(repo, "push", "-q", "origin", "main")
        git(repo, "remote", "set-head", "origin", "main")
        for name, files in (("first", {"one.txt": "1\n"}), ("second", {"two.txt": "2\n"})):
            git(repo, "worktree", "add", "-q", "-b", name, str(directory / name), "origin/main")
            self.commit_files(directory / name, files, name)
        self.commit_files(repo, {"base.txt": "b\n"}, "main moved")
        git(repo, "push", "-q", "origin", "main")

    def commit_files(self, tree: pathlib.Path, files: dict[str, str], message: str) -> None:
        for name, text in files.items():
            (tree / name).parent.mkdir(parents=True, exist_ok=True)
            (tree / name).write_text(text, encoding="utf-8")
        git(tree, "add", "-A")
        git(tree, "commit", "-q", "-m", message)

    def branch(self, name: str, files: dict[str, str]) -> pathlib.Path:
        path = self.tmp / name
        git(self.repo, "worktree", "add", "-q", "-b", name, str(path), "origin/main")
        self.commit_files(path, files, name)
        return path

    def caught_up(self, head: str, ref: str) -> str:
        """The tree `sd-ship prepare --catch-up` makes at `head` against `ref`, built apart from the lane's code."""
        scratch = self.tmp / f"scratch-{len(list(self.tmp.iterdir()))}"
        git(self.repo, "worktree", "add", "-q", "--detach", str(scratch), head)
        try:
            git(scratch, "merge", "--no-ff", "--no-edit", "-m", "catch up", ref)
            return git(scratch, "rev-parse", "HEAD^{tree}")
        finally:
            git(self.repo, "worktree", "remove", "--force", str(scratch))

    def assert_termed_run(self, gated: list[str]) -> None:
        """TERM a runner mid-prepare while a gate runs for each worktree in `gated`; each gate's group ends first."""
        marks = self.tmp / "marks"
        marks.mkdir()
        script = self.tmp / "runner.py"
        script.write_text(TERMED_RUNNER.format(bin=str(REPO_ROOT / "bin"), pack=str(REPO_ROOT / "lib" / "sd_pack")), encoding="utf-8")
        runner = subprocess.Popen([sys.executable, str(script), str(self.repo), json.dumps(self.environ), str(marks),
                                   str(len(gated))],
                                  env=dict(os.environ), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(runner.kill)

        def pid_of(name: str) -> int | None:
            text = (marks / name).read_text() if (marks / name).exists() else ""
            return int(text) if text else None
        pids: dict[str, int] = {}
        for name in [f"gate-{tree}.pid" for tree in gated] + ["prepare.pid"]:
            for _ in range(1200):  # bounded: a runner that never gets there fails on the read below
                if pid_of(name) is not None or runner.poll() is not None:
                    break
                time.sleep(0.05)
            child = pid_of(name)
            if child is None:
                self.fail(f"no {name}: {runner.stderr.read() if runner.poll() is not None else ''}")
            pids[name] = child
            self.addCleanup(end_group, child)
        runner.send_signal(signal.SIGTERM)
        _, errors = runner.communicate(timeout=60)
        self.assertEqual(runner.returncode, -signal.SIGTERM, errors)
        sent = [line.split() for line in (marks / "sent").read_text().splitlines()] if (marks / "sent").exists() else []
        gates = {str(pids[f"gate-{tree}.pid"]) for tree in gated}
        self.assertEqual({group for group, number, _ in sent[:len(gated)] if number == str(int(signal.SIGTERM))},
                         gates, "the runner did not signal every speculative gate's group first")
        ended = float((marks / "prepare-ended").read_text())
        self.assertTrue(all(float(at) < ended for _, _, at in sent[:len(gated)]), "TERM waited for prepare")
        for tree in gated:
            for _ in range(100):
                try:
                    os.kill(pids[f"gate-{tree}.pid"], 0)
                except ProcessLookupError:
                    break
                time.sleep(0.05)
            else:
                self.fail(f"the speculative gate's child for {tree} outlived the runner")


class TreesCopy(Trees):
    """pack sd:14252: the `Trees` copy's worktrees and pushes reach the copy, never the template, and stand clean."""

    def test_the_copy_reaches_its_own_repositories_and_stands_clean(self) -> None:
        template = git_template.template(f"trees-{self.repo_name}", self.build_trees)
        for tree in (self.first, self.second):
            self.assertEqual(git(tree, "rev-parse", "--path-format=absolute", "--git-common-dir"),
                             str(self.repo / ".git"))
            self.assertEqual(git(tree, "status", "--porcelain"), "")
            git(tree, "diff-index", "--quiet", "HEAD")  # raises on a tree the copy left stat-dirty
        self.assertEqual(git(self.repo, "rev-parse", "origin/main"), git(self.origin, "rev-parse", "main"))
        self.assertEqual(git(self.repo, "symbolic-ref", "refs/remotes/origin/HEAD"), "refs/remotes/origin/main")
        git(self.first, "push", "-q", "origin", "first")
        self.assertEqual(git(self.origin, "rev-parse", "first"), git(self.first, "rev-parse", "HEAD"))
        self.assertEqual(git(template / "origin.git", "branch", "--list", "first"), "")
        self.assertEqual(git(template / self.repo_name, "worktree", "list", "--porcelain").count("worktree "), 4)


class Speculation(Trees):
    """sd:2586: while one entry ships, the next one's gate runs on the predicted landing.

    The recorder lands entry 1 as GitHub's squash would: its catch-up tree as a new commit on main.
    """

    def ship(self, argv: list[str], log: pathlib.Path) -> dict:
        verb, item = argv[2], int(argv[argv.index("--item") + 1])
        if (item, verb) == (1, "merge"):
            git(self.repo, "fetch", "-q", "origin")
            tree = self.caught_up(git(self.first, "rev-parse", "HEAD"), "origin/main")
            landed = git(self.repo, "commit-tree", tree, "-p", "origin/main", "-m", "one (#1)")
            git(self.repo, "push", "-q", "origin", f"{landed}:refs/heads/main")
            self.events["landed"].set()
        if (item, verb) == (2, "prepare"):
            self.seen["gate done before prepare 2"] = self.events["gated"].is_set()
        return super().ship(argv, log)

    def gate(self, root: pathlib.Path, head: str, base: str) -> dict:
        """Still running when entry 1 lands, and ends half a second after."""
        self.gates.append((root, head, base))
        self.seen["gate ran while entry 1 shipped"] = self.events["landed"].wait(10)
        time.sleep(0.5)
        self.events["gated"].set()
        return {"status": "success", "summary": "sd-check pass (check pass)", "receipt_revision": 1}

    def queue_both(self, *, manual: bool = True) -> None:
        sd_lane.enqueue_entry(self.first, 1, "fix: one", self.body, self.environ, manual=manual, claim="deliver")
        sd_lane.enqueue_entry(self.second, 2, "fix: two", self.body, self.environ, manual=True, claim="deliver")

    def test_the_next_entry_is_gated_on_the_predicted_landing_while_this_one_ships(self) -> None:
        self.queue_both()
        fork = git(self.repo, "rev-parse", "origin/main")
        sd_lane.run_lane(self.repo, self.environ, self.ship, self.gate)
        [(root, head, base)] = self.gates
        self.assertEqual(root, self.second)
        git(self.repo, "fetch", "-q", "origin")
        landed = git(self.repo, "rev-parse", "origin/main")
        # The predicted landing is another commit than the real one, on the same base, with the same tree.
        self.assertNotEqual(base, landed)
        self.assertEqual(git(self.repo, "rev-parse", f"{base}^"), fork)
        self.assertEqual(git(self.repo, "rev-parse", f"{base}^{{tree}}"), git(self.repo, "rev-parse", "origin/main^{tree}"))
        # The gated tree is the one entry 2's catch-up makes after the real landing.
        self.assertEqual(git(self.repo, "rev-parse", f"{head}^{{tree}}"),
                         self.caught_up(git(self.second, "rev-parse", "HEAD"), "origin/main"))
        self.assertTrue(self.seen["gate ran while entry 1 shipped"])

    def test_the_next_prepare_starts_after_the_speculative_gate_ends(self) -> None:
        self.queue_both()
        sd_lane.run_lane(self.repo, self.environ, self.ship, self.gate)
        self.assertTrue(self.seen["gate done before prepare 2"])

    def test_the_next_entry_records_the_speculation(self) -> None:
        self.queue_both()
        sd_lane.run_lane(self.repo, self.environ, self.ship, self.gate)
        [(_, head, base)] = self.gates
        speculation = self.entries()[1]["speculation"]
        self.assertEqual({key: speculation[key] for key in ("after", "head", "base", "status", "receipt")},
                         {"after": 1, "head": head, "base": base, "status": "success", "receipt": "recorded"})
        self.assertIn('"status": "success"', pathlib.Path(speculation["log"]).read_text(encoding="utf-8"))

    def test_an_entry_queued_without_manual_is_not_predicted(self) -> None:
        """It stops prepared and never lands, so the next entry's gate would name a tree no prepare makes."""
        self.queue_both(manual=False)
        sd_lane.run_lane(self.repo, self.environ, super().ship, self.gate)
        self.assertEqual(self.gates, [])
        self.assertNotIn("speculation", self.entries()[1])

    def test_without_the_tree_key_nothing_is_gated(self) -> None:
        seed_declaration(self.tmp, self.repo, "gate_reuse", None)
        self.queue_both()
        sd_lane.run_lane(self.repo, self.environ, super().ship, self.gate)
        self.assertEqual(self.gates, [])
        self.assertEqual(self.entries()[1]["speculation"]["status"], "skipped")
        self.assertIn("no tree key", self.entries()[1]["speculation"]["reason"])

    def test_a_database_that_does_not_answer_gates_nothing(self) -> None:
        """sd:5109: an unread gate_reuse row is unknown, so the prediction names no key and gates nothing."""
        self.queue_both()
        unread = sd_lane.sd_lib.DatabaseUnreadable("down")
        # The base read (sd:12894) answers, so the gate_reuse read is the one that fails.
        with mock.patch.object(sd_lane.sd_lib, "repo_declaration", side_effect=unread), \
                mock.patch.object(sd_lane.sd_lib, "policy_base", return_value=None):
            sd_lane.run_lane(self.repo, self.environ, super().ship, self.gate)
        self.assertEqual(self.gates, [])
        self.assertEqual(self.entries()[1]["speculation"]["status"], "skipped")
        self.assertIn("the gate_reuse declaration cannot be read: down", self.entries()[1]["speculation"]["reason"])

    def test_a_conflict_with_the_predicted_landing_gates_nothing_and_both_entries_still_run(self) -> None:
        self.commit_files(self.second, {"one.txt": "not 1\n"}, "conflicts with first")
        worktrees = git(self.repo, "worktree", "list", "--porcelain").count("worktree ")
        self.queue_both()
        sd_lane.run_lane(self.repo, self.environ, super().ship, self.gate)
        self.assertEqual(self.gates, [])
        self.assertEqual([entry["status"] for entry in self.entries()], ["merged", "merged"])
        self.assertIn("conflicts with sd:1", self.entries()[1]["speculation"]["reason"])
        self.assertEqual(git(self.repo, "worktree", "list", "--porcelain").count("worktree "), worktrees)

    def test_a_gate_that_raises_does_not_stop_the_lane(self) -> None:
        def broken(root: pathlib.Path, head: str, base: str) -> dict:
            raise RuntimeError("the gate broke")
        self.queue_both()
        sd_lane.run_lane(self.repo, self.environ, super().ship, broken)
        self.assertEqual([entry["status"] for entry in self.entries()], ["merged", "merged"])
        self.assertEqual(self.entries()[1]["speculation"]["status"], "error")

    def test_a_satellite_entry_an_older_version_queued_is_skipped_and_never_shipped(self) -> None:
        """sd:3003. A `gate: satellite` entry the retired hand-off left names the main checkout, not its head."""
        satellite = self.tmp / "satellite"
        git(self.tmp, "clone", "-q", str(self.origin), str(satellite))
        self.commit_files(satellite, {"sat.txt": "s\n"}, "satellite")
        git(satellite, "push", "-q", "origin", "HEAD:refs/heads/sat")
        sd_lane.update(self.store(), lambda rows: rows.append({
            "id": "older", "position": 0, "worktree": str(self.repo), "item": 1, "gate": "satellite", "branch": "sat", "base": "main",
            "expected_head": git(satellite, "rev-parse", "HEAD"), "authority": "manual", "status": "pending",
            "enqueued_at": sd_lane.stamp_now(), "enqueued_on": sd_lane.this_host()}))
        sd_lane.enqueue_entry(self.second, 2, "fix: two", self.body, self.environ, manual=True, claim="deliver")
        sd_lane.run_lane(self.repo, self.environ, super().ship, lambda root, head, base: {"status": "success"})
        self.assertEqual([(entry["item"], entry["status"]) for entry in self.entries()], [(1, "skipped"), (2, "merged")])
        self.assertEqual([call[call.index("--item") + 1] for call in self.calls], ["2", "2"])

    def test_a_stopped_run_cancels_its_speculative_gate_and_frees_its_lock(self) -> None:
        """sd:3361. A run that stopped on a build refusal waited in an unbounded join for the
        speculative gate's `sd-check` child, and held its runner lock the whole time. The stop
        now ends the gate's process group and waits a bounded time for it."""
        import sd_db.database
        from sd_db import remote
        self.queue_both()
        marker = self.tmp / "gate-child.pid"
        refusing: list[bool] = []
        connect = sd_db.database.connect

        def hub(*args: Any, **kwargs: Any) -> Any:
            if refusing:
                raise remote.BuildMismatch("build", "0000aaaa", "1111bbbb")
            return connect(*args, **kwargs)

        def endless(root: pathlib.Path, head: str, base: str) -> dict:
            """A gate whose child would outlive the run by far, run as the real gate runs its `sd-check`."""
            child = f"import os, pathlib, time; pathlib.Path({str(marker)!r}).write_text(str(os.getpid())); time.sleep(60)"
            code, _, _ = sd_lane.gate_run()([sys.executable, "-c", child], dict(os.environ), root, 120)
            return {"status": "failure", "summary": f"exit {code}"}

        def prepare_then_upgrade(argv: list[str], log: pathlib.Path) -> dict:
            for _ in range(200):  # the gate's child is running before the run stops
                if marker.exists() and marker.read_text():
                    break
                time.sleep(0.05)
            self.ship(argv, log)
            refusing.append(True)
            return Runner.HUB_FAULT

        started = time.monotonic()
        with patch_family(sd_lane, "WRITE_RETRY_SECONDS", 600), patch_family(sd_lane, "WRITE_PAUSE", 30), \
                mock.patch("sd_db.database.connect", hub):
            answer = sd_lane.run_lane(self.repo, self.environ, prepare_then_upgrade, endless)
        self.assertLess(time.monotonic() - started, 30)
        self.assertIn("BuildMismatch", answer["stopped"])
        self.assertEqual(answer["speculative_gate"], "cancelled")
        with open(self.store().lock_file, "a", encoding="utf-8") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)  # free for `follow`
        with self.assertRaises(ProcessLookupError):
            os.kill(int(marker.read_text()), 0)


    def test_a_speculative_gate_still_waiting_at_the_runs_deadline_is_cancelled(self) -> None:
        """pack sd:7412, failure table row 4: with the claim-time load stop gone, a speculative gate may wait in the
        slot queue past the run's budget; the runner waited for it after the merge with no regard to the deadline."""
        self.queue_both()
        marker = self.tmp / "gate-child.pid"

        def waiting(root: pathlib.Path, head: str, base: str) -> dict:
            """A gate whose child still waits long after the run's budget, run as the real gate runs `sd-check`."""
            child = f"import os, pathlib, time; pathlib.Path({str(marker)!r}).write_text(str(os.getpid())); time.sleep(60)"
            code, _, _ = sd_lane.gate_run()([sys.executable, "-c", child], dict(os.environ), root, 120)
            return {"status": "failure", "summary": f"exit {code}"}

        def ship(argv: list[str], log: pathlib.Path) -> dict:
            for _ in range(200):  # the gate's child is running before entry 1 ships
                if marker.exists() and marker.read_text():
                    break
                time.sleep(0.05)
            return self.ship(argv, log)

        started = time.monotonic()
        answer = sd_lane.run_lane(self.repo, self.environ, ship, waiting, deadline=sd_lane.clock() + 3)
        self.assertLess(time.monotonic() - started, 30)
        self.assertEqual(answer["speculative_gate"], "cancelled")
        self.assertIn("budget", answer["stopped"])
        self.assertEqual([entry["status"] for entry in self.entries()], ["merged", "pending"])
        with self.assertRaises(ProcessLookupError):
            os.kill(int(marker.read_text()), 0)

    def test_a_sigterm_mid_prepare_ends_the_speculative_gate_first(self) -> None:
        """sd:5776. A TERMed runner ended prepare's group, then TERMed itself again with the default action,
        so `cancel_gate` never ran: the gate's `sd-check`, in a group of its own, ran on with ppid 1 and
        held its slot. A real SIGTERM now reaches the gate's group before prepare's group ends."""
        self.queue_both()
        self.assert_termed_run(["second"])
        [speculation] = [entry["speculation"] for entry in self.entries() if "speculation" in entry]
        self.assertEqual((speculation["after"], speculation["status"]), (1, "cancelled"))

    def test_an_interruption_while_the_gate_starts_still_ends_it(self) -> None:
        """sd:5776, the step between the gate's start and the runner holding it: the run's cleanup ends it."""
        self.queue_both()
        marker, started = self.tmp / "gate-child.pid", []
        start = sd_lane.SpeculativeGate.start

        def endless(root: pathlib.Path, head: str, base: str) -> dict:
            child = f"import os, pathlib, time; pathlib.Path({str(marker)!r}).write_text(str(os.getpid())); time.sleep(60)"
            code, _, _ = sd_lane.gate_run()([sys.executable, "-c", child], dict(os.environ), root, 120)
            return {"status": "failure", "summary": f"exit {code}"}

        def start_then_interrupt(gate: sd_lane.SpeculativeGate) -> None:
            start(gate)
            started.append(gate)
            for _ in range(1200):  # the gate's child runs before the interruption
                if marker.exists() and marker.read_text():
                    break
                time.sleep(0.05)
            raise KeyboardInterrupt
        with mock.patch.object(sd_lane.SpeculativeGate, "start", start_then_interrupt), \
                self.assertRaises(KeyboardInterrupt):
            sd_lane.run_lane(self.repo, self.environ, self.ship, endless)
        self.addCleanup(end_group, int(marker.read_text()))
        [gate] = started
        self.assertTrue(gate.cancelled)
        self.assertFalse(gate.is_alive())
        with self.assertRaises(ProcessLookupError):
            os.kill(int(marker.read_text()), 0)


class Train(Trees):
    """sd:9899: a train stacks up to `sd.lane_train` queued entries and gates the top on the landings below it.

    The recorder's gate fails any tree that holds `red.txt`. Speculative gates share the recorder, so a
    train gate is told by its thread.
    """

    train = 3

    def setUp(self) -> None:
        super().setUp()
        self.third = self.branch("third", {"three.txt": "3\n"})
        self.trains: list[tuple[pathlib.Path, str, str]] = []
        self.answer: dict = {}
        self.hold_train = False
        self.train_until_cancel = False
        self.events.update({name: threading.Event() for name in ("prepare 2", "train done")})

    def gate(self, root: pathlib.Path, head: str, base: str) -> dict:
        if threading.current_thread().name.startswith("sd-lane-train-"):
            self.trains.append((root, head, base))
            self.seen["prepare 1 ran beside the train gate"] = self.events["landed"].wait(10)
            if self.hold_train:  # the conflict repro: the train gate ends only once sd:2 prepares, or after 5 s
                self.seen["sd:2 prepared beside sd:3's gate"] = self.events["prepare 2"].wait(5)
                time.sleep(0.5)
                self.events["train done"].set()
            for _ in range(100) if self.train_until_cancel else ():  # a long gate: it runs until cancelled, or 5 s
                if getattr(threading.current_thread(), "cancelled", False):
                    break
                time.sleep(0.05)
        else:
            self.gates.append((root, head, base))
        red = "red.txt" in self.files(head)
        return {"status": "failed" if red else "success", "summary": "sd-check", "receipt_revision": 1,
                **self.answer}

    def ship(self, argv: list[str], log: pathlib.Path) -> dict:
        if (argv[2], argv[argv.index("--item") + 1]) == ("prepare", "1"):
            self.events["landed"].set()
        if (argv[2], argv[argv.index("--item") + 1]) == ("prepare", "2"):
            self.events["prepare 2"].set()
        if (argv[2], argv[argv.index("--item") + 1]) == ("prepare", "3"):
            self.seen["train gate done before prepare 3"] = self.events["train done"].is_set()
        return super().ship(argv, log)

    def queue_three(self) -> None:
        for item, tree in enumerate((self.first, self.second, self.third), start=1):
            sd_lane.enqueue_entry(tree, item, f"fix: {item}", self.body, self.environ, manual=True, claim="deliver")

    def files(self, head: str) -> set[str]:
        return set(git(self.repo, "ls-tree", "--name-only", head).split())

    def test_the_top_is_gated_on_the_landings_below_it_and_nothing_twice(self) -> None:
        """Review of sd:9899: the gate binds the top as its prepare will, so its receipt is the gate's own."""
        self.queue_three()
        fork = git(self.repo, "rev-parse", "origin/main")
        sd_lane.run_lane(self.repo, self.environ, self.ship, self.gate)
        [(root, head, base)] = self.trains
        self.assertEqual(root, self.third)
        self.assertLessEqual({"one.txt", "two.txt", "three.txt", "base.txt"}, self.files(head))
        self.assertEqual(git(self.repo, "rev-parse", f"{base}^^"), fork)
        # sd:2 gets its speculative gate on sd:1's landing; sd:3 is gated once, by the train.
        self.assertEqual([root for root, _, _ in self.gates], [self.second])
        entries = self.entries()
        self.assertEqual([entry["status"] for entry in entries], ["merged"] * 3)
        self.assertEqual({key: entries[2]["train"][key] for key in ("status", "after", "receipt")},
                         {"status": "success", "after": [entries[0]["id"], entries[1]["id"]], "receipt": "recorded"})
        self.assertNotIn("train", entries[0])

    def test_the_claimed_entry_prepares_beside_the_train_gate(self) -> None:
        """Review of sd:9899: the train gate held the first prepare back for a whole gate, or the budget."""
        self.queue_three()
        sd_lane.run_lane(self.repo, self.environ, self.ship, self.gate)
        self.assertTrue(self.seen["prepare 1 ran beside the train gate"])

    def test_a_pass_whose_receipt_the_gate_withheld_leaves_none(self) -> None:
        """Review of sd:9899: a cover replayed such a pass under a fresh binding and recorded it."""
        self.answer = {"receipt_revision": None, "receipt_skipped": "moved during the run: tools"}
        self.queue_three()
        sd_lane.run_lane(self.repo, self.environ, self.ship, self.gate)
        self.assertEqual(self.entries()[2]["train"]["receipt"], "moved during the run: tools")

    def test_one_red_entry_of_three_lands_the_other_two_and_reports_the_red_one(self) -> None:
        self.commit_files(self.second, {"red.txt": "r\n"}, "breaks the gate")
        self.answers[(2, "prepare")] = {"ok": False, "workflow": {"blocker": {"code": "gate_failed",
                                                                              "reason": "sd-check failed"}}}
        self.queue_three()
        sd_lane.run_lane(self.repo, self.environ, self.ship, self.gate)
        entries = self.entries()
        self.assertEqual([entry["status"] for entry in entries], ["merged", "failed", "merged"])
        self.assertIn(2, [item for item, _, _ in self.notes])

    def test_a_stack_conflict_requeues_only_the_conflicting_entry(self) -> None:
        self.commit_files(self.second, {"one.txt": "not 1\n"}, "conflicts with first")
        self.queue_three()
        sd_lane.run_lane(self.repo, self.environ, self.ship, self.gate)
        root, head, _ = self.trains[0]
        self.assertEqual(root, self.third)
        self.assertNotIn("two.txt", self.files(head))
        entries = self.entries()
        self.assertEqual(entries[1]["train"]["status"], "dropped")
        self.assertIn("it conflicts with", entries[1]["train"]["reason"])

    def test_a_dropped_entry_still_first_is_claimed_beside_the_top_gate(self) -> None:
        """Lane round 3 of sd:9899: with sd:2 dropped, sd:1's settlement waited for sd:3's gate.

        sd:3 is gated on sd:1 alone; sd:2 is the next claim, so the runner claims it at once.
        """
        self.commit_files(self.second, {"one.txt": "not 1\n"}, "conflicts with first")
        self.hold_train = True
        self.queue_three()
        sd_lane.run_lane(self.repo, self.environ, self.ship, self.gate)
        self.assertEqual(self.trains[0][0], self.third)
        self.assertTrue(self.seen["sd:2 prepared beside sd:3's gate"])

    def test_a_merge_outside_the_train_chain_cancels_its_gate(self) -> None:
        """Review of sd:9899: sd:3 gated on sd:1 alone ran on after the dropped sd:2 merged.

        sd:3 lands on sd:2 now, so that gate predicts a landing that will not happen.
        """
        self.commit_files(self.second, {"one.txt": "not 1\n"}, "conflicts with first")
        self.train_until_cancel = True
        self.queue_three()
        sd_lane.run_lane(self.repo, self.environ, self.ship, self.gate)
        top = self.entries()[2]["train"]
        self.assertEqual(top["status"], "cancelled")
        self.assertIn("sd:2 merged", top["reason"])

    def test_an_unread_queue_after_a_merge_waits_for_no_gate(self) -> None:
        """Lane prepare of sd:9899: a failed queue read waited for sd:3's gate with sd:2 still first.

        Only a queue that names the gate's follower next proves the wait.
        """
        self.commit_files(self.second, {"one.txt": "not 1\n"}, "conflicts with first")
        self.hold_train = True
        self.queue_three()
        with patch_family(sd_lane, "queue_rows", lambda queue: None):
            sd_lane.run_lane(self.repo, self.environ, self.ship, self.gate)
        self.assertTrue(self.seen["sd:2 prepared beside sd:3's gate"])

    def test_a_dropped_entry_that_fails_leaves_the_top_its_gate(self) -> None:
        """Lane round 3 of sd:9899: once sd:2 fails, sd:3's gate on sd:1 alone is the landing, so it is waited for."""
        self.commit_files(self.second, {"one.txt": "not 1\n"}, "conflicts with first")
        self.answers[(2, "prepare")] = {"ok": False, "workflow": {"blocker": {"code": "gate_failed",
                                                                              "reason": "sd-check failed"}}}
        self.hold_train = True
        self.queue_three()
        sd_lane.run_lane(self.repo, self.environ, self.ship, self.gate)
        self.assertEqual([entry["status"] for entry in self.entries()], ["merged", "failed", "merged"])
        self.assertTrue(self.seen["train gate done before prepare 3"])

    def run_past_deadline(self, cross: Callable[[str, tuple], bool]) -> list[tuple]:
        """Run the lane on a fake clock that passes the deadline at the first git call `cross` names."""
        now = [sd_lane.clock()]
        deadline = now[0] + 100
        real, calls = sd_lane.scratch_git, []

        def scratch(root: pathlib.Path, *argv: str) -> str | None:
            calls.append(argv)
            if now[0] < deadline and cross(threading.current_thread().name, argv):
                now[0] = deadline + 1
            return real(root, *argv)
        self.queue_three()
        with patch_family(sd_lane, "clock", lambda: now[0]), patch_family(sd_lane, "scratch_git", scratch):
            sd_lane.run_lane(self.repo, self.environ, self.ship, self.gate, deadline=deadline)
        return calls

    def setup_past_deadline(self, setup: Callable[[dict, float], Any], *, on_read: bool) -> list[tuple]:
        """Run one setup on a fake clock that passes its deadline at the queue read, or else at the first fetch."""
        self.queue_three()
        [entry] = [row for row in self.entries() if row["item"] == 1]
        now = [sd_lane.clock()]
        deadline = now[0] + 100
        real_git, real_read, calls = sd_lane.scratch_git, sd_lane.read_queue, []

        def scratch(root: pathlib.Path, *argv: str) -> str | None:
            calls.append(argv)
            if not on_read and argv[0] == "fetch":
                now[0] = max(now[0], deadline + 1)
            return real_git(root, *argv)

        def read(queue: Any) -> list[dict]:
            rows = real_read(queue)
            if on_read:
                now[0] = deadline + 1
            return rows
        with patch_family(sd_lane, "clock", lambda: now[0]), patch_family(sd_lane, "scratch_git", scratch), \
                patch_family(sd_lane, "read_queue", read):
            self.assertFalse(setup(entry, deadline))
        return calls

    def test_a_train_whose_queue_read_crosses_the_deadline_fetches_nothing(self) -> None:
        """Review of sd:9899: the train started its fetch after the members' read crossed the deadline."""
        calls = self.setup_past_deadline(
            lambda entry, deadline: sd_lane.start_train(entry, self.store(), self.gate, self.environ, [], deadline),
            on_read=True)
        self.assertEqual(calls, [])

    def test_a_speculation_whose_queue_read_crosses_the_deadline_predicts_nothing(self) -> None:
        """Review of sd:9899: speculate started `predict` after a slow queue read crossed the deadline."""
        calls = self.setup_past_deadline(
            lambda entry, deadline: sd_lane.speculate(entry, self.store(), self.gate, [], deadline), on_read=True)
        self.assertEqual(calls, [])

    def test_a_prediction_that_crosses_the_deadline_starts_no_further_setup(self) -> None:
        """Review of sd:9899: the next prediction, and the scratch worktree, started past the deadline."""
        calls = self.setup_past_deadline(
            lambda entry, deadline: sd_lane.speculate(entry, self.store(), self.gate, [], deadline), on_read=False)
        self.assertEqual([argv[0] for argv in calls], ["fetch"])

    def test_a_train_whose_fetch_crosses_the_deadline_starts_no_gate(self) -> None:
        """Review of sd:9899: the train and the speculation started after the deadline, past the fetch."""
        calls = self.run_past_deadline(lambda _, argv: argv[0] == "fetch")
        self.assertEqual((self.trains, self.gates), ([], []))
        self.assertNotIn("add", [argv[1] for argv in calls if argv[0] == "worktree"])
        entries = self.entries()
        self.assertEqual(entries[0]["status"], "merged")
        self.assertEqual({entry["train"]["status"] for entry in entries}, {"skipped"})
        self.assertIn("budget", entries[0]["train"]["reason"])

    def git_after_crossing(self, step: tuple[str, ...]) -> list[tuple]:
        """The scratch git calls after the first `step` call crossed the deadline, but the worktree's removal."""
        calls = self.run_past_deadline(lambda _, argv: argv[:len(step)] == step)
        first = next(index for index, argv in enumerate(calls) if argv[:len(step)] == step)
        return [argv for argv in calls[first + 1:] if argv[:2] != ("worktree", "remove")]

    def test_a_member_whose_checkout_crosses_the_deadline_runs_no_more_git(self) -> None:
        """Review of sd:9899: past the deadline, stack still merged and committed the member it checked out."""
        self.assertEqual(self.git_after_crossing(("checkout",)), [])
        self.assertEqual(self.trains, [])
        self.assertIn("budget", self.entries()[0]["train"]["reason"])

    def test_a_speculation_whose_worktree_add_crosses_the_deadline_runs_no_more_git(self) -> None:
        """Review of sd:9899: past the deadline, landings still checked out, merged and committed."""
        with patch_family(sd_lane, "TRAIN", 1):
            self.assertEqual(self.git_after_crossing(("worktree", "add")), [])
        self.assertEqual(self.gates, [])
        self.assertIn("budget", self.entries()[1]["speculation"]["reason"])

    def test_a_stack_that_crosses_the_deadline_stacks_no_further(self) -> None:
        """Review of sd:9899: the stack merged every member after the deadline passed."""
        calls = self.run_past_deadline(lambda _, argv: argv[0] == "merge")
        self.assertEqual([argv for argv in calls if argv[0] == "merge"][1:], [])
        self.assertEqual((self.trains, self.gates), ([], []))

    def test_a_speculation_whose_fetch_crosses_the_deadline_starts_no_gate(self) -> None:
        """Review of sd:9899: a speculation set up past the deadline still started its gate."""
        fetches = []

        def second_fetch(_: str, argv: tuple) -> bool:
            fetches.append(argv[0] == "fetch")
            return fetches.count(True) == 2
        self.run_past_deadline(second_fetch)
        self.assertEqual(len(self.trains), 1)
        self.assertEqual(self.gates, [])
        self.assertIn("budget", self.entries()[1]["speculation"]["reason"])

    def launch_past_deadline(self) -> list[dict]:
        """Run the lane on a fake clock that passes the deadline as the first gate thread starts, after its setup."""
        now = [sd_lane.clock()]
        deadline = now[0] + 100
        start = sd_lane.SpeculativeGate.start

        def late(thread: sd_lane.SpeculativeGate) -> None:
            now[0] = max(now[0], deadline + 1)
            start(thread)
        self.queue_three()
        with patch_family(sd_lane, "clock", lambda: now[0]), \
                mock.patch.object(sd_lane.SpeculativeGate, "start", late):
            sd_lane.run_lane(self.repo, self.environ, self.ship, self.gate, deadline=deadline)
        self.assertEqual((self.trains, self.gates), ([], []))
        return self.entries()

    def test_a_train_launched_past_the_deadline_runs_no_gate(self) -> None:
        """Review of sd:9899: a train set up in time but launched past the deadline still ran its gate."""
        entries = self.launch_past_deadline()
        self.assertEqual(entries[2]["train"]["status"], "skipped")
        self.assertIn("budget", entries[2]["train"]["reason"])

    def test_a_speculation_launched_past_the_deadline_runs_no_gate(self) -> None:
        """Review of sd:9899: with no train, sd:2's gate set up in time but launched past the deadline ran."""
        with patch_family(sd_lane, "TRAIN", 1):
            entries = self.launch_past_deadline()
        self.assertEqual(entries[1]["speculation"]["status"], "skipped")
        self.assertIn("budget", entries[1]["speculation"]["reason"])

    def test_the_stack_is_built_before_the_train_thread_starts(self) -> None:
        """Review of sd:9899: git work inside the thread ran on past a TERM or the deadline."""
        built: list[str] = []
        real = sd_lane.train_stack

        def recorded(members: list[dict], deadline: float) -> dict:
            built.append(threading.current_thread().name)
            return real(members, deadline)
        self.queue_three()
        with patch_family(sd_lane, "train_stack", recorded):
            sd_lane.run_lane(self.repo, self.environ, self.ship, self.gate)
        self.assertEqual(len(built), 1)
        self.assertFalse(built[0].startswith("sd-lane-train-"), built)

    def test_a_train_cancelled_before_its_gate_starts_runs_no_gate(self) -> None:
        self.queue_three()
        [entry] = [row for row in self.entries() if row["item"] == 1]
        train = sd_lane.start_train(entry, self.store(), self.gate, self.environ, [])
        self.assertIsNotNone(train)
        train.signal_gate(signal.SIGTERM)
        train.start()
        train.join(30)
        self.assertEqual(self.trains, [])
        self.assertEqual(self.entries()[2]["train"]["status"], "cancelled")
        self.assertEqual(self.entries()[2]["train"]["items"], [1, 2, 3])

    def test_a_train_waits_while_depth_gates_still_run(self) -> None:
        """Review of sd:9899: each claim started a train past `DEPTH` gates already running."""
        self.queue_three()
        [entry] = [row for row in self.entries() if row["item"] == 1]
        hold = threading.Event()
        self.addCleanup(hold.set)
        running = [sd_lane.SpeculativeGate(lambda: hold.wait(30), f"held-{n}", (f"other-{n}", "h")) for n in (1, 2)]
        for held in running:
            held.start()
        with patch_family(sd_lane, "train_stack", side_effect=AssertionError("stacked")):
            self.assertIsNone(sd_lane.start_train(entry, self.store(), self.gate, self.environ, running))
        self.assertEqual({row["train"]["status"] for row in self.entries()}, {"skipped"})
        self.assertIn(f"{sd_lane.DEPTH} earlier", self.entries()[0]["train"]["reason"])

    def test_a_train_of_one_gates_nothing_extra(self) -> None:
        with patch_family(sd_lane, "TRAIN", 1):
            self.queue_three()
            sd_lane.run_lane(self.repo, self.environ, super().ship, self.gate)
        self.assertEqual(self.trains, [])
        self.assertNotIn("train", self.entries()[0])

    def test_lane_train_reads_the_machine_setting(self) -> None:
        folder = self.tmp / ".config" / "sd-ai-command-pack"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "config.json").write_text(json.dumps({"config": {"sd": {"lane_train": "2"}}}))
        self.assertEqual(sd_lane.lane_train(self.environ), 2)
        (folder / "config.json").write_text(json.dumps({"config": {"sd": {"lane_train": "0"}}}))
        self.assertEqual(sd_lane.lane_train(self.environ), sd_lane.TRAIN)



#: Gate answers as `sd_gate_run.check_reading` shapes them. Only the first proves the tree red (sd:13236 review).
RED_GATE = {"status": "failure", "exit_code": 1,
            "report": {"status": "fail", "checks": [{"name": "test", "status": "fail", "exit_code": 2}]}}
TIMED_OUT_GATE = {"status": "failure", "exit_code": 1, "summary": "timed out",
                  "report": {"status": "fail", "checks": [{"name": "test", "status": "fail", "exit_code": None,
                                                           "reason": "timed out after 3600s"}]}}
SLOT_GATE = {"status": "failure", "exit_code": 1, "summary": "no slot",
             "report": {"status": "fail", "gate_slot": {"timed_out": True},
                        "checks": [{"name": "test", "status": "fail", "exit_code": 1}]}}
FAULT_GATE = {"status": "failure", "exit_code": 2, "summary": "configuration fault", "report": None}
#: A precheck (lint) that ran and failed: `sd-check` then fails every planned check unrun, with no exit code.
BLOCKED = {"name": "test", "status": "fail", "exit_code": None, "reason": "precheck failed, so this did not run"}
PRECHECK_GATE = {"status": "failure", "exit_code": 1, "summary": "precheck fail",
                 "report": {"status": "fail", "precheck": {"name": "precheck", "status": "fail", "exit_code": 2},
                            "checks": [BLOCKED]}}


class TrainChecks(unittest.TestCase):
    """sd:12222 build review: under protection no read names, the train's tip must pass every check, and in a
    `repo.ci = local` repository that is the `sd/local-gate` status, never GitHub Actions runs it never gets."""

    def test_only_a_check_that_ran_and_failed_proves_a_gate_red(self) -> None:
        """Review of sd:13236: every non-pass is `failure`, so a timeout blamed a member and started a bisection."""
        self.assertTrue(sd_lane.gate_red(RED_GATE))
        self.assertTrue(sd_lane.gate_red(PRECHECK_GATE), "a lint failure is the tree's: it bisects")
        hung = {**PRECHECK_GATE, "report": {**PRECHECK_GATE["report"], "precheck": {"status": "fail", "exit_code": None}}}
        refused = {**PRECHECK_GATE, "report": {"status": "fail", "checks": [BLOCKED]}}  # a service or env refusal
        passed = {**PRECHECK_GATE, "report": {"status": "fail", "precheck": {"status": "pass", "exit_code": 0},
                                              "checks": [BLOCKED]}}
        for unproven in (hung, refused, passed):
            self.assertFalse(sd_lane.gate_red(unproven), unproven)
        killed = {**RED_GATE, "report": {"status": "fail", "checks": [{"status": "fail", "exit_code": -15}]}}
        for unproven in (TIMED_OUT_GATE, SLOT_GATE, FAULT_GATE, killed, {"status": "failure", "exit_code": None},
                         {"status": "failure", "exit_code": 1, "report": {"status": "fail", "checks": []}},
                         {"status": "failure", "exit_code": 1, "report": {"status": "fail", "checks": "x"}},
                         {"status": "success", "exit_code": 0}, {}):
            self.assertFalse(sd_lane.gate_red(unproven), unproven)

    def test_a_tip_gate_that_timed_out_is_not_red(self) -> None:
        import sd_local_gate
        import sd_ship_remote

        with tempfile.TemporaryDirectory() as folder:
            database = pathlib.Path(folder) / "sd.db"
            from sd_db.database import connect

            connect(database, create=True).close()
            for gate, red in ((TIMED_OUT_GATE, False), (RED_GATE, True)):
                with (patch_family(sd_lane, "scratch_git", return_value=""),
                      patch_family(sd_lane, "lane_git", return_value="https://github.com/example/repo.git"),
                      mock.patch.object(sd_ship_remote, "GitHub", lambda root, slug: mock.Mock()),
                      mock.patch.object(sd_local_gate, "local_gate", return_value=gate)):
                    outcome = sd_lane.land_train(pathlib.Path(folder), "a" * 40, "main", [1, 2], database=database)
                self.assertEqual((outcome["status"], outcome.get("red", False)), ("failed", red), outcome)

    def test_an_unset_train_is_six_long(self) -> None:
        """sd:13236: one tip gate per train makes a longer train cheap, so the default went from 3 to 6."""
        self.assertEqual(sd_lane.TRAIN, 6)

    def test_the_train_checks_its_tip_as_the_repositorys_ci_says(self) -> None:
        import sd_local_gate
        import sd_ship_remote

        seen: list[str] = []

        class Api:
            repository, prefix, ci = "example/repo", "repos/example/repo", "github"

            def gate(self, base: str, tip: str) -> dict[str, Any]:
                return {"source": sd_ship_remote.CLASSIC_UNSEEN}

            def every_check(self, tip: str) -> None:
                seen.append(self.ci)

        with tempfile.TemporaryDirectory() as folder:
            database = pathlib.Path(folder) / "sd.db"
            from sd_db.database import connect

            connect(database, create=True).close()
            with (patch_family(sd_lane, "scratch_git", return_value=""),
                  patch_family(sd_lane, "lane_git", return_value="https://github.com/example/repo.git"),
                  mock.patch.object(sd_ship_remote, "GitHub", lambda root, slug: Api()),
                  mock.patch.object(sd_local_gate, "local_gate", return_value={"status": "success"}),
                  patch_family(sd_lane, "base_moved", return_value=None),
                  patch_family(sd_lane, "train_pull", return_value=7),
                  patch_family(sd_lane, "train_message", return_value=None),
                  mock.patch.object(sd_lane.sd_lib, "repo_ci", lambda connection, root: "local")):
                outcome = sd_lane.land_train(pathlib.Path(folder), "a" * 40, "main", [1, 2], database=database)
        self.assertEqual((outcome["status"], seen), ("failed", ["local"]), outcome)


class TrainReadBack(unittest.TestCase):
    """sd:9923, class pass: once the train's PUT is sent, only proof that nothing merged fails the train."""

    def test_only_proof_of_no_merge_fails_a_sent_train(self) -> None:
        put, seen = "a" * 40, "b" * 40
        merged = {"merged": True, "base": {"ref": "main"}, "merge_commit_sha": seen}
        stale = {"merged": False, "base": {"ref": "main"}, "merge_commit_sha": None}
        elsewhere = {**merged, "base": {"ref": "other"}}
        rows: list[tuple[Any, str | None, bool, str, str | None]] = [
            # the read after the PUT, the PUT's merge, GitHub refused the PUT -> status, merge commit
            (merged, put, False, "merged", seen), (merged, None, False, "merged", seen),
            (merged, None, True, "merged", seen), ({**merged, "base": {}}, None, False, "merged", seen),
            (stale, put, False, "merged", put), (None, put, False, "merged", put),
            ({"merged": True, "base": "main"}, put, False, "merged", put),
            (stale, None, False, "unknown", None), (None, None, False, "unknown", None),
            ("", None, False, "unknown", None), ({"merged": True, "base": "main"}, None, False, "unknown", None),
            ({**merged, "merge_commit_sha": "zz"}, None, False, "unknown", None),
            (stale, None, True, "failed", None), (None, None, True, "failed", None),
            (elsewhere, put, False, "failed", None), (elsewhere, None, True, "failed", None),
        ]
        for read, sent, refused, status, commit in rows:
            with self.subTest(read=read, put=sent, refused=refused):
                answer = sd_lane.read_back(read, 9, "main", sent, refused)
                self.assertEqual((answer["status"], answer.get("merge_commit")), (status, commit))

    def test_a_put_answer_names_a_merge_only_when_it_says_merged_at_a_commit(self) -> None:
        for answer in (None, "", [], {"merged": True}, {"merged": True, "sha": "zz"}, {"merged": "true", "sha": "a" * 40},
                       {"merged": False, "sha": "a" * 40}, {"merged": True, "sha": 7}):
            with self.subTest(answer=answer):
                self.assertIsNone(sd_lane.put_merge(answer))
        self.assertEqual(sd_lane.put_merge({"merged": True, "sha": "a" * 40}), "a" * 40)


class TrainState(unittest.TestCase):
    """Review of sd:9923: what GitHub shows of a sent train's pull request, read by its shape."""

    def state(self, answer: Any) -> str:
        import sd_ship_remote

        class Api:
            prefix, repository = "/repos/example/pack", "example/pack"

            def __init__(self, *args: Any) -> None:
                pass

            def api(self, path: str) -> Any:
                if isinstance(answer, Exception):
                    raise answer
                return answer
        with mock.patch.object(sd_ship_remote, "GitHub", Api), \
                mock.patch.object(sd_ship_remote, "slug", lambda url: "example/pack"), \
                patch_family(sd_lane, "lane_git", lambda *args: "git@example.test:example/pack.git"):
            return sd_lane.train_state(pathlib.Path("."), "sd-train/abc")

    def test_each_state_is_read_and_any_other_shape_is_unknown(self) -> None:
        pull = {"head": {"ref": "sd-train/abc"}, "state": "closed", "merged_at": None}
        other = {**pull, "head": {"ref": "sd-train/other"}, "state": "open"}
        self.assertEqual([self.state(answer) for answer in (
            [pull], [{**pull, "state": "open"}], [pull, {**pull, "merged_at": "2026-11-23T00:00:00Z"}],
            [other, pull])], ["closed", "open", "merged", "closed"])
        # Class pass of sd:9923: only proof clears the mark. A pull request the fence saw cannot be
        # absent, and one element of another shape may be the open one.
        for answer in ({}, [], [other], [{**pull, "state": None}], [{**pull, "head": "sd-train/abc"}],
                       [pull, {"number": 9, "head": None, "state": "open"}], [{**pull, "head": {"ref": 7}}],
                       [{**pull, "merged_at": 5}], [{**pull, "merged_at": ""}],
                       [{key: value for key, value in pull.items() if key != "merged_at"}], [pull, "text"],
                       RuntimeError("no answer")):
            with self.subTest(answer=answer), self.assertRaises(sd_lane.LaneError) as raised:
                self.state(answer)
            self.assertEqual(raised.exception.code, sd_lane.PUBLISH_UNKNOWN)


class TrainLanding(Trees):
    """sd:9923: a ready train lands as one train pull request, gated once on the joined tree.

    `sd-ship merge --train-onto` answers a joined commit named for its item; `land_train` is the recorder's.
    """

    train = 3

    def setUp(self) -> None:
        super().setUp()
        self.third = self.branch("third", {"three.txt": "3\n"})
        self.joins: list[tuple[int, str]] = []
        self.landed: list[tuple[pathlib.Path, str, str, list[int]]] = []
        self.landing = {"status": "merged", "pull": 9, "merge_commit": "c" * 40}
        self.on_join: dict[int, Callable[[], None]] = {}
        self.during_gate: Callable[[], None] = lambda: None
        self.after_ready: Callable[[], None] = lambda: None
        self.red: set[str] = set()  # tips whose gate fails, as `train_gate` and `land` answer them
        self.gated: list[str] = []  # each tip a bisection gated, in order
        patcher = patch_family(sd_lane, "land_train", self.land)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.train_states: list[str] = []  # what GitHub shows of a sent train's pull request, read by read
        self.deleted: list[str] = []
        for name, fake in (("train_state", self.train_state), ("scratch_git", self.scratch_git),
                           ("train_api", lambda root, database: object()), ("train_gate", self.train_gate)):
            patcher = patch_family(sd_lane, name, fake, create=True)
            patcher.start()
            self.addCleanup(patcher.stop)

    def train_state(self, root: pathlib.Path, branch: str) -> str:
        return self.train_states.pop(0) if self.train_states else "closed"

    def train_gate(self, api: object, root: pathlib.Path, tip: str, base: str) -> dict:
        self.gated.append(tip)
        return {**(RED_GATE if tip in self.red else {"status": "success"}), "summary": "sd-check", "head": tip}

    def scratch_git(self, tree: pathlib.Path, *args: str) -> str | None:
        if args[:4] == ("push", "--quiet", "origin", "--delete") and args[4].startswith("sd-train/"):
            self.deleted.append(args[4])
        if args[:3] == ("push", "--quiet", "origin") and ":refs/heads/sd-train/" in args[3]:
            return ""  # a bisection's push of a joined commit the recorder made up
        return real_scratch_git(tree, *args)

    def gate(self, root: pathlib.Path, head: str, base: str) -> dict:
        return {"status": "success", "summary": "sd-check", "receipt_revision": 1}

    def ship(self, argv: list[str], log: pathlib.Path) -> dict:
        item = int(argv[argv.index("--item") + 1])
        if "--train-onto" in argv:
            self.calls.append(argv)
            self.joins.append((item, argv[argv.index("--train-onto") + 1]))
            self.on_join.get(item, lambda: None)()
            return self.answers.get((item, "join"), {"ok": True, "phase": "train_joined",
                                                     "train_commit": f"{item}" * 40})
        return super().ship(argv, log)

    def land(self, root: pathlib.Path, tip: str, base: str, items: list[int],
             ready: Callable[[], str | None] = lambda: None, checks: Callable[[], str | None] = lambda: None,
             *, database: pathlib.Path, gated: dict | None = None) -> dict:
        """The recorder's landing; once merged, a member's next prepare reconciles, as `sd-ship` does.

        `during_gate` runs where the train gate runs; `checks`, then `ready`, are read after it, as `land_train`
        reads them.
        """
        self.landed.append((root, tip, base, items))
        if gated is None and tip in self.red:  # the tip's gate failed: `land_joined` bisects
            return {"status": "failed", "reason": f"the train gate at {tip} did not pass",
                    **({"red": True} if sd_lane.gate_red(RED_GATE) else {})}
        self.during_gate()
        why = checks() or ready()
        if why is not None:
            return {"status": "failed", "reason": why}
        self.after_ready()  # after the last fence, as the PUT is sent
        trees = {1: self.first, 2: self.second, 3: self.third}
        for item in items[1:] if self.landing["status"] == "merged" else ():
            self.answers[(item, "prepare")] = {"ok": True, "phase": "merged", "merge_commit": f"{item}" * 40,
                                               "head": git(trees[item], "rev-parse", "HEAD")}
        return self.landing

    def queue_three(self) -> None:
        for item, tree in enumerate((self.first, self.second, self.third), start=1):
            sd_lane.enqueue_entry(tree, item, f"fix: {item}", self.body, self.environ, manual=True, claim="deliver")

    def merges(self) -> list[int]:
        """The items each plain `sd-ship merge` named, in order: a lone merge, or a train member's reconcile."""
        return [int(argv[argv.index("--item") + 1]) for argv in self.calls
                if argv[2] == "merge" and "--train-onto" not in argv]

    def test_three_ready_entries_land_in_one_train_pull_request(self) -> None:
        self.queue_three()
        fork = git(self.repo, "rev-parse", "origin/main")
        sd_lane.run_lane(self.repo, self.environ, self.ship, self.gate)
        self.assertEqual(self.joins[:3], [(1, fork), (2, "1" * 40), (3, "2" * 40)])
        [(root, tip, base, items)] = self.landed
        self.assertEqual((root, tip, base, items), (self.first, "3" * 40, "main", [1, 2, 3]))
        self.assertEqual(self.reconciles(), [2, 3, 1])  # the members reconcile, then the claimed entry
        entries = self.entries()
        self.assertEqual([entry["status"] for entry in entries], ["merged"] * 3)
        self.assertEqual({key: entries[0]["train_landing"][key] for key in ("status", "pull", "items")},
                         {"status": "merged", "pull": 9, "items": [1, 2, 3]})
        self.assertEqual([entries[index]["train"]["status"] for index in (1, 2)], ["landed", "landed"])
        # Each member ends at the commit its landing reconcile named, with no second prepare (sd:10105).
        self.assertEqual([entries[index]["merge_commit"] for index in (1, 2)], ["merged-2", "merged-3"])

    def test_a_refresh_waiting_during_a_train_prepares_no_further_member(self) -> None:
        """sd:13983: a train prepared every member while a refresh waited, so the refresh waited a whole queue."""
        self.root.mkdir(parents=True, exist_ok=True)
        refresh = open(self.root / "refresh.lock", "a", encoding="utf-8")
        self.addCleanup(refresh.close)
        self.on_join[2] = lambda: fcntl.flock(refresh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.queue_three()
        answer = sd_lane.run_lane(self.repo, self.environ, self.ship, self.gate)
        prepared = [int(argv[argv.index("--item") + 1]) for argv in self.calls if argv[2] == "prepare"]
        self.assertNotIn(3, prepared, "a member was prepared while a refresh waited")
        self.assertNotIn(3, [item for item, _ in self.joins])
        self.assertEqual(len(self.landed), 1, "the members joined before the refresh still land")
        third = self.entries()[2]
        self.assertEqual(third["status"], "pending")
        self.assertIn("a refresh waits for the lanes", third["train"]["reason"])
        self.assertIn("a refresh waits for the lanes", answer["stopped"])

    def test_a_member_reconciled_at_the_landing_ends_merged_with_its_branch_gone(self) -> None:
        """sd:10105: a member's reconcile answered merged at the train's landing, and its next claim still
        needed a checkout: with its branch gone it ended skipped, though the train had delivered it. A
        member the landing reconciled ends merged at that commit, with no checkout, prepare or merge."""
        def ship(argv: list[str], log: pathlib.Path) -> dict:
            answer = self.ship(argv, log)
            if argv[2] == "reconcile" and argv[argv.index("--item") + 1] == "2":  # the landing's reconcile
                git(self.repo, "worktree", "remove", "--force", str(self.second))
                git(self.repo, "branch", "-D", "second")
                git(self.repo, "push", "-q", "origin", "--delete", "second")
            return answer
        self.queue_three()
        sd_lane.run_lane(self.repo, self.environ, ship, self.gate)
        self.assertEqual(len(self.landed), 1)
        member = self.entries()[1]
        self.assertEqual((member["status"], member.get("merge_commit")), ("merged", "merged-2"), member)
        self.assertTrue(member["train"]["reconciled"])
        after = [argv for argv in self.calls[self.calls.index(next(argv for argv in self.calls
                                                                    if argv[2] == "reconcile")):]
                 if int(argv[argv.index("--item") + 1]) == 2 and argv[2] in ("prepare", "merge")]
        self.assertEqual(after, [], "a reconciled member was prepared or merged again")

    def test_a_member_whose_landing_reconcile_held_its_delivery_is_claimed_again(self) -> None:
        """A reconcile with its delivery pending is no proof of delivery: that member's claim runs as before."""
        self.answers[(2, "reconcile")] = DELIVERY_HELD
        self.queue_three()
        sd_lane.run_lane(self.repo, self.environ, self.ship, self.gate)
        member = self.entries()[1]
        self.assertFalse(member["train"]["reconciled"])
        self.assertIn(["prepare", 2], [[argv[2], int(argv[argv.index("--item") + 1])] for argv in self.calls])

    def reconciles(self) -> list[int]:
        return [int(argv[argv.index("--item") + 1]) for argv in self.calls if argv[2] == "reconcile"]

    def test_a_landed_train_sends_no_merge_and_only_reconciles(self) -> None:
        # Review of sd:9923: after GitHub confirmed the train merged, the lane still ran the write-capable
        # `sd-ship merge` per member and for the claimed entry; a member still read as open merged alone.
        self.queue_three()
        sd_lane.run_lane(self.repo, self.environ, self.ship, self.gate)
        self.assertEqual((self.merges(), self.reconciles()), ([], [2, 3, 1]))

    def test_a_landed_train_whose_claimed_reconcile_refuses_merges_nothing_alone(self) -> None:
        self.answers[(1, "reconcile")] = {"ok": False, "error": "GitHub has not confirmed this pull request merged"}
        self.queue_three()
        sd_lane.run_lane(self.repo, self.environ, self.ship, self.gate)
        self.assertNotIn(1, self.merges())
        self.assertEqual(self.entries()[0]["retryable_fault"]["step"], "train")

    def test_a_landed_train_whose_claimed_reconcile_raises_is_put_back_not_failed(self) -> None:
        """Review of sd:9923: a reconcile log that could not be written raised out of the lead's reconcile,
        so the lane finished a lead whose train had landed as failed."""
        def ship(argv: list[str], log: pathlib.Path) -> dict:
            if argv[2] == "reconcile" and argv[argv.index("--item") + 1] == "1":
                raise OSError(28, "No space left on device")
            return self.ship(argv, log)
        self.queue_three()
        sd_lane.run_lane(self.repo, self.environ, ship, self.gate)
        lead = self.entries()[0]
        self.assertEqual((lead["status"], lead["retryable_fault"]["step"]), ("pending", "train"))
        self.assertIn("No space left on device", lead["retryable_fault"]["reason"])
        self.assertNotIn(1, self.merges())

    def test_a_landed_train_whose_delivery_is_pending_marks_no_member_complete(self) -> None:
        """Review of sd:9923: reconcile answered `merged` with `delivery_pending`; the lead read it as a
        completed merge and the member as reconciled."""
        self.answers[(1, "reconcile")] = DELIVERY_HELD
        self.answers[(2, "reconcile")] = DELIVERY_HELD
        self.queue_three()
        sd_lane.run_lane(self.repo, self.environ, self.ship, self.gate)
        lead, member = self.entries()[:2]
        self.assertEqual((lead["status"], lead.get("delivery_pending"), lead.get("code")),
                         ("merged", True, "base_advanced_at_merge"))
        self.assertEqual((member["train"]["reconciled"], member["train"].get("delivery_pending")), (False, True))

    def recovering(self, retries: int = 0) -> None:
        """sd:1 queued with the mark of a sent train that GitHub reads merged: its recovery claim."""
        self.queue_three()
        sd_lane.update(self.store(), lambda rows: rows[0].update({sd_lane.TRAIN_SENT: "sd-train/abc",
                                                                  "retryable_retries": retries}))
        self.landing = {"status": "failed", "pull": 10, "reason": "no second train"}
        self.train_states = ["merged"]

    def assert_lead_kept(self, held: bool = False) -> dict:
        lead = self.entries()[0]
        self.assertEqual((lead["status"], bool(lead.get("held")), lead.get(sd_lane.TRAIN_LANDED),
                          sd_lane.TRAIN_SENT in lead), ("pending", held, "sd-train/abc", False))
        self.assertNotIn(1, self.merges())
        return lead

    def test_a_landed_trains_recovery_claim_whose_prepare_refuses_is_kept_then_held(self) -> None:
        """Class pass of sd:9923: a landed train's entry failed at every exit no train code named. A GitHub
        timeout in prepare's reconcile, which says no spend, failed the member and left delivery open."""
        self.answers[(1, "prepare")] = {"ok": False, "phase": "prepare", "error": "gh could not finish: timeout",
                                        "workflow": {"blocker": {"code": "command_unavailable", "retryable": True}}}
        self.recovering()
        sd_lane.run_lane(self.repo, self.environ, self.ship, self.gate)
        lead = self.assert_lead_kept()
        self.assertEqual((lead["retryable_retries"], lead["retryable_fault"]["step"]), (1, "prepare"))
        sd_lane.run_lane(self.repo, self.environ, self.ship, self.gate)  # the mark is gone; the row remembers
        self.assertIn("sd-ship lane release", self.assert_lead_kept(held=True)["retryable_fault"]["held"])

    def test_a_landed_trains_recovery_claim_whose_prepare_raises_is_kept(self) -> None:
        """Class pass of sd:9923: a full log volume raised out of the recovery claim's prepare and failed it."""
        def ship(argv: list[str], log: pathlib.Path) -> dict:
            if argv[2] == "prepare" and argv[argv.index("--item") + 1] == "1":
                raise OSError(28, "No space left on device")
            return self.ship(argv, log)
        self.recovering()
        sd_lane.run_lane(self.repo, self.environ, ship, self.gate)
        self.assertIn("No space left on device", self.assert_lead_kept()["retryable_fault"]["reason"])

    def test_a_landed_trains_recovery_claim_that_finds_no_checkout_is_kept(self) -> None:
        """Class pass of sd:9923: a skip (the worktree moved on) ended a landed train's entry as skipped."""
        self.recovering()
        self.commit_files(self.first, {"more.txt": "m\n"}, "moved on")
        sd_lane.run_lane(self.repo, self.environ, self.ship, self.gate)
        self.assertEqual(self.assert_lead_kept()["retryable_fault"]["step"], "worktree")

    def test_a_landed_trains_recovery_claim_whose_checkout_refuses_is_kept(self) -> None:
        self.recovering()
        with patch_family(sd_lane, "checkout_for", side_effect=sd_lane.LaneError("cannot make the worktree")):
            sd_lane.run_lane(self.repo, self.environ, self.ship, self.gate)
        self.assertIn("cannot make the worktree", self.assert_lead_kept()["retryable_fault"]["reason"])

    def test_a_raise_after_the_train_landed_puts_the_lead_back(self) -> None:
        """Class pass of sd:9923: any raise at `step: train` skipped the put-back and failed the lead."""
        self.queue_three()
        with patch_family(sd_lane, "merge_step", side_effect=RuntimeError("broke after the landing")):
            sd_lane.run_lane(self.repo, self.environ, self.ship, self.gate)
        lead = self.entries()[0]
        self.assertEqual((lead["status"], lead["retryable_fault"]["step"]), ("pending", "train"))

    def test_the_last_reclaim_of_a_train_that_may_have_landed_holds_the_entry(self) -> None:
        """Class pass of sd:9923: the `RECLAIMS`th dead runner at `step: train` failed the entry."""
        for case, marks in (("step", {"step": "train"}), ("sent", {"step": "prepare", sd_lane.TRAIN_SENT: "sd-train/abc"}),
                            ("landed", {"step": "merge", sd_lane.TRAIN_LANDED: "sd-train/abc"})):
            with self.subTest(case=case):
                row = {"item": 1, "status": "running", "holder": {"pid": 1, "host": "example.test"},
                       "reclaims": sd_lane.RECLAIMS - 1, "expected_head": "a" * 40, **marks}
                sd_lane.reclaim(row)
                self.assertEqual((row["status"], row.get("held")), ("pending", True))
        plain = {"item": 1, "status": "running", "holder": {"pid": 1}, "reclaims": sd_lane.RECLAIMS - 1,
                 "step": "prepare", "expected_head": "a" * 40}
        sd_lane.reclaim(plain)
        self.assertEqual(plain["status"], "failed")  # no train: the old end stands

    def test_a_landed_train_whose_reconcile_refuses_past_its_retries_is_held_not_failed(self) -> None:
        """Lane review of sd:9923: a stale GitHub read after the train landed spent the one retry and
        failed the entry, so main held the train and its delivery stayed open."""
        self.answers[(1, "reconcile")] = {"ok": False, "error": "GitHub has not confirmed this pull request merged"}
        self.queue_three()
        sd_lane.runner_write(self.store(), lambda entries: entries[0].update(
            retryable_retries=sd_lane.RETRYABLE_RETRIES))
        sd_lane.run_lane(self.repo, self.environ, self.ship, self.gate)
        lead = self.entries()[0]
        self.assertEqual((lead["status"], lead.get("held"), lead["retryable_fault"]["step"]),
                         ("pending", True, "train"))
        self.assertIn("sd-ship lane release", lead["retryable_fault"]["held"])
        self.assertNotIn(1, self.merges())

    def test_a_member_that_does_not_join_drops_and_the_rest_land(self) -> None:
        self.answers[(2, "join")] = {"ok": False, "error": "conflicts with the train landing", "code": "train_conflict"}
        self.queue_three()
        sd_lane.run_lane(self.repo, self.environ, self.ship, self.gate)
        self.assertEqual(self.joins[2], (3, "1" * 40))
        self.assertEqual(self.landed[0][1:], ("3" * 40, "main", [1, 3]))
        dropped = self.entries()[1]["train"]
        self.assertEqual(dropped["status"], "dropped")
        self.assertIn("conflicts with the train landing", dropped["reason"])

    def test_a_member_whose_prepare_stops_drops_out(self) -> None:
        self.answers[(2, "prepare")] = {"ok": False, "workflow": {"blocker": {"code": "gate_failed"}},
                                        "error": "sd-check failed"}
        self.queue_three()
        sd_lane.run_lane(self.repo, self.environ, self.ship, self.gate)
        self.assertEqual(self.landed[0][3], [1, 3])
        self.assertIn("its prepare stopped", self.entries()[1]["train"]["reason"])

    def test_a_claimed_entry_that_cannot_join_prepares_no_other_member(self) -> None:
        self.answers[(1, "join")] = {"ok": False, "error": "merge merging is disabled"}
        self.queue_three()
        sd_lane.run_lane(self.repo, self.environ, self.ship, self.gate)
        prepared = [int(argv[argv.index("--item") + 1]) for argv in self.calls if argv[2] == "prepare"]
        self.assertEqual(prepared[:2], [1, 2])  # sd:2's own claim is the next prepare
        self.assertEqual(self.entries()[0]["train_landing"]["status"], "skipped")
        self.assertIn("merge merging is disabled", self.entries()[0]["train_landing"]["reason"])

    def test_a_train_that_does_not_land_merges_each_entry_alone(self) -> None:
        self.landing = {"status": "failed", "reason": "the train gate did not pass"}
        self.queue_three()
        sd_lane.run_lane(self.repo, self.environ, self.ship, self.gate)
        self.assertEqual(self.merges()[0], 1)  # no member reconciled inside sd:1's run
        entries = self.entries()
        self.assertEqual(entries[0]["train_landing"]["status"], "failed")
        self.assertEqual(entries[1]["train"]["status"], "failed")
        self.assertEqual([entry["status"] for entry in entries], ["merged"] * 3)

    def test_each_member_after_the_claimed_entry_defers_its_gate_to_the_tip(self) -> None:
        """sd:13236: the train's tip gate is the members' one gate; the claimed entry's prepare still gates."""
        self.queue_three()
        sd_lane.run_lane(self.repo, self.environ, self.ship, self.gate)
        deferred = {int(argv[argv.index("--item") + 1]): "--defer-gate" in argv
                    for argv in self.calls if argv[2] == "prepare"}
        self.assertEqual(deferred, {1: False, 2: True, 3: True})

    def test_a_red_tip_lands_its_green_prefix_and_the_rest_ride_on(self) -> None:
        """sd:13236: a red train tip is bisected; the green prefix lands from the gate it already passed."""
        self.red = {"3" * 40}
        self.queue_three()
        sd_lane.run_lane(self.repo, self.environ, self.ship, self.gate)
        self.assertEqual(self.gated, ["2" * 40])  # one gate past the tip's: log2 of the train
        self.assertEqual([(tip, items) for _root, tip, _base, items in self.landed[:2]],
                         [("3" * 40, [1, 2, 3]), ("2" * 40, [1, 2])])
        entries = self.entries()
        self.assertEqual(entries[0]["train_landing"]["red_item"], 3)
        self.assertEqual(entries[1]["train"]["status"], "landed")
        self.assertEqual(entries[2]["train"]["status"], "red")
        self.assertEqual(self.reconciles()[:2], [2, 1])  # sd:3 was not landed with them

    def test_a_tip_red_at_its_precheck_is_bisected_too(self) -> None:
        """Round 4 of sd:13236: a lint failure left every check unrun, and the lane read that as no proof."""
        self.red = {"3" * 40}
        self.queue_three()
        with mock.patch.dict(RED_GATE, PRECHECK_GATE):
            sd_lane.run_lane(self.repo, self.environ, self.ship, self.gate)
        self.assertEqual(self.gated, ["2" * 40])
        self.assertEqual(self.entries()[0]["train_landing"]["red_item"], 3)

    def test_a_red_second_member_lands_the_claimed_entry_alone(self) -> None:
        self.red = {"2" * 40, "3" * 40}
        self.queue_three()
        sd_lane.run_lane(self.repo, self.environ, self.ship, self.gate)
        self.assertEqual(self.gated[0], "2" * 40)
        self.assertEqual(len([items for *_, items in self.landed if items[0] == 1]), 1, "a prefix of one landed")
        self.assertEqual(self.entries()[1]["train"]["status"], "red")  # sd:3's record is its next train's
        self.assertEqual(self.merges()[0], 1)  # the claimed entry merges alone on its own gate

    def test_a_bisection_gate_that_errs_blames_no_member(self) -> None:
        """A gate fails for a timeout, a slot it never got or a fault too: none of those is the member's."""
        for unproven in ({"status": "error", "summary": "slot"}, TIMED_OUT_GATE, SLOT_GATE, FAULT_GATE):
            with self.subTest(gate=unproven.get("summary")):
                self.setUp()
                self.red = {"3" * 40}
                self.queue_three()
                with patch_family(sd_lane, "train_gate", lambda *args, answer=unproven: answer):
                    sd_lane.run_lane(self.repo, self.environ, self.ship, self.gate)
                entries = self.entries()
                self.assertIn("its bisection stopped", entries[0]["train_landing"]["reason"])
                self.assertEqual(entries[1]["train"]["status"], "failed")
                self.doCleanups()

    def test_a_landing_that_raises_leaves_the_claimed_entry_to_merge_alone(self) -> None:
        def broken(*args: object) -> dict:
            raise KeyError("number")
        self.queue_three()
        with patch_family(sd_lane, "land_train", broken):
            sd_lane.run_lane(self.repo, self.environ, self.ship, self.gate)
        entries = self.entries()
        self.assertEqual(entries[0]["train_landing"]["status"], "error")
        self.assertEqual([entry["status"] for entry in entries], ["merged"] * 3)

    def assert_gate_change_lands_nothing(self, change: Callable[[], None], said: str) -> None:
        """Review of sd:9923: eligibility read before the gate was used after it, so the train merged anyway."""
        self.during_gate = change
        self.queue_three()
        sd_lane.run_lane(self.repo, self.environ, self.ship, self.gate)
        self.assertEqual(self.landed[0][3], [1, 2, 3])  # the first train; a later claim may start its own
        landing = self.entries()[0]["train_landing"]
        self.assertEqual(landing["status"], "failed")
        self.assertIn(said, landing["reason"])
        self.assertEqual(self.merges()[0], 1)  # no member reconciled inside sd:1's run

    def test_a_member_held_during_the_train_gate_lands_nothing(self) -> None:
        self.assert_gate_change_lands_nothing(
            lambda: sd_lane.update(self.store(), lambda rows: rows[1].update(held=True)), "sd:2")

    def test_a_member_cancelled_during_the_train_gate_lands_nothing(self) -> None:
        self.assert_gate_change_lands_nothing(
            lambda: sd_lane.update(self.store(), lambda rows: rows[2].update(status="cancelled")), "sd:3")

    def test_a_freeze_except_one_item_trains_and_prepares_no_frozen_entry(self) -> None:
        """sd:13166 review class pass: inside a window that excepts sd:1, its claim runs no train, no
        `--train-onto` join and no catch-up prepare of sd:2 or sd:3; sd:1 merges alone, then the others run."""
        import sd_db
        self.queue_three()
        connection = sd_db.connect(home=self.tmp)
        try:
            sd_db.set_freeze(connection, self.store().repository, "2099-01-01T00:00:00Z", "paid round",
                             now="2098-12-31T00:00:00Z", except_item=1)
        finally:
            connection.close()
        sd_lane.run_lane(self.repo, self.environ, self.ship, self.gate)
        items = [int(argv[argv.index("--item") + 1]) for argv in self.calls]
        first_merge = next(index for index, argv in enumerate(self.calls)
                           if argv[2] == "merge" and "--train-onto" not in argv)
        self.assertEqual(set(items[:first_merge + 1]), {1}, self.calls[:first_merge + 1])
        self.assertNotIn(1, [item for item, _ in self.joins], "sd:1 joined no train")
        self.assertNotIn(1, [row for *_, members in self.landed for row in members])

    def test_a_freeze_except_one_item_starts_no_train_gate_and_no_speculation(self) -> None:
        """sd:13166 review class pass: `start_train` and `speculate` read the window themselves, so no caller
        gates a frozen entry beside the excepted one; with the window lifted both set up as before."""
        import sd_db
        self.queue_three()
        entry, queue = self.entries()[0], self.store()
        self.assertTrue(sd_lane.speculate(entry, queue, self.gate))
        connection = sd_db.connect(home=self.tmp)
        try:
            sd_db.set_freeze(connection, queue.repository, "2099-01-01T00:00:00Z", "paid round",
                             now="2098-12-31T00:00:00Z", except_item=1)
        finally:
            connection.close()
        self.assertEqual(sd_lane.speculate(entry, queue, self.gate), [])
        self.assertIsNone(sd_lane.start_train(entry, queue, self.gate, self.environ, []))

    def test_a_freeze_that_starts_during_the_train_gate_lands_nothing(self) -> None:
        def freeze() -> None:
            import sd_db
            connection = sd_db.connect(home=self.tmp)
            try:
                sd_db.set_freeze(connection, self.store().repository, "2099-01-01T00:00:00Z", "release",
                                 now="2098-12-31T00:00:00Z")
            finally:
                connection.close()
        self.assert_gate_change_lands_nothing(freeze, "frozen")

    def test_a_member_whose_pull_request_closed_during_the_train_gate_lands_nothing(self) -> None:
        """Review of sd:9923: the joins' PR, approval and check reads were not taken again after the gate."""
        def close_second() -> None:
            self.answers[(2, "join")] = {"ok": False, "code": "train_not_open",
                                         "error": "pull request #2 is not open at its head; no train joins it"}
        self.assert_gate_change_lands_nothing(close_second, "sd:2")
        self.assertEqual([item for item, _ in self.joins][:5], [1, 2, 3, 1, 2])  # each joins again, in order

    def test_a_member_whose_join_answers_another_commit_after_the_gate_lands_nothing(self) -> None:
        def move_second() -> None:
            self.answers[(2, "join")] = {"ok": True, "phase": "train_joined", "train_commit": "9" * 40}
        self.assert_gate_change_lands_nothing(move_second, "sd:2")

    def test_a_lane_moved_during_the_train_gate_lands_nothing(self) -> None:
        """Review of sd:9923: the last renewal before the train merge checked the token, not the lane host."""
        def move() -> None:
            import sd_db
            connection = sd_db.connect(home=self.tmp)
            try:
                sd_db.upsert_repo(connection, self.store().repository, remote="https://github.com/example/pack.git",
                                  managed=1)
                connection.execute("UPDATE repo SET lane_host = ?", ("build-2",))
            finally:
                connection.close()
        self.during_gate = move
        self.queue_three()
        sd_lane.run_lane(self.repo, self.environ, self.ship, self.gate)
        self.assertEqual(self.landed[0][3], [1, 2, 3])
        self.assertEqual(self.merges(), [])  # no lone merge and no reconcile from the old host
        lead = self.entries()[0]
        self.assertEqual((lead["status"], lead["moved_off"]["host"]), ("pending", sd_lane.this_host()))

    def lead_step(self) -> tuple[str, str]:
        """The claimed entry's step now, and what a reclaim after a kill here makes of it."""
        lead = self.entries()[0]
        return str(lead.get("step")), sd_lane.reclaim(json.loads(json.dumps(lead)))["status"]

    def test_a_kill_during_a_later_members_prepare_puts_the_claimed_entry_back(self) -> None:
        """Review of sd:9923: the claimed entry was at `step: merge` all through the train, so a kill failed it."""
        seen: list[tuple[str, str]] = []

        def ship(argv: list[str], log: pathlib.Path) -> dict:
            if argv[2] == "prepare" and argv[argv.index("--item") + 1] == "2" and not seen:
                seen.append(self.lead_step())
            return self.ship(argv, log)
        self.queue_three()
        sd_lane.run_lane(self.repo, self.environ, ship, self.gate)
        self.assertEqual(seen, [("prepare", "pending")])

    def test_a_kill_after_the_train_merge_puts_the_claimed_entry_back_to_reconcile(self) -> None:
        """Review of sd:9923: a kill once the train PR merged failed the claimed entry, so it never reconciled."""
        seen: list[tuple[str, str]] = []
        self.during_gate = lambda: None
        real = self.land

        def land(root: pathlib.Path, tip: str, base: str, items: list[int],
                 ready: Callable[[], str | None] = lambda: None, checks: Callable[[], str | None] = lambda: None,
                 *, database: pathlib.Path) -> dict:
            def then() -> str | None:
                why = ready()
                seen.append(self.lead_step())  # the PUT goes out after this
                return why
            return real(root, tip, base, items, then, checks, database=database)
        with patch_family(sd_lane, "land_train", land):
            self.queue_three()
            sd_lane.run_lane(self.repo, self.environ, self.ship, self.gate)
        self.assertEqual(seen, [("train", "pending")])
        self.assertEqual(self.entries()[0]["status"], "merged")

    def test_a_members_reconcile_that_raises_keeps_the_landed_train(self) -> None:
        """Review of sd:9923: a log write that failed in a later member's reconcile discarded the landed train,
        so the claimed entry went on at `step: merge`, which a kill there fails."""
        seen: list[tuple[str, str]] = []
        real = self.ship

        def ship(argv: list[str], log: pathlib.Path) -> dict:
            item = int(argv[argv.index("--item") + 1])
            if argv[2] == "reconcile":
                if item == 3:
                    raise OSError(28, "No space left on device")
                if item == 1:
                    seen.append(self.lead_step())
            return real(argv, log)
        self.queue_three()
        sd_lane.run_lane(self.repo, self.environ, ship, self.gate)
        entries = self.entries()
        self.assertEqual(entries[0]["train_landing"]["status"], "merged")
        self.assertEqual(seen, [("train", "pending")])
        self.assertEqual(entries[1]["train"]["reconciled"], True)
        self.assertEqual(entries[2]["train"]["reconciled"], False)
        self.assertIn("No space left on device", entries[2]["train"]["reason"])

    def assert_authority_withdrawn_during_the_gate_lands_nothing(self, manual: tuple[bool, bool, bool]) -> None:
        """Review of sd:9923: `repo.runner_merge` turned manual during the gate, and the lead was not read again."""
        setting = ["auto"]
        self.during_gate = lambda: setting.__setitem__(0, "manual")
        with patch_family(sd_lane, "default_runner_merge", lambda root: setting[0]):
            for item, tree, by_hand in zip((1, 2, 3), (self.first, self.second, self.third), manual, strict=True):
                sd_lane.enqueue_entry(tree, item, f"fix: {item}", self.body, self.environ, manual=by_hand,
                                      claim="deliver")
            sd_lane.run_lane(self.repo, self.environ, self.ship, self.gate)
        self.assertEqual(self.landed[0][3], [1, 2, 3])
        lead = self.entries()[0]
        self.assertEqual(lead["train_landing"]["status"], "failed")
        self.assertNotIn(1, self.merges())  # no train landing and no lone merge for the lead
        self.assertEqual(lead["status"], "prepared")

    def test_a_lead_whose_authority_ends_during_the_gate_lands_no_train(self) -> None:
        self.assert_authority_withdrawn_during_the_gate_lands_nothing((False, True, True))

    def test_a_lead_whose_train_stopped_on_authority_does_not_merge_alone(self) -> None:
        self.assert_authority_withdrawn_during_the_gate_lands_nothing((False, False, True))

    def test_a_member_cancelled_while_a_later_member_joins_again_lands_nothing(self) -> None:
        """Review of sd:9923: the last queue read came before the serial rejoins after the gate."""
        joins = {"3": 0}

        def cancel_on_rejoin() -> None:
            joins["3"] += 1
            if joins["3"] == 2:  # sd:3's rejoin, after the gate
                sd_lane.update(self.store(), lambda rows: rows[1].update(status="cancelled"))
        self.on_join[3] = cancel_on_rejoin
        self.queue_three()
        sd_lane.run_lane(self.repo, self.environ, self.ship, self.gate)
        landing = self.entries()[0]["train_landing"]
        self.assertEqual(landing["status"], "failed")
        self.assertIn("sd:2", landing["reason"])
        self.assertNotIn(2, self.merges())

    def test_a_member_cancelled_after_the_last_read_is_refused_by_the_fence(self) -> None:
        """Review of sd:9923: the fence checked the lead's claim only, so a cancel after the last read landed."""
        real = sd_lane.left_stop

        def left_stop(entry: dict, queue: Any, step: str) -> Any:
            answer = real(entry, queue, step)
            if entry["item"] == 3 and len(self.joins) >= 5:  # the final read, after every rejoin
                sd_lane.update(self.store(), lambda rows: rows[1].update(held=True))
            return answer
        with patch_family(sd_lane, "left_stop", left_stop):
            self.queue_three()
            sd_lane.run_lane(self.repo, self.environ, self.ship, self.gate)
        landing = self.entries()[0]["train_landing"]
        self.assertEqual(landing["status"], "failed")
        self.assertIn("sd:2", landing["reason"])
        self.assertNotIn(2, self.merges())

    def test_a_train_whose_merge_answer_is_unknown_leaves_the_lead_to_reconcile(self) -> None:
        """Review of sd:9923: an unconfirmed train merge fell back to a lone merge at `step: merge`."""
        self.landing = {"status": "unknown", "pull": 9, "reason": "the train merge was sent and not read back"}
        steps: list[str] = []
        real = sd_lane.advance

        def advance(queue: Any, entry: dict, token: str, step: str = "merge", members: Any = None,
                    train: Any = None) -> None:
            steps.append(step)
            real(queue, entry, token, step, members, train)
        with patch_family(sd_lane, "advance", advance):
            self.queue_three()
            sd_lane.run_lane(self.repo, self.environ, self.ship, self.gate)
        self.assertNotIn(1, self.merges())  # no lone merge of the lead
        self.assertNotIn("merge", steps[:1])
        lead = self.entries()[0]
        self.assertEqual(lead["retryable_fault"]["step"], "train")

    def test_a_train_lead_put_back_after_its_rebase_is_queued_at_the_rewrite(self) -> None:
        """Review of sd:9923: an unknown train put the rebased lead back at its old head, which skips moved."""
        head = self.lead_rebased_requeued("unknown")
        lead = self.entries()[0]
        self.assertEqual((lead["status"], lead["expected_head"], lead.get(sd_lane.TRAIN_SENT, "")[:9]),
                         ("pending", head, "sd-train/"))

    def lead_rebased_requeued(self, landing: str) -> str:
        """`lead_rebased`, with the real put-back, stopping the run after the lead's claim."""
        self.landing = {"status": landing, "pull": 9, "merge_commit": "c" * 40, "reason": "not read back"}
        done: list[str] = []

        def ship(argv: list[str], log: pathlib.Path) -> dict:
            if argv[2] == "prepare" and argv[argv.index("--item") + 1] == "1" and not done:
                self.commit_files(self.repo, {"later.txt": "l\n"}, "main moved again")
                git(self.repo, "push", "-q", "origin", "main")
                git(self.first, "fetch", "-q", "origin")
                git(self.first, "rebase", "-q", "origin/main")
                git(self.first, "commit", "-q", "--amend", "-m", "first\n\nDelivers: sd:1")
                git(self.first, "push", "-q", "--force", "origin", "HEAD:refs/heads/first")
                done.append(git(self.first, "rev-parse", "HEAD"))
                self.calls.append(argv)
                return {"ok": True, "phase": "ready_to_send", "head": done[0]}
            return self.ship(argv, log)
        self.queue_three()
        real = sd_lane.requeue

        def requeue(queue: Any, entry: dict, token: str, outcome: dict) -> str | None:
            real(queue, entry, token, outcome)
            raise SystemExit("stop after the lead")
        with patch_family(sd_lane, "requeue", requeue), self.assertRaises(SystemExit):
            sd_lane.run_lane(self.repo, self.environ, ship, self.gate)
        return done[0]

    def test_a_train_lead_reclaimed_after_its_rebase_is_pending_at_the_rewrite(self) -> None:
        """Review of sd:9923: a runner dead after the train fence left the rebased lead at its old head."""
        self.queue_three()
        lead = self.entries()[0]
        sd_lane.update(self.store(), lambda rows: rows[0].update(status="running", holder={"token": "dead"}))
        self.commit_files(self.repo, {"later.txt": "l\n"}, "main moved again")
        git(self.repo, "push", "-q", "origin", "main")
        git(self.first, "fetch", "-q", "origin")
        git(self.first, "rebase", "-q", "origin/main")
        git(self.first, "commit", "-q", "--amend", "-m", "first\n\nDelivers: sd:1")
        git(self.first, "push", "-q", "--force", "origin", "HEAD:refs/heads/first")
        head = git(self.first, "rev-parse", "HEAD")
        sd_lane.advance(self.store(), {**lead, "status": "running"}, "dead", "train", [],
                        {"head": head, "branch": "sd-train/abc"})
        sd_lane.update(self.store(), lambda rows: sd_lane.reclaim(rows[0]))
        row = self.entries()[0]
        self.assertEqual((row["status"], row["expected_head"], row[sd_lane.TRAIN_SENT]),
                         ("pending", head, "sd-train/abc"))

    def test_an_unsettled_train_sends_no_lone_merge_on_the_next_claim(self) -> None:
        """Review of sd:9923: the next claim merged the lead alone while its train pull request was open."""
        self.queue_three()
        sd_lane.update(self.store(), lambda rows: rows[0].update({sd_lane.TRAIN_SENT: "sd-train/abc"}))
        self.landing = {"status": "failed", "pull": 10, "reason": "the train gate failed"}
        self.train_states = ["open", "open"]
        sd_lane.run_lane(self.repo, self.environ, self.ship, self.gate)
        lead = self.entries()[0]
        self.assertNotIn(1, self.merges())
        self.assertEqual((lead["status"], lead[sd_lane.TRAIN_SENT], self.deleted), ("pending", "sd-train/abc",
                                                                                    ["sd-train/abc"]))
        self.train_states = ["closed"]  # the deletion closed it at last: nothing can land from it now
        sd_lane.run_lane(self.repo, self.environ, self.ship, self.gate)
        lead = self.entries()[0]
        self.assertEqual((lead["status"], sd_lane.TRAIN_SENT in lead), ("merged", False))

    def fenced_lead(self) -> tuple[dict, str, str]:
        """sd:1 running under `dead`, rebased and pushed, then fenced for a train: its row, old and new head."""
        self.queue_three()
        lead = self.entries()[0]
        sd_lane.update(self.store(), lambda rows: rows[0].update(status="running", holder={"token": "dead"}))
        self.commit_files(self.repo, {"later.txt": "l\n"}, "main moved again")
        git(self.repo, "push", "-q", "origin", "main")
        git(self.first, "fetch", "-q", "origin")
        git(self.first, "rebase", "-q", "origin/main")
        git(self.first, "commit", "-q", "--amend", "-m", "first\n\nDelivers: sd:1")
        git(self.first, "push", "-q", "--force", "origin", "HEAD:refs/heads/first")
        head = git(self.first, "rev-parse", "HEAD")
        sd_lane.advance(self.store(), {**lead, "status": "running"}, "dead", "train", self.entries()[1:],
                        {"head": head, "branch": "sd-train/abc"})
        return lead, lead["expected_head"], head

    def test_a_hub_stop_record_of_the_old_head_leaves_a_fenced_lead_at_its_fenced_head(self) -> None:
        """Class pass of sd:9923: a stop record written from the claim's copy restored the pre-rebase head."""
        _lead, old, head = self.fenced_lead()
        sd_lane.update(self.store(), lambda rows: sd_lane.resume_stopped(rows[0], {"expected_head": old, "at": "now"}))
        row = self.entries()[0]
        self.assertEqual((row["status"], row["expected_head"], row[sd_lane.TRAIN_SENT]),
                         ("pending", head, "sd-train/abc"))

    def test_a_put_back_from_the_claims_copy_leaves_a_fenced_lead_at_its_fenced_head(self) -> None:
        """The live put-back, a move and an unanswered checkout all write the head through one place."""
        lead, old, head = self.fenced_lead()
        sd_lane.put_back(self.store(), lead, "dead", old, retryable_retries=1)
        self.assertEqual(self.entries()[0]["expected_head"], head)

    def test_a_fence_that_cannot_read_the_rebased_head_holds_the_lead(self) -> None:
        """Round 3 of sd:9923: both lookups failed, so a landed rebased lead went back runnable at its old head."""
        self.queue_three()
        lead = self.entries()[0]
        sd_lane.update(self.store(), lambda rows: rows[0].update(status="running", holder={"token": "dead"}))
        self.commit_files(self.repo, {"later.txt": "l\n"}, "main moved again")
        git(self.repo, "push", "-q", "origin", "main")
        git(self.first, "fetch", "-q", "origin")
        git(self.first, "rebase", "-q", "origin/main")
        git(self.first, "commit", "-q", "--amend", "-m", "first\n\nDelivers: sd:1")
        git(self.first, "push", "-q", "--force", "origin", "HEAD:refs/heads/first")
        head = git(self.first, "rev-parse", "HEAD")
        with patch_family(sd_lane, "publish_git", lambda *args: None):  # both ls-remote reads fail
            sd_lane.advance(self.store(), {**lead, "status": "running"}, "dead", "train", self.entries()[1:],
                            {"head": head, "branch": "sd-train/abc"})
        sd_lane.put_back(self.store(), lead, "dead", lead["expected_head"], retryable_retries=1)
        row = self.entries()[0]
        self.assertEqual((row["status"], sd_lane.runnable(row), row[sd_lane.TRAIN_SENT]),
                         ("pending", False, "sd-train/abc"))
        self.assertIn("release", row["head_unknown"]["reason"])
        sd_lane.set_hold(self.repo, 1, self.environ, held=False)  # round 4: the release it names must work
        row = self.entries()[0]
        self.assertEqual((sd_lane.runnable(row), row[sd_lane.TRAIN_SENT]), (True, "sd-train/abc"))

    def unread_fence(self) -> tuple[dict, str, str]:
        """sd:1 fenced for a train while no read of `origin` answers; its claimed row, old and rebased head."""
        self.queue_three()
        lead = self.entries()[0]
        sd_lane.update(self.store(), lambda rows: rows[0].update(status="running", holder={"token": "dead"}))
        self.commit_files(self.repo, {"later.txt": "l\n"}, "main moved again")
        git(self.repo, "push", "-q", "origin", "main")
        git(self.first, "fetch", "-q", "origin")
        git(self.first, "rebase", "-q", "origin/main")
        git(self.first, "commit", "-q", "--amend", "-m", "first\n\nDelivers: sd:1")
        git(self.first, "push", "-q", "--force", "origin", "HEAD:refs/heads/first")
        head = git(self.first, "rev-parse", "HEAD")
        with patch_family(sd_lane, "publish_git", lambda *args: None):
            sd_lane.advance(self.store(), {**lead, "status": "running"}, "dead", "train", self.entries()[1:],
                            {"head": head, "branch": "sd-train/abc"})
        return lead, lead["expected_head"], head

    def claimed_again(self) -> dict:
        """sd:1 as its next claim reads it, running under `next`."""
        sd_lane.update(self.store(), lambda rows: rows[0].update(status="running", holder={"token": "next"}))
        return self.entries()[0]

    def test_a_released_lead_of_an_unread_fence_moves_to_its_rebase_on_its_claim(self) -> None:
        """Class pass of sd:9923: the unread fence left no mark, so the released lead skipped as moved."""
        lead, old, head = self.unread_fence()
        sd_lane.put_back(self.store(), lead, "dead", old, retryable_retries=1)
        sd_lane.set_hold(self.repo, 1, self.environ, held=False)
        settled = sd_lane.settle_mark(self.store(), self.claimed_again(), "next", self.repo)
        row = self.entries()[0]
        self.assertEqual((settled["expected_head"], row["expected_head"], row[sd_lane.TRAIN_SENT]),
                         (head, head, "sd-train/abc"))
        self.assertFalse({sd_lane.TRAIN_PREPARING, "head_unknown"} & set(row))

    def test_a_released_lead_of_an_unread_fence_moves_to_the_head_its_prepare_named(self) -> None:
        """Round 5 of sd:9923: a rebase whose tree is not the three-way merge kept the old head."""
        lead, old, head = self.unread_fence()
        sd_lane.put_back(self.store(), lead, "dead", old, retryable_retries=1)
        sd_lane.set_hold(self.repo, 1, self.environ, held=False)
        with patch_family(sd_lane, "rebase_of", lambda *args: False):
            settled = sd_lane.settle_mark(self.store(), self.claimed_again(), "next", self.repo)
        self.assertEqual((settled["expected_head"], self.entries()[0]["expected_head"]), (head, head))
        self.assertNotIn(sd_lane.TRAIN_PLACED, self.entries()[0])

    def test_a_reclaimed_or_stopped_lead_of_an_unread_fence_keeps_its_mark(self) -> None:
        """Class pass of sd:9923: each put-back of the fenced row keeps the mark its next claim settles."""
        for name, back in (("reclaim", lambda row, old: sd_lane.reclaim(row)),
                           ("hub stop", lambda row, old: sd_lane.resume_stopped(row, {"expected_head": old,
                                                                                    "at": "now"}))):
            with self.subTest(name):
                self.setUp()
                _lead, old, head = self.unread_fence()
                sd_lane.update(self.store(), lambda rows, back=back, old=old: back(rows[0], old))
                row = self.entries()[0]
                self.assertEqual((row["status"], sd_lane.runnable(row), row.get(sd_lane.TRAIN_PREPARING)),
                                 ("pending", False, old))
                sd_lane.set_hold(self.repo, 1, self.environ, held=False)
                self.assertEqual(sd_lane.settle_mark(self.store(), self.claimed_again(), "next",
                                                     self.repo)["expected_head"], head)

    def test_the_fence_marks_each_member_with_the_sent_train(self) -> None:
        """Class pass of sd:9923: a member claimed before its lead had no guard against a lone merge."""
        self.fenced_lead()
        self.assertEqual([row.get(sd_lane.TRAIN_SENT) for row in self.entries()], ["sd-train/abc"] * 3)

    def test_a_member_of_an_unsettled_train_joins_no_train_and_merges_alone_only_once_settled(self) -> None:
        self.queue_three()
        sd_lane.update(self.store(), lambda rows: rows[1].update({sd_lane.TRAIN_SENT: "sd-train/abc"}))
        self.train_states = ["open", "open"]
        sd_lane.run_lane(self.repo, self.environ, self.ship, self.gate)
        second = self.entries()[1]
        self.assertNotIn(2, [item for item, _onto in self.joins])
        self.assertNotIn(2, self.merges())
        self.assertEqual((second["status"], second[sd_lane.TRAIN_SENT]), ("pending", "sd-train/abc"))

    def test_a_lone_merge_put_back_after_a_failed_train_keeps_the_fenced_head(self) -> None:
        """Class pass of sd:9923: the claim's copy kept the pre-rebase head after the fence moved the row."""
        with patch_family(sd_lane, "merge_step", lambda *args: {
                "status": "failed", "step": "merge", "retryable": True, "reason": "a transient refusal"}):
            head = self.lead_rebased_requeued("failed")
        lead = self.entries()[0]
        self.assertEqual((lead["status"], lead["expected_head"]), ("pending", head))

    def test_a_new_entry_for_an_item_takes_over_its_unsettled_train(self) -> None:
        """Class pass of sd:9923: `lane retry` and a new enqueue copied the row without its train mark."""
        self.queue_three()
        sd_lane.update(self.store(), lambda rows: rows[0].update({"status": "failed", sd_lane.TRAIN_SENT: "sd-train/abc"}))
        last = self.entries()[0]
        copied = {key: value for key, value in last.items() if key != sd_lane.TRAIN_SENT}  # as `retry` keeps keys
        sd_lane.add_entry(self.store(), {**copied, "id": sd_lane.entry_id(), "status": "pending"})
        rows = [row for row in self.entries() if row["item"] == 1]
        self.assertEqual([(row["status"], row.get(sd_lane.TRAIN_SENT)) for row in rows],
                         [("failed", None), ("pending", "sd-train/abc")])

    def test_a_cancel_or_hold_of_a_row_in_an_unsettled_train_is_refused(self) -> None:
        self.queue_three()
        sd_lane.update(self.store(), lambda rows: rows[1].update({sd_lane.TRAIN_SENT: "sd-train/abc"}))
        for change in (lambda: sd_lane.cancel(self.repo, 2, self.environ),
                       lambda: sd_lane.set_hold(self.repo, 2, self.environ, held=True)):
            with self.assertRaises(sd_lane.LaneError) as refused:
                change()
            self.assertEqual(refused.exception.code, sd_lane.TRAIN_MERGING)
        self.assertEqual((self.entries()[1]["status"], bool(self.entries()[1].get("held"))), ("pending", False))

    def test_a_train_mark_that_names_no_train_branch_is_kept_and_holds_the_entry(self) -> None:
        """A mark of another shape proves nothing, so it clears nothing; its train may have landed, so the
        entry is put back, then held, never failed (class pass of sd:9923)."""
        self.queue_three()
        sd_lane.update(self.store(), lambda rows: rows[0].update({sd_lane.TRAIN_SENT: 7}))
        sd_lane.run_lane(self.repo, self.environ, self.ship, self.gate)
        sd_lane.run_lane(self.repo, self.environ, self.ship, self.gate)
        lead = self.entries()[0]
        self.assertNotIn(1, self.merges())
        self.assertEqual((lead["status"], lead.get("held"), lead[sd_lane.TRAIN_SENT]), ("pending", True, 7))
        self.assertIn("names no train branch", lead["retryable_fault"]["reason"])

    def caught_up_in_the_train(self, landing: str) -> None:
        """Main moves before the train prepares sd:2, and its prepare pushes a catch-up merge of it."""
        self.landing = {"status": landing, "pull": 9, "merge_commit": "c" * 40, "reason": "the train gate failed"}
        done: list[bool] = []

        def ship(argv: list[str], log: pathlib.Path) -> dict:
            if argv[2] == "prepare" and argv[argv.index("--item") + 1] == "2" and not done:
                done.append(True)
                self.commit_files(self.repo, {"later.txt": "l\n"}, "main moved again")
                git(self.repo, "push", "-q", "origin", "main")
                git(self.second, "fetch", "-q", "origin")
                git(self.second, "merge", "-q", "--no-ff", "--no-edit", "-m", "catch up", "origin/main")
                git(self.second, "push", "-q", "origin", "HEAD:refs/heads/second")
                self.calls.append(argv)
                return {"ok": True, "phase": "ready_to_send", "head": git(self.second, "rev-parse", "HEAD")}
            return self.ship(argv, log)
        self.queue_three()
        sd_lane.run_lane(self.repo, self.environ, ship, self.gate)

    def test_a_member_caught_up_in_a_train_that_did_not_land_runs_on_its_next_claim(self) -> None:
        """Review of sd:9923: a member's catch-up push in the train left its queued head behind."""
        self.caught_up_in_the_train("failed")
        second = self.entries()[1]
        self.assertNotEqual(second.get("code"), sd_lane.HEAD_MOVED, second.get("reason"))
        self.assertEqual(second["status"], "merged")

    def test_a_members_train_catch_up_becomes_its_queued_head(self) -> None:
        """Review of sd:9923: each train that did not land added a catch-up link to the queued head.

        Past `CATCH_UPS` links the member's next claim skipped it as moved.
        Its row now names the pushed catch-up, so each train adds one link
        at most, as a put-back does.
        """
        self.caught_up_in_the_train("failed")
        second = self.entries()[1]
        self.assertNotEqual(second.get("code"), sd_lane.HEAD_MOVED, second.get("reason"))
        self.assertEqual((second["status"], second["expected_head"]),
                         ("merged", git(self.second, "rev-parse", "HEAD")))

    def rebased_in_the_train(self, landing: str, pushed: bool = True,
                             after_push: Callable[[], None] = lambda: None) -> str:
        """Main moves, and sd:2's train prepare rebases it as a rebase policy's does; the rewritten head.

        `pushed` False is a prepare that refused after the rewrite and before its push; `after_push`
        runs once the rewrite is on `origin`.
        """
        self.landing = {"status": landing, "pull": 9, "merge_commit": "c" * 40, "reason": "the train gate failed"}
        done: list[str] = []

        def ship(argv: list[str], log: pathlib.Path) -> dict:
            if argv[2] == "prepare" and argv[argv.index("--item") + 1] == "2" and not done:
                self.commit_files(self.repo, {"later.txt": "l\n"}, "main moved again")
                git(self.repo, "push", "-q", "origin", "main")
                git(self.second, "fetch", "-q", "origin")
                git(self.second, "rebase", "-q", "origin/main")
                git(self.second, "commit", "-q", "--amend", "-m", "second\n\nDelivers: sd:2")
                done.append(git(self.second, "rev-parse", "HEAD"))
                self.calls.append(argv)
                if not pushed:
                    return {"ok": False, "phase": "review", "error": "local review blocking"}
                git(self.second, "push", "-q", "--force", "origin", "HEAD:refs/heads/second")
                after_push()
                return {"ok": True, "phase": "ready_to_send", "head": done[0]}
            return self.ship(argv, log)
        self.queue_three()
        sd_lane.run_lane(self.repo, self.environ, ship, self.gate)
        return done[0]

    def test_a_member_rebased_in_a_train_that_did_not_land_runs_on_its_next_claim(self) -> None:
        """Class pass of sd:9923: a rebase policy's prepare rewrites the branch, and the row kept the old head."""
        head = self.rebased_in_the_train("failed")
        second = self.entries()[1]
        self.assertNotEqual(second.get("code"), sd_lane.HEAD_MOVED, second.get("reason"))
        self.assertEqual((second["status"], second["expected_head"]), ("merged", head))

    def test_a_member_rebased_in_a_train_that_landed_reconciles(self) -> None:
        self.rebased_in_the_train("merged")
        self.assertEqual([entry["status"] for entry in self.entries()], ["merged"] * 3)

    def test_an_unpublished_rewrite_never_becomes_the_queued_head(self) -> None:
        """Round 3 of sd:9923: a rewrite only in the worktree went into the shared queue.

        Another lane host fetches `origin`, which still holds the queued head,
        so the row keeps it; this host's claim skips the worktree as moved, as
        the lone lane does for a prepare that refused after its rewrite.
        """
        queued = git(self.second, "rev-parse", "HEAD")
        head = self.rebased_in_the_train("failed", pushed=False)
        second = self.entries()[1]
        self.assertNotEqual(head, queued)
        self.assertEqual((second["expected_head"], second.get("code")), (queued, sd_lane.HEAD_MOVED))
        self.assertNotIn(sd_lane.TRAIN_PREPARING, second)

    def test_a_follow_write_that_fails_after_a_rebase_push_is_settled_by_the_members_claim(self) -> None:
        """Round 3 of sd:9923: the row kept the old head when the write after the push failed.

        The mark written before the prepare stays, so the member's own claim
        moves the row to the rewrite `origin` holds and runs it there.
        """
        armed: list[bool] = []
        real = sd_lane.update

        def update(queue: Any, change: Any, check: Any = None) -> Any:
            if armed:
                armed.clear()
                raise sd_lane.LaneError("the hub did not answer", code=sd_lane.HUB_UNAVAILABLE)
            return real(queue, change, check)
        with patch_family(sd_lane, "update", update):
            head = self.rebased_in_the_train("failed", after_push=lambda: armed.append(True))
        second = self.entries()[1]
        self.assertNotEqual(second.get("code"), sd_lane.HEAD_MOVED, second.get("reason"))
        self.assertEqual((second["status"], second["expected_head"]), ("merged", head))
        self.assertNotIn(sd_lane.TRAIN_PREPARING, second)

    def test_a_follow_that_cannot_read_the_rebased_head_keeps_the_mark(self) -> None:
        """Round 4 of sd:9923: both reads failed, so the follow dropped the mark and kept the old head."""
        self.queue_three()
        old = self.entries()[1]["expected_head"]
        sd_lane.update(self.store(), lambda rows: rows[1].update({sd_lane.TRAIN_PREPARING: old}))
        self.commit_files(self.repo, {"later.txt": "l\n"}, "main moved again")
        git(self.repo, "push", "-q", "origin", "main")
        git(self.second, "fetch", "-q", "origin")
        git(self.second, "rebase", "-q", "origin/main")
        git(self.second, "commit", "-q", "--amend", "-m", "second\n\nDelivers: sd:2")
        git(self.second, "push", "-q", "--force", "origin", "HEAD:refs/heads/second")
        with patch_family(sd_lane, "publish_git", lambda *args: None):  # both ls-remote reads fail
            followed = sd_lane.follow_prepare(self.store(), self.entries()[1], None)
        second = self.entries()[1]
        self.assertEqual((followed, second["expected_head"], second.get(sd_lane.TRAIN_PREPARING)), (None, old, old))

    def test_an_unread_follow_moves_the_member_to_its_prepared_head_on_its_claim(self) -> None:
        """Round 5 of sd:9923: the follow kept no prepared head, so the claim read the tree."""
        self.queue_three()
        old = self.entries()[1]["expected_head"]
        sd_lane.update(self.store(), lambda rows: rows[1].update({sd_lane.TRAIN_PREPARING: old}))
        self.commit_files(self.repo, {"later.txt": "l\n"}, "main moved again")
        git(self.repo, "push", "-q", "origin", "main")
        git(self.second, "fetch", "-q", "origin")
        git(self.second, "rebase", "-q", "origin/main")
        git(self.second, "commit", "-q", "--amend", "-m", "second\n\nDelivers: sd:2")
        git(self.second, "push", "-q", "--force", "origin", "HEAD:refs/heads/second")
        head = git(self.second, "rev-parse", "HEAD")
        with patch_family(sd_lane, "publish_git", lambda *args: None):
            self.assertIsNone(sd_lane.follow_prepare(self.store(), self.entries()[1], head))
        sd_lane.update(self.store(), lambda rows: rows[1].update(status="running", holder={"token": "next"}))
        with patch_family(sd_lane, "rebase_of", lambda *args: False):
            settled = sd_lane.settle_mark(self.store(), self.entries()[1], "next", self.repo)
        self.assertEqual(settled["expected_head"], head)

    def test_a_member_whose_mark_cannot_be_written_is_not_prepared_by_the_train(self) -> None:
        """No mark, no prepare: a write that fails before it leaves the branch where the row says."""
        armed: list[bool] = []
        real_update, real_left = sd_lane.update, sd_lane.left_stop

        def update(queue: Any, change: Any, check: Any = None) -> Any:
            if armed:
                armed.clear()
                raise sd_lane.LaneError("the hub did not answer", code=sd_lane.HUB_UNAVAILABLE)
            return real_update(queue, change, check)

        def left_stop(entry: dict, queue: Any, step: str = "merge") -> Any:
            answer = real_left(entry, queue, step)
            if entry["item"] == 2 and not self.joins[1:]:
                armed.append(True)
            return answer
        logs: list[str] = []
        real_ship = self.ship

        def ship(argv: list[str], log: pathlib.Path) -> dict:
            logs.append(log.name)
            return real_ship(argv, log)
        self.queue_three()
        with patch_family(sd_lane, "update", update), patch_family(sd_lane, "left_stop", left_stop):
            sd_lane.run_lane(self.repo, self.environ, ship, self.gate)
        self.assertFalse([name for name in logs if name.startswith("train-prepare-2-")])
        self.assertEqual(self.entries()[1]["status"], "merged")  # its own claim prepares it

    def test_a_member_the_train_never_prepared_keeps_its_queued_head(self) -> None:
        """Round 3 of sd:9923: an amend made after the enqueue became the queued head with no prepare.

        The member's head check refuses it, so the train runs no prepare and
        moves no row; its own claim skips it as moved (sd:3413).
        """
        self.queue_three()
        queued = self.entries()[1]["expected_head"]
        git(self.second, "commit", "-q", "--amend", "-m", "second, reworded")
        sd_lane.run_lane(self.repo, self.environ, self.ship, self.gate)
        second = self.entries()[1]
        self.assertEqual((second["expected_head"], second.get("code")), (queued, sd_lane.HEAD_MOVED))

    def test_a_members_row_follows_its_prepare_before_the_train_gate(self) -> None:
        """A train that stops in its gate or merge writes no train record; the row must have moved by then."""
        seen: list[tuple[str, str]] = []
        self.during_gate = lambda: seen.append((self.entries()[1]["expected_head"],
                                                git(self.second, "rev-parse", "HEAD")))
        queued = git(self.second, "rev-parse", "HEAD")
        head = self.rebased_in_the_train("failed")
        self.assertEqual((seen[0], head != queued), ((head, head), True))

    def test_a_member_enqueued_again_during_its_train_prepare_keeps_the_head_it_queued(self) -> None:
        """The row moves only while it is pending at the head the train read; any other write wins."""
        self.queue_three()
        row = self.entries()[1]
        self.commit_files(self.second, {"more.txt": "m\n"}, "more")
        head = git(self.second, "rev-parse", "HEAD")
        for change in ({"expected_head": "f" * 40}, {"status": "cancelled"}):
            with self.subTest(change=change):
                sd_lane.update(self.store(), lambda rows, change=change: rows[1].update(
                    {"status": "pending", "expected_head": row["expected_head"], **change}))
                self.assertIsNone(sd_lane.follow_prepare(self.store(), row, head))  # the member drops out
                self.assertEqual({key: self.entries()[1][key] for key in change}, change)
        git(self.second, "push", "-q", "origin", "HEAD:refs/heads/second")
        sd_lane.update(self.store(), lambda rows: rows[1].update(status="pending", expected_head=row["expected_head"]))
        self.assertEqual((sd_lane.follow_prepare(self.store(), row, head)["expected_head"],
                          self.entries()[1]["expected_head"]), (head, head))
        sd_lane.update(self.store(), lambda rows: rows[1].update(expected_head=row["expected_head"],
                                                                 train_preparing=row["expected_head"]))
        self.assertEqual(sd_lane.follow_prepare(self.store(), row, None), row)  # no head it can name: nothing moves
        self.assertNotIn(sd_lane.TRAIN_PREPARING, self.entries()[1])  # and the mark goes

    def test_a_member_caught_up_in_a_train_that_landed_reconciles(self) -> None:
        self.caught_up_in_the_train("merged")
        self.assertEqual([entry["status"] for entry in self.entries()], ["merged"] * 3)

    def test_a_member_fenced_for_the_train_refuses_a_cancel_or_hold_until_it_ends(self) -> None:
        """Review of sd:9923: a cancel after the last fence reported success, and the train merged it."""
        refused: list[str | None] = []

        def change_second() -> None:
            for change in (lambda: sd_lane.cancel(self.repo, 2, self.environ),
                           lambda: sd_lane.set_hold(self.repo, 2, self.environ, held=True)):
                try:
                    change()
                    refused.append(None)
                except sd_lane.LaneError as error:
                    refused.append(error.code)
        self.after_ready = change_second
        self.queue_three()
        sd_lane.run_lane(self.repo, self.environ, self.ship, self.gate)
        self.assertEqual(refused, [sd_lane.TRAIN_MERGING] * 2)
        self.assertEqual([entry["status"] for entry in self.entries()], ["merged"] * 3)

    def test_a_train_mark_whose_lead_is_not_merging_blocks_no_cancel(self) -> None:
        """A lead that stopped or was reclaimed leaves its mark; the member cancels as any pending entry."""
        self.queue_three()
        lead = self.entries()[0]["id"]
        sd_lane.update(self.store(), lambda rows: rows[1].update(train_of=lead))
        self.assertEqual(sd_lane.cancel(self.repo, 2, self.environ)["status"], "cancelled")

    def test_a_later_train_of_the_lead_clears_the_mark_of_a_member_it_left_out(self) -> None:
        self.queue_three()
        lead = sd_lane.claim_entry(self.store(), "mine")
        sd_lane.update(self.store(), lambda rows: rows[2].update(train_of=lead["id"]))
        sd_lane.advance(self.store(), lead, "mine", "train", [self.entries()[1]])
        entries = self.entries()
        self.assertEqual((entries[1].get("train_of"), "train_of" in entries[2]), (lead["id"], False))
        self.assertEqual(sd_lane.cancel(self.repo, 3, self.environ)["status"], "cancelled")
        with self.assertRaises(sd_lane.LaneError) as merging:
            sd_lane.cancel(self.repo, 2, self.environ)
        self.assertEqual(merging.exception.code, sd_lane.TRAIN_MERGING)

    def test_a_member_cancelled_during_the_train_lands_nothing(self) -> None:
        def cancel_second() -> None:
            sd_lane.update(self.store(), lambda rows: rows[1].update(status="cancelled"))
        self.on_join[3] = cancel_second
        self.queue_three()
        sd_lane.run_lane(self.repo, self.environ, self.ship, self.gate)
        self.assertEqual(self.landed, [])
        landing = self.entries()[0]["train_landing"]
        self.assertEqual(landing["status"], "skipped")
        self.assertIn("sd:2 left the queue, moved or is held", landing["reason"])


class SettleReordered(unittest.TestCase):
    """Lane prepare of sd:9899 (note #71950): X and C move ahead of B while A runs; C is gated on A and B."""

    def test_a_follower_moved_ahead_of_a_pending_prerequisite_is_waited_for_by_no_one(self) -> None:
        rows = [{"id": "A", "item": 1, "status": "running"}, {"id": "X", "item": 4, "status": "pending"},
                {"id": "C", "item": 3, "status": "pending"}, {"id": "B", "item": 2, "status": "pending"}]
        gate: sd_lane.SpeculativeGate

        def target() -> None:
            while not gate.cancelled:
                time.sleep(0.01)
        gate = sd_lane.SpeculativeGate(target, "C on A and B", ("C", "h"), ("A", "B"))
        gate.start()
        self.addCleanup(gate.cancel_gate)
        gates = [gate]
        with patch_family(sd_lane, "read_queue", lambda queue: rows):
            rows[0]["status"] = "merged"
            sd_lane.settle_gates(gates, {"id": "A", "item": 1}, {"status": "merged"}, sd_lane.clock() + 3, object())
            rows[1]["status"] = "failed"
            started = time.monotonic()
            sd_lane.settle_gates(gates, {"id": "X", "item": 4}, {"status": "failed"}, sd_lane.clock() + 3, object())
        self.assertLess(time.monotonic() - started, 1, "the failed X waited for C's gate with B still pending")
        self.assertEqual(gates, [])
        self.assertTrue(gate.cancelled)
        self.assertIn("sd:2", gate.why)


class SettlePrerequisite(unittest.TestCase):
    """Lane prepare of sd:9899 (note #72581): C is gated on A and B; A merges, then B is in each state, X fails.

    Settlement may wait for C's gate only once every entry it predicted
    landed, in its order; a prerequisite that cannot land first ends it.
    """

    def gate_on(self, chain: tuple[str, ...]) -> sd_lane.SpeculativeGate:
        gate: sd_lane.SpeculativeGate

        def target() -> None:
            while not gate.cancelled:
                time.sleep(0.01)
        gate = sd_lane.SpeculativeGate(target, "C on its chain", ("C", "h"), chain)
        gate.start()
        self.addCleanup(gate.cancel_gate)
        return gate

    def settle(self, gates: list, rows: list[dict], entry: dict, status: str) -> float:
        started = time.monotonic()
        with patch_family(sd_lane, "read_queue", lambda queue: rows):
            sd_lane.settle_gates(gates, entry, {"status": status}, sd_lane.clock() + 3, object())
        return time.monotonic() - started

    def after_x_fails(self, b: dict | None) -> tuple[list, sd_lane.SpeculativeGate, float]:
        rows = [{"id": "A", "item": 1, "status": "merged"}, {"id": "X", "item": 4, "status": "pending"},
                *([b] if b is not None else []), {"id": "C", "item": 3, "status": "pending"}]
        gate = self.gate_on(("A", "B"))
        gates = [gate]
        self.settle(gates, rows, {"id": "A", "item": 1}, "merged")
        rows[1]["status"] = "failed"
        return gates, gate, self.settle(gates, rows, {"id": "X", "item": 4}, "failed")

    def test_a_prerequisite_that_cannot_land_first_ends_the_gate_unwaited(self) -> None:
        for name, b in [("held", {"status": "pending", "held": True}), ("cancelled", {"status": "cancelled"}),
                        ("failed", {"status": "failed"}), ("skipped", {"status": "skipped"}),
                        ("prepared", {"status": "prepared"}), ("merged elsewhere", {"status": "merged"}),
                        ("removed", None)]:
            with self.subTest(name):
                gates, gate, waited = self.after_x_fails(None if b is None else {"id": "B", "item": 2, **b})
                self.assertLess(waited, 1, f"{name}: X's settlement waited for C's gate")
                self.assertEqual(gates, [], f"{name}: C's gate was kept")
                self.assertTrue(gate.cancelled)
                self.assertIn("(B)" if b is None else "sd:2", gate.why)

    def test_a_running_prerequisite_keeps_the_gate_unwaited(self) -> None:
        gates, gate, waited = self.after_x_fails({"id": "B", "item": 2, "status": "running"})
        self.assertLess(waited, 1, "X's settlement waited for C's gate with B still running")
        self.assertEqual(gates, [gate])
        self.assertFalse(gate.cancelled)

    def test_a_pending_prerequisite_ahead_keeps_the_gate_unwaited(self) -> None:
        gates, gate, waited = self.after_x_fails({"id": "B", "item": 2, "status": "pending"})
        self.assertLess(waited, 1)
        self.assertEqual(gates, [gate])
        self.assertFalse(gate.cancelled)

    def test_a_prerequisite_merged_out_of_order_ends_the_gate(self) -> None:
        rows = [{"id": "B", "item": 2, "status": "merged"}, {"id": "C", "item": 3, "status": "pending"},
                {"id": "A", "item": 1, "status": "pending", "held": True}]
        gate = self.gate_on(("A", "B"))
        gates = [gate]
        waited = self.settle(gates, rows, {"id": "B", "item": 2}, "merged")
        self.assertLess(waited, 1, "B's settlement waited for C's gate with A not landed")
        self.assertEqual(gates, [])
        self.assertTrue(gate.cancelled)

    def test_every_prerequisite_landed_in_order_is_waited_for(self) -> None:
        rows = [{"id": "A", "item": 1, "status": "merged"}, {"id": "B", "item": 2, "status": "pending"},
                {"id": "C", "item": 3, "status": "pending"}]
        gate = sd_lane.SpeculativeGate(lambda: None, "C on A and B", ("C", "h"), ("A", "B"))
        joined: list[float] = []
        gate.join = lambda timeout=None: joined.append(timeout)  # type: ignore[method-assign]
        gates = [gate]
        self.settle(gates, rows, {"id": "A", "item": 1}, "merged")
        self.assertEqual(joined, [])
        rows[1]["status"] = "merged"
        self.settle(gates, rows, {"id": "B", "item": 2}, "merged")
        self.assertEqual(len(joined), 1)
        self.assertEqual(gates, [gate])


class DepthTwo(Trees):
    """pack sd:7412, slice 2: the entry after next is gated on both predicted landings, chained.

    The recorder lands every merged entry as GitHub's squash would, so each
    gated tree can be held against the real catch-up after the run.
    """

    def setUp(self) -> None:
        super().setUp()
        self.third = self.branch("third", {"three.txt": "3\n"})
        self.fourth = self.branch("fourth", {"four.txt": "4\n"})
        self.trees = {1: self.first, 2: self.second, 3: self.third, 4: self.fourth}
        self.landed: dict[int, str] = {}

    def queue_all(self, count: int) -> None:
        for item in range(1, count + 1):
            sd_lane.enqueue_entry(self.trees[item], item, f"fix: {item}", self.body, self.environ, manual=True,
                                  claim="deliver")

    def ship(self, argv: list[str], log: pathlib.Path) -> dict:
        verb, item = argv[2], int(argv[argv.index("--item") + 1])
        if verb == "merge":
            git(self.repo, "fetch", "-q", "origin")
            tree = self.caught_up(git(self.trees[item], "rev-parse", "HEAD"), "origin/main")
            self.landed[item] = git(self.repo, "commit-tree", tree, "-p", "origin/main", "-m", f"{item} (#{item})")
            git(self.repo, "push", "-q", "origin", f"{self.landed[item]}:refs/heads/main")
        return Lane.ship(self, argv, log)

    def passing(self, root: pathlib.Path, head: str, base: str) -> dict:
        self.gates.append((root, head, base))
        return {"status": "success", "summary": "sd-check pass (check pass)", "receipt_revision": 1}

    def endless(self, root: pathlib.Path, head: str, base: str) -> dict:
        """A gate whose child sleeps far past the run, as the real gate runs `sd-check`; it marks its pid."""
        self.gates.append((root, head, base))
        mark = self.tmp / f"gate-{root.name}.pid"
        child = f"import os, pathlib, time; pathlib.Path({str(mark)!r}).write_text(str(os.getpid())); time.sleep(60)"
        code, _, _ = sd_lane.gate_run()([sys.executable, "-c", child], dict(os.environ), root, 120)
        return {"status": "failure", "summary": f"exit {code}"}

    def wait_for_gates(self, *names: str) -> None:
        for _ in range(200):  # bounded: a gate that never starts fails on the pid read
            if all((self.tmp / f"gate-{name}.pid").exists() and (self.tmp / f"gate-{name}.pid").read_text()
                   for name in names):
                return
            time.sleep(0.05)

    def assert_ended(self, *names: str) -> None:
        for name in names:
            pid = int((self.tmp / f"gate-{name}.pid").read_text())
            self.addCleanup(end_group, pid)
            for _ in range(100):
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.05)
            else:
                self.fail(f"the gate for {name} outlived the run")

    def tree(self, rev: str) -> str:
        return git(self.repo, "rev-parse", f"{rev}^{{tree}}")

    def test_each_entry_is_gated_once_two_ahead_on_the_chained_landings(self) -> None:
        self.queue_all(4)
        fork = git(self.repo, "rev-parse", "origin/main")
        sd_lane.run_lane(self.repo, self.environ, self.ship, self.passing)
        self.assertEqual([entry["status"] for entry in self.entries()], ["merged"] * 4)
        self.assertEqual(sorted(root.name for root, _, _ in self.gates), ["fourth", "second", "third"])
        gated = {root.name: (head, base) for root, head, base in self.gates}
        head, base = gated["third"]
        # Gated while entry 1 shipped: entry 2's landing is predicted on entry 1's predicted landing on the fork.
        self.assertNotEqual(git(self.repo, "rev-parse", f"{base}^"), self.landed[1])
        self.assertEqual(git(self.repo, "rev-parse", f"{base}^^"), fork)
        self.assertEqual(self.tree(f"{base}^"), self.tree(self.landed[1]))
        self.assertEqual(self.tree(base), self.tree(self.landed[2]))
        self.assertEqual(self.tree(head), self.caught_up(git(self.third, "rev-parse", "HEAD"), self.landed[2]))
        head, base = gated["fourth"]
        self.assertEqual(git(self.repo, "rev-parse", f"{base}^^"), self.landed[1])
        self.assertEqual(self.tree(base), self.tree(self.landed[3]))
        self.assertEqual(self.tree(head), self.caught_up(git(self.fourth, "rev-parse", "HEAD"), self.landed[3]))
        self.assertEqual([(entry["speculation"]["after"], entry["speculation"]["depth"], entry["speculation"]["status"])
                          for entry in self.entries()[1:]], [(1, 1, "success"), (2, 2, "success"), (3, 2, "success")])

    def test_a_failure_ahead_cancels_both_gates_and_the_next_entry_gates_again(self) -> None:
        self.queue_all(3)
        self.answers[(1, "prepare")] = {"ok": False, "phase": "review_blocked", "error": "a blocking finding"}

        def gate(root: pathlib.Path, head: str, base: str) -> dict:
            return self.endless(root, head, base) if len(self.gates) < 2 else self.passing(root, head, base)

        def ship(argv: list[str], log: pathlib.Path) -> dict:
            self.wait_for_gates("second", "third")
            return self.ship(argv, log)
        sd_lane.run_lane(self.repo, self.environ, ship, gate, deadline=sd_lane.clock() + 20)
        self.assert_ended("second", "third")
        self.assertEqual([root.name for root, _, _ in self.gates], ["second", "third", "third"])
        self.assertEqual([entry["status"] for entry in self.entries()], ["failed", "merged", "merged"])
        cancelled = self.entries()[1]["speculation"]
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertIn("sd:1 did not merge", cancelled["reason"])
        again = self.entries()[2]["speculation"]
        self.assertEqual((again["after"], again["depth"], again["status"]), (2, 1, "success"))

    def test_the_runs_deadline_cancels_both_gates(self) -> None:
        self.queue_all(3)

        def ship(argv: list[str], log: pathlib.Path) -> dict:
            self.wait_for_gates("second", "third")
            return self.ship(argv, log)
        started = time.monotonic()
        answer = sd_lane.run_lane(self.repo, self.environ, ship, self.endless, deadline=sd_lane.clock() + 3)
        self.assertLess(time.monotonic() - started, 30)
        self.assert_ended("second", "third")
        self.assertEqual(answer["speculative_gate"], "cancelled")
        self.assertIn("budget", answer["stopped"])
        self.assertEqual([entry["status"] for entry in self.entries()], ["merged", "pending", "pending"])

    def test_a_refresh_waiting_after_an_entry_waits_for_no_next_gate(self) -> None:
        """sd:13983: the runner waited out the next entry's gate before it saw the refresh, so the refresh waited."""
        self.queue_all(3)
        self.root.mkdir(parents=True, exist_ok=True)
        refresh = open(self.root / "refresh.lock", "a", encoding="utf-8")
        self.addCleanup(refresh.close)

        def ship(argv: list[str], log: pathlib.Path) -> dict:
            self.wait_for_gates("second", "third")
            if argv[2] == "merge":  # the drain holds it, then waits for runner locks
                fcntl.flock(refresh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return self.ship(argv, log)
        started = time.monotonic()
        answer = sd_lane.run_lane(self.repo, self.environ, ship, self.endless, deadline=sd_lane.clock() + 600)
        self.assertLess(time.monotonic() - started, 30, "the run waited on a gate while a refresh waited")
        self.assert_ended("second", "third")
        self.assertIn("a refresh waits for the lanes", answer["stopped"])
        self.assertEqual([entry["status"] for entry in self.entries()], ["merged", "pending", "pending"])

    def test_a_sigterm_mid_prepare_ends_both_gates_first(self) -> None:
        self.queue_all(3)
        self.assert_termed_run(["second", "third"])
        self.assertEqual([(entry["speculation"]["after"], entry["speculation"]["status"])
                          for entry in self.entries()[1:]], [(1, "cancelled"), (2, "cancelled")])


class Landing(Lane):
    """sd:2568: after a merge, clean up, note the item and fast-forward the main checkout."""

    def setUp(self) -> None:
        super().setUp()
        git(self.repo, "push", "-q", "-u", "origin", "main")
        if str(REPO_ROOT / "dashboard") not in sys.path:  # as sd_lane.local_data adds it
            sys.path.insert(0, str(REPO_ROOT / "dashboard"))
        from sd_dashboard import health_collectors
        # No process works in a test tree; the real lsof gave no answer under load (sd:7025).
        self.cwds = mock.patch.object(health_collectors, "_cwds", return_value=[])
        self.cwds.start()
        self.addCleanup(self.cwds.stop)

    def topic(self, name: str = "topic") -> tuple[pathlib.Path, str]:
        """A pushed worktree whose commit tracks a file, a nested file and a symlink, as a real one does."""
        tree = self.worktree(name)
        (tree / "pkg/mod").mkdir(parents=True)
        (tree / "README.md").write_text("readme\n", encoding="utf-8")
        (tree / "pkg/mod/a.py").write_text("A = 1\n", encoding="utf-8")
        (tree / "link").symlink_to("README.md")
        git(tree, "add", "-A")
        git(tree, "commit", "-q", "-m", name)
        git(tree, "push", "-q", "origin", name)
        return tree, git(tree, "rev-parse", "HEAD")

    def merge_lands(self, tree: pathlib.Path, item: int, head: str) -> None:
        sd_lane.enqueue_entry(tree, item, "fix: t", self.body, self.environ, manual=True, claim="deliver")
        self.answers[(item, "prepare")] = {"ok": True, "phase": "ready_to_send", "head": head}
        self.answers[(item, "merge")] = {"ok": True, "phase": "merged", "merge_commit": "c0ffee" * 6 + "c0ff"}

    def drain(self, ship=None) -> dict:
        return sd_lane.run_lane(self.repo, self.environ, ship or self.ship)

    def remote_branches(self) -> list[str]:
        return git(self.origin, "for-each-ref", "--format=%(refname:short)", "refs/heads").split()

    def advance_origin_main(self) -> str:
        upstream = self.tmp / "upstream"
        subprocess.run(["git", "clone", "-q", str(self.origin), str(upstream)], check=True)
        git(upstream, "-c", "user.email=t@example.test", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "landed")
        git(upstream, "push", "-q", "origin", "main")
        return git(upstream, "rev-parse", "HEAD")

    def test_a_merged_worktree_stays_and_the_note_names_its_removal_command(self) -> None:
        """The review's race (sd:2568): removal can race a live builder, so the runner never removes the worktree."""
        tree, head = self.topic()
        self.merge_lands(tree, 1, head)
        self.drain()
        self.assertEqual((tree / "pkg/mod/a.py").read_text(encoding="utf-8"), "A = 1\n")
        self.assertEqual(os.readlink(tree / "link"), "README.md")
        self.assertEqual(git(self.repo, "rev-parse", "refs/heads/topic"), head)
        self.assertEqual(self.remote_branches(), ["main"])
        remove = f"git -C {self.repo} worktree remove {tree} && git -C {self.repo} update-ref -d refs/heads/topic {head}"
        [(item, body, main)] = self.notes
        self.assertEqual((item, main), (1, self.repo))
        self.assertEqual(body, f"Landed: merged at c0ffeec0ffee (head {head[:12]}). Cleanup: removed origin/topic, "
                               f"worktree {tree} and branch topic kept on {sd_lane.this_host()} for removal once the builder stops. "
                               f"Recover: git branch topic {head}. Remove: {remove}")
        entry = self.entries()[0]
        self.assertEqual((entry["status"], entry["remove"]), ("merged", remove))
        subprocess.run(remove, shell=True, check=True, capture_output=True)  # the printed command works as printed
        self.assertFalse(tree.exists())
        self.assertEqual(git(self.repo, "branch", "--list", "topic"), "")

    def watched(self, *items: int) -> list[str]:
        lines: list[str] = []
        self.assertEqual(sd_lane.watch_items(self.store(), list(items), write=lines.append), 0)
        return lines

    def test_the_watch_after_a_merge_removes_a_clean_stopped_worktree_and_its_branches(self) -> None:
        """sd:6727: the operator ran the landing note's removal command by hand three times in one day."""
        tree, head = self.topic()
        self.merge_lands(tree, 1, head)
        self.drain()
        git(self.origin, "update-ref", "refs/heads/topic", head)  # a remote branch the landing left
        removed = f"Removed: worktree {tree}, branch topic, origin/topic (merged head {head[:12]})"
        lines = self.watched(1)
        self.assertEqual(lines, ["pack sd:1 merged at c0ffeec0ffee", f"pack sd:1 {removed}; the builder had stopped."])
        self.assertFalse(tree.exists())
        self.assertEqual(git(self.repo, "branch", "--list", "topic"), "")
        self.assertEqual(self.remote_branches(), ["main"])
        self.assertEqual(self.notes[-1][1], f"{removed}; the builder had stopped.")
        self.assertEqual(self.watched(1), ["pack sd:1 merged at c0ffeec0ffee"])  # gone: nothing left to do

    def test_a_read_only_folder_in_build_output_leaves_no_half_removed_worktree(self) -> None:
        """sd:11506: `git worktree remove` deleted every tracked file, then stopped at a folder it could not delete
        in ignored build output; the lane kept a tree whose status read every file deleted. The watch finishes
        the removal git began, so the tree, its entry and its branch all go."""
        tree, head = self.topic()
        git(tree, "config", "core.excludesFile", str(self.tmp / "ignore"))
        (self.tmp / "ignore").write_text("target/\n", encoding="utf-8")
        locked = tree / "target" / "debug" / "locked"
        locked.mkdir(parents=True)
        (locked / "build.o").write_text("object\n", encoding="utf-8")
        locked.chmod(0o555)
        self.addCleanup(lambda: locked.exists() and locked.chmod(0o755))
        self.merge_lands(tree, 1, head)
        self.drain()
        lines = self.watched(1)
        self.assertTrue(lines[-1].startswith("pack sd:1 Removed: worktree"), lines)
        self.assertFalse(tree.exists())
        self.assertNotIn(str(tree), git(self.repo, "worktree", "list", "--porcelain"))
        self.assertEqual(git(self.repo, "branch", "--list", "topic"), "")

    def test_a_merged_worktree_whose_delivery_is_pending_is_kept_for_its_reconcile(self) -> None:
        """Review of sd:9923: `sd-ship reconcile` runs in the worktree the watch and the prune removed."""
        tree, head = self.topic()
        self.merge_lands(tree, 1, head)
        self.answers[(1, "merge")] = {**DELIVERY_HELD, "merge_commit": "c0ffee" * 6 + "c0ff"}
        self.drain()
        entry = self.entries()[0]
        self.assertIn("delivery pending", sd_lane.reap(self.store(), entry))
        self.assertTrue(tree.exists())
        landed = [body for _, body, _ in self.notes if body.startswith("Landed")]
        self.assertIn("delivery pending", landed[0])

    def test_a_landing_whose_delivery_is_pending_cleans_nothing_up(self) -> None:
        """Review of sd:9923: the landing deleted origin's branch and named the removal of the
        checkout `sd-ship reconcile` still runs in."""
        tree, head = self.topic()
        self.merge_lands(tree, 1, head)
        self.answers[(1, "merge")] = {**DELIVERY_HELD, "merge_commit": "c0ffee" * 6 + "c0ff"}
        self.drain()
        [landed] = [body for _, body, _ in self.notes if body.startswith("Landed")]
        self.assertNotIn("Remove:", landed)
        self.assertIn("topic", self.remote_branches())
        self.assertIn("delivery pending", sd_lane.reap(self.store(), self.entries()[0]))
        sd_lane.delivery_settled(tree, 1, "c0ffee" * 6 + "c0ff", self.environ)
        self.assertTrue(sd_lane.reap(self.store(), self.entries()[0]).startswith("Removed: worktree"))
        self.assertFalse(tree.exists())

    def test_a_reconcile_that_delivers_clears_the_pending_delivery(self) -> None:
        """Review of sd:9923: a successful `sd-ship reconcile` left the row reading delivery pending."""
        tree, head = self.topic()
        self.merge_lands(tree, 1, head)
        self.answers[(1, "merge")] = {**DELIVERY_HELD, "merge_commit": "c0ffee" * 6 + "c0ff"}
        self.drain()
        self.assertFalse(sd_lane.merge_delivered(self.entries()[0]))
        sd_lane.delivery_settled(tree, 1, "c0ffee" * 6 + "c0ff", self.environ)
        entry = self.entries()[0]
        self.assertTrue(sd_lane.merge_delivered(entry), entry)
        self.assertNotIn("delivery pending", entry.get("reason") or "")
        sd_lane.delivery_settled(tree, 1, "c0ffee" * 6 + "c0ff", self.environ)  # twice: nothing left to change
        self.assertEqual(self.entries(), [entry])

    def test_a_reconcile_clears_only_the_merge_it_delivered(self) -> None:
        """Class pass of sd:9923: the clear matched the item alone, so another merge of it read delivered."""
        tree, head = self.topic()
        self.merge_lands(tree, 1, head)
        self.answers[(1, "merge")] = {**DELIVERY_HELD, "merge_commit": "c0ffee" * 6 + "c0ff"}
        self.drain()
        other = {**self.entries()[0], "id": "another-merge", "merge_commit": "d" * 40}
        sd_lane.update(self.store(), lambda rows: rows.append(other))
        self.assertEqual(sd_lane.delivery_settled(tree, 1, "c0ffee" * 6 + "c0ff", self.environ), 1)
        pending = {row["merge_commit"]: bool(row.get("delivery_pending")) for row in self.entries()}
        self.assertEqual(pending, {"c0ffee" * 6 + "c0ff": False, "d" * 40: True})
        self.assertEqual(sd_lane.delivery_settled(tree, 1, "", self.environ), 0)  # no commit matches nothing
        self.assertEqual(sd_lane.delivery_settled(tree, 1, "e" * 40, self.environ), 0)

    def test_a_reconcile_before_the_runners_record_keeps_it_from_reading_pending(self) -> None:
        """Class pass of sd:9923: `sd-ship` answered delivery pending, a reconcile delivered, and the
        runner then recorded the stale answer; nothing cleared it again."""
        tree, head = self.topic()
        self.merge_lands(tree, 1, head)

        def ship(argv: list[str], log: pathlib.Path) -> dict:
            answer = self.ship(argv, log)
            if argv[2] == "merge":
                sd_lane.delivery_settled(tree, 1, "c0ffee" * 6 + "c0ff", self.environ)  # the row is still running
            return answer
        self.answers[(1, "merge")] = {**DELIVERY_HELD, "merge_commit": "c0ffee" * 6 + "c0ff"}
        self.drain(ship)
        entry = self.entries()[0]
        self.assertTrue(sd_lane.merge_delivered(entry), entry)

    def test_an_older_prs_reconcile_keeps_the_running_entrys_confirmation(self) -> None:
        """Review of sd:9923: a reconcile of an older merge overwrote the running row's mark, so the
        runner's stale answer for the delivered merge read pending again."""
        tree, head = self.topic()
        self.merge_lands(tree, 1, head)

        def ship(argv: list[str], log: pathlib.Path) -> dict:
            answer = self.ship(argv, log)
            if argv[2] == "merge":
                sd_lane.delivery_settled(tree, 1, "c0ffee" * 6 + "c0ff", self.environ)
                sd_lane.delivery_settled(tree, 1, "d" * 40, self.environ)  # an older pull request's merge
            return answer
        self.answers[(1, "merge")] = {**DELIVERY_HELD, "merge_commit": "c0ffee" * 6 + "c0ff"}
        self.drain(ship)
        entry = self.entries()[0]
        self.assertTrue(sd_lane.merge_delivered(entry), entry)

    def test_a_reconcile_of_another_merge_leaves_the_runners_record_pending(self) -> None:
        tree, head = self.topic()
        self.merge_lands(tree, 1, head)

        def ship(argv: list[str], log: pathlib.Path) -> dict:
            if argv[2] == "merge":
                sd_lane.delivery_settled(tree, 1, "d" * 40, self.environ)
            return self.ship(argv, log)
        self.answers[(1, "merge")] = {**DELIVERY_HELD, "merge_commit": "c0ffee" * 6 + "c0ff"}
        self.drain(ship)
        self.assertEqual(self.entries()[0].get("delivery_pending"), True)

    def test_a_hub_stop_record_written_after_a_reconcile_does_not_read_pending(self) -> None:
        """Class pass of sd:9923: the outcome a stopped runner left is the same stale answer."""
        outcome = {"status": "merged", "merge_commit": "c" * 40, "delivery_pending": True, "code": "held",
                   "reason": "merged; delivery pending: verify"}
        row = {"item": 1, "status": "running", "holder": {}, "expected_head": "h", "delivery_settled": "c" * 40}
        sd_lane.resume_stopped(row, {"outcome": dict(outcome), "at": "now"})
        self.assertTrue(sd_lane.merge_delivered(row), row)
        other = {**row, "status": "running", "delivery_settled": "d" * 40}
        other.pop("merge_commit")
        sd_lane.resume_stopped(other, {"outcome": dict(outcome), "at": "now"})
        self.assertEqual((other["status"], other.get("delivery_pending")), ("merged", True))

    def test_a_held_dirty_or_moved_merged_worktree_is_kept_and_tried_again(self) -> None:
        import sd_db
        from sd_db import sessions
        tree, head = self.topic()
        self.merge_lands(tree, 1, head)
        self.drain()
        landed = len(self.notes)
        connection = sd_db.connect(home=self.tmp)
        try:
            sessions.beat(connection, "session-a", machine=sd_lane.this_host(), cwd=None,
                          found=sessions.worktrees([str(tree)]))
            connection.commit()
            [line] = self.watched(1)[1:]
            self.assertIn(f"kept {tree}: a live session holds it", line)
            sessions.end(connection, "session-a")
            connection.commit()
        finally:
            connection.close()
        (tree / "scratch").write_text("x\n", encoding="utf-8")
        self.assertEqual(self.watched(1)[1:], [f"pack sd:1 kept {tree}: it has uncommitted changes"])
        (tree / "scratch").unlink()
        git(tree, "commit", "-q", "--allow-empty", "-m", "later")
        self.assertEqual(self.watched(1)[1:], [f"pack sd:1 kept {tree}: its tip is not the merged head {head[:12]}"])
        self.assertTrue(tree.exists())
        self.assertEqual(len(self.notes), landed)  # the landing's note, with its command, still stands
        git(tree, "reset", "-q", "--hard", head)
        self.assertEqual(self.watched(1)[1][:24], "pack sd:1 Removed: workt")

    def test_a_merged_worktree_on_another_branch_at_the_merged_head_is_kept(self) -> None:
        """Review of sd:6727: a new task branch started at the merged head is not the merged branch."""
        tree, head = self.topic()
        self.merge_lands(tree, 1, head)
        self.drain()
        git(tree, "switch", "-q", "-c", "next-task")
        self.assertEqual(self.watched(1)[1:], [f"pack sd:1 kept {tree}: it is on next-task, not the merged branch "
                                               "topic"])
        self.assertTrue(tree.exists())
        self.assertEqual(git(tree, "rev-parse", "refs/heads/next-task"), head)

    def test_an_active_build_keeps_a_merged_worktree(self) -> None:
        import sd_db
        tree, head = self.topic()
        self.merge_lands(tree, 1, head)
        self.drain()
        connection = sd_db.connect(home=self.tmp)
        try:
            connection.execute("PRAGMA foreign_keys = OFF")
            connection.execute("INSERT INTO build (id, item, role, status) VALUES (9, 1, 'author', 'done')")
            connection.execute("INSERT INTO build (id, item, role, status) VALUES (7, 1, 'author', 'running')")
            connection.commit()
            self.assertEqual(self.watched(1)[1:], [f"pack sd:1 kept {tree}: build 7 of item 1 is active"])
            connection.execute("UPDATE build SET status = 'done' WHERE id = 7")
            connection.commit()
        finally:
            connection.close()
        self.assertEqual(self.watched(1)[1][:24], "pack sd:1 Removed: workt")

    def test_ignored_data_beyond_build_output_keeps_a_merged_worktree(self) -> None:
        """Review of sd:6727: `git worktree remove` deletes ignored files without --force."""
        tree, head = self.topic()
        self.merge_lands(tree, 1, head)
        self.drain()
        (self.repo / ".git/info/exclude").write_text(".env\n__pycache__/\n", encoding="utf-8")
        (tree / "__pycache__").mkdir()
        (tree / "__pycache__/a.pyc").write_bytes(b"x")
        (tree / ".env").write_text("TOKEN=local\n", encoding="utf-8")
        self.assertEqual(self.watched(1)[1:], [f"pack sd:1 kept {tree}: it holds ignored files that are not "
                                               "build output: .env"])
        self.assertEqual((tree / ".env").read_text(encoding="utf-8"), "TOKEN=local\n")
        (tree / ".env").unlink()
        self.assertEqual(self.watched(1)[1][:24], "pack sd:1 Removed: workt")  # build output alone goes
        self.assertFalse(tree.exists())

    def test_ignored_data_keeps_the_worktree_whatever_status_shows_by_default(self) -> None:
        """Review of sd:6727: `status.showUntrackedFiles=no` hides ignored files from a bare status too."""
        tree, head = self.topic()
        self.merge_lands(tree, 1, head)
        self.drain()
        git(self.repo, "config", "status.showUntrackedFiles", "no")
        (self.repo / ".git/info/exclude").write_text(".env\n", encoding="utf-8")
        (tree / ".env").write_text("TOKEN=local\n", encoding="utf-8")
        self.assertEqual(self.watched(1)[1:], [f"pack sd:1 kept {tree}: it holds ignored files that are not "
                                               "build output: .env"])
        self.assertEqual((tree / ".env").read_text(encoding="utf-8"), "TOKEN=local\n")

    def test_a_process_working_in_a_merged_worktree_keeps_it(self) -> None:
        """Review of sd:6727: a build or server no registry names still runs there; an unread list keeps it too."""
        self.cwds.stop()  # this test reads the real lsof
        tree, head = self.topic()
        self.merge_lands(tree, 1, head)
        self.drain()
        sleeper = subprocess.Popen(["sleep", "60"], cwd=tree)  # noqa: S607 - a stand-in for a manual build
        try:
            [line] = self.watched(1)[1:]
            self.assertIn(f"kept {tree}: a process works in ", line)
        finally:
            sleeper.kill()
            sleeper.wait()
        from sd_dashboard import health_collectors
        with mock.patch.object(health_collectors, "_cwds", return_value=None):
            self.assertEqual(self.watched(1)[1:], [f"pack sd:1 kept {tree}: not known whether a process works "
                                                   "in it: lsof gave no answer"])
        self.assertTrue(tree.exists())
        self.assertEqual(self.watched(1)[1][:24], "pack sd:1 Removed: workt")

    def test_a_worktree_the_merge_removed_is_landed_from_the_lane_root(self) -> None:
        """sd:3096. `sd-ship merge` removes a clean worktree (sd:3006); git cannot name the main
        checkout from a directory that is gone, so the landing used to read the dead path as the main
        checkout, note from it (FileNotFoundError) and see a detached HEAD."""
        tree, head = self.topic()
        landed = self.advance_origin_main()
        self.merge_lands(tree, 1, head)
        ship = self.ship

        def remove_after_merge(argv: list[str], log: pathlib.Path) -> dict:
            answer = ship(argv, log)
            if argv[2] == "merge":
                git(self.repo, "worktree", "remove", "--force", str(tree))
            return answer
        self.drain(remove_after_merge)
        entry = self.entries()[0]
        self.assertEqual(entry["note"], "written")
        [(item, body, main)] = self.notes
        self.assertEqual((item, main), (1, self.repo))
        self.assertIn("was already removed by the merge", body)
        self.assertIn("was already removed by the merge", entry["cleanup"])
        self.assertIsNone(entry["remove"])
        self.assertIn("fast-forwarded", entry["fast_forward"])
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), landed)

    def test_a_builder_write_through_an_open_handle_survives_the_landing(self) -> None:
        """The second review's case: a handle opened before the landing, written after it."""
        tree, head = self.topic()
        self.merge_lands(tree, 1, head)
        with open(tree / "README.md", "a", encoding="utf-8") as handle:
            self.drain()
            handle.write("late\n")
        self.assertEqual((tree / "README.md").read_text(encoding="utf-8"), "readme\nlate\n")

    def test_the_runner_notes_through_default_note_when_given_none(self) -> None:
        """The fixture replaces `default_note`; `run_lane` must read it at the call, or a suite writes real notes."""
        tree, head = self.topic()
        self.merge_lands(tree, 1, head)
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual([item for item, _, _ in self.notes], [1])
        self.assertEqual(self.entries()[0]["note"], "written")

    def test_a_tip_past_the_merged_head_is_kept(self) -> None:
        tree, head = self.topic()
        self.merge_lands(tree, 1, head)
        ship = self.ship

        def commit_after_prepare(argv: list[str], log: pathlib.Path) -> dict:
            if argv[2] == "merge":
                git(tree, "commit", "-q", "--allow-empty", "-m", "later")
            return ship(argv, log)
        self.drain(commit_after_prepare)
        self.assertTrue(tree.exists())
        self.assertEqual(self.remote_branches(), ["main", "topic"])
        self.assertIn("is not the merged head", self.entries()[0]["cleanup"])

    def test_a_remote_branch_that_moved_is_not_deleted(self) -> None:
        tree, head = self.topic()
        self.merge_lands(tree, 1, head)  # enqueue refuses an origin/topic already past the head (sd:5989)
        other = self.tmp / "other"
        subprocess.run(["git", "clone", "-q", "-b", "topic", str(self.origin), str(other)], check=True)
        git(other, "-c", "user.email=t@example.test", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "x")
        git(other, "push", "-q", "origin", "topic")
        self.drain()
        self.assertEqual(self.remote_branches(), ["main", "topic"])
        self.assertIn("origin/topic kept: it is at", self.entries()[0]["cleanup"])

    def test_the_main_checkout_is_never_removed(self) -> None:
        git(self.repo, "switch", "-q", "-c", "side")  # the lane refuses an entry on the default branch
        head = git(self.repo, "rev-parse", "HEAD")
        self.merge_lands(self.repo, 1, head)
        self.drain()
        self.assertTrue((self.repo / ".git").exists())
        self.assertIn("is the main checkout", self.entries()[0]["cleanup"])

    def test_the_main_checkout_fast_forwards_to_the_merged_base(self) -> None:
        tree, head = self.topic()
        landed = self.advance_origin_main()
        self.merge_lands(tree, 1, head)
        self.drain()
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), landed)
        self.assertIn("fast-forwarded", self.entries()[0]["fast_forward"])

    def test_a_checkout_off_the_default_branch_is_not_moved(self) -> None:
        tree, head = self.topic()
        git(self.repo, "switch", "-q", "-c", "elsewhere")
        before = git(self.repo, "rev-parse", "HEAD")
        self.advance_origin_main()
        self.merge_lands(tree, 1, head)
        self.drain()
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), before)
        self.assertIn("on elsewhere, not the default branch", self.entries()[0]["fast_forward"])

    def test_a_branch_checkout_that_deploys_by_post_merge_is_not_moved(self) -> None:
        # REGRESSION sd:3647 review: the lane moved the code, then post-merge refused the install,
        # leaving new code on old dependencies; the refusal must come before the move.
        tree, head = self.topic()
        (self.repo / "Makefile").write_text("post-merge:\n\ttrue\n", encoding="utf-8")
        before = git(self.repo, "rev-parse", "HEAD")
        self.advance_origin_main()
        self.merge_lands(tree, 1, head)
        self.drain()
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), before)
        self.assertIn("switch --detach", self.entries()[0]["fast_forward"])

    def test_origin_head_names_the_default_branch_over_the_usual_names(self) -> None:
        tree, head = self.topic()
        git(self.repo, "remote", "set-head", "origin", "main")
        git(self.repo, "switch", "-q", "-c", "master")
        before = git(self.repo, "rev-parse", "HEAD")
        self.advance_origin_main()
        self.merge_lands(tree, 1, head)
        self.drain()
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), before)
        self.assertIn("on master, not the default branch", self.entries()[0]["fast_forward"])

    def test_the_tools_checkout_tries_another_lanes_lock_once_and_never_waits(self) -> None:
        """The pack checkout runs every lane's `sd-ship`; move it only while no other lane runs."""
        tree, head = self.topic()
        before = git(self.repo, "rev-parse", "HEAD")
        self.advance_origin_main()
        self.merge_lands(tree, 1, head)
        other = self.root / "system/lane/queue/runner.lock"
        other.parent.mkdir(parents=True)
        with open(other, "a", encoding="utf-8") as held, patch_family(sd_lane, "BIN", self.repo / "bin"):
            fcntl.flock(held, fcntl.LOCK_EX)
            started = time.monotonic()
            self.drain()
        self.assertLess(time.monotonic() - started, 30)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), before)
        self.assertIn("the system lane is running from this checkout", self.entries()[0]["fast_forward"])
        tree, head = self.topic("later")
        self.merge_lands(tree, 2, head)
        with patch_family(sd_lane, "BIN", self.repo / "bin"):
            self.drain()  # the other lane is idle now: the next landing catches up
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), git(self.origin, "rev-parse", "main"))

    def test_a_failing_note_does_not_undo_the_merge(self) -> None:
        tree, head = self.topic()
        self.merge_lands(tree, 1, head)

        def broken(item: int, body: str, main: pathlib.Path) -> str:
            raise OSError("the store is locked")
        sd_lane.run_lane(self.repo, self.environ, self.ship, note=broken)
        entry = self.entries()[0]
        self.assertEqual(entry["status"], "merged")
        self.assertIn("the store is locked", entry["note"])
        self.assertIn("fast-forward", entry["fast_forward"])

    def post_merge(self, *recipe: str) -> None:
        """A stub Makefile in the main checkout with a `post-merge` target, untracked, as an install step would be."""
        lines = ["VERSION := 1", "post-merge:", *(f"\t{line}" for line in recipe), "other:", "\t@echo other"]
        (self.repo / "Makefile").write_text("\n".join(lines) + "\n", encoding="utf-8")

    def test_post_merge_runs_once_per_run_after_the_runner_lock_is_released(self) -> None:
        """sd:3566. The system target's `repo-sync.sh refresh` waits for every lane's runner lock; under this
        lane's own it waited out its 45-minute bound. So the target runs once the run released the lock."""
        first, first_head = self.topic()
        second, second_head = self.topic("second")
        self.advance_origin_main()
        git(self.repo, "switch", "-q", "--detach")  # a deploying checkout is pinned (sd:3647)
        lock = self.store().lock_file
        self.post_merge(f'"{sys.executable}" -c "import fcntl, sys; '
                        f'fcntl.flock(open(sys.argv[1], \'a\'), fcntl.LOCK_EX | fcntl.LOCK_NB)" "{lock}"',
                        "echo ran >> post-merge.out")
        self.merge_lands(first, 1, first_head)
        self.merge_lands(second, 2, second_head)
        answer = self.drain()
        self.assertEqual([row["status"] for row in self.entries()], ["merged", "merged"])
        self.assertEqual(answer["post_merge"], f"make post-merge passed in {self.repo}")
        self.assertEqual((self.repo / "post-merge.out").read_text(encoding="utf-8").splitlines(), ["ran"])
        self.assertEqual([(item, body) for item, body, _ in self.notes if body.startswith("Post-merge")],
                         [(1, f"Post-merge: make post-merge passed in {self.repo}"),
                          (2, f"Post-merge: make post-merge passed in {self.repo}")])
        self.assertEqual(self.note_kinds[-2:], ["comment", "comment"])

    def test_a_passing_post_merge_resolves_the_repositorys_earlier_post_merge_followups(self) -> None:
        """sd:10406, sd:10407: a refresh refused while a lane held its lock filed a followup on every merge,
        217 of them, each answered by the next refresh that passed. A pass resolves one only when the main
        checkout holds its item's delivered commit (B1): an older pin, another repository's, a person's stay."""
        import sd_db
        covered, pinned, landed = self.register_items(3)
        held = git(self.repo, "rev-parse", "HEAD")
        newer = self.advance_origin_main()  # on origin, not in the pinned checkout the pass runs in
        connection = sd_db.connect(home=self.tmp)
        try:
            sd_db.upsert_repo(connection, str(self.tmp / "other"), remote="https://github.com/example/other.git",
                              managed=1)
            other = sd_db.create_item(connection, kind="task", title="other", status="done", repo=str(self.tmp / "other"))
            failed, late, foreign = (
                sd_db.add_note(connection, item, "action",
                               f"Post-merge: make post-merge failed (exit 2)\nMerged at {commit}",
                               session=sd_lane.LANE_SESSION)
                for item, commit in ((covered, held), (pinned, newer), (other, held)))
            person = sd_db.add_note(connection, covered, "action", "Post-merge: I check the refresh by hand",
                                    session="operator")
            connection.commit()
        finally:
            connection.close()
        tree, head = self.topic()
        git(self.repo, "switch", "-q", "--detach")  # a deploying checkout is pinned (sd:3647)
        self.post_merge("touch ran")
        self.merge_lands(tree, landed, head)
        answer = self.drain()
        self.assertEqual(answer["post_merge"],
                         f"make post-merge passed in {self.repo}; resolved earlier post-merge followups #{failed}")
        connection = sd_db.connect(home=self.tmp)
        try:
            still = [row[0] for row in connection.execute(
                "SELECT id FROM note WHERE kind = 'action' AND resolved_at IS NULL ORDER BY id")]
        finally:
            connection.close()
        self.assertNotIn(newer, git(self.repo, "rev-list", "HEAD").split())  # the pin holds the older commit only
        self.assertEqual(still, [late, foreign, person])

    def test_the_library_knows_the_lanes_session_by_the_lanes_own_name(self) -> None:
        from sd_db import workflow
        self.assertEqual(workflow.LANE_SESSION, sd_lane.LANE_SESSION)

    def test_the_library_reads_the_merge_the_lanes_followup_names(self) -> None:
        from sd_db import workflow
        commit = "ab" * 20
        body = "Post-merge: make post-merge failed (exit 2)" + sd_lane.post_merge_stamp({"merge_commit": commit})
        self.assertEqual(workflow.stamped_merge(body), commit)
        # Class pass: a row with no full commit says so on the last line, so the line is always the
        # lane's own: a target's output that ends like a stamp is not read as one.
        forged = f"Post-merge: make post-merge failed: stderr: x\nMerged at {commit}"
        for merged in (None, "", "not-a-sha", "AB" * 20, commit + "\nMerged at " + commit, 7):
            with self.subTest(merged=merged):
                stamp = sd_lane.post_merge_stamp({"merge_commit": merged})
                self.assertEqual(stamp, "\nMerge commit not recorded: no pass resolves this, resolve it by hand")
                self.assertIsNone(workflow.stamped_merge(forged + stamp))

    def test_a_makefile_without_the_target_runs_nothing_and_notes_nothing(self) -> None:
        tree, head = self.topic()
        (self.repo / "Makefile").write_text("post-merge-later:\n\ttouch ran\npost-merge := 1\n", encoding="utf-8")
        self.merge_lands(tree, 1, head)
        answer = self.drain()
        self.assertEqual((self.entries()[0]["status"], "post_merge" in answer, len(self.notes)), ("merged", False, 1))
        self.assertFalse((self.repo / "ran").exists())

    def test_a_run_that_merged_nothing_runs_no_post_merge(self) -> None:
        tree, head = self.topic()
        self.post_merge("touch ran")
        self.merge_lands(tree, 1, head)
        self.answers[(1, "prepare")] = {"ok": False, "phase": "review_blocked", "error": "a blocking finding"}
        answer = self.drain()
        self.assertEqual((self.entries()[0]["status"], "post_merge" in answer), ("failed", False))
        self.assertFalse((self.repo / "ran").exists())

    def test_a_failing_or_slow_post_merge_never_fails_the_merged_entry_and_files_a_followup(self) -> None:
        tree, head = self.topic()
        git(self.repo, "switch", "-q", "--detach")  # a deploying checkout is pinned (sd:3647)
        self.post_merge("@echo the install broke >&2", "@exit 3")
        self.merge_lands(tree, 1, head)
        answer = self.drain()
        self.assertEqual(self.entries()[0]["status"], "merged")
        self.assertTrue(answer["post_merge"].startswith(f"make post-merge failed (exit 2) in {self.repo}:"), answer)
        self.assertIn("the install broke", answer["post_merge"])
        # Round 2: the followup names the merge it reports, so only a pass that holds it answers it.
        self.assertEqual((self.notes[-1][1], self.note_kinds[-1]),
                         (f"Post-merge: {answer['post_merge']}\nMerged at {'c0ffee' * 6 + 'c0ff'}", "action"))
        tree, head = self.topic("slow")
        self.post_merge("sleep 60")
        self.merge_lands(tree, 2, head)
        started = time.monotonic()
        with patch_family(sd_lane, "POST_MERGE_SECONDS", 1):
            answer = self.drain()
        self.assertLess(time.monotonic() - started, 30)
        self.assertEqual((self.entries()[-1]["status"], answer["post_merge"]),
                         ("merged", f"make post-merge timed out after 1s in {self.repo}"))
        self.assertEqual(self.note_kinds[-1], "action")

    def test_a_failed_post_merge_reports_both_tails_when_the_refusal_is_on_stdout(self) -> None:
        """sd:4047. A `[step]` line always fills stderr, so a refusal printed on stdout was dropped."""
        tree, head = self.topic()
        git(self.repo, "switch", "-q", "--detach")  # a deploying checkout is pinned (sd:3647)
        self.post_merge("@echo '[step] stop consumers' >&2", "@echo 'refused: the database is locked'",
                        f"@{sys.executable} -c \"print('x' * 900)\" >&2", "@exit 3")
        self.merge_lands(tree, 1, head)
        answer = self.drain()
        self.assertEqual(self.entries()[0]["status"], "merged")
        # make's own error line and exit code differ between make versions, so neither is asserted.
        head, _, stdout = answer["post_merge"].rpartition("; stdout: ")
        _, _, stderr = head.partition(": stderr: ")
        self.assertIn("refused: the database is locked", stdout)
        self.assertIn("x" * 100, stderr)
        self.assertLessEqual(len(stderr), 300)  # each tail stays bounded

    def test_a_checkout_that_did_not_fast_forward_skips_the_post_merge_and_says_why(self) -> None:
        tree, head = self.topic()
        git(self.repo, "switch", "-q", "-c", "elsewhere")
        self.post_merge("touch ran")
        self.merge_lands(tree, 1, head)
        answer = self.drain()
        self.assertFalse((self.repo / "ran").exists())
        self.assertEqual(self.entries()[0]["status"], "merged")
        self.assertTrue(answer["post_merge"].startswith("make post-merge skipped: the main checkout did not "
                                                        "fast-forward (fast-forward skipped: the main checkout is on "
                                                        "elsewhere"), answer["post_merge"])
        self.assertEqual((self.notes[-1][1], self.note_kinds[-1]),
                         (f"Post-merge: {answer['post_merge']}\nMerged at {'c0ffee' * 6 + 'c0ff'}", "action"))

    def test_a_variable_the_lanes_environment_omits_never_reaches_the_post_merge(self) -> None:
        """sd:7051: `{**os.environ, **environ}` put back what the caller dropped, such as a GIT_DIR naming
        another repository, so the target ran against it."""
        self.post_merge('@echo "[$$GIT_DIR]" > env.out')
        environ = clean_environment()  # read before the ambient value is set: it has no GIT_DIR
        with mock.patch.dict(os.environ, {"GIT_DIR": str(self.tmp / "decoy" / ".git")}):
            ran = sd_lane.make_post_merge(self.repo, environ, "fast-forwarded to origin/main")
        self.assertEqual(ran, f"make post-merge passed in {self.repo}")
        self.assertEqual((self.repo / "env.out").read_text(encoding="utf-8").strip(), "[]")

    def test_a_pinned_detached_checkout_runs_the_post_merge_that_refreshes_it(self) -> None:
        """sd:3647. The hub's main checkout is pinned (detached): the fast-forward skips it, and `repo-sync.sh
        refresh`, which the target runs, moves only a pinned checkout. So the target must run for it."""
        tree, head = self.topic()
        git(self.repo, "switch", "-q", "--detach")
        self.post_merge("touch ran")
        self.merge_lands(tree, 1, head)
        answer = self.drain()
        self.assertEqual(self.entries()[0]["status"], "merged")
        self.assertEqual(answer.get("post_merge"), f"make post-merge passed in {self.repo}")
        self.assertTrue((self.repo / "ran").exists())

    def pin_at_a_base_without_the_target(self) -> str:
        """The real bootstrap: origin/main tracks a Makefile with no `post-merge`; the main checkout is pinned there."""
        (self.repo / "Makefile").write_text("other:\n\t@echo other\n", encoding="utf-8")
        git(self.repo, "add", "Makefile")
        git(self.repo, "-c", "user.email=t@example.test", "-c", "user.name=t", "commit", "-q", "-m", "base")
        git(self.repo, "push", "-q", "origin", "main")
        git(self.repo, "switch", "-q", "--detach")
        return git(self.repo, "rev-parse", "HEAD")

    def land_a_makefile(self, text: str) -> str:
        upstream = self.tmp / "upstream"
        subprocess.run(["git", "clone", "-q", str(self.origin), str(upstream)], check=True, env=clean_environment())
        (upstream / "Makefile").write_text(text, encoding="utf-8")
        git(upstream, "add", "Makefile")
        git(upstream, "-c", "user.email=t@example.test", "-c", "user.name=t", "commit", "-q", "-m", "target")
        git(upstream, "push", "-q", "origin", "main")
        return git(upstream, "rev-parse", "HEAD")

    def test_a_checkout_pinned_at_a_base_without_the_target_runs_origins_target_and_stays_put(self) -> None:
        """sd:3647. The first landing cannot rely on the old Makefile. The lane runs origin's, with the pin still
        checked out: the recipe's `repo-sync.sh refresh` stops the consumers, records the old SHA and moves it."""
        tree, head = self.topic()
        base = self.pin_at_a_base_without_the_target()
        landed = self.land_a_makefile("post-merge:\n\tgit rev-parse HEAD >> head.out\n")
        self.merge_lands(tree, 1, head)
        answer = self.drain()
        self.assertNotEqual(base, landed)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), base)
        self.assertEqual((self.repo / "Makefile").read_text(encoding="utf-8"), "other:\n\t@echo other\n")
        self.assertEqual((self.repo / "head.out").read_text(encoding="utf-8").split(), [base])
        self.assertEqual(answer.get("post_merge"), f"make post-merge passed in {self.repo}")

    def test_a_pinned_checkout_whose_origin_has_no_target_runs_nothing(self) -> None:
        tree, head = self.topic()
        base = self.pin_at_a_base_without_the_target()
        self.land_a_makefile("other:\n\t@echo other again\n")
        self.merge_lands(tree, 1, head)
        answer = self.drain()
        self.assertEqual((git(self.repo, "rev-parse", "HEAD"), "post_merge" in answer), (base, False))

    def test_a_pinned_checkout_that_cannot_fetch_origin_says_unknown_not_no_target(self) -> None:
        tree, head = self.topic()
        self.pin_at_a_base_without_the_target()
        self.merge_lands(tree, 1, head)
        self.origin.rename(self.origin.with_name("origin-moved"))
        answer = self.drain()
        self.assertTrue(answer["post_merge"].startswith("make post-merge unknown: git fetch failed"), answer)
        self.assertEqual(self.note_kinds[-1], "action")

    def released(self, policy: dict, ruled: dict | None = None) -> dict:
        """One run with `policy` as the repository's declaration; `ruled` answers the chain's questions by step."""
        def declared(root, kind, environ=None):
            return policy if kind == "policy" else None
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(sd_lane.sd_lib, "repo_declaration", declared))
            if ruled is not None:
                stack.enter_context(patch_family(sd_lane, "release_ruling", lambda queue, item, main: lambda tag, step, question: ruled.get(step)))
            return self.drain()

    def feat_on_origin_main(self) -> str:
        upstream = self.tmp / "feat"
        subprocess.run(["git", "clone", "-q", str(self.origin), str(upstream)], check=True, env=clean_environment())
        git(upstream, "-c", "user.email=t@example.test", "-c", "user.name=t", "commit", "-q", "--allow-empty",
            "-m", "feat: a thing")
        git(upstream, "push", "-q", "origin", "main")
        return git(upstream, "rev-parse", "HEAD")

    def tag_on_origin(self, tag: str) -> str:
        return subprocess.run(["git", "-C", str(self.origin), "rev-parse", "-q", "--verify", f"refs/tags/{tag}^{{commit}}"],
                              capture_output=True, text=True, check=False, env=clean_environment()).stdout.strip()

    def test_a_merge_in_a_repository_whose_policy_declares_release_tags_main(self) -> None:
        """sd:6881: the lane runs the release chain after it lands a PR; version from the commit types."""
        tree, head = self.topic()
        sha = self.feat_on_origin_main()
        self.merge_lands(tree, 1, head)
        answer = self.released({"release": {}})
        self.assertEqual(answer["release"], "released v0.1.0")
        self.assertEqual(self.tag_on_origin("v0.1.0"), sha)
        self.assertEqual(self.entries()[0]["release"]["step"], "done")
        self.assertEqual((self.notes[-1][:2], self.note_kinds[-1]), ((1, "Release: released v0.1.0"), "comment"))
        self.assertNotIn("release", self.released({"release": {}}))  # a run with no owed chain adds nothing

    def test_a_merge_whose_run_could_not_read_the_policy_is_released_by_a_later_run(self) -> None:
        """Review: the obligation was marked from this run's merges only, so a run that stopped, or failed to
        read the policy, after recording a merge left it with no release for good."""
        tree, head = self.topic()
        sha = self.feat_on_origin_main()
        self.merge_lands(tree, 1, head)

        def unread(root, kind, environ=None):
            raise sd_lane.sd_lib.DatabaseUnreadable("the hub did not answer")
        with mock.patch.object(sd_lane.sd_lib, "repo_declaration", unread):
            answer = self.drain()
        self.assertTrue(answer["release"].startswith("not run: the policy was not read"), answer)
        self.assertEqual(self.entries()[0]["release"], "owed")
        answer = self.released({"release": {}})
        self.assertEqual((answer["release"], self.tag_on_origin("v0.1.0")), ("released v0.1.0", sha))

    def test_a_release_killed_after_the_tag_push_resumes_at_the_verify(self) -> None:
        """Review: the step was stored only once the chain returned, so a kill after the tag push left it at
        version, and the restart read the pushed tag as the last one and released nothing."""
        tree, head = self.topic()
        sha = self.feat_on_origin_main()
        self.merge_lands(tree, 1, head)
        policy = {"release": {"verify": 'test "$SD_RELEASE_VERSION" = 0.1.0'}}

        def killed(world, command, tag, version, sha, deploy=False):
            raise Killed
        with mock.patch.object(sd_lane.ReleaseWorld, "verify", killed), self.assertRaises(Killed):
            self.released(policy)
        chain = self.entries()[0]["release"]
        self.assertEqual((chain["step"], chain["tag"], self.tag_on_origin("v0.1.0")), ("verify", "v0.1.0", sha))
        self.assertEqual(self.released(policy)["release"], "released v0.1.0")

    def test_a_tag_the_policy_holds_at_ask_waits_and_a_later_run_resumes_it(self) -> None:
        tree, head = self.topic()
        sha = self.feat_on_origin_main()
        self.merge_lands(tree, 1, head)
        answer = self.released({"mode": "org", "release": {}}, ruled={})
        self.assertTrue(answer["release"].startswith("waiting for the operator's ruling on: push the tag v0.1.0"),
                        answer)
        self.assertEqual((self.tag_on_origin("v0.1.0"), self.entries()[0]["release"]["step"]), ("", "tag"))
        notes = len(self.notes)
        self.released({"mode": "org", "release": {}}, ruled={})
        self.assertEqual(len(self.notes), notes)  # the same wait notes once
        answer = self.released({"mode": "org", "release": {}}, ruled={"tag": "go"})
        self.assertEqual((answer["release"], self.tag_on_origin("v0.1.0")), ("released v0.1.0", sha))

    def test_a_repository_without_a_release_policy_owes_no_chain(self) -> None:
        tree, head = self.topic()
        self.feat_on_origin_main()
        self.merge_lands(tree, 1, head)
        answer = self.released({"mode": "managed"})
        self.assertNotIn("release", answer)
        self.assertEqual(self.entries()[0]["release"], "owed")  # the mark waits; no chain runs
        self.assertEqual(self.tag_on_origin("v0.1.0"), "")

    def test_an_explicitly_empty_release_types_releases_nothing(self) -> None:
        """sd:7016: `release_types: []` fell back to the default types, so a `feat` still tagged."""
        tree, head = self.topic()
        self.feat_on_origin_main()
        self.merge_lands(tree, 1, head)
        answer = self.released({"commit_convention": {"release_types": []}, "release": {}})
        self.assertEqual(answer["release"], "nothing to release: release_types names no type")
        self.assertEqual((self.entries()[0]["release"]["step"], self.tag_on_origin("v0.1.0")), ("done", ""))

    def test_a_stored_release_the_reader_refuses_runs_nothing(self) -> None:
        """Older state: the reader accepted any `release` object, so a stored one may name a deploy repository
        with no file or key; a tag-only chain would skip the deploy it names."""
        tree, head = self.topic()
        self.feat_on_origin_main()
        self.merge_lands(tree, 1, head)
        answer = self.released({"release": {"deploy_repo": "~/repos/org/deploy"}})
        self.assertEqual(answer["release"], "not run: the policy declaration: release: deploy_repo, file and key "
                                            "are declared together", answer)
        self.assertEqual((self.entries()[0]["release"], self.tag_on_origin("v0.1.0")), ("owed", ""))

    def test_a_run_killed_after_the_tag_push_resumes_at_the_bump(self) -> None:
        """sd:7014: a policy naming a deploy repository runs the bump after the tag, under the deploy policy."""
        tree, head = self.topic()
        self.feat_on_origin_main()
        self.merge_lands(tree, 1, head)
        policy = {"merge_method": "rebase",
                  "release": {"deploy_repo": str(self.tmp / "deploy"), "file": "values.yaml", "key": "image.tag"}}
        made = []

        def killed(world):
            made.append((world.deploy, world.file, world.merge_method))
            raise Killed
        with mock.patch.object(sd_lane.ReleaseWorld, "deployed", killed), self.assertRaises(Killed):
            self.released(policy)
        chain = self.entries()[0]["release"]
        self.assertEqual((chain["step"], chain["tag"]), ("bump", "v0.1.0"))
        self.assertEqual(made, [(self.tmp / "deploy", "values.yaml", "rebase")], "the deploy policy's merge method")


class Killed(BaseException):
    """A process killed between two steps: nothing after the raise runs, and no `except Exception` catches it."""


class SharedQueue(Lane):
    """sd:3282, slice 1 of the sd:3174 design: the queue in the hub database. One test per failure-table row."""

    def setUp(self) -> None:
        super().setUp()
        for name, value in (("WRITE_RETRY_SECONDS", 0), ("WRITE_PAUSE", 0)):
            patcher = patch_family(sd_lane, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.git_verbs: list[str] = []
        real = sd_lane.publish_git

        def recorded(root: pathlib.Path, *args: str) -> subprocess.CompletedProcess | None:
            self.git_verbs.append(args[0])
            return real(root, *args)
        patcher = patch_family(sd_lane, "publish_git", recorded)
        patcher.start()
        self.addCleanup(patcher.stop)

    def remote_tip(self, branch: str) -> str | None:
        return git(self.origin, "for-each-ref", "--format=%(objectname)", f"refs/heads/{branch}") or None

    def committed(self, name: str, *messages: str) -> tuple[pathlib.Path, list[str]]:
        tree = self.worktree(name)
        heads = []
        for message in messages:
            git(tree, "commit", "-q", "--allow-empty", "-m", message)
            heads.append(git(tree, "rev-parse", "HEAD"))
        return tree, heads

    def merged_receipt(self, branch: str, item: int, head: str, phase: str = "merged") -> None:
        """The ship receipt `sd-ship merge` leaves for `branch` and `item`, in the lane or by hand."""
        import sd_db
        from sd_db import ship
        connection = sd_db.connect(home=self.tmp)
        try:
            key = ship.receipt_key("example/pack", branch, item)
            ship.save(connection, key, ship.read(connection, key)[0],
                      {"repository": "example/pack", "branch": branch, "item": item, "phase": phase, "head": head,
                       "merge_commit": "1" * 40})
        finally:
            connection.close()

    def rows(self) -> list[tuple[str, dict]]:
        import sd_db
        connection = sd_db.connect(home=self.tmp, write=False)
        try:
            return [(row["key"], json.loads(row["body"])) for row in connection.execute(
                "SELECT key, body FROM state WHERE kind = 'checkpoint' AND key LIKE 'lane:v1:%' ORDER BY id")]
        finally:
            connection.close()

    def failing(self, verb: str) -> Any:
        """A `publish_git` whose `verb` fails as a refused push or a dropped network does."""
        real = sd_lane.publish_git

        def answer(root: pathlib.Path, *args: str) -> subprocess.CompletedProcess | None:
            self.git_verbs.append(args[0])
            if args[0] == verb:
                return subprocess.CompletedProcess(["git", *args], 1, "", "remote: refused")
            return real(root, *args)
        return patch_family(sd_lane, "publish_git", answer)

    def repo_row(self, host: str | None = None) -> None:
        import sd_db
        connection = sd_db.connect(home=self.tmp)
        try:
            sd_db.upsert_repo(connection, str(self.repo), remote="https://github.com/example/pack.git", managed=1)
            connection.execute("UPDATE repo SET lane_host = ?", (host,))
        finally:
            connection.close()

    def failing_store(self, when: Any) -> Any:
        real = sd_lane.store

        def store(connection: Any, repository: str, entry: dict) -> None:
            if when(entry):
                raise sqlite3.OperationalError("the hub went away")
            real(connection, repository, entry)
        return patch_family(sd_lane, "store", store)

    def make_dead(self) -> None:
        """The runner that holds the running entry exits, as a stopped or killed one does."""
        runner = subprocess.Popen([sys.executable, "-c", ""])
        runner.wait()
        sd_lane.update(self.store(), lambda rows: [row["holder"].update(pid=runner.pid) for row in rows
                                                   if row.get("status") == "running"])


class Publishing(SharedQueue):
    def test_a_failing_push_leaves_no_row_and_a_diverged_remote_refuses(self) -> None:
        """Failure table, enqueue: push refused or fails, or branch_diverged; nothing queued."""
        tree, [head] = self.committed("topic", "work")
        with self.failing("push"), self.assertRaises(sd_lane.LaneError) as refused:
            sd_lane.enqueue_entry(tree, 1, "fix: t", self.body, self.environ, claim="deliver")
        self.assertEqual((refused.exception.code, self.rows()), (sd_lane.PUBLISH_UNKNOWN, []))
        other = self.tmp / "other"
        git(self.tmp, "clone", "-q", str(self.origin), str(other))
        git(other, "-c", "user.email=t@example.test", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "x")
        git(other, "push", "-q", "origin", "HEAD:refs/heads/topic")
        with self.assertRaises(sd_lane.LaneError) as refused:
            sd_lane.enqueue_entry(tree, 1, "fix: t", self.body, self.environ, claim="deliver")
        self.assertEqual((refused.exception.code, self.rows()), (sd_lane.BRANCH_DIVERGED, []))
        self.assertNotEqual(self.remote_tip("topic"), head)

    def test_enqueue_from_the_default_branch_refuses_before_any_push(self) -> None:
        """Failure table, enqueue: a main checkout with a commit origin lacks; nothing is pushed or queued."""
        before = self.remote_tip("main")
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "unreviewed")
        with self.assertRaises(sd_lane.LaneError) as refused:
            sd_lane.enqueue_entry(self.repo, 1, "fix: t", self.body, self.environ, claim="deliver")
        self.assertEqual((refused.exception.code, self.rows(), self.remote_tip("main"), self.git_verbs),
                         (sd_lane.DEFAULT_BRANCH, [], before, ["ls-remote"]))
        head = git(self.repo, "rev-parse", "HEAD")
        self.assertEqual(sd_lane.publish_head(self.repo, "", head), sd_lane.DEFAULT_BRANCH)

    def test_a_declared_base_takes_pull_requests_only_and_is_where_the_lane_lands(self) -> None:
        """sd:12894: `policy.base: nightly` is refused as a publish target, as origin's default is, and
        `origin_default` answers nightly and its tip, not origin's HEAD."""
        tree, _ = self.committed("nightly", "unreviewed")
        git(self.repo, "push", "-q", "origin", "main:refs/heads/nightly")
        before = self.remote_tip("nightly")
        with mock.patch.object(sd_lane.sd_lib, "policy_base", return_value="nightly"):
            self.assertEqual(sd_lane.publish_head(tree, "nightly", git(tree, "rev-parse", "HEAD")),
                             sd_lane.DEFAULT_BRANCH)
            self.assertEqual(sd_lane.origin_default(self.repo), ("nightly", before))
        self.assertEqual((self.remote_tip("nightly"), "push" in self.git_verbs), (before, False))

    def test_the_enqueue_checks_read_the_declared_base_fetched_fresh(self) -> None:
        """sd:12894: enqueue's checks measure the branch against `policy.base`, not origin's HEAD, and
        read `origin/<base>` as origin has it now, not a stale local copy."""
        git(self.repo, "push", "-q", "origin", "main:refs/heads/nightly")
        other = self.tmp / "other"
        git(self.tmp, "clone", "-q", str(self.origin), str(other))
        git(other, "-c", "user.email=t@example.test", "-c", "user.name=t", "commit", "-q", "--allow-empty",
            "-m", "nightly moved")
        git(other, "push", "-q", "origin", "HEAD:refs/heads/nightly")
        tree, [head] = self.committed("topic", "work")
        seen = []
        with mock.patch.object(sd_lane.sd_lib, "policy_base", return_value="nightly"):
            sd_lane.publish_head(tree, "topic", head, check=lambda base: seen.append(
                (base, git(tree, "rev-parse", f"refs/remotes/origin/{base}"))))
        self.assertEqual(seen, [("nightly", self.remote_tip("nightly"))])

    def test_an_unread_policy_publishes_nothing(self) -> None:
        """sd:12894: a policy that does not read leaves the base unknown; the publish refuses, pushes nothing."""
        tree, _ = self.committed("topic", "work")
        unread = sd_lane.sd_lib.DatabaseUnreadable("no answer")
        with mock.patch.object(sd_lane.sd_lib, "policy_base", side_effect=unread), \
                self.assertRaises(sd_lane.LaneError) as refused:
            sd_lane.publish_head(tree, "topic", git(tree, "rev-parse", "HEAD"))
        self.assertEqual((refused.exception.code, self.remote_tip("topic")), (sd_lane.HUB_UNAVAILABLE, None))

    def test_with_no_local_origin_head_the_default_branch_is_origins_not_a_guess(self) -> None:
        """Failure table, enqueue: no local `origin/HEAD`, and origin's default is `trunk`, not the local `main`."""
        git(self.repo, "push", "-q", "origin", "main:refs/heads/trunk")
        git(self.origin, "symbolic-ref", "HEAD", "refs/heads/trunk")
        before = self.remote_tip("trunk")
        tree, _ = self.committed("trunk", "unreviewed")
        self.assertEqual(git(self.repo, "for-each-ref", "refs/remotes/origin/HEAD"), "")
        with self.assertRaises(sd_lane.LaneError) as refused:
            sd_lane.enqueue_entry(tree, 1, "fix: t", self.body, self.environ, claim="deliver")
        self.assertEqual((refused.exception.code, self.rows(), self.remote_tip("trunk"), "push" in self.git_verbs),
                         (sd_lane.DEFAULT_BRANCH, [], before, False))

    def test_a_stale_local_origin_head_does_not_hide_origins_default_branch(self) -> None:
        """Failure table, enqueue: the local `origin/HEAD` still names `old`; origin's HEAD is `main`."""
        git(self.repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/old")
        before = self.remote_tip("main")
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "unreviewed")
        with self.assertRaises(sd_lane.LaneError) as refused:
            sd_lane.enqueue_entry(self.repo, 1, "fix: t", self.body, self.environ, claim="deliver")
        self.assertEqual((refused.exception.code, self.rows(), self.remote_tip("main"), "push" in self.git_verbs),
                         (sd_lane.DEFAULT_BRANCH, [], before, False))

    def test_an_origin_that_names_no_default_branch_is_unknown_and_pushes_nothing(self) -> None:
        """Failure table, enqueue: origin advertises no HEAD symref; the lane does not guess one."""
        git(self.origin, "symbolic-ref", "HEAD", "refs/heads/unborn")
        tree, _ = self.committed("topic", "work")
        with self.assertRaises(sd_lane.LaneError) as refused:
            sd_lane.enqueue_entry(tree, 1, "fix: t", self.body, self.environ, claim="deliver")
        self.assertEqual((refused.exception.code, self.rows(), self.remote_tip("topic"), "push" in self.git_verbs),
                         (sd_lane.PUBLISH_UNKNOWN, [], None, False))

    def test_the_publish_pushes_the_named_head_and_not_the_branch_tip(self) -> None:
        """Failure table, publish: the tip moved past the head; the explicit refspec publishes that head.

        Enqueue refuses such a head (`EnqueuePrechecks`); retry still publishes one.
        """
        tree, [older, tip] = self.committed("topic", "one", "two")
        self.assertIsNone(sd_lane.publish_head(tree, "topic", older))
        self.assertEqual(self.remote_tip("topic"), older)
        self.assertNotEqual(tip, older)

    def test_a_rerun_after_a_kill_between_push_and_row_writes_one_entry_and_pushes_nothing(self) -> None:
        """Failure table, enqueue: killed between the push and the row write."""
        tree, [head] = self.committed("topic", "work")
        with patch_family(sd_lane, "add_entry", side_effect=Killed), self.assertRaises(Killed):
            sd_lane.enqueue_entry(tree, 1, "fix: t", self.body, self.environ, claim="deliver")
        self.assertEqual((self.remote_tip("topic"), self.rows()), (head, []))
        self.git_verbs.clear()
        sd_lane.enqueue_entry(tree, 1, "fix: t", self.body, self.environ, claim="deliver")
        self.assertNotIn("push", self.git_verbs)
        self.assertEqual([row["item"] for row in self.entries()], [1])

    def test_a_write_that_lands_but_reports_failure_gives_one_entry_on_rerun(self) -> None:
        """Failure table, enqueue: a hub fault after the write landed; the verb says hub_unavailable."""
        real = sd_lane.on_hub

        def landed_then_lost(queue: sd_lane.Queue, work: Any, **options: Any) -> Any:
            before = self.rows()
            answer = real(queue, work, **options)
            if self.rows() == before:  # a read, such as enqueue's check before it publishes (sd:3283)
                return answer
            raise sd_lane.LaneError("the session dropped", code=sd_lane.HUB_UNAVAILABLE)
        with patch_family(sd_lane, "on_hub", landed_then_lost), self.assertRaises(sd_lane.LaneError) as lost:
            sd_lane.enqueue_entry(self.feature, 1, "fix: t", self.body, self.environ, claim="deliver")
        self.assertEqual(lost.exception.code, sd_lane.HUB_UNAVAILABLE)
        with self.assertRaisesRegex(sd_lane.LaneError, "already queued"):
            sd_lane.enqueue_entry(self.feature, 1, "fix: t", self.body, self.environ, claim="deliver")
        self.assertEqual(len(self.entries()), 1)


class HubReads(SharedQueue):
    """pack sd:7042: a read of the queue takes no write lock, so it waits on no writer."""

    def test_a_queue_read_does_not_wait_on_a_writer(self) -> None:
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        import sd_db
        writer = sd_db.connect(home=self.tmp)
        self.addCleanup(writer.close)
        writer.execute("BEGIN IMMEDIATE")
        started = time.monotonic()
        try:
            entries = sd_lane.read_queue(self.store())
            waited = time.monotonic() - started
        finally:
            writer.execute("ROLLBACK")
        self.assertLess(waited, 1.0, "a queue read waited on the write lock")
        self.assertEqual(len(entries), 1)

    def held(self) -> Any:
        import sd_db
        writer = sd_db.connect(home=self.tmp)
        self.addCleanup(writer.close)
        writer.execute("BEGIN IMMEDIATE")
        self.addCleanup(lambda: writer.in_transaction and writer.execute("ROLLBACK"))
        return writer

    def test_the_watch_poll_and_the_freeze_check_do_not_wait_on_a_writer(self) -> None:
        """sd:8819: `lane watch` and the runner's freeze check read while a hub writer holds the lock."""
        writer, queue = self.held(), self.store()
        # A read that waited would fail HUB_UNAVAILABLE and pause; the pause ends the writer, so the test ends.
        released = patch_family(sd_lane, "watch_pause", lambda: writer.execute("ROLLBACK"))
        started = time.monotonic()
        with released:
            sd_lane.watch_items(queue, [7], write=lambda line: None)
            stop = sd_lane.freeze_stop(queue)
        self.assertLess(time.monotonic() - started, 1.0, "a hub read waited on the write lock")
        self.assertIsNone(stop)
        self.assertTrue(writer.in_transaction, "a hub read waited until the writer rolled back")


class EndedBodies(SharedQueue):
    """sd:14319: a queue read left every ended entry's pull-request text in the database, 11 MB of it."""

    def ended(self, text: str) -> None:
        """Item 1 enqueued with body `text`, run until it stops prepared: an end `retry` takes."""
        self.body.write_text(text, encoding="utf-8")
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, claim="deliver")
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual(self.entries()[0]["status"], "prepared")

    def test_the_enqueue_read_under_the_lock_leaves_out_ended_bodies(self) -> None:
        self.ended("Item: sd:1\n" + "ended words\n" * 20000)
        import sd_db.workflow as workflow
        real, reads = workflow.lane_stored, []

        def measured(connection: Any, repository: str, *rest: Any) -> list[dict]:
            rows = real(connection, repository, *rest)
            reads.append((connection.in_transaction, len(json.dumps(rows))))
            return rows
        tree = self.worktree("topic")
        self.body.write_text("Item: sd:2\n", encoding="utf-8")
        with mock.patch.object(workflow, "lane_stored", measured):
            sd_lane.enqueue_entry(tree, 2, "fix: two", self.body, self.environ, claim="deliver")
        locked = [size for held, size in reads if held]
        self.assertTrue(locked, "no queue read ran in the enqueue's write transaction")
        self.assertLess(max(locked), 10000, "the enqueue read an ended entry's body under the lock")
        prepared, pending = self.entries()
        self.assertEqual(("body" in prepared, pending["body"]), (False, "Item: sd:2\n"))

    def test_a_retry_takes_the_ended_entrys_body(self) -> None:
        text = "Item: sd:1\n\nWords é <b>of</b> the entry.\n"
        self.ended(text)
        self.assertEqual(sd_lane.retry(self.repo, 1, self.environ, manual=True)["body"], text)
        self.assertEqual(self.entries()[-1]["body"], text)

    def test_a_change_to_an_ended_entry_keeps_its_body(self) -> None:
        self.ended("Item: sd:1\nkept\n")
        sd_lane.update(self.store(), lambda rows: [row.update(note="seen") for row in rows
                                                   if row.get("status") == "prepared"])
        key, last = self.rows()[-1]
        self.assertEqual((last.get("note"), last.get("body")), ("seen", "Item: sd:1\nkept\n"))


class EnqueuePrechecks(SharedQueue):
    """sd:5989. Enqueue refuses, in seconds, what the lane would skip or fail before its review.

    system sd:5921 failed three lane runs in one night: a head the worktree
    had moved past, which the lane skipped `head_moved`, then a docs lint
    failure, each read only once the entry reached the queue's head. Enqueue
    now runs the head check and prepare's docs lint first; nothing is pushed
    or queued when either refuses. Tests stay in the lane's gate.
    """

    lints_docs = True

    def setUp(self) -> None:
        super().setUp()
        # The lint reads the privacy patterns and the item rows under `HOME`: this fixture's, never the operator's.
        patterns = self.tmp / "config" / "privacy-patterns"
        patterns.parent.mkdir()
        patterns.write_text("secret-host\\.example\\.test\n", encoding="utf-8")
        patcher = mock.patch.dict(os.environ, {"HOME": str(self.tmp), "XDG_CONFIG_HOME": str(self.tmp / "xdg"),
                                               "SYSTEM_TOOLS_CONFIG": str(patterns.parent), "JEV_SD_DOCS_LINT": "0"})
        patcher.start()
        self.addCleanup(patcher.stop)
        (self.repo / "docs/work").mkdir(parents=True)
        (self.repo / "docs/work/README.md").write_text("# Work\n", encoding="utf-8")
        git(self.repo, "add", "docs/work/README.md")
        git(self.repo, "commit", "-q", "-m", "work root")
        git(self.repo, "push", "-q", "origin", "main")

    def refused(self, tree: pathlib.Path, **extra: Any) -> sd_lane.LaneError:
        with self.assertRaises(sd_lane.LaneError) as refused:
            sd_lane.enqueue_entry(tree, 1, "fix: t", self.body, self.environ, claim="deliver", **extra)
        self.assertEqual((self.rows(), "push" in self.git_verbs), ([], False))
        return refused.exception

    def test_an_expected_head_the_worktree_moved_past_is_refused_before_any_push(self) -> None:
        """The lane skips this entry `head_moved` on this host; enqueue says so first."""
        tree, [older, tip] = self.committed("topic", "one", "two")
        refused = self.refused(tree, expected_head=older)
        self.assertEqual(refused.code, sd_lane.HEAD_MOVED)
        self.assertIn(f"{tree} is at {tip}, not the head {older}", str(refused))
        self.assertIn("nothing was queued or pushed", str(refused))
        self.assertIsNone(self.remote_tip("topic"))

    def test_an_expected_head_the_worktree_caught_up_from_is_queued(self) -> None:
        """Prepare's catch-up merge of the head is a head the lane runs (`at_head`)."""
        tree, [head] = self.committed("topic", "work")
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "main moves")
        git(self.repo, "push", "-q", "origin", "main")
        git(tree, "merge", "-q", "--no-ff", "-m", "Merge origin/main", "origin/main")
        entry = sd_lane.enqueue_entry(tree, 1, "fix: t", self.body, self.environ, claim="deliver", expected_head=head)
        self.assertEqual((entry["status"], entry["expected_head"]), ("pending", head))

    def test_an_origin_branch_past_the_head_is_refused_before_any_push(self) -> None:
        """Another host's lane would skip it `head_moved`, and this host's prepare could not push."""
        tree, [head, ahead] = self.committed("topic", "one", "two")
        git(tree, "push", "-q", "origin", f"{ahead}:refs/heads/topic")
        git(tree, "reset", "-q", "--hard", head)
        refused = self.refused(tree)
        self.assertEqual(refused.code, sd_lane.HEAD_MOVED)
        self.assertIn(f"origin/topic is at {ahead}, past {head}", str(refused))
        self.assertEqual(self.remote_tip("topic"), ahead)

    def test_an_origin_branch_at_the_heads_catch_up_is_queued(self) -> None:
        """The lane pushed its catch-up of the head; that tip is the head's, not another change."""
        tree, [head] = self.committed("topic", "work")
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "main moves")
        git(self.repo, "push", "-q", "origin", "main")
        git(tree, "merge", "-q", "--no-ff", "-m", "Merge origin/main", "origin/main")
        caught_up = git(tree, "rev-parse", "HEAD")
        git(tree, "push", "-q", "origin", "HEAD:refs/heads/topic")
        git(tree, "reset", "-q", "--hard", head)
        entry = sd_lane.enqueue_entry(tree, 1, "fix: t", self.body, self.environ, claim="deliver")
        self.assertEqual((entry["expected_head"], self.remote_tip("topic")), (head, caught_up))

    def test_a_docs_lint_failure_the_branch_adds_is_refused_before_any_push(self) -> None:
        tree = self.worktree("topic")
        (tree / "docs/work/not-dated").mkdir(parents=True)
        (tree / "docs/work/not-dated/design.md").write_text("---\nitem: sd:1\n---\n\n# Design\n", encoding="utf-8")
        git(tree, "add", "docs/work/not-dated/design.md")
        git(tree, "commit", "-q", "-m", "a work item off the shape")
        refused = self.refused(tree)
        self.assertEqual(refused.code, "docs_lint_failed")
        self.assertIn("sd-docs-lint: 1 failure(s) this branch introduces", str(refused))
        self.assertIn("FAIL docs/work/not-dated", str(refused))
        self.assertIn("nothing was queued or pushed", str(refused))
        self.assertIsNone(self.remote_tip("topic"))

    def test_a_body_the_privacy_rule_refuses_is_refused_before_any_push(self) -> None:
        tree, _ = self.committed("topic", "work")
        self.body.write_text("Ran on secret-host.example.test\n", encoding="utf-8")
        self.assertEqual(self.refused(tree).code, "docs_lint_failed")

    def test_a_home_with_no_privacy_pattern_file_queues_nothing(self) -> None:
        """Review of sd:11407: the lint warned on a missing pattern file and enqueue dropped the warning,
        so the lane published the body unscanned. A missing file fails; only the operator writes one."""
        tree, _ = self.committed("topic", "work")
        self.body.write_text("Internal host: secret-host.example.test\n", encoding="utf-8")
        (self.tmp / "config" / "privacy-patterns").unlink()
        refused = self.refused(tree)
        self.assertEqual(refused.code, "docs_lint_failed")
        self.assertIn("write one ERE per line to this file", str(refused))
        self.assertNotIn("sd db init", str(refused))
        self.assertIsNone(self.remote_tip("topic"))

    def test_a_lint_that_cannot_run_is_unknown_and_queues_nothing(self) -> None:
        """Failures: a lint that did not finish is no pass."""
        tree, _ = self.committed("topic", "work")
        import sd_ship_body
        from sd_ship_remote import Refusal
        stopped = Refusal("sd-docs-lint could not finish: timed out", code="command_unavailable")
        with mock.patch.object(sd_ship_body, "completed_process", side_effect=stopped):
            refused = self.refused(tree)
        self.assertEqual(refused.code, "command_unavailable")
        self.assertIsNone(self.remote_tip("topic"))

    def test_a_clean_branch_is_linted_and_queued(self) -> None:
        tree, [head] = self.committed("topic", "work")
        entry = sd_lane.enqueue_entry(tree, 1, "fix: t", self.body, self.environ, claim="deliver")
        self.assertEqual((entry["status"], self.remote_tip("topic")), ("pending", head))

    def diverged(self, name: str, ours: str, theirs: str, path: str = "shared.txt") -> pathlib.Path:
        """A branch and origin/main that each change `path` from the same base; main moves only on origin."""
        tree = self.worktree(name)
        (tree / path).parent.mkdir(parents=True, exist_ok=True)
        (tree / path).write_text(ours, encoding="utf-8")
        git(tree, "add", path)
        git(tree, "commit", "-q", "-m", "fix: ours")
        other = self.tmp / f"{name}-main"
        git(self.tmp, "clone", "-q", str(self.origin), str(other))
        git(other, "config", "user.email", "t@example.test")
        git(other, "config", "user.name", "t")
        (other / path).parent.mkdir(parents=True, exist_ok=True)
        (other / path).write_text(theirs, encoding="utf-8")
        git(other, "add", path)
        git(other, "commit", "-q", "-m", "main moves")
        git(other, "push", "-q", "origin", "main")
        return tree

    def test_a_branch_that_conflicts_with_origin_main_is_refused_and_names_the_files(self) -> None:
        """sd:12837. 52 lane runs failed at prepare's merge of origin/main; enqueue probes that merge
        (`git merge-tree`) first. Main moved only on origin: the probe fetches it, not a stale ref."""
        tree = self.diverged("topic", "ours\n", "theirs\n", "dir é/shared file.txt")
        refused = self.refused(tree)
        self.assertEqual(refused.code, sd_lane.MERGE_CONFLICT)
        self.assertIn("dir é/shared file.txt", str(refused))
        self.assertIn("nothing was queued or pushed", str(refused))
        self.assertIsNone(self.remote_tip("topic"))

    def test_a_branch_that_merges_cleanly_with_a_moved_origin_main_is_queued(self) -> None:
        self.diverged("topic", "ours\n", "theirs\n")  # main moves on origin, on a file this branch keeps
        clean = self.worktree("clean")
        (clean / "mine.txt").write_text("mine\n", encoding="utf-8")
        git(clean, "add", "mine.txt")
        git(clean, "commit", "-q", "-m", "fix: mine")
        head = git(clean, "rev-parse", "HEAD")
        entry = sd_lane.enqueue_entry(clean, 1, "fix: t", self.body, self.environ, claim="deliver")
        self.assertEqual((entry["status"], self.remote_tip("clean")), ("pending", head))

    def test_a_rebase_repository_is_not_merge_probed(self) -> None:
        """Review of sd:12837: under a rebase policy prepare replays each commit, so a merge conflict
        is not prepare's answer: a commit main already landed replays empty, and the branch lands."""
        tree = self.diverged("topic", "ours\n", "theirs\n")
        with mock.patch.object(sd_lane.sd_lib, "repo_declaration",
                               lambda root, kind, environ=None: {"merge_method": "rebase"} if kind == "policy" else None):
            entry = sd_lane.enqueue_entry(tree, 1, "fix: t", self.body, self.environ, claim="deliver")
        self.assertEqual(entry["status"], "pending")

    def crossed(self, *, pushed: bool, checked_out: bool) -> tuple[pathlib.Path, str, str]:
        """A head that conflicts with origin/main while its catch-up does not: main made the branch's
        change (M1), the catch-up merged that, then main moved on (M2). `(tree, head, catch-up)`."""
        tree = self.worktree("topic")
        (tree / "shared.txt").write_text("h\n", encoding="utf-8")
        git(tree, "add", "shared.txt")
        git(tree, "commit", "-q", "-m", "fix: ours")
        head = git(tree, "rev-parse", "HEAD")
        other = self.tmp / "topic-main"
        git(self.tmp, "clone", "-q", str(self.origin), str(other))
        git(other, "config", "user.email", "t@example.test")
        git(other, "config", "user.name", "t")
        caught = ""
        for text, message in (("h\n", "main makes the same change"), ("h2\n", "main moves on")):
            (other / "shared.txt").write_text(text, encoding="utf-8")
            git(other, "add", "shared.txt")
            git(other, "commit", "-q", "-m", message)
            git(other, "push", "-q", "origin", "main")
            if not caught:
                git(tree, "fetch", "-q", "origin")
                git(tree, "merge", "-q", "--no-ff", "-m", "Merge origin/main", "origin/main")
                caught = git(tree, "rev-parse", "HEAD")
                if pushed:
                    git(tree, "push", "-q", "origin", "HEAD:refs/heads/topic")
                if not checked_out:
                    git(tree, "reset", "-q", "--hard", head)
        return tree, head, caught

    def lane_host(self, here: Any) -> None:
        """Whether this host runs the lane: True, False, or an exception for a host that cannot be read."""
        patcher = mock.patch.object(sd_lane.sd_lib, "hosts_lane",
                                    **({"side_effect": here} if isinstance(here, Exception) else {"return_value": here}))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_another_hosts_lane_starts_from_the_origin_catch_up(self) -> None:
        """Review of sd:12837: a lane on another host prepares origin/<branch>, here prepare's catch-up of
        the head, and merges main into that tip: the head conflicts with main, the tip does not."""
        self.lane_host(False)
        tree, head, _ = self.crossed(pushed=True, checked_out=False)
        entry = sd_lane.enqueue_entry(tree, 1, "fix: t", self.body, self.environ, claim="deliver")
        self.assertEqual((entry["status"], entry["expected_head"]), ("pending", head))

    def test_this_hosts_lane_starts_from_the_worktree_not_the_origin_catch_up(self) -> None:
        """Round 3: this host's runner prepares the entry's own worktree (`checkout_for`), at the head; an
        unreviewed catch-up on origin is never merged there, so its clean merge approves nothing."""
        self.lane_host(True)
        tree, _, _ = self.crossed(pushed=True, checked_out=False)
        refused = self.refused(tree)
        self.assertEqual(refused.code, sd_lane.MERGE_CONFLICT)
        self.assertIn("shared.txt", str(refused))

    def test_this_hosts_lane_starts_from_a_catch_up_checked_out_in_the_worktree(self) -> None:
        """Round 3: the worktree at prepare's catch-up of the queued head is what the runner prepares
        (`at_head`), on origin or not: main merges into it cleanly, so the entry queues."""
        self.lane_host(True)
        tree, head, _ = self.crossed(pushed=False, checked_out=True)
        entry = sd_lane.enqueue_entry(tree, 1, "fix: t", self.body, self.environ, claim="deliver", expected_head=head)
        self.assertEqual((entry["status"], entry["expected_head"]), ("pending", head))

    def test_a_reviewed_catch_up_the_worktree_lacks_is_merged_back_first(self) -> None:
        """Round 3: prepare merges back a reviewed catch-up the worktree dropped (sd:4925), a fast-forward
        here, before it merges main; the probe starts from it as prepare does."""
        self.lane_host(True)
        tree, head, caught = self.crossed(pushed=True, checked_out=False)
        import sd_db
        from sd_db import ship
        connection = sd_db.connect(home=self.tmp)
        try:
            key = ship.receipt_key("example/pack", "topic", 1)
            ship.save(connection, key, ship.read(connection, key)[0],
                      {"repository": "example/pack", "branch": "topic", "item": 1, "phase": "reviewed",
                       "head": caught, "passes": [{"head": caught}]})
        finally:
            connection.close()
        entry = sd_lane.enqueue_entry(tree, 1, "fix: t", self.body, self.environ, claim="deliver")
        self.assertEqual((entry["status"], entry["expected_head"]), ("pending", head))

    def test_a_lane_host_that_cannot_be_read_refuses_only_what_every_start_conflicts_on(self) -> None:
        """Round 3: with the lane host unknown either start may run; one that merges main queues the entry,
        and the lane decides."""
        self.lane_host(RuntimeError("lane host unread"))
        tree, head, _ = self.crossed(pushed=True, checked_out=False)
        entry = sd_lane.enqueue_entry(tree, 1, "fix: t", self.body, self.environ, claim="deliver")
        self.assertEqual((entry["status"], entry["expected_head"]), ("pending", head))

    def test_a_rebase_repository_still_fetches_the_base_the_later_checks_read(self) -> None:
        """Round 3: the rebase skip returned before the fetch, so the line, convention and citation
        checks read a stale or missing origin/main."""
        tree, _ = self.committed("topic", "fix: fine")
        git(self.repo, "update-ref", "-d", "refs/remotes/origin/main")
        with mock.patch.object(sd_lane.sd_lib, "repo_declaration",
                               lambda root, kind, environ=None: {"merge_method": "rebase"} if kind == "policy" else None):
            entry = sd_lane.enqueue_entry(tree, 1, "fix: t", self.body, self.environ, claim="deliver")
        self.assertEqual(entry["status"], "pending")
        self.assertTrue(git(self.repo, "rev-parse", "--verify", "refs/remotes/origin/main"))

    def test_a_catch_up_that_still_conflicts_is_refused(self) -> None:
        """The catch-up tip is probed, not passed: one that conflicts with main too refuses."""
        tree = self.worktree("topic")
        (tree / "shared.txt").write_text("ours\n", encoding="utf-8")
        git(tree, "add", "shared.txt")
        git(tree, "commit", "-q", "-m", "fix: ours")
        head = git(tree, "rev-parse", "HEAD")
        other = self.tmp / "topic-main"
        git(self.tmp, "clone", "-q", str(self.origin), str(other))
        git(other, "config", "user.email", "t@example.test")
        git(other, "config", "user.name", "t")
        for name, text in (("other.txt", "m1\n"), ("shared.txt", "theirs\n")):
            (other / name).write_text(text, encoding="utf-8")
            git(other, "add", name)
            git(other, "commit", "-q", "-m", f"main changes {name}")
            git(other, "push", "-q", "origin", "main")
            if name == "other.txt":  # a clean catch-up of the head, before main conflicts
                git(tree, "fetch", "-q", "origin")
                git(tree, "merge", "-q", "--no-ff", "-m", "Merge origin/main", "origin/main")
                git(tree, "push", "-q", "origin", "HEAD:refs/heads/topic")
                git(tree, "reset", "-q", "--hard", head)
        with self.assertRaises(sd_lane.LaneError) as refused:
            sd_lane.enqueue_entry(tree, 1, "fix: t", self.body, self.environ, claim="deliver")
        self.assertEqual(refused.exception.code, sd_lane.MERGE_CONFLICT)
        self.assertIn("shared.txt", str(refused.exception))
        self.assertEqual(self.rows(), [])

    def test_a_merge_probe_git_cannot_run_is_unknown_and_queues_nothing(self) -> None:
        """An error is no pass: a merge-tree that fails for another reason refuses `publish_unknown`."""
        tree, _ = self.committed("topic", "work")
        real = sd_lane.publish_git

        def broken(root: pathlib.Path, *args: str) -> subprocess.CompletedProcess | None:
            if args[0] == "merge-tree":
                return subprocess.CompletedProcess(["git", *args], 128, "", "fatal: broken")
            return real(root, *args)
        with patch_family(sd_lane, "publish_git", broken):
            refused = self.refused(tree)
        self.assertEqual(refused.code, sd_lane.PUBLISH_UNKNOWN)


class ItemChecks(SharedQueue):
    """sd:3473. Enqueue refuses what prepare refuses on the item, before it pushes or queues anything.

    Eight system entries waited 3 to 32 minutes at the queue's head, then
    failed in seconds on an item of another repository, a `Closes:` item of
    another repository, or an item with no registered repository. A body
    `Closes:` line is refused now, and a later `--item` is checked instead (sd:3704).
    """

    checks_item = True

    def setUp(self) -> None:
        super().setUp()
        [self.own] = self.register_items(1)
        import sd_db
        other = self.tmp / "other"
        other.mkdir()
        connection = sd_db.connect(home=self.tmp)
        try:
            sd_db.upsert_repo(connection, str(other), remote="https://github.com/example/other.git", managed=1)
            self.foreign = sd_db.create_item(connection, kind="task", title="theirs", status="in_progress", repo=str(other))
            self.unregistered = sd_db.create_item(connection, kind="task", title="nowhere", status="in_progress")
        finally:
            connection.close()
        self.tree, _ = self.committed("topic", "work")

    def refused(self, item: int, title: str = "fix: t", body: str = "Words.\n", claim: str = "deliver",
                closes: tuple[int, ...] = ()) -> sd_lane.LaneError:
        self.body.write_text(body, encoding="utf-8")
        with self.assertRaises(sd_lane.LaneError) as refused:
            sd_lane.enqueue_entry(self.tree, item, title, self.body, self.environ, claim=claim, closes=closes)
        self.assertEqual((self.rows(), "push" in self.git_verbs, self.remote_tip("topic")), ([], False, None))
        return refused.exception

    def test_an_item_of_another_repository_is_refused_before_any_push(self) -> None:
        refused = self.refused(self.foreign)
        self.assertEqual(refused.code, "item_repository_mismatch")
        self.assertIn(f"item sd:{self.foreign} belongs to example/other, not example/pack", str(refused))

    def test_an_item_with_no_registered_repository_is_refused_before_any_push(self) -> None:
        self.assertIn("requires an item with a registered repository", str(self.refused(self.unregistered)))

    def test_an_item_a_teammate_run_holds_is_refused_before_any_push(self) -> None:
        """pack sd:7221: the lane takes the branch only once the lead ends the run, the proof the builder stopped."""
        import sd_db
        from sd_db import teammate
        connection = sd_db.connect(home=self.tmp)
        try:
            repo = connection.execute("SELECT repo FROM item WHERE id = ?", (self.own,)).fetchone()["repo"]
            run = teammate.start(connection, [self.own], worktree=str(self.tree), branch="topic", budget_minutes=60,
                                 owner="lead")
            self.assertTrue(repo)
        finally:
            connection.close()
        refused = self.refused(self.own)
        self.assertEqual(refused.code, "teammate_held")
        self.assertIn(f"sd:{self.own} is held by teammate run {run['id']}", str(refused))
        self.assertIn(f"sd builds beat {self.own} --end", str(refused))

    def test_an_explicit_close_a_teammate_run_holds_is_refused_before_any_push(self) -> None:
        """pack sd:7221: each later `--item` is delivered too, so it is checked as the claimed item is."""
        import sd_db
        from sd_db import teammate
        connection = sd_db.connect(home=self.tmp)
        try:
            repo = connection.execute("SELECT repo FROM item WHERE id = ?", (self.own,)).fetchone()["repo"]
            other = sd_db.create_item(connection, kind="task", title="a teammate's", status="in_progress", repo=repo)
            run = teammate.start(connection, [other], worktree="/w/teammate", branch="feat/t", budget_minutes=60,
                                 owner="lead")
        finally:
            connection.close()
        refused = self.refused(self.own, closes=(other,))
        self.assertEqual(refused.code, "teammate_held")
        self.assertIn(f"sd:{other} is held by teammate run {run['id']}", str(refused))

    def test_an_item_recorded_on_another_branch_is_refused_before_any_push(self) -> None:
        """sd:11048: prepare refuses an item whose recorded branch is not this one, minutes after enqueue."""
        import sd_db
        connection = sd_db.connect(home=self.tmp)
        try:
            with connection:
                connection.execute("UPDATE item SET branch = ? WHERE id = ?", ("build/sd-1", self.own))
        finally:
            connection.close()
        refused = self.refused(self.own)
        self.assertEqual(refused.code, "item_branch_mismatch")
        self.assertIn(f"sd:{self.own} is recorded on branch build/sd-1, not topic", str(refused))
        self.assertIn(f"sd task edit {self.own} --branch topic", str(refused))

    def test_a_body_closes_line_is_refused_before_any_push(self) -> None:
        """sd:3704: the --item list is the one closing set, so a body `Closes:` line waits for no prepare to refuse it."""
        refused = self.refused(self.own, "fix: t", f"Closes: sd:{self.own + 99}\n")
        self.assertEqual(refused.code, "body_trailer_refused")
        self.assertIn("a body `Closes:` line closes nothing; name each item the merge closes with --item", str(refused))

    def test_a_second_item_of_another_repository_is_refused(self) -> None:
        """sd:3704: each later --item must be an item of this repository."""
        refused = self.refused(self.own, closes=(self.foreign,))
        self.assertEqual(refused.code, "closes_item_foreign")
        self.assertIn(f"names sd:{self.foreign}, which belongs to another repository", str(refused))

    def test_a_title_naming_another_repositorys_item_is_queued(self) -> None:
        """sd:3704: a title closes nothing, so the item it names is context, not a refusal."""
        self.body.write_text("Words.\n", encoding="utf-8")
        entry = sd_lane.enqueue_entry(self.tree, self.own, f"fix: two fixes (sd:{self.own}, sd:{self.foreign})", self.body,
                                      self.environ, claim="deliver")
        self.assertEqual(entry["status"], "pending")

    def items(self, *statuses: str, kind: str = "task") -> list[int]:
        """One item of this repository in each of `statuses`."""
        import sd_db
        connection = sd_db.connect(home=self.tmp)
        try:
            return [sd_db.create_item(connection, kind=kind, title=f"also {status}", status=status,
                                      repo=str(self.repo)) for status in statuses]
        finally:
            connection.close()

    def queued(self, title: str, body: str, claim: str = "deliver", closes: tuple[int, ...] = ()) -> None:
        self.body.write_text(body, encoding="utf-8")
        entry = sd_lane.enqueue_entry(self.tree, self.own, title, self.body, self.environ, claim=claim, closes=closes)
        self.assertEqual(entry["status"], "pending")

    def test_a_summary_heading_naming_an_open_item_missing_from_item_is_refused(self) -> None:
        """sd:5375: a bundled pull request closed only its first --item, and 18 items it delivered stayed open.
        Each `## Summary` group heading `<repo> sd:N` of this repository must be named with --item."""
        also, later = self.items("planning", "ready")
        body = (f"## Summary\n\npack sd:{self.own}: the first\n\n- pack sd:{also}: the second\n\n"
                f"## Test plan\n\n- pack sd:{later}: its test\n")
        refused = self.refused(self.own, "fix: two fixes", body)
        self.assertEqual(refused.code, "closing_set_incomplete")
        self.assertIn(f"names sd:{also}, which this merge leaves open; add --item {also}", str(refused))
        self.assertNotIn(f"sd:{later}", str(refused))

    def test_a_title_naming_an_open_item_missing_from_item_is_refused(self) -> None:
        """sd:5375: the title's ids of this repository count too; prepare's warning ran where no one read it."""
        first, second = self.items("in_progress", "ready_to_send", kind="task")
        refused = self.refused(self.own, f"Three fixes (sd:{self.own}, sd:{first}, sd:{second})", closes=(first,))
        self.assertEqual(refused.code, "closing_set_incomplete")
        self.assertIn(f"add --item {second}", str(refused))
        self.assertNotIn(f"--item {first}", str(refused))

    def test_every_named_item_with_an_item_flag_is_queued(self) -> None:
        also, = self.items("planning")
        self.queued(f"fix: two fixes (sd:{self.own}, sd:{also})", f"## Summary\n\npack sd:{also}: the second\n",
                    closes=(also,))

    def test_an_item_the_merge_cannot_or_need_not_close_is_not_demanded(self) -> None:
        """Done and blocked items, another repository's heading, a Refs: line, a quoted heading and an idea
        name nothing the merge must close; an associate-only claim closes nothing at all."""
        done, blocked, refs, quoted, other = self.items("done", "blocked", "planning", "planning", "planning")
        idea, = self.items("planning", kind="idea")
        body = (f"## Summary\n\npack sd:{done}: done\n\npack sd:{blocked}: blocked\n\nsystem sd:{other}: elsewhere\n\n"
                f"pack sd:{refs}: context only\n\npack sd:{idea}: an idea\n\n```\npack sd:{quoted}: example\n```\n\n"
                f"Refs: sd:{refs}\n")
        self.queued(f"fix: fixes (sd:{done}, sd:{self.foreign}, sd:{self.unregistered})", body)
        sd_lane.update(self.store(), lambda rows: rows[0].update(status="cancelled"))
        self.queued(f"docs: context (sd:{other})", "## Summary\n\nWords.\n", claim="associate-only")

    def test_a_failed_read_of_a_named_item_is_unknown_and_queues_nothing(self) -> None:
        """Failures: the hub fails on the named item's read; that is no pass, so nothing is pushed or queued."""
        also, = self.items("planning")
        real = sd_ship_body.refuse_left_open

        def hub_drops(connection: Any, *args: Any) -> None:
            class Dropped:
                def execute(self, *_: Any) -> None:
                    raise sqlite3.OperationalError("disk I/O error")
            real(Dropped(), *args)
        with mock.patch.object(sd_ship_body, "refuse_left_open", hub_drops):
            refused = self.refused(self.own, f"fix: two fixes (sd:{self.own}, sd:{also})")
        self.assertEqual(refused.code, sd_lane.HUB_UNAVAILABLE)

    def test_retry_of_an_entry_whose_named_item_reopened_is_refused(self) -> None:
        """Older state: an entry queued while its named item was done; the item reopened, so a retry
        would leave it open."""
        also, = self.items("done")
        self.queued(f"fix: two fixes (sd:{self.own}, sd:{also})", "Words.\n")
        sd_lane.update(self.store(), lambda rows: rows[0].update(status="failed"))
        import sd_db
        connection = sd_db.connect(home=self.tmp)
        try:
            connection.execute("UPDATE item SET status = 'planning' WHERE id = ?", (also,))
        finally:
            connection.close()
        with self.assertRaises(sd_lane.LaneError) as refused:
            sd_lane.retry(self.repo, self.own, self.environ)
        self.assertEqual(refused.exception.code, "closing_set_incomplete")
        self.assertEqual([row["status"] for row in self.entries()], ["failed"])

    def test_an_associate_only_claim_with_a_second_item_is_refused(self) -> None:
        refused = self.refused(self.own, claim="associate-only", closes=(self.own + 99,))
        self.assertEqual(refused.code, "closes_need_delivery")

    def test_an_item_of_this_repository_is_queued(self) -> None:
        self.body.write_text("Words.\n", encoding="utf-8")
        entry = sd_lane.enqueue_entry(self.tree, self.own, f"fix: one fix (sd:{self.own})", self.body, self.environ,
                                      claim="deliver")
        self.assertEqual(([row["item"] for row in self.entries()], entry["status"]), ([self.own], "pending"))

    def test_retry_checks_the_item_again(self) -> None:
        """A retry queues the same item again; one moved to another repository since refuses as enqueue does."""
        sd_lane.enqueue_entry(self.tree, self.own, "fix: t", self.body, self.environ, claim="deliver")
        sd_lane.update(self.store(), lambda rows: rows[0].update(status="failed"))
        import sd_db
        connection = sd_db.connect(home=self.tmp)
        try:
            connection.execute("UPDATE item SET repo = (SELECT repo FROM item WHERE id = ?) WHERE id = ?",
                               (self.foreign, self.own))
        finally:
            connection.close()
        with self.assertRaises(sd_lane.LaneError) as refused:
            sd_lane.retry(self.repo, self.own, self.environ)
        self.assertEqual(refused.exception.code, "item_repository_mismatch")
        self.assertEqual([row["status"] for row in self.entries()], ["failed"])


class WatchMine(SharedQueue):
    """sd:11249: `lane watch --mine` follows every build and lane entry this harness session started, with no
    item list, picks up one started after it, and prints one line per item as each ends."""

    def setUp(self) -> None:
        super().setUp()
        self.items = self.register_items(4)
        self.environ["CLAUDE_CODE_SESSION_ID"] = "session-one"
        import sd_db
        from sd_db import build
        connection = sd_db.connect(home=self.tmp)
        try:
            for item in self.items:
                connection.execute("UPDATE item SET status = 'ready' WHERE id = ?", (item,))
            with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "session-one"}):
                build.queue(connection, self.items[:2], who="operator")
            with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "session-two"}):
                build.queue(connection, [self.items[3]], who="operator")
        finally:
            connection.close()
        self.queue = sd_lane.queue_for(self.repo, self.environ)

    def end_builds(self) -> None:
        import sd_db
        connection = sd_db.connect(home=self.tmp)
        try:
            connection.execute("UPDATE build SET status = 'blocked', result = 'a test blocker', "
                               "ended = '2026-11-30T12:00:00+00:00' WHERE scope = 'build'")
        finally:
            connection.close()

    def test_a_palette_job_of_this_session_is_not_a_build_to_watch(self) -> None:
        """Lead review of sd:11274: an `exec` job's queue note reads `Build N queued by ...` after 054, so
        `--mine` took its item as this session's build and watched unrelated work."""
        import sd_db
        from sd_db import paths
        connection = sd_db.connect(home=self.tmp)
        try:
            connection.execute("UPDATE build SET scope = 'exec' WHERE item = ?", (self.items[1],))
            keys = paths.keys(str(self.repo))
            found = sd_lane.mine(connection, self.queue.repository, keys, "session-one")
        finally:
            connection.close()
        self.assertIn(self.items[0], found)
        self.assertNotIn(self.items[1], found)

    def test_a_design_build_this_session_queued_is_followed(self) -> None:
        """sd:11813: `starters` read `Build N queued` notes of scope `build` alone, so `--mine` reported no work
        while this session's design build (`Design build N queued`, scope `draft`) ran; its done end is the
        design written, no failure: the item rides the next code build."""
        import sd_db
        from sd_db import draft, paths
        connection = sd_db.connect(home=self.tmp)
        try:
            with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "session-one"}):
                draft.queue_design(connection, self.items[2], who="operator")
            with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "session-two"}):
                draft.queue_design(connection, self.items[3], who="operator")
            found = sd_lane.mine(connection, self.queue.repository, paths.keys(str(self.repo)), "session-one")
            self.assertEqual(found[self.items[2]][1]["status"], "queued")
            self.assertEqual(sd_lane.mine(connection, self.queue.repository, paths.keys(str(self.repo)),
                                          "session-two")[self.items[3]][1]["status"], "queued")
            connection.execute("UPDATE build SET status = 'cancelled', result = 'operator stop', "
                               "ended = '2026-11-30T12:00:00+00:00' WHERE scope = 'build'")
            connection.execute("UPDATE build SET status = 'done', ended = '2026-11-30T12:00:00+00:00' "
                               "WHERE scope = 'draft'")
        finally:
            connection.close()
        # Lead review round 3: done with no code build queued is no handoff, whatever the reason.
        lines: list[str] = []
        self.assertEqual(sd_lane.watch_mine(self.queue, self.repo, "session-one", lines.append), 1, lines)
        self.assertIn(f"pack sd:{self.items[2]} design written, and no code build is queued: Build it", lines)

    def design_done(self, connection: Any, item: int) -> None:
        """A design build of `item` that session one queued and that ended done; every code build cancelled."""
        from sd_db import draft
        connection.execute("UPDATE item SET fields = ? WHERE id = ?", ('{"work_kind": "design"}', item))
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "session-one"}):
            draft.queue_design(connection, item, who="operator")
        connection.execute("UPDATE build SET status = 'cancelled', result = 'operator stop', "
                           "ended = '2026-11-30T12:00:00+00:00' WHERE scope = 'build'")
        connection.execute("UPDATE build SET status = 'done', ended = '2026-11-30T12:00:00+00:00' "
                           "WHERE scope = 'draft'")

    def test_a_design_ride_with_no_code_build_to_join_ends_the_watch(self) -> None:
        """Ruling round of sd:11813: a done design's own queued row never leads a build, so with no code build
        queued in the repository the watch polled for good. It says what the row waits on and ends, exit 0;
        with a code build queued to lead, the ride still runs."""
        import sd_db
        from sd_db import build, paths
        connection = sd_db.connect(home=self.tmp)
        item = self.items[2]
        try:
            self.design_done(connection, item)
            build.queue_row(connection, item, who="design run x")
        finally:
            connection.close()
        lines: list[str] = []
        with patch_family(sd_lane, "watch_pause", side_effect=AssertionError("polled a ride nothing leads")):
            code = sd_lane.watch_mine(self.queue, self.repo, "session-one", lines.append)
        self.assertEqual(code, 0, lines)
        self.assertIn(f"pack sd:{item} design written; its build waits for the repository's next code build, "
                      "finished, not a failure", lines)
        connection = sd_db.connect(home=self.tmp)
        try:
            connection.execute("UPDATE build SET status = 'queued', result = NULL, ended = NULL WHERE item = ?",
                               (self.items[3],))
            found = sd_lane.mine(connection, self.queue.repository, paths.keys(str(self.repo)), "session-one")
        finally:
            connection.close()
        self.assertTrue(sd_lane.still_runs(found[item][0], found[item][1]), found[item])

    def test_a_paused_design_ride_holds_the_watch_for_the_operator(self) -> None:
        """Lead review of sd:11810: the scheduler takes no parked design and none whose question reopened
        (`build.riders`, `build.design_waits`), so a queued ride of one waits on the operator, not on the next
        code build: the watch names the hold and fails, exit 1."""
        import sd_db
        from sd_db import build
        connection = sd_db.connect(home=self.tmp)
        item = self.items[2]
        try:
            self.design_done(connection, item)
            build.queue_row(connection, item, who="design run x")
            connection.execute("UPDATE item SET status = 'parked', fields = json_set(?, '$.park', json_object("
                               "'from', status, 'at', '2026-11-30T12:30:00+00:00', 'hand', 'Parked by operator')) "
                               "WHERE id = ?", ('{"work_kind": "design"}', item))
        finally:
            connection.close()
        lines: list[str] = []
        with patch_family(sd_lane, "watch_pause", side_effect=AssertionError("polled a parked ride")):
            code = sd_lane.watch_mine(self.queue, self.repo, "session-one", lines.append)
        self.assertEqual(code, 1, lines)
        self.assertTrue(any(line.startswith(f"pack sd:{item} design is parked: Parked by operator")
                            for line in lines), lines)

    def test_a_queued_retry_or_member_leads_no_design_ride(self) -> None:
        """Review of sd:11813, the class: only a fresh code row leads a bundle a ride joins (`build._bundle`).
        A queued retry (`run_count`) or a member under a lead (`parent`) bundles alone, so the ride does not
        run beside one, and the watch must not poll it as running."""
        import sd_db
        from sd_db import build, paths
        connection = sd_db.connect(home=self.tmp)
        item = self.items[2]
        try:
            self.design_done(connection, item)
            build.queue_row(connection, item, who="design run x")
            lead = connection.execute("SELECT id FROM build WHERE item = ?", (self.items[0],)).fetchone()[0]
            connection.execute("UPDATE build SET status = 'blocked' WHERE item IN (?, ?)",
                               (self.items[0], self.items[1]))
            for change in ("run_count = 1", f"parent = {lead}"):
                connection.execute(f"UPDATE build SET status = 'queued', result = NULL, ended = NULL, {change} "
                                   "WHERE item = ?", (self.items[3],))
                found = sd_lane.mine(connection, self.queue.repository, paths.keys(str(self.repo)), "session-one")
                self.assertEqual(found[item][1]["status"], sd_lane.RIDES, change)
                connection.execute("UPDATE build SET run_count = 0, parent = NULL WHERE item = ?", (self.items[3],))
        finally:
            connection.close()

    def test_a_done_design_hands_off_only_to_a_queued_code_build(self) -> None:
        """Lead review round 3 of sd:11813, the class: a done design build is a handoff only when a code build
        took it. A refused ride names its refusal, an answered question still needs Build, and a queued ride,
        whoever's note queued it, is the build the watch follows."""
        import sd_db
        from sd_db import build, paths
        from sd_db.writes import add_note
        connection = sd_db.connect(home=self.tmp)
        item = self.items[2]
        try:
            self.design_done(connection, item)
            add_note(connection, item, "comment", "Design written; no build queued: sd:9 is not ready")
        finally:
            connection.close()
        lines: list[str] = []
        self.assertEqual(sd_lane.watch_mine(self.queue, self.repo, "session-one", lines.append), 1, lines)
        self.assertIn(f"pack sd:{item} design written; no build queued: sd:9 is not ready", lines)
        connection = sd_db.connect(home=self.tmp)
        try:
            with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "session-two"}):
                ride = build.queue_row(connection, item, who="design run x")
            found = sd_lane.mine(connection, self.queue.repository, paths.keys(str(self.repo)), "session-one")
            # No code build is queued to lead it, so the ride waits (`RIDES`); it is still the row followed.
            self.assertEqual((found[item][1]["scope"], found[item][1]["status"]), ("build", sd_lane.RIDES))
            connection.execute("UPDATE build SET status = 'blocked', result = 'ride blocked', "
                               "ended = '2026-11-30T13:00:00+00:00' WHERE id = ?", (ride,))
        finally:
            connection.close()
        lines = []
        self.assertEqual(sd_lane.watch_mine(self.queue, self.repo, "session-one", lines.append), 1, lines)
        self.assertIn(f"pack sd:{item} build blocked: ride blocked", lines)
        # A lane entry enqueued after the design ended speaks for the item; an older one does not.
        held = {"status": "done", "ended": "2026-11-30T12:00:00+00:00", "holds": "design holds"}
        self.assertIsNone(sd_lane.design_holds({"enqueued_at": "2026-11-30T12:00:01+00:00"}, held))
        self.assertEqual(sd_lane.design_holds({"enqueued_at": "2026-11-30T11:00:00+00:00"}, held), "design holds")
        self.assertEqual(sd_lane.design_holds({"enqueued_at": "unread"}, held), "design holds")

    def test_a_design_that_waits_on_a_question_fails_the_watch(self) -> None:
        """Lead review of sd:11813: a done design build whose item still waits on a design question rides
        nothing; the watch read it as written and exited 0. It names the question and exits 1."""
        import sd_db
        from sd_db import draft
        from sd_db.writes import add_note
        connection = sd_db.connect(home=self.tmp)
        try:
            item = self.items[2]
            connection.execute("UPDATE item SET fields = ? WHERE id = ?", ('{"work_kind": "design"}', item))
            with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "session-one"}):
                draft.queue_design(connection, item, who="operator")
            asked = add_note(connection, item, "question", "Which shape?\nOption: a (Recommended)\nOption: b")
            connection.execute("UPDATE build SET status = 'cancelled', result = 'operator stop', "
                               "ended = '2026-11-30T12:00:00+00:00' WHERE scope = 'build'")
            connection.execute("UPDATE build SET status = 'done', ended = '2026-11-30T12:00:00+00:00' "
                               "WHERE scope = 'draft'")
        finally:
            connection.close()
        lines: list[str] = []
        self.assertEqual(sd_lane.watch_mine(self.queue, self.repo, "session-one", lines.append), 1, lines)
        self.assertIn(f"pack sd:{item} design waits on design question note #{asked}", lines)

    def test_an_entry_enqueued_after_the_start_is_followed(self) -> None:
        """Its failure ends the watch while both builds still run (sd:11184); another session's build is not read."""
        entry = {"id": sd_lane.entry_id(), "repository": self.queue.repository, "item": self.items[2],
                 "branch": "topic", "expected_head": "0" * 40, "title": "fix: t", "body": "b", "closes": [],
                 "status": "pending", "enqueued_at": sd_lane.stamp_now(), "claim": "deliver",
                 **sd_lane.session_field(self.environ)}
        steps = [lambda: sd_lane.add_entry(self.queue, entry),
                 lambda: sd_lane.update(self.queue, lambda rows: [row.update(status="failed", reason="gate red")
                                                                  for row in rows])]
        lines: list[str] = []
        with patch_family(sd_lane, "watch_pause", lambda: steps.pop(0)()):
            code = sd_lane.watch_mine(self.queue, self.repo, "session-one", lines.append)
        self.assertEqual((code, steps), (1, []))
        self.assertEqual(len(lines), 1, lines)
        self.assertTrue(lines[0].endswith(f"sd:{self.items[2]} failed: gate red"), lines)
        self.assertFalse([line for line in lines if f"sd:{self.items[3]}" in line], "another session's build")

    def test_a_hub_that_refuses_this_build_ends_the_watch(self) -> None:
        """Lead review round 3 of sd:11249: a build mismatch (`BuildRefused`, a `hub_unavailable` LaneError) no
        retry in this process passes; the watch read it as a transient fault and polled for good. It propagates,
        as `--item` does, so the session's restart rule sees `hub_unavailable`. A transient fault reads again."""
        transient = sd_lane.LaneError("down", code=sd_lane.HUB_UNAVAILABLE)
        refused = sd_lane.BuildRefused("schema mismatch", code=sd_lane.HUB_UNAVAILABLE)
        faults = [refused, transient]
        lines: list[str] = []

        def flaky(queue: sd_lane.Queue, work: Any, **options: Any) -> Any:
            raise faults.pop()
        with patch_family(sd_lane, "on_hub", flaky), patch_family(sd_lane, "watch_pause", lambda: None), \
                self.assertRaises(sd_lane.BuildRefused) as raised:
            sd_lane.watch_mine(self.queue, self.repo, "session-one", lines.append)
        self.assertEqual((raised.exception.code, faults, lines),
                         (sd_lane.HUB_UNAVAILABLE, [], ["hub unavailable: down; reading again"]))

    def test_a_mine_watch_a_hub_refused_for_its_build_starts_again_with_mine(self) -> None:
        """sd:14471: a `--mine` watch follows the hub's build as `--item` does, and starts again as `--mine`."""
        from sd_db import follow, remote  # noqa: PLC0415
        refused = sd_lane.BuildRefused("refused", code=sd_lane.HUB_UNAVAILABLE)
        refused.fault = remote.BuildMismatch("build", "0000aaaa", "1111bbbb", hub_build="1111bbbb")
        ran: list[list[str]] = []
        lines: list[str] = []

        class Replaced(Exception):
            pass

        def exec_(argv: list[str], env: dict[str, str]) -> None:
            ran.append(argv)
            raise Replaced

        def flaky(queue: sd_lane.Queue, work: Any, **options: Any) -> Any:
            raise refused
        with patch_family(sd_lane, "on_hub", flaky), patch_family(sd_lane, "watch_pause", lambda: None), \
                mock.patch.object(remote, "disk_holds", lambda fault: True), \
                mock.patch.object(follow, "_exec", exec_), self.assertRaises(Replaced):
            sd_lane.watch_mine(self.queue, self.repo, "session-one", lines.append, again=["sd-ship", "lane", "watch"])
        self.assertEqual(ran, [["sd-ship", "lane", "watch", "--mine"]])
        self.assertEqual(lines, ["the disk holds the hub's build 1111bbbb; starting the watch again on it"])

    def test_a_failure_prints_at_once_while_another_build_runs(self) -> None:
        """Merge of main's sd:11184: a `--mine` watch run with its output to a file held each line until exit,
        as `--item` did; one build's failure is on the stream before the watch waits on the other."""
        class Flushes(io.StringIO):
            seen = ""

            def flush(self) -> None:
                self.seen = self.getvalue()

        class Waited(Exception):
            pass
        import sd_db
        connection = sd_db.connect(home=self.tmp)
        try:
            connection.execute("UPDATE build SET status = 'blocked', result = 'a test blocker', "
                               "ended = '2026-11-30T12:00:00+00:00' WHERE scope = 'build' AND item = ?",
                               (self.items[0],))
        finally:
            connection.close()
        stream = Flushes()
        with patch_family(sd_lane, "watch_pause", side_effect=Waited), contextlib.redirect_stdout(stream):
            try:
                sd_lane.watch_mine(self.queue, self.repo, "session-one")
            except Waited:
                pass
        self.assertEqual(stream.seen.splitlines(), [f"pack sd:{self.items[0]} build blocked: a test blocker"])

    def test_a_failure_ends_the_watch_while_another_build_runs(self) -> None:
        """Lead ruling on sd:11249: `--mine` ends on its first failure, as `--item` does (sd:11184); a watch that
        waited on the other build woke the lead only once all of them ended."""
        import sd_db
        connection = sd_db.connect(home=self.tmp)
        try:
            connection.execute("UPDATE build SET status = 'blocked', result = 'a test blocker', "
                               "ended = '2026-11-30T12:00:00+00:00' WHERE scope = 'build' AND item = ?",
                               (self.items[0],))
        finally:
            connection.close()
        lines: list[str] = []
        with patch_family(sd_lane, "watch_pause", side_effect=AssertionError("waited on the running build")):
            code = sd_lane.watch_mine(self.queue, self.repo, "session-one", lines.append)
        self.assertEqual((code, lines), (1, [f"pack sd:{self.items[0]} build blocked: a test blocker"]))

    def test_a_failure_present_at_the_first_poll_is_reported_and_fails_the_watch(self) -> None:
        """Review of sd:11249: a build that ended blocked before the watch started is this session's failure too;
        the watch reports it and exits 1, never 0 over it."""
        self.end_builds()
        lines: list[str] = []
        self.assertEqual(sd_lane.watch_mine(self.queue, self.repo, "session-one", lines.append), 1)
        self.assertEqual(sum(line.endswith("build blocked: a test blocker") for line in lines), 2, lines)

    def foreign(self, item: int, status: str) -> None:
        """A newer build of `item` that session two queued and that ended `status`."""
        import sd_db
        from sd_db.writes import add_note, create_build
        connection = sd_db.connect(home=self.tmp)
        try:
            ident = create_build(connection, item=item, role="author", status=status, lane="parallel",
                                      budget_minutes=30)
            connection.execute("UPDATE build SET scope = 'build', result = 'another session', "
                               "ended = '2026-11-30T13:00:00+00:00' WHERE id = ?", (ident,))
            add_note(connection, item, "comment", f"Build {ident} queued by operator",
                     harness_session="session-two")
        finally:
            connection.close()

    def test_another_sessions_build_of_the_same_item_is_not_this_sessions_end(self) -> None:
        """Review of sd:11249: the watch read each item's newest build, whoever started it. Its newest entry is
        the item's, whoever enqueued it, as `--item` reads it (lead review round 4)."""
        self.end_builds()
        self.foreign(self.items[1], "cancelled")
        sd_lane.add_entry(self.queue, {"id": sd_lane.entry_id(), "repository": self.queue.repository,
                                       "item": self.items[0], "branch": "topic", "expected_head": "0" * 40,
                                       "title": "fix: t", "body": "b", "closes": [], "status": "failed",
                                       "reason": "another session", "enqueued_at": sd_lane.stamp_now(),
                                       "claim": "deliver", "session": "session-two"})
        lines: list[str] = []
        self.assertEqual(sd_lane.watch_mine(self.queue, self.repo, "session-one", lines.append), 1)
        self.assertEqual(sorted(lines), [f"pack sd:{self.items[0]} failed: another session",
                                         f"pack sd:{self.items[1]} build blocked: a test blocker"])

    def build(self, item: int) -> tuple[int, int]:
        """`item`'s build session one queued, and its bundle's lead."""
        import sd_db
        connection = sd_db.connect(home=self.tmp)
        try:
            row = connection.execute("SELECT id, COALESCE(parent, id) AS lead FROM build WHERE item = ? "
                                     "AND scope = 'build' ORDER BY id LIMIT 1", (item,)).fetchone()
            return row["id"], row["lead"]
        finally:
            connection.close()

    def requeued(self, item: int, who: str, session: str | None) -> None:
        """`item`'s build queued again, as Retry or a send-back does: the same row, a new queue note."""
        import sd_db
        from sd_db.writes import add_note
        ident = self.build(item)[0]
        connection = sd_db.connect(home=self.tmp)
        try:
            connection.execute("UPDATE build SET result = ? WHERE id = ?", (f"rerun by {who}", ident))
            add_note(connection, item, "comment", f"Build {ident} queued again by {who}: a retry",
                     harness_session=session)
        finally:
            connection.close()

    def branch_entry(self, item: int, reason: str, session: str | None) -> None:
        from sd_db import build
        sd_lane.add_entry(self.queue, {"id": sd_lane.entry_id(), "repository": self.queue.repository,
                                       "item": item, "branch": build.branch(self.build(item)[1]),
                                       "expected_head": "0" * 40, "title": "fix: t", "body": "b", "closes": [],
                                       "status": "failed", "reason": reason, "enqueued_at": sd_lane.stamp_now(),
                                       "claim": "deliver", **({"session": session} if session else {})})

    def member_left(self, result: str, *, parked: bool = False) -> tuple[int, list[str], int]:
        """The lead built and enqueued alone, its entry pending until the watch's first pause merges it; the
        member's build cancelled with `result`, its item ready, parked or not: the watch's exit code, its
        lines, and how many pauses were left."""
        import sd_db
        from sd_db import build
        lead, member = self.items[0], self.items[1]
        connection = sd_db.connect(home=self.tmp)
        try:
            connection.execute("UPDATE build SET status = 'done', ended = '2026-11-30T12:00:00+00:00' "
                               "WHERE id = ?", (self.build(lead)[0],))
            connection.execute("UPDATE build SET status = 'cancelled', ended = '2026-11-30T12:00:00+00:00', "
                               "result = ? WHERE id = ?", (result, self.build(member)[0]))
            connection.execute("UPDATE item SET status = 'ready' WHERE id = ?", (member,))
            if parked:
                connection.execute("UPDATE item SET status = 'parked', fields = json_set(COALESCE(fields, '{}'), "
                                   "'$.park', json_object('from', 'ready', 'at', '2026-11-30T12:00:00+00:00')) "
                                   "WHERE id = ?", (member,))
        finally:
            connection.close()
        sd_lane.add_entry(self.queue, {
            "id": sd_lane.entry_id(), "repository": self.queue.repository, "item": lead,
            "branch": build.branch(self.build(lead)[1]), "expected_head": "0" * 40, "title": "fix: t",
            "body": "b", "closes": [], "status": "pending", "enqueued_at": sd_lane.stamp_now(), "claim": "deliver"})
        steps = [lambda: sd_lane.update(self.queue, lambda rows: [
            row.update(status="merged", merge_commit="m" * 40) for row in rows])]
        lines: list[str] = []
        with patch_family(sd_lane, "watch_pause", lambda: steps.pop(0)()):
            code = sd_lane.watch_mine(self.queue, self.repo, "session-one", lines.append)
        return code, lines, len(steps)

    def test_a_member_the_run_skipped_is_no_failure_and_the_lead_is_followed(self) -> None:
        """Lead review of sd:11249: the supervisor enqueued the lead alone and cancelled the skipped member's
        build, its item back at ready (sd:11248). The watch read that cancel as a failure and exited 1 while
        the lead's entry was pending; a restart repeated it."""
        from sd_db import build
        code, lines, left = self.member_left(f"{build.SKIPPED_ALONE}run-1: no commit carries its trailer")
        self.assertEqual((code, left, len(lines)), (0, 0, 2), lines)
        self.assertIn(f"sd:{self.items[1]} cancelled on its own by build: skipped by run run-1", lines[0])
        self.assertTrue(lines[1].endswith(f"sd:{self.items[0]} merged at {'m' * 12}"), lines)

    def test_a_member_a_retry_left_out_to_build_alone_is_no_failure(self) -> None:
        """Class pass of the lead review of sd:11249: a Retry whose lead waits on a member frees it to build on its
        own, unparked (`build._free`); one that waits on its own dependency stays ready with no new build."""
        from sd_db import build
        from sd_db.runner import ALONE
        code, lines, left = self.member_left(f"{ALONE}operator: {build.LEFT_OUT}run-1")
        self.assertEqual((code, left, len(lines)), (0, 0, 2), lines)
        self.assertIn("left its bundle, not a failure", lines[0])

    def test_a_member_a_retry_left_out_parked_on_its_question_ends_the_watch(self) -> None:
        """Class pass: the same cancel with the item parked waits on the operator's answer (`build._leave`)."""
        from sd_db import build
        from sd_db.runner import ALONE
        code, lines, left = self.member_left(f"{ALONE}operator: {build.LEFT_OUT}run-1", parked=True)
        self.assertEqual((code, left), (1, 1), lines)
        self.assertIn(f"sd:{self.items[1]} build cancelled", lines[0])

    def test_an_operators_cancel_of_a_build_is_finished(self) -> None:
        """Lead review round 6 of sd:11249: a cancel is the operator's normal act. A cancelled run's members end
        with its detail, parked (`build._settle`); the watch said exit 1 for it. Now finished, as a cancelled
        entry is, and the watch follows the lead's entry to its merge."""
        code, lines, left = self.member_left("cancelled by operator", parked=True)
        self.assertEqual((code, left), (0, 0), lines)
        self.assertEqual(lines[0], f"pack sd:{self.items[1]} build cancelled: cancelled by operator; "
                                   f"finished, not a failure")

    def test_a_build_another_session_queued_again_is_that_sessions(self) -> None:
        """Class pass of sd:11249: a Retry reuses the build row, so the row's end is its last starter's. One
        the supervisor queued again, no session on its note, stays with the session that started it."""
        self.end_builds()
        self.requeued(self.items[0], "another", "session-two")
        self.requeued(self.items[1], "build", None)
        lines: list[str] = []
        self.assertEqual(sd_lane.watch_mine(self.queue, self.repo, "session-one", lines.append), 1)
        self.assertEqual(len(lines), 1, lines)
        self.assertTrue(lines[0].endswith(f"sd:{self.items[1]} build blocked: rerun by build"), lines)
        other: list[str] = []
        self.assertEqual(sd_lane.watch_mine(self.queue, self.repo, "session-two", other.append), 1)
        self.assertEqual(sum(line.endswith(f"sd:{self.items[0]} build blocked: rerun by another")
                             for line in other), 1, other)

    def test_an_entry_on_this_sessions_build_branch_is_followed_whoever_enqueued_it(self) -> None:
        """Lead review round 4 of sd:11249: the session picks the items, and each follows its newest entry: the
        supervisor's, which carries no session, and one another session enqueued or retried there alike."""
        self.end_builds()
        import sd_db
        connection = sd_db.connect(home=self.tmp)
        try:  # two bundles, so two branches
            connection.execute("UPDATE build SET parent = NULL WHERE scope = 'build'")
        finally:
            connection.close()
        self.branch_entry(self.items[0], "another session", "session-two")
        self.branch_entry(self.items[1], "gate red", None)
        lines: list[str] = []
        self.assertEqual(sd_lane.watch_mine(self.queue, self.repo, "session-one", lines.append), 1)
        self.assertEqual(len(lines), 2, lines)
        self.assertTrue(any(line.endswith(f"sd:{self.items[0]} failed: another session") for line in lines), lines)
        self.assertTrue(any(line.endswith(f"sd:{self.items[1]} failed: gate red") for line in lines), lines)

    def hand_entry(self, item: int, status: str, session: str | None, **fields: Any) -> None:
        """A lane entry of `item` with no build, enqueued or retried by `session`, or by the dashboard (None)."""
        sd_lane.add_entry(self.queue, {"id": sd_lane.entry_id(), "repository": self.queue.repository, "item": item,
                                       "branch": "topic", "expected_head": "0" * 40, "title": "fix: t", "body": "b",
                                       "closes": [], "status": status, "enqueued_at": sd_lane.stamp_now(),
                                       "claim": "deliver", **({"session": session} if session else {}), **fields})

    def test_a_dashboard_retry_of_this_sessions_entry_is_followed(self) -> None:
        """Lead review round 4 of sd:11249: Today's Retry runs `lane retry` with no session. For an item with no
        build the watch kept only this session's entry, so after the retry merged it still read the failed one
        and exited 1, on a restart too. The session picks the items; each follows its newest entry, whoever
        enqueued it, as `--item` does."""
        import sd_db
        connection = sd_db.connect(home=self.tmp)
        try:  # hand-enqueued work only: no build of this session's
            connection.execute("DELETE FROM note WHERE body LIKE 'Build %'")
        finally:
            connection.close()
        self.hand_entry(self.items[2], "failed", "session-one", reason="gate red")
        self.hand_entry(self.items[2], "merged", None, merge_commit="m" * 40)
        lines: list[str] = []
        self.assertEqual(sd_lane.watch_mine(self.queue, self.repo, "session-one", lines.append), 0, lines)
        self.assertEqual(len(lines), 1, lines)
        self.assertTrue(lines[0].endswith(f"sd:{self.items[2]} merged at {'m' * 12}"), lines)

    def test_a_fresh_dashboard_build_of_this_sessions_item_is_followed(self) -> None:
        """Class pass, lead review round 4 of sd:11249: Build on Today queues a new build whose queue note
        names no session. The watch kept the session's blocked build and exited 1 while the new one ran; a
        sessionless build stays with the item's last starter, as a sessionless Retry note does."""
        import sd_db
        from sd_db.writes import add_note, create_build
        self.end_builds()
        connection = sd_db.connect(home=self.tmp)
        try:
            ident = create_build(connection, item=self.items[0], role="author", status="running",
                                      lane="parallel", budget_minutes=30)
            connection.execute("UPDATE build SET scope = 'build' WHERE id = ?", (ident,))
            add_note(connection, self.items[0], "comment", f"Build {ident} queued by operator")
        finally:
            connection.close()
        lines: list[str] = []
        self.assertEqual(sd_lane.watch_mine(self.queue, self.repo, "session-one", lines.append), 1)
        self.assertEqual(lines, [line for line in lines if f"sd:{self.items[0]} " not in line], "it still runs")
        self.assertTrue(any(line.endswith(f"sd:{self.items[1]} build blocked: a test blocker") for line in lines),
                        lines)

    def test_a_queue_note_written_before_054_still_names_its_build(self) -> None:
        """Pack sd:11274: 054 renamed the build and left notes as written, so a build queued before it
        has a queue note in the old wording. The watch reads both, as `build.worded` does."""
        import sd_db
        from sd_db import build
        from sd_db.writes import add_note, create_build
        self.end_builds()
        connection = sd_db.connect(home=self.tmp)
        try:
            ident = create_build(connection, item=self.items[0], role="author", status="running",
                                 lane="parallel", budget_minutes=30)
            connection.execute("UPDATE build SET scope = 'build' WHERE id = ?", (ident,))
            add_note(connection, self.items[0], "comment", f"Build {build.WAS} {ident} queued by operator")
        finally:
            connection.close()
        lines: list[str] = []
        self.assertEqual(sd_lane.watch_mine(self.queue, self.repo, "session-one", lines.append), 1)
        self.assertEqual(lines, [line for line in lines if f"sd:{self.items[0]} " not in line], "it still runs")

    def test_a_dashboard_build_after_this_sessions_failed_hand_entry_is_followed(self) -> None:
        """Lead review of sd:11244: an item this session enqueued by hand fails, then Build on Today queues its
        first build with no session on the note. No starter claims the build, so the watch read the failed entry
        alone and exited 1 while the build ran; it follows the item's newest build, as `--item` does."""
        import sd_db
        from sd_db.writes import add_note, create_build
        self.hand_only()
        self.hand_entry(self.items[2], "failed", "session-one", reason="gate red")
        connection = sd_db.connect(home=self.tmp)
        try:
            ident = create_build(connection, item=self.items[2], role="author", status="running",
                                      lane="parallel", budget_minutes=30)
            connection.execute("UPDATE build SET scope = 'build' WHERE id = ?", (ident,))
            add_note(connection, self.items[2], "comment", f"Build {ident} queued by operator")
        finally:
            connection.close()
        def lands() -> None:
            done = sd_db.connect(home=self.tmp)
            try:
                done.execute("UPDATE build SET status = 'done', ended = '2026-12-02T00:00:00Z' WHERE id = ?",
                             (ident,))
            finally:
                done.close()
            self.hand_entry(self.items[2], "merged", None, merge_commit="m" * 40)
        steps = [lands]
        lines: list[str] = []
        with patch_family(sd_lane, "watch_pause", lambda: steps.pop(0)()):
            code = sd_lane.watch_mine(self.queue, self.repo, "session-one", lines.append)
        self.assertEqual((code, steps), (0, []), lines)
        self.assertTrue(lines[-1].endswith(f"sd:{self.items[2]} merged at {'m' * 12}"), lines)

    def hand_only(self) -> None:
        """No build of this session's: its items come from its own lane entries alone."""
        import sd_db
        connection = sd_db.connect(home=self.tmp)
        try:
            connection.execute("DELETE FROM note WHERE body LIKE 'Build %'")
        finally:
            connection.close()

    def test_a_cancelled_entry_with_no_build_is_finished_while_another_runs(self) -> None:
        """Lead review round 6 of sd:11249: enqueue two items, cancel one. The cancel keeps the entry's session,
        so the item stays this session's, but the cancelled entry read as none: `none` and exit 1 while the other
        was pending, on a restart too. A cancelled newest entry with no live build is finished, no failure."""
        self.hand_only()
        self.hand_entry(self.items[0], "cancelled", "session-one", reason="cancelled by the operator")
        self.hand_entry(self.items[1], "pending", "session-one")
        steps = [lambda: sd_lane.update(self.queue, lambda rows: [
            row.update(status="merged", merge_commit="m" * 40) for row in rows if row["status"] == "pending"])]
        lines: list[str] = []
        with patch_family(sd_lane, "watch_pause", lambda: steps.pop(0)()):
            code = sd_lane.watch_mine(self.queue, self.repo, "session-one", lines.append)
        self.assertEqual((code, steps), (0, []), lines)
        self.assertEqual(lines, [f"pack sd:{self.items[0]} lane entry cancelled: cancelled by the operator; "
                                 f"finished, not a failure", f"pack sd:{self.items[1]} merged at {'m' * 12}"])

    def test_an_item_closed_by_hand_is_finished(self) -> None:
        """Class pass, lead review round 6 of sd:11249: an item the operator closed, its build blocked, needs
        nothing more from the lead: finished, no failure. An item has no cancelled status; done is its close."""
        import sd_db
        self.end_builds()
        connection = sd_db.connect(home=self.tmp)
        try:
            connection.execute("UPDATE item SET status = 'done' WHERE id IN (?, ?)", tuple(self.items[:2]))
        finally:
            connection.close()
        lines: list[str] = []
        self.assertEqual(sd_lane.watch_mine(self.queue, self.repo, "session-one", lines.append), 0, lines)
        self.assertEqual(lines, [f"pack sd:{item} item done; finished, not a failure" for item in self.items[:2]])

    def test_a_done_items_merge_still_speaks_as_a_merge(self) -> None:
        """Class pass, lead review round 6 of sd:11249: a merge closes the item; its line and a pending delivery
        are still the merge's, so a delivery the merge left pending fails the watch."""
        import sd_db
        self.end_builds()
        connection = sd_db.connect(home=self.tmp)
        try:
            connection.execute("UPDATE build SET status = 'done' WHERE scope = 'build'")
            connection.execute("UPDATE item SET status = 'done' WHERE id = ?", (self.items[0],))
        finally:
            connection.close()
        self.hand_entry(self.items[0], "merged", "session-one", merge_commit="m" * 40, delivery_pending=True,
                        reason="delivery pending")
        lines: list[str] = []
        self.assertEqual(sd_lane.watch_mine(self.queue, self.repo, "session-one", lines.append), 1, lines)
        self.assertEqual(lines[0], f"pack sd:{self.items[0]} merged at {'m' * 12}; delivery pending")

    def test_a_dropped_item_is_followed_into_its_fresh_build(self) -> None:
        """Class pass, lead review round 6 of sd:11249: a bundle drop cancels the dropped row out (`ALONE`,
        `DROPPED`) and queues the item alone, its queue note naming no session from the dashboard: the watch
        follows the fresh build, not the cancelled row."""
        import sd_db
        from sd_db import build
        from sd_db.runner import ALONE
        from sd_db.writes import add_note, create_build
        self.end_builds()
        connection = sd_db.connect(home=self.tmp)
        try:
            connection.execute("UPDATE build SET status = 'cancelled', result = ? WHERE id = ?",
                               (f"{ALONE}operator: {build.DROPPED}run-1", self.build(self.items[0])[0]))
            ident = create_build(connection, item=self.items[0], role="author", status="queued",
                                      lane="parallel", budget_minutes=30)
            connection.execute("UPDATE build SET scope = 'build' WHERE id = ?", (ident,))
            add_note(connection, self.items[0], "comment", f"Build {ident} queued by operator")
        finally:
            connection.close()
        lines: list[str] = []
        self.assertEqual(sd_lane.watch_mine(self.queue, self.repo, "session-one", lines.append), 1)
        self.assertEqual(lines, [f"pack sd:{self.items[1]} build blocked: a test blocker"])

    def test_a_member_moved_to_another_repository_leaves_the_watch(self) -> None:
        """Class pass, lead review round 6 of sd:11249: a member whose item moved away ends `ALONE`, Build it
        again there; this repository's watch no longer reads it, and the other item still speaks."""
        import sd_db
        from sd_db.runner import ALONE
        self.end_builds()
        connection = sd_db.connect(home=self.tmp)
        try:
            connection.execute("UPDATE build SET status = 'cancelled', result = ? WHERE id = ?",
                               (f"{ALONE}build: its item moved to elsewhere; Build it again there",
                                self.build(self.items[1])[0]))
            connection.execute("INSERT INTO repo (path, created_at, updated_at) SELECT '/elsewhere', created_at, updated_at FROM repo LIMIT 1")
            connection.execute("UPDATE item SET repo = '/elsewhere' WHERE id = ?", (self.items[1],))
        finally:
            connection.close()
        lines: list[str] = []
        self.assertEqual(sd_lane.watch_mine(self.queue, self.repo, "session-one", lines.append), 1)
        self.assertEqual(lines, [f"pack sd:{self.items[0]} build blocked: a test blocker"])

    def test_a_hand_comment_in_the_queue_notes_form_takes_no_build(self) -> None:
        """Ruling round of sd:11249: `sd task note` from another session, worded as a queue note, made that
        session the build's starter, and this session's watch dropped a blocked build and exited 0. A note a
        person or session wrote names its author (`note.session`); the build's own queue note names none."""
        import sd_db
        from sd_db.writes import add_note
        self.end_builds()
        connection = sd_db.connect(home=self.tmp)
        try:
            add_note(connection, self.items[0], "comment",
                     f"Build {self.build(self.items[0])[0]} queued by mistake",
                     session="operator", harness_session="session-two")
        finally:
            connection.close()
        lines: list[str] = []
        self.assertEqual(sd_lane.watch_mine(self.queue, self.repo, "session-one", lines.append), 1)
        self.assertEqual(sum(line.endswith("build blocked: a test blocker") for line in lines), 2, lines)

    def test_the_newest_entry_of_this_sessions_item_is_its_end_whoever_retried_it(self) -> None:
        """Lead review round 4 of sd:11249, reversing the ruling round: the item's newest entry, here another
        session's retry, is its end, as `--item` reads it."""
        for session, status in (("session-one", "failed"), ("session-two", "skipped")):
            sd_lane.add_entry(self.queue, {"id": sd_lane.entry_id(), "repository": self.queue.repository,
                                           "item": self.items[2], "branch": "topic", "expected_head": "0" * 40,
                                           "title": "fix: t", "body": "b", "closes": [], "status": status,
                                           "reason": f"by {session}", "enqueued_at": sd_lane.stamp_now(),
                                           "claim": "deliver", "session": session})
        self.end_builds()
        lines: list[str] = []
        self.assertEqual(sd_lane.watch_mine(self.queue, self.repo, "session-one", lines.append), 1)
        self.assertTrue(any(line.endswith(f"sd:{self.items[2]} skipped: by session-two") for line in lines), lines)
        self.assertFalse([line for line in lines if "by session-one" in line], lines)

    def test_a_note_that_only_mentions_a_queue_names_no_build(self) -> None:
        """Class pass of sd:11249: the queue note is matched by its form, `Build N queued ...`, not by
        the word anywhere in a note about the build."""
        import sd_db
        from sd_db.writes import add_note
        ident = self.build(self.items[3])[0]
        connection = sd_db.connect(home=self.tmp)
        try:
            add_note(connection, self.items[3], "comment",
                     f"Build {ident} left its bundle: it was queued again elsewhere",
                     harness_session="session-three")
        finally:
            connection.close()
        lines: list[str] = []
        with patch_family(sd_lane, "watch_pause", side_effect=AssertionError("it waits on another's build")):
            self.assertEqual(sd_lane.watch_mine(self.queue, self.repo, "session-three", lines.append), 0)
        self.assertEqual(lines, [f"nothing session session-three started runs in {self.queue.repository}"])

    def test_the_watch_keeps_its_items_after_the_worktree_it_started_in_is_gone(self) -> None:
        """Review of sd:11249: each pass resolved the repository from the start folder; once a merge removed
        that worktree, the builds read as none and the watch ended at 0 over them."""
        steps = [self.end_builds]
        lines: list[str] = []
        roots = iter([self.repo])
        with patch_family(sd_lane, "watch_pause", lambda: steps.pop(0)()), \
                mock.patch.object(sd_lane.sd_lib, "main_worktree_root",
                                  lambda _root: next(roots, self.tmp / "gone")):
            code = sd_lane.watch_mine(self.queue, self.repo, "session-one", lines.append)
        self.assertEqual(code, 1, lines)
        self.assertEqual(sum(line.endswith("build blocked: a test blocker") for line in lines), 2, lines)

    def test_an_item_reported_once_that_builds_again_keeps_the_watch_alive(self) -> None:
        """Review of sd:11249: an item whose end was reported was skipped before its new build was read, so the
        watch ended while that build ran. Its first end is a merge here, as a failure ends the watch (sd:11184),
        and an `associate-only` one, an earlier pull request, so the build that blocked after it speaks."""
        environ = {**self.environ, "CLAUDE_CODE_SESSION_ID": "session-four"}

        def entry(item: int, status: str, claim: str) -> dict[str, Any]:
            return {"id": sd_lane.entry_id(), "repository": self.queue.repository, "item": item,
                    "branch": f"topic-{item}", "expected_head": "0" * 40, "title": "fix: t", "body": "b",
                    "closes": [], "status": status, "merge_commit": "m" * 40, "enqueued_at": sd_lane.stamp_now(),
                    "claim": claim, **sd_lane.session_field(environ)}
        sd_lane.add_entry(self.queue, entry(self.items[2], "merged", "associate-only"))
        sd_lane.add_entry(self.queue, entry(self.items[1], "pending", "deliver"))

        def build_again() -> None:
            import sd_db
            from sd_db import build
            connection = sd_db.connect(home=self.tmp)
            try:
                connection.execute("UPDATE item SET status = 'ready' WHERE id = ?", (self.items[2],))
                with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "session-four"}):
                    build.queue(connection, [self.items[2]], who="operator")
            finally:
                connection.close()
            sd_lane.update(self.queue, lambda rows: [row.update(status="merged") for row in rows
                                                     if row["item"] == self.items[1]])

        def block_it() -> None:  # after its merged entry, so the build is its newest end
            import sd_db
            connection = sd_db.connect(home=self.tmp)
            try:
                connection.execute("UPDATE build SET status = 'blocked', result = 'a test blocker', ended = ? "
                                   "WHERE scope = 'build' AND item = ?", (sd_lane.stamp_now(), self.items[2]))
            finally:
                connection.close()
        steps = [build_again, block_it]
        lines: list[str] = []
        with patch_family(sd_lane, "watch_pause", lambda: steps.pop(0)()):
            code = sd_lane.watch_mine(self.queue, self.repo, "session-four", lines.append)
        self.assertEqual(code, 1, (steps, lines))
        self.assertEqual(steps, [], lines)
        self.assertTrue(lines[-1].endswith(f"sd:{self.items[2]} build blocked: a test blocker"), lines)

    def test_a_session_with_nothing_started_ends_at_once(self) -> None:
        lines: list[str] = []
        self.assertEqual(sd_lane.watch_mine(self.queue, self.repo, "session-three", lines.append), 0)
        self.assertEqual(lines, [f"nothing session session-three started runs in {self.queue.repository}"])

    def test_the_cli_needs_a_session_and_takes_no_item_list(self) -> None:
        parser = argparse.ArgumentParser()
        sd_lane.add_lane_verbs(parser.add_subparsers(dest="command"))
        for argv, env, said in ((["--mine"], {"CLAUDE_CODE_SESSION_ID": ""}, "--mine needs the harness session"),
                                (["--mine", "--item", "1"], {}, "drop --item")):
            args = parser.parse_args(["lane", "watch", *argv])
            with mock.patch.dict(os.environ, {**self.environ, **env}), \
                    mock.patch.object(sd_lane.sd_lib, "repo_root", return_value=self.repo), \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(sd_lane.lane_main(args), 3)
            self.assertIn(said, json.loads(out.getvalue())["error"])


class CitedCloses(SharedQueue):
    """sd:5999, operator ruling 2026-10-24 (grill Q20): the merge closes every item a merged commit delivers.

    Enqueue adds to the closing set each open item of this repository that
    a branch commit's `Closes: sd:N` trailer names, or that a `Lane review
    fix, <repo> sd:N` line of the body or a commit names. Only those forms
    (lane review round 5 ruling): a subject or prose closes nothing. System
    sd:5939 shipped in #505 and stayed in_progress.
    """

    checks_item = True

    def setUp(self) -> None:
        super().setUp()
        [self.own] = self.register_items(1)
        import sd_db
        other = self.tmp / "other"
        other.mkdir()
        connection = sd_db.connect(home=self.tmp)
        try:
            sd_db.upsert_repo(connection, str(other), remote="https://github.com/example/other.git", managed=1)
            self.foreign = sd_db.create_item(connection, kind="task", title="theirs", status="in_progress",
                                             repo=str(other))
            self.open = [sd_db.create_item(connection, kind="task", title=f"cited {n}", status="in_progress",
                                           repo=str(self.repo)) for n in range(6)]
            self.done = sd_db.create_item(connection, kind="task", title="done", status="done", repo=str(self.repo))
        finally:
            connection.close()

    def enqueue(self, body: str, *subjects: str, claim: str = "deliver") -> dict:
        tree, _ = self.committed(f"topic-{len(self.entries())}", *subjects)
        self.body.write_text(body, encoding="utf-8")
        return sd_lane.enqueue_entry(tree, self.own, "fix: a slice", self.body, self.environ, claim=claim)

    def test_cited_open_items_join_the_closing_set_and_prose_does_not(self) -> None:
        a, b, c, d, e, f = self.open
        body = (f"## Summary\n\nKeeps the sd:{c} guard.\n\nLane review fix, pack sd:{b}: the read is unknown.\n"
                f"```\nLane review fix, pack sd:{d}: an example\n```\n<!--\nLane review fix, pack sd:{d}\n-->\n"
                f"Refs: sd:{f}\n")
        entry = self.enqueue(body, f"fix(lane): the slice (pack sd:{d})\n\nCloses: sd:{a}",
                             f"fix: a done one and a foreign one\n\nCloses: sd:{self.done}\nCloses: sd:{self.foreign}",
                             f"fix: a review fix\n\nLane review fix, pack sd:{e}: one more.\nAlso keeps sd:{c}.")
        self.assertEqual(entry["closes"], [a, b, e])
        self.calls.clear()
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        [prepare] = [call for call in self.calls if call[2] == "prepare"]
        self.assertEqual([prepare[i + 1] for i, part in enumerate(prepare) if part == "--item"],
                         [str(self.own), str(a), str(b), str(e)])

    def test_an_imported_historys_trailers_close_nothing(self) -> None:
        """pack sd:11941: another repository's history names its own items; an import
        of it delivers none of this repository's, whatever number a trailer holds."""
        a, b = self.open[:2]
        tree, _ = self.committed("topic", f"fix: own\n\nCloses: sd:{a}")
        fetched_history(self.tmp, tree, f"feat: theirs\n\nCloses: sd:{b}")
        git(tree, "merge", "-q", "--no-ff", "--allow-unrelated-histories", "-m", "feat: import", "FETCH_HEAD")
        self.body.write_text("## Summary\n", encoding="utf-8")
        entry = sd_lane.enqueue_entry(tree, self.own, "fix: a slice", self.body, self.environ, claim="deliver")
        self.assertEqual(entry["closes"], [a])

    def test_a_policy_read_that_fails_later_closes_nothing_imported(self) -> None:
        """Lead review at c99930c7c: lint, convention and citations read one exclusion set.
        A policy read that succeeds once and fails later must not let the imported
        trailer, which lint already passed over, reach `closes`."""
        a, b = self.open[:2]
        tree, _ = self.committed("topic", f"fix: own\n\nCloses: sd:{a}")
        fetched_history(self.tmp, tree, f"feat: theirs\n\nCloses: sd:{b}")
        git(tree, "merge", "-q", "--no-ff", "--allow-unrelated-histories", "-m", "feat: import", "FETCH_HEAD")
        self.body.write_text("## Summary\n", encoding="utf-8")
        real, calls = sd_lane.sd_lib.repo_declaration, []

        def flaky(root, kind, environ=None):
            calls.append(kind)
            if kind == "policy" and calls.count("policy") > 2:
                raise sd_lane.sd_lib.DatabaseUnreadable("the hub went away")
            return real(root, kind, environ)

        with mock.patch.object(sd_lane.sd_lib, "repo_declaration", flaky):
            try:
                entry = sd_lane.enqueue_entry(tree, self.own, "fix: a slice", self.body, self.environ,
                                              claim="deliver")
            except sd_lane.LaneError:
                return  # refused: nothing was queued, so nothing closes
        self.assertEqual(entry["closes"], [a])

    def test_an_unread_policy_refuses_an_import(self) -> None:
        """Fail closed: with the merge method unknown, the import is neither exempt nor checked."""
        tree, _ = self.committed("topic", "fix: own")
        fetched_history(self.tmp, tree, "feat: theirs")
        git(tree, "merge", "-q", "--no-ff", "--allow-unrelated-histories", "-m", "feat: import", "FETCH_HEAD")
        unread = mock.Mock(side_effect=sd_lane.sd_lib.DatabaseUnreadable("the hub went away"))
        with mock.patch.object(sd_lane.sd_lib, "repo_declaration", unread), \
                self.assertRaises(sd_lane.LaneError) as refused:
            sd_lane.enqueue_entry(tree, self.own, "fix: a slice", self.body, self.environ, claim="deliver")
        self.assertEqual(refused.exception.code, sd_lane.HUB_UNAVAILABLE)
        self.assertIn("the hub went away", str(refused.exception))

    def test_a_blocked_item_a_merged_branch_cites_is_refused_until_named(self) -> None:
        """sd:9918: a bundle merged another build branch whose commits cite parked items; the merge left them open,
        unseen. A blocked item may be blocked for a reason the commit does not settle (lane review), so enqueue
        closes none on its own: it refuses with the list, and `--item` closes one or a `Refs:` line keeps it."""
        import sd_db
        a, b, *_ = self.open
        connection = sd_db.connect(home=self.tmp)
        try:
            connection.execute("UPDATE item SET status = 'blocked' WHERE id = ?", (a,))
            connection.commit()
        finally:
            connection.close()
        tree, _ = self.committed("topic-carried")
        git(tree, "switch", "-q", "-c", "carried")
        (tree / "carried.txt").write_text("carried\n", encoding="utf-8")
        git(tree, "add", "carried.txt")
        git(tree, "commit", "-q", "-m", f"fix: parked work\n\nCloses: sd:{a}")
        git(tree, "switch", "-q", "topic-carried")
        git(tree, "commit", "-q", "--allow-empty", "-m", f"fix: own work\n\nCloses: sd:{b}")
        git(tree, "merge", "-q", "--no-ff", "--no-edit", "carried")
        self.body.write_text("Words.\n", encoding="utf-8")
        before = len(self.entries())
        with self.assertRaises(sd_lane.LaneError) as refused:
            sd_lane.enqueue_entry(tree, self.own, "fix: a slice", self.body, self.environ, claim="deliver")
        self.assertEqual(refused.exception.code, "cited_blocked")
        self.assertIn(f"sd:{a}", str(refused.exception))
        self.assertEqual((len(self.entries()), "push" in self.git_verbs), (before, False))
        entry = sd_lane.enqueue_entry(tree, self.own, "fix: a slice", self.body, self.environ, claim="deliver",
                                      closes=(a,))
        self.assertEqual(sorted(entry["closes"]), sorted([a, b]), "a named blocked item closes")

    def test_a_review_fix_line_closes_no_blocked_item(self) -> None:
        """Lane review of sd:9918: only a `Closes:` trailer closes a parked item; a review fix line in the body or a
        commit message names one, and the merge would mark unrelated parked work done."""
        import sd_db
        a, b, *_ = self.open
        connection = sd_db.connect(home=self.tmp)
        try:
            connection.executemany("UPDATE item SET status = 'blocked' WHERE id = ?", [(a,), (b,)])
            connection.commit()
        finally:
            connection.close()
        entry = self.enqueue(f"## Summary\n\nWords.\n\nLane review fix, pack sd:{a}: x.\n",
                             f"fix: a review fix\n\nLane review fix, pack sd:{b}: y.")
        self.assertEqual((entry["closes"], "cited" in entry), ([], False))

    def test_a_refs_line_keeps_a_cited_blocked_item_open(self) -> None:
        """Lane review of sd:9918: the operator blocked a task after its commit, as a followup remains; a `Refs:`
        line leaves it blocked and the enqueue goes on."""
        import sd_db
        a, b, *_ = self.open
        connection = sd_db.connect(home=self.tmp)
        try:
            connection.execute("UPDATE item SET status = 'blocked' WHERE id = ?", (a,))
            connection.commit()
        finally:
            connection.close()
        entry = self.enqueue(f"Words.\n\nRefs: sd:{a}\n", f"fix: part\n\nCloses: sd:{a}", f"fix: rest\n\nCloses: sd:{b}")
        self.assertEqual(entry["closes"], [b])

    def test_a_cited_close_a_teammate_run_holds_is_refused_before_any_push(self) -> None:
        """pack sd:7221: a cited close is delivered too, and the cited set is known only before the push."""
        import sd_db
        from sd_db import teammate
        a = self.open[0]
        connection = sd_db.connect(home=self.tmp)
        try:
            run = teammate.start(connection, [a], worktree="/w/teammate", branch="feat/t", budget_minutes=60,
                                 owner="lead")
        finally:
            connection.close()
        before = len(self.entries())
        with self.assertRaises(sd_lane.LaneError) as refused:
            self.enqueue("## Summary\n\nWords.\n", f"fix(lane): the slice\n\nCloses: sd:{a}")
        self.assertEqual(refused.exception.code, "teammate_held")
        self.assertIn(f"sd:{a} is held by teammate run {run['id']}", str(refused.exception))
        self.assertEqual((len(self.entries()), "push" in self.git_verbs), (before, False))

    def test_a_merge_whose_delivery_is_pending_notes_no_close_by_citation(self) -> None:
        """Review of sd:9923: the merge closed nothing yet, and each cited item was noted as closed."""
        a, *_ = self.open
        self.enqueue("## Summary\n\nWords.\n", f"fix(lane): the slice\n\nCloses: sd:{a}")
        self.answers[(self.own, "merge")] = DELIVERY_HELD
        with patch_family(sd_lane, "default_runner_merge", lambda root: "auto"):
            sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual(self.entries()[-1].get("delivery_pending"), True)
        self.assertEqual([body for _, body, _ in self.notes if body.startswith("Closed by citation")], [])

    def test_each_cited_close_is_listed_in_the_body_and_noted_on_its_item(self) -> None:
        """Lane review of sd:5999, operator ruling: a reader sees every close by citation, so a wrong one is one reopen.

        Each line names no repository: a private repo's name fails prepare's docs lint (sd:9135)."""
        a, b, c, *_ = self.open
        entry = self.enqueue(f"## Summary\n\nWords.\n\nLane review fix, pack sd:{b}: x.\n\nRefs: sd:{c}\n",
                             f"fix(lane): the slice\n\nCloses: sd:{a}", f"fix: first part (sd:{c})")
        sha = self.entries()[-1]["expected_head"]
        first = git(self.repo, "rev-parse", f"{sha}~1")
        self.assertEqual(entry["closes"], [a, b])
        self.assertEqual(entry["cited"], [{"item": a, "source": f"Closes trailer of commit {first[:12]}"},
                                          {"item": b, "source": "review fix line in the body"}])
        self.assertEqual(entry["body"], f"## Summary\n\nWords.\n\nLane review fix, pack sd:{b}: x.\n\n"
                                        f"## Closed by citation\n\n- sd:{a}: Closes trailer of commit {first[:12]}\n"
                                        f"- sd:{b}: review fix line in the body\n\nRefs: sd:{c}\n")
        bodies: list[str] = []

        def ship(argv: list[str], log: pathlib.Path) -> dict:
            if argv[2] == "prepare":
                bodies.append(pathlib.Path(argv[argv.index("--body-file") + 1]).read_text(encoding="utf-8"))
            return self.ship(argv, log)
        with patch_family(sd_lane, "default_runner_merge", lambda root: "auto"):
            sd_lane.run_lane(self.repo, self.environ, ship)
        self.assertEqual(bodies, [entry["body"]])
        cited = {item: body for item, body, _ in self.notes if item in (a, b)}
        self.assertEqual(sorted(cited), [a, b])
        self.assertIn(f"Closed by citation at merge merged-{self.own}: the Closes trailer of commit {first[:12]} cites it",
                      cited[a])
        self.assertIn(f"sd task status {b} in_progress", cited[b])

    def test_only_a_closes_trailer_closes_and_a_subject_does_not(self) -> None:
        """Lane review of sd:5999, round 5 ruling: no word list catches every way to say partial."""
        a, b, *_ = self.open
        entry = self.enqueue("Words.\n", f"fix: first part (sd:{a})", f"fix: the rest\n\nCloses: sd:{b}")
        self.assertEqual(entry["closes"], [b])

    def test_a_commit_the_branch_reverts_closes_nothing(self) -> None:
        """Lane review of sd:5999, round 2: `git revert` undoes the work its commit cites."""
        a, b, *_ = self.open
        tree, _ = self.committed("topic-revert")
        (tree / "work.txt").write_text("work\n", encoding="utf-8")
        git(tree, "add", "work.txt")
        git(tree, "commit", "-q", "-m", f"fix: implement\n\nLane review fix, pack sd:{b}: y.\n\nCloses: sd:{a}")
        git(tree, "revert", "--no-edit", "HEAD")
        self.body.write_text("Words.\n", encoding="utf-8")
        entry = sd_lane.enqueue_entry(tree, self.own, "fix: a slice", self.body, self.environ, claim="deliver")
        self.assertEqual((entry["closes"], "cited" in entry), ([], False))

    def test_a_merge_the_branch_reverts_closes_nothing_it_brought_in(self) -> None:
        """Lane review of sd:5999, round 3: `git revert -m 1` of a merge undoes the commits it brought in."""
        a, b, c, *_ = self.open
        tree, _ = self.committed("topic-merge")
        git(tree, "switch", "-q", "-c", "side")
        (tree / "side.txt").write_text("side\n", encoding="utf-8")
        git(tree, "add", "side.txt")
        git(tree, "commit", "-q", "-m", f"fix: implement\n\nLane review fix, pack sd:{b}: y.\n\nCloses: sd:{a}")
        git(tree, "switch", "-q", "topic-merge")
        git(tree, "commit", "-q", "--allow-empty", "-m", f"fix: mainline\n\nCloses: sd:{c}")
        git(tree, "merge", "-q", "--no-ff", "--no-edit", "side")
        git(tree, "revert", "--no-edit", "-m", "1", "HEAD")
        self.body.write_text("Words.\n", encoding="utf-8")
        entry = sd_lane.enqueue_entry(tree, self.own, "fix: a slice", self.body, self.environ, claim="deliver")
        self.assertEqual(entry["closes"], [c])

    def test_a_listed_merge_reverted_against_parent_two_keeps_the_second_parents_work(self) -> None:
        """pack sd:9666 review, round 8: a hand-written revert that lists a merge, made with `-m 2`, undid
        the second parent's work by a first-parent guess and closed the first parent's reverted work."""
        a, c, *_ = self.open
        tree, _ = self.committed("topic-merge-two")
        git(tree, "switch", "-q", "-c", "side")
        (tree / "side.txt").write_text("side\n", encoding="utf-8")
        git(tree, "add", "side.txt")
        git(tree, "commit", "-q", "-m", f"fix: implement\n\nCloses: sd:{a}")
        git(tree, "switch", "-q", "topic-merge-two")
        (tree / "main.txt").write_text("main\n", encoding="utf-8")
        git(tree, "add", "main.txt")
        git(tree, "commit", "-q", "-m", f"fix: mainline\n\nCloses: sd:{c}")
        git(tree, "merge", "-q", "--no-ff", "--no-edit", "side")
        merge = git(tree, "rev-parse", "--short=9", "HEAD").strip()
        git(tree, "revert", "--no-commit", "-m", "2", "HEAD")
        git(tree, "commit", "-q", "-m", f"revert: drop the mainline half\n\nReverted commits:\n\n- {merge} the merge\n")
        self.body.write_text("Words.\n", encoding="utf-8")
        entry = sd_lane.enqueue_entry(tree, self.own, "fix: a slice", self.body, self.environ, claim="deliver")
        self.assertEqual(entry["closes"], [a])

    def test_a_listed_octopus_merge_closes_nothing_its_third_side_cites(self) -> None:
        """pack sd:10388: a hand-written revert listing a three-parent merge read only its first two
        parents, so a review fix line on the third side still closed the item it undid."""
        b, c, *_ = self.open
        tree, _ = self.committed("topic-octopus")
        for name in ("two", "three"):
            git(tree, "switch", "-q", "-c", f"side-{name}", "topic-octopus")
            (tree / f"{name}.txt").write_text(f"{name}\n", encoding="utf-8")
            git(tree, "add", f"{name}.txt")
            fix = f"\n\nLane review fix, pack sd:{b}: y." if name == "three" else ""
            git(tree, "commit", "-q", "-m", f"fix: side {name}{fix}")
        git(tree, "switch", "-q", "topic-octopus")
        (tree / "main.txt").write_text("main\n", encoding="utf-8")
        git(tree, "add", "main.txt")
        git(tree, "commit", "-q", "-m", f"fix: mainline\n\nCloses: sd:{c}")
        git(tree, "merge", "-q", "--no-ff", "--no-edit", "side-two", "side-three")
        merge = git(tree, "rev-parse", "--short=9", "HEAD").strip()
        git(tree, "revert", "--no-commit", "-m", "1", "HEAD")
        git(tree, "commit", "-q", "-m", f"revert: drop the sides\n\nReverted commits:\n\n- {merge} the merge\n")
        self.body.write_text("Words.\n", encoding="utf-8")
        entry = sd_lane.enqueue_entry(tree, self.own, "fix: a slice", self.body, self.environ, claim="deliver")
        self.assertEqual(entry["closes"], [c])

    def test_a_listed_merge_closes_nothing_its_reverted_side_cites_by_a_review_fix_line(self) -> None:
        """pack sd:10108: a hand-written revert listing a merge undid its side commit, cited only by a
        `Lane review fix` line; the file check read only commits with `Closes:`, so sd:N still closed."""
        b, c, *_ = self.open
        tree, _ = self.committed("topic-merge-fix")
        git(tree, "switch", "-q", "-c", "side")
        (tree / "side.txt").write_text("side\n", encoding="utf-8")
        git(tree, "add", "side.txt")
        git(tree, "commit", "-q", "-m", f"fix: implement\n\nLane review fix, pack sd:{b}: y.")
        git(tree, "switch", "-q", "topic-merge-fix")
        (tree / "main.txt").write_text("main\n", encoding="utf-8")
        git(tree, "add", "main.txt")
        git(tree, "commit", "-q", "-m", f"fix: mainline\n\nCloses: sd:{c}")
        git(tree, "merge", "-q", "--no-ff", "--no-edit", "side")
        merge = git(tree, "rev-parse", "--short=9", "HEAD").strip()
        git(tree, "revert", "--no-commit", "-m", "1", "HEAD")
        git(tree, "commit", "-q", "-m", f"revert: drop the side\n\nReverted commits:\n\n- {merge} the merge\n")
        self.body.write_text("Words.\n", encoding="utf-8")
        entry = sd_lane.enqueue_entry(tree, self.own, "fix: a slice", self.body, self.environ, claim="deliver")
        self.assertEqual(entry["closes"], [c])

    def test_a_revert_that_keeps_a_review_fix_in_another_file_leaves_its_citation(self) -> None:
        """Lane review of build/sd-1654 (sd_lane.py:1006): a review fix cited only by its `Lane review fix`
        line, then a later revert that put its file back and kept the fix in another file. The file check
        read every cited commit under any later revert, so it dropped the citation. A review fix line is
        read that way only on a side commit of a merge a revert lists (pack sd:10108)."""
        b, *_ = self.open
        tree, _ = self.committed("topic-moved-fix")
        (tree / "a.txt").write_text("fix\n", encoding="utf-8")
        git(tree, "add", "a.txt")
        git(tree, "commit", "-q", "-m", f"fix: guard\n\nLane review fix, pack sd:{b}: y.")
        (tree / "a.txt").unlink()
        (tree / "b.txt").write_text("fix\n", encoding="utf-8")
        git(tree, "add", "-A")
        git(tree, "commit", "-q", "-m", "revert: move the guard\n\nThe guard lives in b.txt now.")
        self.body.write_text("Words.\n", encoding="utf-8")
        entry = sd_lane.enqueue_entry(tree, self.own, "fix: a slice", self.body, self.environ, claim="deliver")
        self.assertEqual(entry["closes"], [b])

    def _side_merge(self, name: str, mainline_fix: int, side_fix: int) -> tuple[pathlib.Path, str]:
        """Topic commit `a.txt` citing `mainline_fix` and side commit `side.txt` citing `side_fix`, each by a
        `Lane review fix` line, then the side merged in; the merge's short sha."""
        tree, _ = self.committed(name)
        git(tree, "switch", "-q", "-c", f"{name}-side")
        (tree / "side.txt").write_text("side\n", encoding="utf-8")
        git(tree, "add", "side.txt")
        git(tree, "commit", "-q", "-m", f"fix: side\n\nLane review fix, pack sd:{side_fix}: y.")
        git(tree, "switch", "-q", name)
        (tree / "a.txt").write_text("guard\n", encoding="utf-8")
        git(tree, "add", "a.txt")
        git(tree, "commit", "-q", "-m", f"fix: guard\n\nLane review fix, pack sd:{mainline_fix}: y.")
        git(tree, "merge", "-q", "--no-ff", "--no-edit", f"{name}-side")
        return tree, git(tree, "rev-parse", "--short=9", "HEAD").strip()

    def _move(self, tree: pathlib.Path, old: str, new: str) -> None:
        """A later commit, citing nothing, that keeps `old`'s fix in `new`."""
        (tree / old).unlink()
        (tree / new).write_text("moved\n", encoding="utf-8")
        git(tree, "add", "-A")
        git(tree, "commit", "-q", "-m", f"refactor: keep the fix in {new}")

    def test_a_listed_merge_reads_no_commit_on_the_side_its_revert_kept(self) -> None:
        """Review of build/sd-1654 (sd_lane.py:1018): the file check read both sides of a listed merge, so
        a topic commit the `-m 1` revert kept, whose fix a later commit moved, lost its citation. A side
        file that is not UTF-8 reads too."""
        b, c, *_ = self.open
        tree, merge = self._side_merge("topic-kept-side", b, c)
        (tree / "side.bin").write_bytes(b"\xff\xfe side\n")
        git(tree, "add", "side.bin")
        git(tree, "commit", "-q", "--amend", "--no-edit")
        merge = git(tree, "rev-parse", "--short=9", "HEAD").strip()
        git(tree, "revert", "--no-commit", "-m", "1", "HEAD")
        git(tree, "commit", "-q", "-m", f"revert: drop the side\n\nReverted commits:\n\n- {merge} the merge\n")
        self._move(tree, "a.txt", "b.txt")
        self.body.write_text("Words.\n", encoding="utf-8")
        entry = sd_lane.enqueue_entry(tree, self.own, "fix: a slice", self.body, self.environ, claim="deliver")
        self.assertEqual(entry["closes"], [b])

    def test_a_listed_merge_reverted_on_its_other_side_reads_the_side_it_undid(self) -> None:
        """Review of build/sd-1654 (sd_lane.py:1041): a revert listing the merge undid its topic side
        (`-m 2`). The side commit survived, its fix moved by a later commit, and the file check dropped it."""
        b, c, *_ = self.open
        tree, merge = self._side_merge("topic-other-side", b, c)
        git(tree, "revert", "--no-commit", "-m", "2", "HEAD")
        git(tree, "commit", "-q", "-m", f"revert: drop the guard\n\nReverted commits:\n\n- {merge} the merge\n")
        self._move(tree, "side.txt", "other.txt")
        self.body.write_text("Words.\n", encoding="utf-8")
        entry = sd_lane.enqueue_entry(tree, self.own, "fix: a slice", self.body, self.environ, claim="deliver")
        self.assertEqual(entry["closes"], [c])

    def test_a_listed_merge_revert_that_changes_another_file_still_undoes_its_side(self) -> None:
        """Last round, review of build/sd-1654 (sd_lane.py:1022): the side was picked by the revert's whole
        patch, so a revert that also changed an unrelated file matched neither side, read none, and closed
        the item whose fix it removed. Each side commit is read by the files the revert itself changed."""
        b, c, *_ = self.open
        tree, merge = self._side_merge("topic-no-side", b, c)
        git(tree, "revert", "--no-commit", "-m", "1", "HEAD")
        (tree / "extra.txt").write_text("extra\n", encoding="utf-8")
        git(tree, "add", "extra.txt")
        git(tree, "commit", "-q", "-m", f"revert: drop the side\n\nReverted commits:\n\n- {merge} the merge\n")
        self.body.write_text("Words.\n", encoding="utf-8")
        entry = sd_lane.enqueue_entry(tree, self.own, "fix: a slice", self.body, self.environ, claim="deliver")
        self.assertEqual(entry["closes"], [b])

    def test_a_listed_merge_revert_that_undoes_part_of_a_side_commit_keeps_it(self) -> None:
        """Class pass: a revert listing the merge that put back one of a side commit's two files left the
        other in place, so the fix partly survives and its citation stays."""
        b, c, *_ = self.open
        tree, _ = self.committed("topic-part")
        git(tree, "switch", "-q", "-c", "topic-part-side")
        for name in ("one.txt", "two.txt"):
            (tree / name).write_text("side\n", encoding="utf-8")
        git(tree, "add", "-A")
        git(tree, "commit", "-q", "-m", f"fix: side\n\nLane review fix, pack sd:{c}: y.")
        git(tree, "switch", "-q", "topic-part")
        git(tree, "commit", "-q", "--allow-empty", "-m", f"fix: mainline\n\nCloses: sd:{b}")
        git(tree, "merge", "-q", "--no-ff", "--no-edit", "topic-part-side")
        merge = git(tree, "rev-parse", "--short=9", "HEAD").strip()
        git(tree, "rm", "-q", "one.txt")
        git(tree, "commit", "-q", "-m", f"revert: drop one\n\nReverted commits:\n\n- {merge} the merge\n")
        self.body.write_text("Words.\n", encoding="utf-8")
        entry = sd_lane.enqueue_entry(tree, self.own, "fix: a slice", self.body, self.environ, claim="deliver")
        self.assertEqual(sorted(entry["closes"]), sorted([b, c]))

    def test_a_listed_merge_revert_keeps_a_mainline_fix_in_a_file_both_sides_edited(self) -> None:
        """Ruling round, review of build/sd-1654 (sd_lane.py:1060): both sides added to one existing file,
        the merge was reverted `-m 1`, and a later commit moved the surviving mainline function out. The
        revert changed the shared file, so the mainline commit was read and its citation dropped. A revert
        whose patch undoes one side exactly reads that side alone."""
        b, c, *_ = self.open
        tree, _ = self.committed("topic-shared")
        shared = tree / "shared.txt"
        shared.write_text("".join(f"line {n}\n" for n in range(20)), encoding="utf-8")
        git(tree, "add", "shared.txt")
        git(tree, "commit", "-q", "-m", "chore: the shared file")
        before = shared.read_text(encoding="utf-8")
        git(tree, "switch", "-q", "-c", "topic-shared-side")
        shared.write_text(before + "side function\n", encoding="utf-8")
        git(tree, "commit", "-q", "-am", f"fix: side\n\nLane review fix, pack sd:{c}: y.")
        git(tree, "switch", "-q", "topic-shared")
        shared.write_text("mainline function\n" + before, encoding="utf-8")
        git(tree, "commit", "-q", "-am", f"fix: guard\n\nLane review fix, pack sd:{b}: y.")
        git(tree, "merge", "-q", "--no-ff", "--no-edit", "topic-shared-side")
        merge = git(tree, "rev-parse", "--short=9", "HEAD").strip()
        git(tree, "revert", "--no-commit", "-m", "1", "HEAD")
        git(tree, "commit", "-q", "-m", f"revert: drop the side\n\nReverted commits:\n\n- {merge} the merge\n")
        shared.write_text(before, encoding="utf-8")
        (tree / "moved.txt").write_text("mainline function\n", encoding="utf-8")
        git(tree, "add", "-A")
        git(tree, "commit", "-q", "-m", "refactor: keep the guard in moved.txt")
        self.body.write_text("Words.\n", encoding="utf-8")
        entry = sd_lane.enqueue_entry(tree, self.own, "fix: a slice", self.body, self.environ, claim="deliver")
        self.assertEqual(entry["closes"], [b])

    def test_a_listed_merge_revert_whose_side_the_branch_restores_and_moves_keeps_it(self) -> None:
        """Class pass, review of build/sd-1654 (sd_lane.py:1023, 1086): a revert listing the merge undid
        the side, a later commit put the side's fix back and another moved it. Its file read as before the
        side commit at the head, so the citation dropped though the fix survives. A side commit is read by
        what each later commit did to its own patch: a revert takes it out, any commit puts it back."""
        b, c, *_ = self.open
        tree, merge = self._side_merge("topic-restored", b, c)
        git(tree, "revert", "--no-commit", "-m", "1", "HEAD")
        git(tree, "commit", "-q", "-m", f"revert: drop the side\n\nReverted commits:\n\n- {merge} the merge\n")
        (tree / "side.txt").write_text("side\n", encoding="utf-8")
        git(tree, "add", "side.txt")
        git(tree, "commit", "-q", "-m", "fix: put the side back")
        self._move(tree, "side.txt", "other.txt")
        self.body.write_text("Words.\n", encoding="utf-8")
        entry = sd_lane.enqueue_entry(tree, self.own, "fix: a slice", self.body, self.environ, claim="deliver")
        self.assertEqual(sorted(entry["closes"]), sorted([b, c]))

    def test_a_listed_merge_revert_with_an_unrelated_edit_keeps_a_mainline_fix_in_a_shared_file(self) -> None:
        """Class pass, review of build/sd-1654 (sd_lane.py:1038, 1086): as the shared-file case, but the
        revert also adds an unrelated file, so its patch matches neither side exactly. Both sides were then
        read by the revert's files, and the kept mainline fix, moved later, lost its citation."""
        b, c, *_ = self.open
        tree, _ = self.committed("topic-shared-extra")
        shared = tree / "shared.txt"
        shared.write_text("".join(f"line {n}\n" for n in range(20)), encoding="utf-8")
        git(tree, "add", "shared.txt")
        git(tree, "commit", "-q", "-m", "chore: the shared file")
        before = shared.read_text(encoding="utf-8")
        git(tree, "switch", "-q", "-c", "topic-shared-extra-side")
        shared.write_text(before + "side function\n", encoding="utf-8")
        git(tree, "commit", "-q", "-am", f"fix: side\n\nLane review fix, pack sd:{c}: y.")
        git(tree, "switch", "-q", "topic-shared-extra")
        shared.write_text("mainline function\n" + before, encoding="utf-8")
        git(tree, "commit", "-q", "-am", f"fix: guard\n\nLane review fix, pack sd:{b}: y.")
        git(tree, "merge", "-q", "--no-ff", "--no-edit", "topic-shared-extra-side")
        merge = git(tree, "rev-parse", "--short=9", "HEAD").strip()
        git(tree, "revert", "--no-commit", "-m", "1", "HEAD")
        (tree / "extra.txt").write_text("extra\n", encoding="utf-8")
        git(tree, "add", "extra.txt")
        git(tree, "commit", "-q", "-m", f"revert: drop the side\n\nReverted commits:\n\n- {merge} the merge\n")
        shared.write_text(before, encoding="utf-8")
        (tree / "moved.txt").write_text("mainline function\n", encoding="utf-8")
        git(tree, "add", "-A")
        git(tree, "commit", "-q", "-m", "refactor: keep the guard in moved.txt")
        self.body.write_text("Words.\n", encoding="utf-8")
        entry = sd_lane.enqueue_entry(tree, self.own, "fix: a slice", self.body, self.environ, claim="deliver")
        self.assertEqual(entry["closes"], [b])

    def test_a_listed_merge_revert_whose_side_comes_back_changed_and_moves_keeps_it(self) -> None:
        """Last round, review of build/sd-1654 (sd_lane.py:1023, 1086): as the restore-and-move case, but
        the restoring commit adds one more line, so the side's patch applies neither way to the restored
        file and the side still read as gone. A later commit that adds one of the side's lines back to one
        of its files restores it, exact or not."""
        b, c, *_ = self.open
        tree, merge = self._side_merge("topic-restored-more", b, c)
        git(tree, "revert", "--no-commit", "-m", "1", "HEAD")
        git(tree, "commit", "-q", "-m", f"revert: drop the side\n\nReverted commits:\n\n- {merge} the merge\n")
        (tree / "side.txt").write_text("side\nand one more line\n", encoding="utf-8")
        git(tree, "add", "side.txt")
        git(tree, "commit", "-q", "-m", "fix: put the side back, with more")
        self._move(tree, "side.txt", "other.txt")
        self.body.write_text("Words.\n", encoding="utf-8")
        entry = sd_lane.enqueue_entry(tree, self.own, "fix: a slice", self.body, self.environ, claim="deliver")
        self.assertEqual(sorted(entry["closes"]), sorted([b, c]))

    def test_a_listed_merge_revert_keeps_a_mainline_fix_whose_patch_no_longer_reads(self) -> None:
        """Last round, review of build/sd-1654 (sd_lane.py:1038, 1086): the side edits the third line of a
        shared file and the mainline prepends its guard, so the merged file no longer holds the context
        the mainline patch needs: it reads neither way at the listing revert, which also adds an unrelated
        file. The file check then decided, and the guard, moved later, lost its citation. A commit cited
        only by a review fix line whose patch does not read stays, as on the base. So does the side here:
        its hunk starts at the file's first line, which the guard moved, so it proves nothing either."""
        b, c, *_ = self.open
        tree, _ = self.committed("topic-drift")
        shared = tree / "shared.txt"
        lines = [f"line {n}\n" for n in range(20)]
        shared.write_text("".join(lines), encoding="utf-8")
        git(tree, "add", "shared.txt")
        git(tree, "commit", "-q", "-m", "chore: the shared file")
        git(tree, "switch", "-q", "-c", "topic-drift-side")
        shared.write_text("".join([*lines[:2], "side edit\n", *lines[3:]]), encoding="utf-8")
        git(tree, "commit", "-q", "-am", f"fix: side\n\nLane review fix, pack sd:{c}: y.")
        git(tree, "switch", "-q", "topic-drift")
        shared.write_text("mainline function\n" + "".join(lines), encoding="utf-8")
        git(tree, "commit", "-q", "-am", f"fix: guard\n\nLane review fix, pack sd:{b}: y.")
        git(tree, "merge", "-q", "--no-ff", "--no-edit", "topic-drift-side")
        merge = git(tree, "rev-parse", "--short=9", "HEAD").strip()
        git(tree, "revert", "--no-commit", "-m", "1", "HEAD")
        (tree / "extra.txt").write_text("extra\n", encoding="utf-8")
        git(tree, "add", "extra.txt")
        git(tree, "commit", "-q", "-m", f"revert: drop the side\n\nReverted commits:\n\n- {merge} the merge\n")
        shared.write_text("".join(lines), encoding="utf-8")
        (tree / "moved.txt").write_text("mainline function\n", encoding="utf-8")
        git(tree, "add", "-A")
        git(tree, "commit", "-q", "-m", "refactor: keep the guard in moved.txt")
        self.body.write_text("Words.\n", encoding="utf-8")
        entry = sd_lane.enqueue_entry(tree, self.own, "fix: a slice", self.body, self.environ, claim="deliver")
        self.assertEqual(sorted(entry["closes"]), sorted([b, c]))

    def test_a_listed_merge_revert_stays_undone_when_an_ours_merge_discards_the_restore(self) -> None:
        """Advisory, review of build/sd-1654 (sd_lane.py:1071): the side was put back on a branch forked
        after the revert, and `git merge -s ours` brought that branch in without its change. The walk
        read the discarded commit as a restore and the reverted item closed. Only a commit on the head's
        first-parent line restores."""
        b, c, *_ = self.open
        tree, merge = self._side_merge("topic-ours", b, c)
        git(tree, "revert", "--no-commit", "-m", "1", "HEAD")
        git(tree, "commit", "-q", "-m", f"revert: drop the side\n\nReverted commits:\n\n- {merge} the merge\n")
        git(tree, "switch", "-q", "-c", "topic-ours-restore")
        (tree / "side.txt").write_text("side\n", encoding="utf-8")
        git(tree, "add", "side.txt")
        git(tree, "commit", "-q", "-m", "fix: put the side back")
        git(tree, "switch", "-q", "topic-ours")
        git(tree, "commit", "-q", "--allow-empty", "-m", "chore: go on without it")
        git(tree, "merge", "-q", "-s", "ours", "--no-edit", "topic-ours-restore")
        self.body.write_text("Words.\n", encoding="utf-8")
        entry = sd_lane.enqueue_entry(tree, self.own, "fix: a slice", self.body, self.environ, claim="deliver")
        self.assertEqual(entry["closes"], [b])

    def test_a_listed_merge_revert_whose_side_deletion_the_branch_repeats_keeps_it(self) -> None:
        """Ruling round, review of build/sd-1654 (sd_lane.py:1092): the side fix deletes an obsolete file,
        the listed merge revert puts the file back, and a later commit deletes it again. The restore check
        matched added lines only, a deletion adds none, and the citation dropped. A later commit that puts
        the side's patch back whole, or takes out a line it took out, restores it too."""
        b, c, *_ = self.open
        tree, _ = self.committed("topic-deletes")
        (tree / "obsolete.txt").write_text("old\nolder\n", encoding="utf-8")
        git(tree, "add", "obsolete.txt")
        git(tree, "commit", "-q", "-m", "chore: an obsolete file")
        git(tree, "switch", "-q", "-c", "topic-deletes-side")
        git(tree, "rm", "-q", "obsolete.txt")
        git(tree, "commit", "-q", "-m", f"fix: side\n\nLane review fix, pack sd:{c}: y.")
        git(tree, "switch", "-q", "topic-deletes")
        (tree / "a.txt").write_text("guard\n", encoding="utf-8")
        git(tree, "add", "a.txt")
        git(tree, "commit", "-q", "-m", f"fix: guard\n\nLane review fix, pack sd:{b}: y.")
        git(tree, "merge", "-q", "--no-ff", "--no-edit", "topic-deletes-side")
        merge = git(tree, "rev-parse", "--short=9", "HEAD").strip()
        git(tree, "revert", "--no-commit", "-m", "1", "HEAD")
        git(tree, "commit", "-q", "-m", f"revert: drop the side\n\nReverted commits:\n\n- {merge} the merge\n")
        git(tree, "rm", "-q", "obsolete.txt")
        git(tree, "commit", "-q", "-m", "fix: delete it again")
        self.body.write_text("Words.\n", encoding="utf-8")
        entry = sd_lane.enqueue_entry(tree, self.own, "fix: a slice", self.body, self.environ, claim="deliver")
        self.assertEqual(sorted(entry["closes"]), sorted([b, c]))

    def _restored(self, name: str, b: int, c: int) -> pathlib.Path:
        """`_side_merge`, the listed merge revert, then a commit putting the side's fix back."""
        tree, merge = self._side_merge(name, b, c)
        git(tree, "revert", "--no-commit", "-m", "1", "HEAD")
        git(tree, "commit", "-q", "-m", f"revert: drop the side\n\nReverted commits:\n\n- {merge} the merge\n")
        (tree / "side.txt").write_text("side\n", encoding="utf-8")
        git(tree, "add", "side.txt")
        git(tree, "commit", "-q", "-m", "fix: put the side back")
        return tree

    def test_a_listed_merge_side_restored_then_deleted_again_closes_only_the_mainline(self) -> None:
        """Review of build/sd-1654 (sd_lane.py:1098): the side's fix was put back, then a later commit
        took it out again. The first restore read as final, so the side's item closed with no fix at the
        head. A later commit that takes the fix out and adds nothing undoes the restore."""
        b, c, *_ = self.open
        tree = self._restored("topic-restored-gone", b, c)
        git(tree, "rm", "-q", "side.txt")
        git(tree, "commit", "-q", "-m", "chore: drop the side file")
        self.body.write_text("Words.\n", encoding="utf-8")
        entry = sd_lane.enqueue_entry(tree, self.own, "fix: a slice", self.body, self.environ, claim="deliver")
        self.assertEqual(entry["closes"], [b])

    def test_a_listed_merge_side_restored_then_reverted_closes_only_the_mainline(self) -> None:
        """Same class (sd_lane.py:1137): `git revert` of the restoring commit undoes it too."""
        b, c, *_ = self.open
        tree = self._restored("topic-restored-reverted", b, c)
        git(tree, "revert", "--no-edit", "HEAD")
        self.body.write_text("Words.\n", encoding="utf-8")
        entry = sd_lane.enqueue_entry(tree, self.own, "fix: a slice", self.body, self.environ, claim="deliver")
        self.assertEqual(entry["closes"], [b])

    def test_a_listed_merge_side_binary_restored_then_undone_closes_only_the_mainline(self) -> None:
        """Same class (sd_lane.py:1099): a binary side fix has no line to match, so the whole patch put
        back read as a final restore; the branch then put the old bytes back."""
        b, c, *_ = self.open
        tree, _ = self.committed("topic-binary-undone")
        old, fixed = b"\x00\xffold bytes\n", b"\x00\xfffixed bytes\n"
        (tree / "data.bin").write_bytes(old)
        git(tree, "add", "data.bin")
        git(tree, "commit", "-q", "-m", "chore: a data file")
        git(tree, "switch", "-q", "-c", "topic-binary-undone-side")
        (tree / "data.bin").write_bytes(fixed)
        git(tree, "commit", "-q", "-am", f"fix: side\n\nLane review fix, pack sd:{c}: y.")
        git(tree, "switch", "-q", "topic-binary-undone")
        (tree / "a.txt").write_text("guard\n", encoding="utf-8")
        git(tree, "add", "a.txt")
        git(tree, "commit", "-q", "-m", f"fix: guard\n\nLane review fix, pack sd:{b}: y.")
        git(tree, "merge", "-q", "--no-ff", "--no-edit", "topic-binary-undone-side")
        merge = git(tree, "rev-parse", "--short=9", "HEAD").strip()
        git(tree, "revert", "--no-commit", "-m", "1", "HEAD")
        git(tree, "commit", "-q", "-m", f"revert: drop the side\n\nReverted commits:\n\n- {merge} the merge\n")
        (tree / "data.bin").write_bytes(fixed)
        git(tree, "commit", "-q", "-am", "fix: the fixed bytes again")
        (tree / "data.bin").write_bytes(old)
        git(tree, "commit", "-q", "-am", "chore: the old bytes after all")
        self.body.write_text("Words.\n", encoding="utf-8")
        entry = sd_lane.enqueue_entry(tree, self.own, "fix: a slice", self.body, self.environ, claim="deliver")
        self.assertEqual(entry["closes"], [b])

    def test_a_listed_merge_side_deletion_repeated_then_undone_closes_only_the_mainline(self) -> None:
        """Same class (sd_lane.py:1099): the side deleted a file, the branch deleted it again after the
        revert, then put it back. The repeated deletion read as final, so the side's item closed."""
        b, c, *_ = self.open
        tree, _ = self.committed("topic-deletion-undone")
        (tree / "obsolete.txt").write_text("old\nolder\n", encoding="utf-8")
        git(tree, "add", "obsolete.txt")
        git(tree, "commit", "-q", "-m", "chore: an obsolete file")
        git(tree, "switch", "-q", "-c", "topic-deletion-undone-side")
        git(tree, "rm", "-q", "obsolete.txt")
        git(tree, "commit", "-q", "-m", f"fix: side\n\nLane review fix, pack sd:{c}: y.")
        git(tree, "switch", "-q", "topic-deletion-undone")
        (tree / "a.txt").write_text("guard\n", encoding="utf-8")
        git(tree, "add", "a.txt")
        git(tree, "commit", "-q", "-m", f"fix: guard\n\nLane review fix, pack sd:{b}: y.")
        git(tree, "merge", "-q", "--no-ff", "--no-edit", "topic-deletion-undone-side")
        merge = git(tree, "rev-parse", "--short=9", "HEAD").strip()
        git(tree, "revert", "--no-commit", "-m", "1", "HEAD")
        git(tree, "commit", "-q", "-m", f"revert: drop the side\n\nReverted commits:\n\n- {merge} the merge\n")
        git(tree, "rm", "-q", "obsolete.txt")
        git(tree, "commit", "-q", "-m", "fix: delete it again")
        (tree / "obsolete.txt").write_text("old\nolder\n", encoding="utf-8")
        git(tree, "add", "obsolete.txt")
        git(tree, "commit", "-q", "-m", "chore: keep the obsolete file after all")
        self.body.write_text("Words.\n", encoding="utf-8")
        entry = sd_lane.enqueue_entry(tree, self.own, "fix: a slice", self.body, self.environ, claim="deliver")
        self.assertEqual(entry["closes"], [b])

    def _two_line_restored(self, name: str, b: int, c: int) -> pathlib.Path:
        """A side fix of two lines in `side.txt`, merged, undone by a listed merge revert, then put back."""
        tree, _ = self.committed(name)
        git(tree, "switch", "-q", "-c", f"{name}-side")
        (tree / "side.txt").write_text("first\nsecond\n", encoding="utf-8")
        git(tree, "add", "side.txt")
        git(tree, "commit", "-q", "-m", f"fix: side\n\nLane review fix, pack sd:{c}: y.")
        git(tree, "switch", "-q", name)
        (tree / "a.txt").write_text("guard\n", encoding="utf-8")
        git(tree, "add", "a.txt")
        git(tree, "commit", "-q", "-m", f"fix: guard\n\nLane review fix, pack sd:{b}: y.")
        git(tree, "merge", "-q", "--no-ff", "--no-edit", f"{name}-side")
        merge = git(tree, "rev-parse", "--short=9", "HEAD").strip()
        git(tree, "revert", "--no-commit", "-m", "1", "HEAD")
        git(tree, "commit", "-q", "-m", f"revert: drop the side\n\nReverted commits:\n\n- {merge} the merge\n")
        (tree / "side.txt").write_text("first\nsecond\n", encoding="utf-8")
        git(tree, "add", "side.txt")
        git(tree, "commit", "-q", "-m", "fix: put the side back")
        return tree

    def _closes(self, tree: pathlib.Path) -> list[int]:
        self.body.write_text("Words.\n", encoding="utf-8")
        entry = sd_lane.enqueue_entry(tree, self.own, "fix: a slice", self.body, self.environ, claim="deliver")
        return sorted(entry["closes"])

    def test_a_listed_merge_side_restored_then_partly_taken_out_keeps_it(self) -> None:
        """Last round, review of build/sd-1654 (sd_lane.py:1113): a later commit took one of the restored
        fix's two lines out and added nothing. One line out read as the whole restore undone, so the
        citation dropped though the rest of the fix ships. An undo needs every line of the fix gone."""
        b, c, *_ = self.open
        tree = self._two_line_restored("topic-partly-out", b, c)
        (tree / "side.txt").write_text("first\n", encoding="utf-8")
        git(tree, "commit", "-q", "-am", "chore: drop the second line")
        self.assertEqual(self._closes(tree), sorted([b, c]))

    def test_a_listed_merge_side_restored_then_partly_reverted_keeps_it(self) -> None:
        """Same class (sd_lane.py:1118): a hand-written revert that takes one line of the fix out."""
        b, c, *_ = self.open
        tree = self._two_line_restored("topic-partly-reverted", b, c)
        (tree / "side.txt").write_text("first\nother\n", encoding="utf-8")
        git(tree, "commit", "-q", "-am", "revert: the second line only")
        self.assertEqual(self._closes(tree), sorted([b, c]))

    def test_a_listed_merge_side_deletion_repeated_then_partly_put_back_keeps_it(self) -> None:
        """Same class (sd_lane.py:1111): the side deleted a two-line file, the branch deleted it again after
        the revert, then put one of its lines back. One line back read as the whole deletion undone."""
        b, c, *_ = self.open
        tree, _ = self.committed("topic-deletion-partly")
        (tree / "obsolete.txt").write_text("old\nolder\n", encoding="utf-8")
        git(tree, "add", "obsolete.txt")
        git(tree, "commit", "-q", "-m", "chore: an obsolete file")
        git(tree, "switch", "-q", "-c", "topic-deletion-partly-side")
        git(tree, "rm", "-q", "obsolete.txt")
        git(tree, "commit", "-q", "-m", f"fix: side\n\nLane review fix, pack sd:{c}: y.")
        git(tree, "switch", "-q", "topic-deletion-partly")
        (tree / "a.txt").write_text("guard\n", encoding="utf-8")
        git(tree, "add", "a.txt")
        git(tree, "commit", "-q", "-m", f"fix: guard\n\nLane review fix, pack sd:{b}: y.")
        git(tree, "merge", "-q", "--no-ff", "--no-edit", "topic-deletion-partly-side")
        merge = git(tree, "rev-parse", "--short=9", "HEAD").strip()
        git(tree, "revert", "--no-commit", "-m", "1", "HEAD")
        git(tree, "commit", "-q", "-m", f"revert: drop the side\n\nReverted commits:\n\n- {merge} the merge\n")
        git(tree, "rm", "-q", "obsolete.txt")
        git(tree, "commit", "-q", "-m", "fix: delete it again")
        (tree / "obsolete.txt").write_text("old\n", encoding="utf-8")
        git(tree, "add", "obsolete.txt")
        git(tree, "commit", "-q", "-m", "chore: one line of it is still read")
        self.assertEqual(self._closes(tree), sorted([b, c]))

    def test_a_listed_merge_side_restored_then_taken_out_in_two_steps_closes_only_the_mainline(self) -> None:
        """The other edge of that class: the second partial takeout leaves no line of the fix, so the
        restore is undone."""
        b, c, *_ = self.open
        tree = self._two_line_restored("topic-out-in-steps", b, c)
        (tree / "side.txt").write_text("first\n", encoding="utf-8")
        git(tree, "commit", "-q", "-am", "chore: drop the second line")
        git(tree, "rm", "-q", "side.txt")
        git(tree, "commit", "-q", "-m", "chore: drop the rest")
        self.assertEqual(self._closes(tree), [b])

    def test_a_listed_merge_mixed_side_restored_then_its_added_line_reverted_keeps_it(self) -> None:
        """Ruling round, review of build/sd-1654 (sd_lane.py:1146): the side took an obsolete fallback out
        and added a diagnostic; the branch restored both, then took only the diagnostic out. The rest check
        read a mixed patch by its added lines alone, so the citation dropped though the fallback stays
        deleted. Gone needs no added line left and every line it took out back."""
        b, c, *_ = self.open
        tree, _ = self.committed("topic-mixed-partly")
        (tree / "side.txt").write_text("fallback\nkeep\n", encoding="utf-8")
        git(tree, "add", "side.txt")
        git(tree, "commit", "-q", "-m", "chore: a file with a fallback")
        git(tree, "switch", "-q", "-c", "topic-mixed-partly-side")
        (tree / "side.txt").write_text("keep\ndiagnostic\n", encoding="utf-8")
        git(tree, "commit", "-q", "-am", f"fix: side\n\nLane review fix, pack sd:{c}: y.")
        git(tree, "switch", "-q", "topic-mixed-partly")
        (tree / "a.txt").write_text("guard\n", encoding="utf-8")
        git(tree, "add", "a.txt")
        git(tree, "commit", "-q", "-m", f"fix: guard\n\nLane review fix, pack sd:{b}: y.")
        git(tree, "merge", "-q", "--no-ff", "--no-edit", "topic-mixed-partly-side")
        merge = git(tree, "rev-parse", "--short=9", "HEAD").strip()
        git(tree, "revert", "--no-commit", "-m", "1", "HEAD")
        git(tree, "commit", "-q", "-m", f"revert: drop the side\n\nReverted commits:\n\n- {merge} the merge\n")
        (tree / "side.txt").write_text("keep\ndiagnostic\n", encoding="utf-8")
        git(tree, "commit", "-q", "-am", "fix: put the side back")
        (tree / "side.txt").write_text("keep\n", encoding="utf-8")
        git(tree, "commit", "-q", "-am", "revert: the diagnostic only")
        self.assertEqual(self._closes(tree), sorted([b, c]))

    def test_a_listed_merge_side_line_the_file_holds_elsewhere_closes_as_on_the_base(self) -> None:
        """Ruling round, review of build/sd-1654 (sd_lane.py:1146), rejected: the side's one line is also
        elsewhere in its file; the branch restores the fix, edits context beside it, then takes the restored
        line out. The duplicate reads as the fix kept, and the item closes. The base closes it too: it never
        file-checks a commit cited only by a review fix line. This pins that reading."""
        b, c, *_ = self.open
        tree, _ = self.committed("topic-duplicate-line")
        (tree / "side.txt").write_text("one:\nenabled = True\ntwo:\nend\n", encoding="utf-8")
        git(tree, "add", "side.txt")
        git(tree, "commit", "-q", "-m", "chore: two sections")
        git(tree, "switch", "-q", "-c", "topic-duplicate-line-side")
        (tree / "side.txt").write_text("one:\nenabled = True\ntwo:\nenabled = True\nend\n", encoding="utf-8")
        git(tree, "commit", "-q", "-am", f"fix: side\n\nLane review fix, pack sd:{c}: y.")
        git(tree, "switch", "-q", "topic-duplicate-line")
        (tree / "a.txt").write_text("guard\n", encoding="utf-8")
        git(tree, "add", "a.txt")
        git(tree, "commit", "-q", "-m", f"fix: guard\n\nLane review fix, pack sd:{b}: y.")
        git(tree, "merge", "-q", "--no-ff", "--no-edit", "topic-duplicate-line-side")
        merge = git(tree, "rev-parse", "--short=9", "HEAD").strip()
        git(tree, "revert", "--no-commit", "-m", "1", "HEAD")
        git(tree, "commit", "-q", "-m", f"revert: drop the side\n\nReverted commits:\n\n- {merge} the merge\n")
        (tree / "side.txt").write_text("one:\nenabled = True\ntwo:\nenabled = True\nend\n", encoding="utf-8")
        git(tree, "commit", "-q", "-am", "fix: put the side back")
        (tree / "side.txt").write_text("one:\nenabled = True\nsecond:\nenabled = True\nfinish\n", encoding="utf-8")
        git(tree, "commit", "-q", "-am", "refactor: rename the context")
        (tree / "side.txt").write_text("one:\nenabled = True\nsecond:\nfinish\n", encoding="utf-8")
        git(tree, "commit", "-q", "-am", "revert: the restored line only")
        self.assertEqual(self._closes(tree), sorted([b, c]))

    def test_a_range_the_branch_reverts_closes_nothing(self) -> None:
        """Lane review of sd:5999, round 3: `git revert A..B` writes one revert per commit, each naming it."""
        a, b, c, *_ = self.open
        tree, _ = self.committed("topic-range")
        for number in (a, b, c):
            (tree / f"{number}.txt").write_text("work\n", encoding="utf-8")
            git(tree, "add", f"{number}.txt")
            git(tree, "commit", "-q", "-m", f"fix: implement\n\nCloses: sd:{number}")
        git(tree, "revert", "--no-edit", "HEAD~2..HEAD")
        self.body.write_text("Words.\n", encoding="utf-8")
        entry = sd_lane.enqueue_entry(tree, self.own, "fix: a slice", self.body, self.environ, claim="deliver")
        self.assertEqual(entry["closes"], [a])

    def test_a_hand_written_revert_closes_nothing_it_undid(self) -> None:
        """sd:8373: a `revert:` commit naming no sha undid a cited commit and its fixes; the item closed."""
        a, b, *_ = self.open
        tree, _ = self.committed("topic-hand-revert")
        (tree / "kept.txt").write_text("kept\n", encoding="utf-8")
        git(tree, "add", "kept.txt")
        git(tree, "commit", "-q", "-m", f"fix: kept\n\nCloses: sd:{b}")
        (tree / "work.txt").write_text("work\n", encoding="utf-8")
        git(tree, "add", "work.txt")
        git(tree, "commit", "-q", "-m", f"feat: implement\n\nCloses: sd:{a}")
        (tree / "work.txt").write_text("work, fixed\n", encoding="utf-8")
        git(tree, "commit", "-q", "-am", "fix: the work")
        git(tree, "rm", "-q", "work.txt")
        git(tree, "commit", "-q", "-m", "revert: hold the work for a redesign\n\nThe operator split it out.")
        self.body.write_text("Words.\n", encoding="utf-8")
        entry = sd_lane.enqueue_entry(tree, self.own, "fix: a slice", self.body, self.environ, claim="deliver")
        self.assertEqual(entry["closes"], [b])

    def test_a_hand_written_revert_to_the_base_closes_nothing_a_stacked_commit_cited(self) -> None:
        """sd:10214: system PR #727 closed three items whose work a path-restore revert had undone.

        Two cited commits edit one file, so the second's parent is not the
        base; the revert puts the file back as the base has it. Reading
        only `sha^` kept both, and enqueue closed them.
        """
        a, b, c, *_ = self.open
        tree, _ = self.committed("topic-stacked-revert")
        (tree / "meter.txt").write_text("one reader\n", encoding="utf-8")
        git(tree, "add", "meter.txt")
        git(tree, "commit", "-q", "-m", f"feat: the first reader\n\nCloses: sd:{a}")
        (tree / "meter.txt").write_text("one reader\ntwo readers\n", encoding="utf-8")
        git(tree, "commit", "-q", "-am", f"feat: the second reader\n\nCloses: sd:{b}")
        git(tree, "rm", "-q", "meter.txt")
        git(tree, "commit", "-q", "-m", "revert: drop the readers from this bundle\n\nThe operator split it.")
        git(tree, "commit", "-q", "--allow-empty", "-m", f"fix: the gate\n\nCloses: sd:{c}")
        self.body.write_text("Words.\n", encoding="utf-8")
        entry = sd_lane.enqueue_entry(tree, self.own, "fix: a slice", self.body, self.environ, claim="deliver")
        self.assertEqual(entry["closes"], [c])
        # The build run reads delivery the same way and names each as an --item (system sd:9928's path).
        import sd_operations
        head = git(tree, "rev-parse", "HEAD")
        self.assertEqual(sd_operations.cited(tree, "origin/main", head, "Words.\n"), {c})

    def test_a_revert_that_reads_as_the_base_still_undoes_its_commit(self) -> None:
        """sd:10214 review: a `git revert` that carries its own `Closes:` reads as the base, and a later revert
        subject made the base check drop it; `kept_commits` then no longer saw the commit it undid."""
        a, b, *_ = self.open
        tree, _ = self.committed("topic-revert-at-base")
        (tree / "work.txt").write_text("work\n", encoding="utf-8")
        git(tree, "add", "work.txt")
        git(tree, "commit", "-q", "-m", f"feat: implement\n\nCloses: sd:{a}")
        work = git(tree, "rev-parse", "HEAD").strip()
        (tree / "other.txt").write_text("other\n", encoding="utf-8")
        git(tree, "add", "other.txt")
        git(tree, "commit", "-q", "-m", "fix: other")
        git(tree, "revert", "--no-commit", work)
        git(tree, "commit", "-q", "-m",
            f'Revert "feat: implement"\n\nThis reverts commit {work}.\n\nCloses: sd:{b}')
        git(tree, "rm", "-q", "other.txt")
        git(tree, "commit", "-q", "-m", "revert: hold the other fix")
        self.body.write_text("Words.\n", encoding="utf-8")
        entry = sd_lane.enqueue_entry(tree, self.own, "fix: a slice", self.body, self.environ, claim="deliver")
        self.assertEqual(entry["closes"], [b])

    def test_a_revert_under_its_own_subject_still_undoes_its_commit(self) -> None:
        """sd:10214 class pass: `kept_commits` reads `This reverts commit` under any subject. A partial revert
        with a custom subject read as the base and was dropped, so the commit it names closed its item."""
        a, b, *_ = self.open
        tree, _ = self.committed("topic-custom-revert")
        (tree / "work.txt").write_text("work\n", encoding="utf-8")
        (tree / "shared.txt").write_text("one\n", encoding="utf-8")
        git(tree, "add", "work.txt", "shared.txt")
        git(tree, "commit", "-q", "-m", f"feat: implement\n\nCloses: sd:{a}")
        work = git(tree, "rev-parse", "HEAD").strip()
        (tree / "shared.txt").write_text("two\n", encoding="utf-8")
        (tree / "other.txt").write_text("other\n", encoding="utf-8")
        git(tree, "add", "shared.txt", "other.txt")
        git(tree, "commit", "-q", "-m", "fix: other")
        git(tree, "rm", "-q", "work.txt")  # the conflict on shared.txt was resolved to keep the later text
        git(tree, "commit", "-q", "-m", f"fix: back out the reader\n\nThis reverts commit {work}.\n\nCloses: sd:{b}")
        git(tree, "rm", "-q", "other.txt")
        git(tree, "commit", "-q", "-m", "revert: hold the other fix")
        self.body.write_text("Words.\n", encoding="utf-8")
        entry = sd_lane.enqueue_entry(tree, self.own, "fix: a slice", self.body, self.environ, claim="deliver")
        self.assertEqual(entry["closes"], [b])

    def test_an_undone_commit_keeps_its_place_and_cites_nothing(self) -> None:
        """sd:10214 class pass: `kept_commits` resolves a listed short sha against the whole list, so the
        file check removes no commit; it empties the message of the one it finds undone."""
        a, *_ = self.open
        tree, _ = self.committed("topic-undone-stays")
        (tree / "work.txt").write_text("work\n", encoding="utf-8")
        git(tree, "add", "work.txt")
        git(tree, "commit", "-q", "-m", f"feat: implement\n\nCloses: sd:{a}")
        work = git(tree, "rev-parse", "HEAD").strip()
        git(tree, "rm", "-q", "work.txt")
        git(tree, "commit", "-q", "-m", "revert: hold the work")
        head = git(tree, "rev-parse", "HEAD").strip()
        commits = sd_lane.branch_commits(tree, "main", head, sd_lane.imported(tree, "main", head, self.environ))
        kept = sd_lane.unreverted(tree, head, commits, "main")
        self.assertEqual([sha for sha, _ in kept], [sha for sha, _ in commits])
        self.assertEqual(dict(kept)[work], "")

    def test_a_revert_of_other_work_keeps_a_close_on_a_quoted_filename(self) -> None:
        """sd:8373 review: git quotes a name with a tab or non-ASCII byte; a quoted pathspec matched nothing."""
        a, b, *_ = self.open
        tree, _ = self.committed("topic-quoted-name")
        name = " naïve\tname.txt"
        (tree / name).write_text("work\n", encoding="utf-8")
        git(tree, "add", "--", name)
        git(tree, "commit", "-q", "-m", f"feat: implement\n\nCloses: sd:{a}")
        (tree / "other.txt").write_text("other\n", encoding="utf-8")
        git(tree, "add", "other.txt")
        git(tree, "commit", "-q", "-m", f"fix: other\n\nCloses: sd:{b}")
        git(tree, "rm", "-q", "other.txt")
        git(tree, "commit", "-q", "-m", "revert: hold the other fix")
        self.body.write_text("Words.\n", encoding="utf-8")
        entry = sd_lane.enqueue_entry(tree, self.own, "fix: a slice", self.body, self.environ, claim="deliver")
        self.assertEqual(entry["closes"], [a])

    def test_a_later_change_that_is_no_revert_keeps_the_close(self) -> None:
        """sd:8373: only a revert subject undoes a cited commit; a later fix that empties the file does not."""
        a, *_ = self.open
        tree, _ = self.committed("topic-later-fix")
        (tree / "work.txt").write_text("work\n", encoding="utf-8")
        git(tree, "add", "work.txt")
        git(tree, "commit", "-q", "-m", f"feat: implement\n\nCloses: sd:{a}")
        git(tree, "rm", "-q", "work.txt")
        git(tree, "commit", "-q", "-m", "refactor: fold the work into the caller")
        self.body.write_text("Words.\n", encoding="utf-8")
        entry = sd_lane.enqueue_entry(tree, self.own, "fix: a slice", self.body, self.environ, claim="deliver")
        self.assertEqual(entry["closes"], [a])

    def test_a_custom_subject_revert_of_a_rewritten_commit_closes_nothing(self) -> None:
        """pack sd:10301: a revert whose subject was rewritten keeps git's `This reverts commit` line, but
        a rebase gave the cited commit a new sha, so no reader matched the line and the item closed."""
        a, *_ = self.open
        tree, _ = self.committed("topic-custom-revert")
        (tree / "work.txt").write_text("work\n", encoding="utf-8")
        git(tree, "add", "work.txt")
        git(tree, "commit", "-q", "-m", f"feat: implement\n\nCloses: sd:{a}")
        git(tree, "rm", "-q", "work.txt")
        git(tree, "commit", "-q", "-m", f"fix: back out the work\n\nThis reverts commit {'1' * 40}.")
        self.body.write_text("Words.\n", encoding="utf-8")
        entry = sd_lane.enqueue_entry(tree, self.own, "fix: a slice", self.body, self.environ, claim="deliver")
        self.assertEqual(entry["closes"], [])

    def test_an_unrelated_revert_keeps_the_close_of_work_a_later_change_moved(self) -> None:
        """sd:10214 review round 4: a revert that touches none of a cited commit's files undid none of its work.

        A later refactor moves the cited work out of its file, so the file
        reads as before it; a revert of other work on the same branch made
        that read count as an undo, and the shipped item stayed open.
        """
        a, *_ = self.open
        tree, _ = self.committed("topic-unrelated-revert")
        (tree / "work.txt").write_text("work\n", encoding="utf-8")
        git(tree, "add", "work.txt")
        git(tree, "commit", "-q", "-m", f"feat: implement\n\nCloses: sd:{a}")
        git(tree, "rm", "-q", "work.txt")
        (tree / "caller.txt").write_text("work\n", encoding="utf-8")
        git(tree, "add", "caller.txt")
        git(tree, "commit", "-q", "-m", "refactor: fold the work into the caller")
        (tree / "other.txt").write_text("other\n", encoding="utf-8")
        git(tree, "add", "other.txt")
        git(tree, "commit", "-q", "-m", "fix: other")
        git(tree, "rm", "-q", "other.txt")
        git(tree, "commit", "-q", "-m", "revert: hold the other fix")
        self.body.write_text("Words.\n", encoding="utf-8")
        entry = sd_lane.enqueue_entry(tree, self.own, "fix: a slice", self.body, self.environ, claim="deliver")
        self.assertEqual(entry["closes"], [a])
        import sd_operations
        head = git(tree, "rev-parse", "HEAD")
        self.assertEqual(sd_operations.cited(tree, "origin/main", head, "Words.\n"), {a})

    def test_a_revert_of_other_work_in_the_same_file_keeps_the_close(self) -> None:
        """sd:10214 class pass 2: who undid a cited commit is read where its work left, not from a file name.

        A refactor moves the work out of its file; another fix then reuses
        the path and a revert drops that fix. The revert touched the cited
        file, and the file reads as before the cited commit, but the
        refactor took the work out, and it still ships.
        """
        a, *_ = self.open
        tree, _ = self.committed("topic-same-file-revert")
        (tree / "work.txt").write_text("work\n", encoding="utf-8")
        git(tree, "add", "work.txt")
        git(tree, "commit", "-q", "-m", f"feat: implement\n\nCloses: sd:{a}")
        git(tree, "rm", "-q", "work.txt")
        (tree / "caller.txt").write_text("the caller\nholds the reader itself\nand a good deal more\n", encoding="utf-8")
        git(tree, "add", "caller.txt")
        git(tree, "commit", "-q", "-m", "refactor: fold the work into the caller")
        (tree / "work.txt").write_text("another use of the path\n", encoding="utf-8")
        git(tree, "add", "work.txt")
        git(tree, "commit", "-q", "-m", "fix: other")
        git(tree, "rm", "-q", "work.txt")
        git(tree, "commit", "-q", "-m", "revert: hold the other fix")
        self.body.write_text("Words.\n", encoding="utf-8")
        entry = sd_lane.enqueue_entry(tree, self.own, "fix: a slice", self.body, self.environ, claim="deliver")
        self.assertEqual(entry["closes"], [a])
        import sd_operations
        head = git(tree, "rev-parse", "HEAD")
        self.assertEqual(sd_operations.cited(tree, "origin/main", head, "Words.\n"), {a})

    def test_a_revert_after_a_file_move_closes_nothing_it_undid(self) -> None:
        """sd:10214 class pass 2: a cited commit's file is followed through a later move; a hand-written revert
        that removes it under its new name undid the work, though it never touched the old name."""
        a, b, *_ = self.open
        tree, _ = self.committed("topic-moved-revert")
        (tree / "work.txt").write_text("one reader\ntwo readers\nthree readers\n", encoding="utf-8")
        git(tree, "add", "work.txt")
        git(tree, "commit", "-q", "-m", f"feat: implement\n\nCloses: sd:{a}")
        git(tree, "mv", "work.txt", "reader.txt")
        git(tree, "commit", "-q", "-m", "refactor: name the file for what it holds")
        git(tree, "rm", "-q", "reader.txt")
        git(tree, "commit", "-q", "-m", "revert: hold the reader for a redesign")
        git(tree, "commit", "-q", "--allow-empty", "-m", f"fix: the gate\n\nCloses: sd:{b}")
        self.body.write_text("Words.\n", encoding="utf-8")
        entry = sd_lane.enqueue_entry(tree, self.own, "fix: a slice", self.body, self.environ, claim="deliver")
        self.assertEqual(entry["closes"], [b])
        import sd_operations
        head = git(tree, "rev-parse", "HEAD")
        self.assertEqual(sd_operations.cited(tree, "origin/main", head, "Words.\n"), {b})

    def test_a_fix_that_restores_the_base_keeps_its_close_past_an_unrelated_revert(self) -> None:
        """sd:10214 round 5: a cited fix that puts a file back as the merge base holds it undid nothing a later
        revert of other work did; the item it cites closes."""
        a, b, *_ = self.open
        tree, _ = self.committed("topic-restores-base")
        (tree / "gate.txt").write_text("loose\n", encoding="utf-8")
        git(tree, "add", "gate.txt")
        git(tree, "commit", "-q", "-m", "feat: loosen the gate")
        git(tree, "rm", "-q", "gate.txt")
        git(tree, "commit", "-q", "-m", f"fix: restore the gate\n\nCloses: sd:{a}")
        (tree / "other.txt").write_text("other\n", encoding="utf-8")
        git(tree, "add", "other.txt")
        git(tree, "commit", "-q", "-m", "revert: the other reader")
        git(tree, "commit", "-q", "--allow-empty", "-m", f"fix: the gate\n\nCloses: sd:{b}")
        self.body.write_text("Words.\n", encoding="utf-8")
        entry = sd_lane.enqueue_entry(tree, self.own, "fix: a slice", self.body, self.environ, claim="deliver")
        self.assertEqual(sorted(entry["closes"]), sorted([a, b]))
        import sd_operations
        head = git(tree, "rev-parse", "HEAD")
        self.assertEqual(sd_operations.cited(tree, "origin/main", head, "Words.\n"), {a, b})

    def test_a_merge_that_keeps_a_revert_from_one_parent_closes_nothing_it_undid(self) -> None:
        """sd:10214 round 5: a revert on one side of a merge stays undone after the merge, though the other side
        still held the work and the merge itself carries no revert subject."""
        a, b, *_ = self.open
        tree, _ = self.committed("topic-merge-keeps-revert")
        (tree / "work.txt").write_text("the reader\n", encoding="utf-8")
        git(tree, "add", "work.txt")
        git(tree, "commit", "-q", "-m", f"feat: implement\n\nCloses: sd:{a}")
        base = git(tree, "rev-parse", "HEAD")
        for revert_first in (True, False):
            with self.subTest(revert_first=revert_first):
                git(tree, "checkout", "-q", "--detach", base)
                git(tree, "rm", "-q", "work.txt")
                git(tree, "commit", "-q", "-m", "revert: hold the reader")
                reverted = git(tree, "rev-parse", "HEAD")
                git(tree, "checkout", "-q", "--detach", base)
                (tree / "other.txt").write_text("other\n", encoding="utf-8")
                git(tree, "add", "other.txt")
                git(tree, "commit", "-q", "-m", "docs: other")
                other = git(tree, "rev-parse", "HEAD")
                one, two = (reverted, other) if revert_first else (other, reverted)
                git(tree, "checkout", "-q", "--detach", one)
                git(tree, "merge", "-q", "--no-ff", "-m", "Merge the two lines", two)
                git(tree, "commit", "-q", "--allow-empty", "-m", f"fix: the gate\n\nCloses: sd:{b}")
                head = git(tree, "rev-parse", "HEAD")
                self.assertFalse((tree / "work.txt").exists())
                import sd_operations
                self.assertEqual(sd_operations.cited(tree, "origin/main", head, "Words.\n"), {b})
                commits = sd_lane.branch_commits(tree, "main", head, sd_lane.imported(tree, "main", head, self.environ))
                kept = sd_lane.unreverted(tree, head, commits, "main")
                self.assertEqual([sha for sha, message in kept if f"sd:{a}" in message], [])

    def test_a_three_parent_merge_that_keeps_a_revert_closes_nothing_it_undid(self) -> None:
        """sd:10214 review: an octopus merge of a revert and two lines that still hold the work, forked with
        it in, carries the revert, as a two-parent merge does; its own subject is no revert's."""
        import sd_operations
        a, b, *_ = self.open
        tree, _ = self.committed("topic-octopus-keeps-revert")
        (tree / "work.txt").write_text("the reader\n", encoding="utf-8")
        git(tree, "add", "work.txt")
        git(tree, "commit", "-q", "-m", f"feat: implement\n\nCloses: sd:{a}")
        base = git(tree, "rev-parse", "HEAD")
        lines = []
        for name in ("one.txt", "two.txt"):
            git(tree, "checkout", "-q", "--detach", base)
            (tree / name).write_text(f"{name}\n", encoding="utf-8")
            git(tree, "add", name)
            git(tree, "commit", "-q", "-m", f"docs: {name}")
            lines.append(git(tree, "rev-parse", "HEAD"))
        for revert_first in (True, False):
            with self.subTest(revert_first=revert_first):
                git(tree, "checkout", "-q", "--detach", base)
                git(tree, "rm", "-q", "work.txt")
                git(tree, "commit", "-q", "-m", "revert: hold the reader")
                reverted = git(tree, "rev-parse", "HEAD")
                first, *rest = [reverted, *lines] if revert_first else [lines[0], reverted, lines[1]]
                git(tree, "checkout", "-q", "--detach", first)
                git(tree, "merge", "-q", "--no-ff", "-m", "Merge the three lines", *rest)
                self.assertEqual(len(git(tree, "rev-list", "--parents", "-n", "1", "HEAD").split()), 4)
                git(tree, "commit", "-q", "--allow-empty", "-m", f"fix: the gate\n\nCloses: sd:{b}")
                head = git(tree, "rev-parse", "HEAD")
                self.assertFalse((tree / "work.txt").exists())
                self.assertEqual(sd_operations.cited(tree, "origin/main", head, "Words.\n"), {b})

    def test_a_merge_of_two_partial_reverts_closes_nothing_it_undid(self) -> None:
        """sd:10214 review: each side of a merge reverts one of the cited commit's two files; the merge carries
        both removals, so reverts alone took all the work out, though neither side read as before on its own."""
        import sd_operations
        a, b, *_ = self.open
        tree, _ = self.committed("topic-two-partial-reverts")
        for name in ("one.txt", "two.txt"):
            (tree / name).write_text(f"{name}\n", encoding="utf-8")
        git(tree, "add", "one.txt", "two.txt")
        git(tree, "commit", "-q", "-m", f"feat: implement\n\nCloses: sd:{a}")
        base = git(tree, "rev-parse", "HEAD")
        git(tree, "rm", "-q", "one.txt")
        git(tree, "commit", "-q", "-m", "revert: hold the first reader")
        first = git(tree, "rev-parse", "HEAD")
        git(tree, "checkout", "-q", "--detach", base)
        git(tree, "rm", "-q", "two.txt")
        git(tree, "commit", "-q", "-m", "revert: hold the second reader")
        git(tree, "merge", "-q", "--no-ff", "-m", "Merge the two lines", first)
        git(tree, "commit", "-q", "--allow-empty", "-m", f"fix: the gate\n\nCloses: sd:{b}")
        head = git(tree, "rev-parse", "HEAD")
        self.assertEqual(sd_operations.cited(tree, "origin/main", head, "Words.\n"), {b})

    def test_a_hand_written_revert_of_a_rename_closes_nothing_it_undid(self) -> None:
        """sd:10214 review: a cited commit renames a file and a revert moves it back. The new name is not
        followed into the old one, which reads as before under its own name: the revert undid the rename."""
        import sd_operations
        a, b, *_ = self.open
        tree, _ = self.committed("topic-rename-reverted")
        (tree / "old.txt").write_text("one reader\ntwo readers\nthree readers\n", encoding="utf-8")
        git(tree, "add", "old.txt")
        git(tree, "commit", "-q", "-m", "docs: the reader")
        git(tree, "mv", "old.txt", "new.txt")
        git(tree, "commit", "-q", "-m", f"refactor: name the reader\n\nCloses: sd:{a}")
        git(tree, "mv", "new.txt", "old.txt")
        git(tree, "commit", "-q", "-m", "revert: keep the old name")
        git(tree, "commit", "-q", "--allow-empty", "-m", f"fix: the gate\n\nCloses: sd:{b}")
        head = git(tree, "rev-parse", "HEAD")
        self.assertEqual(sd_operations.cited(tree, "origin/main", head, "Words.\n"), {b})

    def test_a_move_back_that_keeps_the_cited_edits_keeps_the_close(self) -> None:
        """sd:10214 class pass 5: a cited commit renames a file and edits it; a revert moves it back but keeps
        the edits. The file is one file under two names: at the old name it still holds the work. Undoing the
        edits too closes nothing."""
        import sd_operations
        a, *_ = self.open
        tree, _ = self.committed("topic-rename-keeps-edits")
        lines = "".join(f"reader line {n}\n" for n in range(20))
        (tree / "old.txt").write_text(lines, encoding="utf-8")
        git(tree, "add", "old.txt")
        git(tree, "commit", "-q", "-m", "docs: the reader")
        git(tree, "mv", "old.txt", "new.txt")
        (tree / "new.txt").write_text(lines + "the cited edit\n", encoding="utf-8")
        git(tree, "commit", "-q", "-am", f"feat: the reader\n\nCloses: sd:{a}")
        git(tree, "mv", "new.txt", "old.txt")
        git(tree, "commit", "-q", "-m", "revert: keep the old name")
        head = git(tree, "rev-parse", "HEAD")
        self.assertEqual(sd_operations.cited(tree, "origin/main", head, "Words.\n"), {a})
        (tree / "old.txt").write_text(lines, encoding="utf-8")
        git(tree, "commit", "-q", "-am", "revert: drop the edit too")
        head = git(tree, "rev-parse", "HEAD")
        self.assertEqual(sd_operations.cited(tree, "origin/main", head, "Words.\n"), set())

    def test_a_move_back_git_does_not_pair_keeps_the_close(self) -> None:
        """sd:10214 class pass 6: a cited commit renames a branch file and edits it; a revert moves it back,
        keeps the edit and rewrites the rest, so git pairs no rename. Neither name reads as the base: the old
        name holds the work. Git's pairing decides nothing; both names are read. A true revert still closes
        nothing."""
        import sd_operations
        a, *_ = self.open
        tree, _ = self.committed("topic-move-back-unpaired")
        lines = "".join(f"reader line {n}\n" for n in range(20))
        (tree / "old.txt").write_text(lines, encoding="utf-8")
        git(tree, "add", "old.txt")
        git(tree, "commit", "-q", "-m", "docs: the reader")
        start = git(tree, "rev-parse", "HEAD")
        git(tree, "mv", "old.txt", "new.txt")
        (tree / "new.txt").write_text(lines + "the cited edit\n", encoding="utf-8")
        git(tree, "commit", "-q", "-am", f"feat: the reader\n\nCloses: sd:{a}")
        cited = git(tree, "rev-parse", "HEAD")
        git(tree, "mv", "new.txt", "old.txt")
        (tree / "old.txt").write_text("".join(f"writer {n}\n" for n in range(40)) + "the cited edit\n",
                                      encoding="utf-8")
        git(tree, "commit", "-q", "-am", "revert: keep the old name")
        head = git(tree, "rev-parse", "HEAD")
        status = git(tree, "diff", "-M", "--name-status", cited, head)
        self.assertNotIn("R", status[:1], "the fixture must be a move back git does not pair")
        self.assertEqual(sd_operations.cited(tree, "origin/main", head, "Words.\n"), {a})
        git(tree, "checkout", "-q", "--detach", cited)
        git(tree, "mv", "new.txt", "old.txt")
        (tree / "old.txt").write_text(lines, encoding="utf-8")
        git(tree, "commit", "-q", "-am", "revert: the reader")
        head = git(tree, "rev-parse", "HEAD")
        self.assertEqual(git(tree, "diff", "--name-only", start, head), "")
        self.assertEqual(sd_operations.cited(tree, "origin/main", head, "Words.\n"), set())

    def test_a_revert_of_one_file_keeps_the_close_of_a_fix_the_other_file_ships(self) -> None:
        """sd:10214 review: a cited commit deletes a file the branch added and adds another; a revert takes the
        new file out. Against the base the deletion reads as no work, but against its parent it still ships:
        a file holds no work only when every read says so. Reverting the deletion too closes nothing."""
        import sd_operations
        a, *_ = self.open
        tree, _ = self.committed("topic-one-file-reverted")
        (tree / "broken.txt").write_text("a broken draft\n", encoding="utf-8")
        git(tree, "add", "broken.txt")
        git(tree, "commit", "-q", "-m", "docs: a draft")
        git(tree, "rm", "-q", "broken.txt")
        (tree / "fix.txt").write_text("the fix\n", encoding="utf-8")
        git(tree, "add", "fix.txt")
        git(tree, "commit", "-q", "-m", f"fix: drop the draft\n\nCloses: sd:{a}")
        git(tree, "rm", "-q", "fix.txt")
        git(tree, "commit", "-q", "-m", "revert: hold the new file")
        head = git(tree, "rev-parse", "HEAD")
        self.assertEqual(sd_operations.cited(tree, "origin/main", head, "Words.\n"), {a})
        (tree / "broken.txt").write_text("a broken draft\n", encoding="utf-8")
        git(tree, "add", "broken.txt")
        git(tree, "commit", "-q", "-m", "revert: bring the draft back")
        head = git(tree, "rev-parse", "HEAD")
        self.assertEqual(sd_operations.cited(tree, "origin/main", head, "Words.\n"), set())

    def test_a_plain_text_copy_of_a_reverted_executable_closes_nothing(self) -> None:
        """sd:10214 review: a revert that removes a cited executable and keeps its text in a plain file took
        the work out: the copy does not run. Nor does the same text in an executable file keep the close: a
        revert moves no work (class pass 12)."""
        import sd_operations
        a, *_ = self.open
        tree, _ = self.committed("topic-executable-copied-as-text")
        script = "".join(f"echo step {n}\n" for n in range(20))
        (tree / "run.sh").write_text(script, encoding="utf-8")
        (tree / "run.sh").chmod(0o755)
        git(tree, "add", "run.sh")
        git(tree, "commit", "-q", "-m", f"feat: the runner\n\nCloses: sd:{a}")
        start = git(tree, "rev-parse", "HEAD")
        for executable, expected in ((False, set()), (True, set())):
            with self.subTest(executable=executable):
                git(tree, "checkout", "-q", "--detach", start)
                git(tree, "rm", "-q", "run.sh")
                (tree / "notes.sh").write_text("# notes\n" + script, encoding="utf-8")
                (tree / "notes.sh").chmod(0o755 if executable else 0o644)
                git(tree, "add", "notes.sh")
                git(tree, "commit", "-q", "-m", "revert: keep the runner as notes")
                head = git(tree, "rev-parse", "HEAD")
                self.assertEqual(sd_operations.cited(tree, "origin/main", head, "Words.\n"), expected)

    def test_a_revert_that_disables_a_delivered_executable_undoes_it(self) -> None:
        """sd:10214 review, class pass 22: the work is the entry the fix left, its mode with its text. A
        revert that clears the executable bit of a fixed script keeps its text but not its work: the script
        no longer runs. At its own name, after a move, and at a stale mapping's new name, alike."""
        import sd_operations
        a, *_ = self.open
        original = "#!/bin/sh\n" + "".join(f"echo step {n}\n" for n in range(20))
        fixed = original.replace("echo step 7\n", "echo step 7 fixed\n")
        # Class pass 23: every way a place is read, the early returns too. `stale-other` puts other text
        # at the old name; `own-move` has the cited commit itself rename the script.
        for case, closes in (("in-place", set()), ("moved", set()), ("stale", set()),
                             ("stale-kept", {a}), ("moved-kept", {a}),
                             ("stale-other", set()), ("stale-other-kept", {a}),
                             ("own-move", set()), ("own-move-kept", {a}),
                             ("own-move-back", set()), ("own-move-back-kept", {a}),
                             # The ruling on class pass 23: other text that runs at the old name is not the fix.
                             ("own-move-back-other", set()), ("own-move-back-other-kept", {a})):
            with self.subTest(case=case):
                tree, _ = self.committed(f"topic-disabled-executable-{case}")
                git(tree, "fetch", "-q", "origin")
                git(tree, "reset", "-q", "--hard", "origin/main")
                if not (tree / "run.sh").exists():  # the second case builds on the first's main
                    self.on_main(tree, {"run.sh": original})
                    (tree / "run.sh").chmod(0o755)
                    git(tree, "add", "run.sh")
                    git(tree, "commit", "-q", "-m", "chore: run.sh runs")
                    git(tree, "push", "-q", "origin", "HEAD:main")
                    git(tree, "fetch", "-q", "origin")
                (tree / "run.sh").write_text(fixed, encoding="utf-8")
                if case.startswith("own-move"):
                    git(tree, "mv", "run.sh", "tool.sh")
                git(tree, "commit", "-q", "-am", f"fix: step 7\n\nCloses: sd:{a}")
                name = "run.sh"
                if case != "in-place":
                    if not case.startswith("own-move"):
                        git(tree, "mv", "run.sh", "tool.sh")
                        git(tree, "commit", "-q", "-m", "refactor: rename run to tool")
                    name = "tool.sh"
                if case.startswith(("stale", "own-move-back")):  # the old name comes back, the new one stays
                    (tree / "run.sh").write_text("echo other\n" if "other" in case else original, encoding="utf-8")
                    (tree / "run.sh").chmod(0o755)
                    git(tree, "add", "run.sh")
                if not case.endswith("kept"):
                    (tree / name).chmod(0o644)
                    git(tree, "add", name)
                else:
                    (tree / "other.txt").write_text("other\n", encoding="utf-8")
                    git(tree, "add", "other.txt")
                git(tree, "commit", "-q", "-m", "revert: the step 7 fix")
                head = git(tree, "rev-parse", "HEAD")
                self.assertEqual(sd_operations.cited(tree, "origin/main", head, "Words.\n"), closes)

    def test_a_new_script_kept_whole_beside_a_stale_name_keeps_its_close(self) -> None:
        """sd:10214, the ruling on class pass 23: a script the cited commit added has no text before it, so
        the place holds its work while the script stands there whole and runs. A revert that adds another
        script at the old name and a comment to the moved one took nothing out; one that rewrites the moved
        script, or clears its executable bit, did."""
        import sd_operations
        a, *_ = self.open
        script = "#!/bin/sh\n" + "".join(f"echo step {n}\n" for n in range(20))
        for case, text, mode, closes in (("commented", script + "# a note\n", 0o755, {a}),
                                         ("rewritten", "#!/bin/sh\necho other\n", 0o755, set()),
                                         ("disabled", script + "# a note\n", 0o644, set())):
            with self.subTest(case=case):
                tree, _ = self.committed(f"topic-new-script-{case}")
                (tree / "tool.sh").write_text(script, encoding="utf-8")
                (tree / "tool.sh").chmod(0o755)
                git(tree, "add", "tool.sh")
                git(tree, "commit", "-q", "-m", f"feat: the tool\n\nCloses: sd:{a}")
                git(tree, "mv", "tool.sh", "tool-new.sh")
                git(tree, "commit", "-q", "-m", "refactor: rename the tool")
                (tree / "tool.sh").write_text("#!/bin/sh\necho separate\n", encoding="utf-8")
                (tree / "tool.sh").chmod(0o755)
                (tree / "tool-new.sh").write_text(text, encoding="utf-8")
                (tree / "tool-new.sh").chmod(mode)
                git(tree, "add", "tool.sh", "tool-new.sh")
                git(tree, "commit", "-q", "-m", "revert: an unrelated change")
                head = git(tree, "rev-parse", "HEAD")
                self.assertEqual(sd_operations.cited(tree, "origin/main", head, "Words.\n"), closes)

    def test_a_mode_only_revert_of_a_module_keeps_the_close(self) -> None:
        """sd:10214 review, class pass 24: the executable bit is the work only for a script, a file that
        starts with `#!`. A revert that clears the bit of a Python module, which runs by import, leaves the
        fix shipping: at its own name, after a move, at a stale mapping's new name, and through a refactor
        that moves the module and clears the bit at once. A `.py` file that starts with `#!` is a module
        too: something may import it, so its bit proves nothing (class pass 25). A shell script so disabled
        still undoes it (test_a_revert_that_disables_a_delivered_executable_undoes_it)."""
        import sd_operations
        a, *_ = self.open
        module = "".join(f"STEP_{n} = {n}\n" for n in range(20))
        script = "#!/usr/bin/env python3\n" + module
        for case in ("in-place", "moved", "stale", "refactor",
                     "shebang-in-place", "shebang-moved", "shebang-stale", "shebang-refactor"):
            with self.subTest(case=case):
                original = script if case.startswith("shebang") else module
                closes, case = {a}, case.removeprefix("shebang-")
                fixed = original.replace("STEP_7 = 7\n", "STEP_7 = 70\n")
                tree, _ = self.committed(f"topic-mode-only-module-{len(original)}-{case}")
                git(tree, "fetch", "-q", "origin")
                git(tree, "reset", "-q", "--hard", "origin/main")
                lib = f"lib_{len(original)}_{case.replace('-', '_')}.py"
                self.on_main(tree, {lib: original})
                (tree / lib).chmod(0o755)
                git(tree, "add", lib)
                git(tree, "commit", "-q", "-m", f"chore: {lib} lands")
                git(tree, "push", "-q", "origin", "HEAD:main")
                git(tree, "fetch", "-q", "origin")
                (tree / lib).write_text(fixed, encoding="utf-8")
                git(tree, "commit", "-q", "-am", f"fix: step 7\n\nCloses: sd:{a}")
                name = lib
                if case in ("moved", "stale", "refactor"):
                    name = f"moved_{lib}"
                    git(tree, "mv", lib, name)
                    if case == "refactor":
                        (tree / name).chmod(0o644)
                        git(tree, "add", name)
                    git(tree, "commit", "-q", "-m", "refactor: move the module")
                if case == "stale":  # the old name comes back as before, the new one stays
                    (tree / lib).write_text(original, encoding="utf-8")
                    (tree / lib).chmod(0o755)
                    git(tree, "add", lib)
                if case != "refactor":
                    (tree / name).chmod(0o644)
                    git(tree, "add", name)
                    git(tree, "commit", "-q", "-m", "revert: the step 7 fix")
                head = git(tree, "rev-parse", "HEAD")
                self.assertEqual(sd_operations.cited(tree, "origin/main", head, "Words.\n"), closes)

    def test_a_reverted_script_kept_only_in_documentation_closes_nothing(self) -> None:
        """sd:10214 class pass 11: a file of another kind than the cited one cannot hold its work. A revert
        that moves a cited script into a document, whether git pairs the move as a rename or the text lands
        in a document main already holds, took the work out: the document does not run."""
        import sd_operations
        a, *_ = self.open
        script = "".join(f"print('step {n}')\n" for n in range(20))
        for paired in (True, False):  # the unpaired case moves main, so it runs last
            with self.subTest(paired=paired):
                tree, _ = self.committed(f"topic-script-kept-as-docs-{paired}")
                if not paired:
                    self.on_main(tree, {"run.py": "print('draft')\n", "notes.md": "# notes\n"})
                (tree / "run.py").write_text(script, encoding="utf-8")
                git(tree, "add", "run.py")
                git(tree, "commit", "-q", "-m", f"feat: the runner\n\nCloses: sd:{a}")
                cited = git(tree, "rev-parse", "HEAD")
                if paired:
                    git(tree, "mv", "run.py", "run.md")
                else:
                    (tree / "notes.md").write_text("# notes\n" + script, encoding="utf-8")
                    (tree / "run.py").write_text("print('draft')\n", encoding="utf-8")
                git(tree, "add", "-A")
                git(tree, "commit", "-q", "-m", "revert: keep the runner as notes")
                head = git(tree, "rev-parse", "HEAD")
                status = git(tree, "diff", "-M", "--name-status", cited, head)
                self.assertEqual(paired, status.startswith("R"), status)
                self.assertEqual(sd_operations.cited(tree, "origin/main", head, "Words.\n"), set())

    def test_a_revert_moves_no_work_unless_it_cites_the_item(self) -> None:
        """sd:10214 class pass 12: no path proves that reverted work still ships. A revert-titled commit that
        moves a cited script to a fixture of the same suffix, as a rename git pairs or as text in a file
        main already holds, took the work out. The same commit keeps the close by citing the item itself."""
        import sd_operations
        a, *_ = self.open
        script = "".join(f"print('step {n}')\n" for n in range(20))
        for paired, cites in ((True, False), (True, True), (False, False), (False, True)):  # unpaired moves main
            with self.subTest(paired=paired, cites=cites):
                tree, _ = self.committed(f"topic-script-kept-as-a-fixture-{paired}-{cites}")
                if not paired:
                    git(tree, "fetch", "-q", "origin")
                    git(tree, "reset", "-q", "--hard", "origin/main")
                    if not (tree / "run.py").exists():  # the second unpaired case builds on the first's main
                        self.on_main(tree, {"run.py": "print('draft')\n", "sample.py": "print('sample')\n"})
                (tree / "run.py").write_text(script, encoding="utf-8")
                git(tree, "add", "run.py")
                git(tree, "commit", "-q", "-m", f"feat: the runner\n\nCloses: sd:{a}")
                cited = git(tree, "rev-parse", "HEAD")
                if paired:
                    git(tree, "mv", "run.py", "unused.py")
                else:
                    (tree / "sample.py").write_text("print('sample')\n" + script, encoding="utf-8")
                    (tree / "run.py").write_text("print('draft')\n", encoding="utf-8")
                git(tree, "add", "-A")
                git(tree, "commit", "-q", "-m", "revert: keep the runner as a fixture"
                    + (f"\n\nCloses: sd:{a}" if cites else ""))
                head = git(tree, "rev-parse", "HEAD")
                status = git(tree, "diff", "-M", "--name-status", cited, head)
                self.assertEqual(paired, status.startswith("R"), status)
                self.assertEqual(sd_operations.cited(tree, "origin/main", head, "Words.\n"), {a} if cites else set())
                # A later commit that is no revert does not bring the work back by touching another file.
                (tree / "other.txt").write_text("other\n", encoding="utf-8")
                git(tree, "add", "other.txt")
                git(tree, "commit", "-q", "-m", "docs: another file")
                head = git(tree, "rev-parse", "HEAD")
                self.assertEqual(sd_operations.cited(tree, "origin/main", head, "Words.\n"), {a} if cites else set())

    def test_a_revert_that_brings_the_old_name_back_reads_both_names(self) -> None:
        """sd:10214 review: a refactor renamed the cited file, then a revert brought the old name back and left
        the new one in place. The rename's mapping is stale there: both names are read, so the old content
        back at the old name undoes the work, and the fix kept at the old name keeps the close."""
        import sd_operations
        a, *_ = self.open
        original = "".join(f"line {n}\n" for n in range(20))
        fixed = original.replace("line 7\n", "line 7 fixed\n")
        cleaned = fixed.replace("line 3\n", "line 3 tidy\n").replace("line 12\n", "line 12 tidy\n")
        guarded = original.replace("line 7\n", "line 7\nguard\n")
        audited = original.replace("line 7\n", "line 7\nguard\naudit\n")
        removed = original.replace("line 7\n", "")
        for case, (old_text, new_text, closes) in {
                "reverted": (original, "unrelated text\n", set()),
                "kept": (fixed, original, {a}),
                # Class pass 14: the fix kept at the new name with one more edit still ships; the old
                # content there with one more edit does not.
                "edited": (original, fixed + "one more line\n", {a}),
                "edited-old": (original, original + "one more line\n", set()),
                # The ruling on class pass 14: the fix's content decides, not a line count. An inline edit
                # of the fixed line keeps the work; the old line back beside the fix's cleanups does not.
                "other-line": (original, fixed.replace("line 12\n", "line 12 # note\n"), {a}),
                # Class pass 17: no text tells an edited fix line from an undone one, so each place the fix
                # changed reads exactly as the fix wrote it; a revert that keeps an edited fix cites the item.
                "inline": (original, fixed.replace("line 7 fixed\n", "line 7 fixed # note\n"), set()),
                "negated": (original, fixed.replace("line 7 fixed\n", "line 7 fixed, not\n"), set()),
                "added-swapped": (original, original.replace("line 7\n", "line 7\naudit\nguard\n"), set()),
                "added-split": (original, original.replace("line 7\n", "line 7\nguard\nskip\naudit\n"), set()),
                "added-joined": (original, original.replace("line 7\n", "line 7\nguard\raudit\n"), set()),
                "removed-replaced": (original, original.replace("line 7\n", "other text\n"), set()),
                "removed": (original, original.replace("line 7\n", "").replace("line 12\n", "line 12 # note\n"), {a}),
                "cleanups-kept": (original, cleaned.replace("line 7 fixed\n", "line 7\n"), set()),
                "fix-deleted": (original, fixed.replace("line 7 fixed\n", ""), set()),
                # The review of class pass 15: an edit of the old line is no fix, and a line the fix
                # added counts only where the fix put it.
                "old-edited": (original, original.replace("line 7\n", "line 7 # fallback\n"), set()),
                "added-elsewhere": (original, original + "guard\n", set()),
                "added-in-place": (original, guarded.replace("line 15\n", "line 15 tidy\n"), {a})}.items():
            with self.subTest(case=case):
                cited = {"cleanups-kept": cleaned, "added-elsewhere": guarded, "added-in-place": guarded,
                         "added-swapped": audited, "added-split": audited, "added-joined": audited,
                         "removed-replaced": removed, "removed": removed}.get(case, fixed)
                tree, _ = self.committed(f"topic-stale-rename-{case}")
                git(tree, "fetch", "-q", "origin")
                git(tree, "reset", "-q", "--hard", "origin/main")
                if not (tree / "x.txt").exists():  # the second case builds on the first's main
                    self.on_main(tree, {"x.txt": original})
                (tree / "x.txt").write_text(cited, encoding="utf-8")
                git(tree, "commit", "-q", "-am", f"fix: line 7\n\nCloses: sd:{a}")
                git(tree, "mv", "x.txt", "y.txt")
                git(tree, "commit", "-q", "-m", "refactor: rename x to y")
                (tree / "x.txt").write_text(old_text, encoding="utf-8")
                (tree / "y.txt").write_text(new_text, encoding="utf-8")
                git(tree, "add", "-A")
                git(tree, "commit", "-q", "-m", "revert: line 7")
                head = git(tree, "rev-parse", "HEAD")
                self.assertEqual(sd_operations.cited(tree, "origin/main", head, "Words.\n"), closes)

    def test_a_comment_beside_a_kept_fix_keeps_the_close(self) -> None:
        """sd:10214 review of b64f392ff: a place the fix changed was read as exactly the fix's lines, so a
        comment beside a kept fix read as the fix undone and dropped the close. The fix's lines must stand
        whole and in one block at their place; other lines may stand beside them, but no line the fix took
        out may. Read at the place (a revert in place), at a moved place (a stale rename) and after a put
        back. A deletion stays exact: no text tells a comment from other text in its place.

        Last round of that review: a line beside the fix may disable it (`return` before a guard), so only
        a blank line or a whole-line comment in the file's own syntax may stand beside; a file kind with no
        known comment syntax reads exactly."""
        import sd_operations
        a, *_ = self.open
        original = "".join(f"line {n}\n" for n in range(20))
        fixed = original.replace("line 7\n", "line 7 fixed\n")
        guarded = original.replace("line 7\n", "line 7\nguard\naudit\n")
        for case, (cited, kept, closes) in {
                "before": (fixed, fixed.replace("line 7 fixed\n", "# note\nline 7 fixed\n"), {a}),
                "after": (fixed, fixed.replace("line 7 fixed\n", "line 7 fixed\n# note\n"), {a}),
                "both": (fixed, fixed.replace("line 7 fixed\n", "# a\nline 7 fixed\n# b\n"), {a}),
                "added-after": (guarded, guarded.replace("audit\n", "audit\n# note\n"), {a}),
                "added-before": (guarded, guarded.replace("guard\n", "# note\nguard\n"), {a}),
                "old-back-beside": (fixed, fixed.replace("line 7 fixed\n", "line 7\nline 7 fixed\n"), set()),
                "inside": (guarded, guarded.replace("audit\n", "# note\naudit\n"), set()),
                "code-before": (guarded, guarded.replace("guard\n", "return\nguard\n"), set()),
                "code-after": (fixed, fixed.replace("line 7 fixed\n", "line 7 fixed\nline 7 = None\n"), set()),
                "other-syntax": (fixed, fixed.replace("line 7 fixed\n", "// note\nline 7 fixed\n"), set()),
                "no-syntax": (fixed, fixed.replace("line 7 fixed\n", "# note\nline 7 fixed\n"), set())}.items():
            x, y = ("beside.txt", "moved.txt") if case == "no-syntax" else ("beside.py", "moved.py")
            # The negative cases read only where the fix's text decides (a stale rename): in place, any
            # text other than the file before the fix keeps the close, as it did before.
            for shape in ("in-place", "renamed", "put-back") if closes else ("renamed",):
                with self.subTest(case=case, shape=shape):
                    tree, _ = self.committed(f"topic-comment-beside-{case}-{shape}")
                    git(tree, "fetch", "-q", "origin")
                    git(tree, "reset", "-q", "--hard", "origin/main")
                    if not (tree / x).exists():  # later cases build on the first's main
                        self.on_main(tree, {x: original})
                    (tree / x).write_text(cited, encoding="utf-8")
                    git(tree, "commit", "-q", "-am", f"fix: line 7\n\nCloses: sd:{a}")
                    if shape == "renamed":
                        git(tree, "mv", x, y)
                        git(tree, "commit", "-q", "-m", "refactor: rename x to y")
                        (tree / x).write_text(original, encoding="utf-8")
                        (tree / y).write_text(kept, encoding="utf-8")
                        git(tree, "add", "-A")
                        git(tree, "commit", "-q", "-m", "revert: line 7")
                    elif shape == "put-back":
                        (tree / x).write_text(original, encoding="utf-8")
                        git(tree, "commit", "-q", "-am", "revert: line 7")
                        (tree / x).write_text(kept, encoding="utf-8")
                        git(tree, "commit", "-q", "-am", "fix: line 7 again")
                    else:
                        (tree / x).write_text(kept, encoding="utf-8")
                        (tree / "other.txt").write_text("other\n", encoding="utf-8")
                        git(tree, "add", "-A")
                        git(tree, "commit", "-q", "-m", "revert: line 7")
                    head = git(tree, "rev-parse", "HEAD")
                    self.assertEqual(sd_operations.cited(tree, "origin/main", head, "Words.\n"), closes)

    def test_a_line_beside_an_added_file_decides_the_close(self) -> None:
        """sd:10214, last round of the review of b64f392ff: a file the fix added is its whole text. A revert
        that brings it back under its old name with a line of code before it may disable it, so the close
        drops; a comment or a blank line there keeps it."""
        import sd_operations
        a, *_ = self.open
        script = "".join(f"print('step {n}')\n" for n in range(20))
        for case, (kept, closes) in {"code": ("raise SystemExit\n" + script, set()),
                                     "comment": ("# kept for the nightly job\n\n" + script, {a}),
                                     "code-after": (script + "undo()\n", set())}.items():
            with self.subTest(case=case):
                tree, _ = self.committed(f"topic-added-file-beside-{case}")
                git(tree, "fetch", "-q", "origin")
                git(tree, "reset", "-q", "--hard", "origin/main")
                (tree / "added.py").write_text(script, encoding="utf-8")
                git(tree, "add", "added.py")
                git(tree, "commit", "-q", "-m", f"feat: the tool\n\nCloses: sd:{a}")
                git(tree, "mv", "added.py", "renamed.py")
                git(tree, "commit", "-q", "-m", "refactor: rename the tool")
                (tree / "added.py").write_text(kept, encoding="utf-8")
                (tree / "renamed.py").write_text("print('other')\n", encoding="utf-8")
                git(tree, "add", "-A")
                git(tree, "commit", "-q", "-m", "revert: the rename")
                head = git(tree, "rev-parse", "HEAD")
                self.assertEqual(sd_operations.cited(tree, "origin/main", head, "Words.\n"), closes)

    def test_a_reverted_fix_put_back_with_one_more_edit_keeps_the_close(self) -> None:
        """sd:10214 class pass 14: the exact read of what the cited commit left (`back`) drops no close. A
        fix a revert took out and a later commit put back with one more edit still ships, also after a
        refactor moves it."""
        import sd_operations
        a, *_ = self.open
        original = "".join(f"line {n}\n" for n in range(20))
        fixed = original.replace("line 7\n", "line 7 fixed\n")
        tree, _ = self.committed("topic-put-back-edited")
        self.on_main(tree, {"x.txt": original})
        for text, subject in ((fixed, f"fix: line 7\n\nCloses: sd:{a}"), (original, "revert: line 7"),
                              (fixed + "one more line\n", "fix: line 7 again")):
            (tree / "x.txt").write_text(text, encoding="utf-8")
            git(tree, "commit", "-q", "-am", subject)
        head = git(tree, "rev-parse", "HEAD")
        self.assertEqual(sd_operations.cited(tree, "origin/main", head, "Words.\n"), {a})
        git(tree, "mv", "x.txt", "y.txt")
        git(tree, "commit", "-q", "-m", "refactor: rename x to y")
        head = git(tree, "rev-parse", "HEAD")
        self.assertEqual(sd_operations.cited(tree, "origin/main", head, "Words.\n"), {a})

    def test_a_revert_to_the_base_undoes_a_fix_whatever_part_it_kept(self) -> None:
        """sd:10214 review, class passes 19 to 21: a cited fix both undid part of a draft and made a change
        of its own; a revert of its own change left the file as the base has it. Two rounds guessed which
        part was the item's work, from the lines put back and then from spacing, and each guess kept a false
        close. No text tells, so the base read decides every case: the close drops, and a revert that keeps
        part of a fix cites the item itself, which keeps it."""
        import sd_operations
        a, *_ = self.open
        for case, (base, draft, cited, closes) in {
                # The fix turned the API back on and tidied the file; the revert took the tidying out.
                "formatting": ("api: on\nname:  example\n", "api: off\nname:  example\n",
                               "api: on\nname: example\n", set()),
                # The fix deleted the draft's line and tidied the file.
                "deleted": ("name:  example\n", "deny: true\nname:  example\n", "name: example\n", set()),
                # The fix turned the API back on and set the fast mode its item asked for; the revert took
                # the fast mode out.
                "fast-mode": ("api: on\nmode: slow\n", "api: off\nmode: slow\n", "api: on\nmode: fast\n", set()),
                # The fix deleted the draft's line and changed a quoted value by one space; the revert put
                # the old value back.
                "quoted": ('NAME="a  b"\n', 'DENY=true\nNAME="a  b"\n', 'NAME="a b"\n', set()),
                # PR #727's case: a stacked fix that undid nothing of the draft.
                "stacked": ("api: on\nname:  example\n", "api: off\nname:  example\n",
                            "api: off\nname: example\nmode: fast\n", set())}.items():
            with self.subTest(case=case):
                tree, _ = self.committed(f"topic-revert-to-base-{case}")
                git(tree, "fetch", "-q", "origin")
                git(tree, "reset", "-q", "--hard", "origin/main")
                name = f"settings-{case}.txt"
                self.on_main(tree, {name: base})
                (tree / name).write_text(draft, encoding="utf-8")
                git(tree, "commit", "-q", "-am", "feat: a draft")
                (tree / name).write_text(cited, encoding="utf-8")
                git(tree, "commit", "-q", "-am", f"fix: the settings\n\nCloses: sd:{a}")
                (tree / name).write_text(base, encoding="utf-8")
                git(tree, "commit", "-q", "-am", "revert: part of the settings fix")
                head = git(tree, "rev-parse", "HEAD")
                self.assertEqual(sd_operations.cited(tree, "origin/main", head, "Words.\n"), closes)
        # The revert that says it keeps part of the fix cites the item, and the close stands.
        git(tree, "commit", "-q", "--amend", "-m", f"revert: part of the settings fix\n\nCloses: sd:{a}")
        head = git(tree, "rev-parse", "HEAD")
        self.assertEqual(sd_operations.cited(tree, "origin/main", head, "Words.\n"), {a})

    def test_a_merge_reads_the_move_each_parent_made(self) -> None:
        """sd:10214 review, class pass 18: a merge read only its first parent's moves. Its first parent
        reverted x, its second moved x to y with the fix; a merge that keeps y as moved still ships the
        fix, at either parent order. Git's own merge carries the revert into y and undoes it."""
        import sd_operations
        a, *_ = self.open
        original = "".join(f"line {n}\n" for n in range(20))
        fixed = original.replace("line 7\n", "line 7 fixed\n")
        for case, (first, y_text, closes) in {"kept": ("main", fixed, {a}), "kept-moved-first": ("side", fixed, {a}),
                                              "carried": ("main", original, set()),
                                              "carried-moved-first": ("side", original, set())}.items():
            with self.subTest(case=case):
                tree, _ = self.committed(f"topic-merge-moves-{case}")
                git(tree, "fetch", "-q", "origin")
                git(tree, "reset", "-q", "--hard", "origin/main")
                if not (tree / "x.txt").exists():
                    self.on_main(tree, {"x.txt": original})
                (tree / "x.txt").write_text(fixed, encoding="utf-8")
                git(tree, "commit", "-q", "-am", f"fix: line 7\n\nCloses: sd:{a}")
                git(tree, "branch", "-f", "moves")
                git(tree, "checkout", "-q", "moves")
                git(tree, "mv", "x.txt", "y.txt")
                git(tree, "commit", "-q", "-m", "refactor: rename x to y")
                git(tree, "checkout", "-q", "-")
                (tree / "x.txt").write_text(original, encoding="utf-8")
                git(tree, "commit", "-q", "-am", "revert: line 7")
                if first == "side":
                    git(tree, "branch", "-f", "reverts")
                    git(tree, "reset", "-q", "--hard", "moves")
                    other = "reverts"
                else:
                    other = "moves"
                git(tree, "merge", "-q", "--no-ff", "--no-commit", other)
                (tree / "x.txt").write_text(original, encoding="utf-8")
                (tree / "y.txt").write_text(y_text, encoding="utf-8")
                git(tree, "add", "-A")
                git(tree, "commit", "-q", "-m", "Merge the two lines")
                head = git(tree, "rev-parse", "HEAD")
                self.assertEqual(sd_operations.cited(tree, "origin/main", head, "Words.\n"), closes)

    def test_a_submodule_link_holds_no_text_and_hides_no_revert(self) -> None:
        """sd:10214 class pass 10: a submodule link is a commit, not text. An unrelated link the head changed
        is no failed read that keeps a reverted item's close, and a cited link a revert set back is undone."""
        import sd_operations
        a, b, *_ = self.open
        tree, _ = self.committed("topic-submodule-link")
        first, second = git(tree, "rev-parse", "HEAD"), git(tree, "rev-parse", "HEAD^{tree}")
        (tree / "work.txt").write_text("the reader\n", encoding="utf-8")
        git(tree, "add", "work.txt")
        git(tree, "commit", "-q", "-m", f"feat: implement\n\nCloses: sd:{a}")
        git(tree, "update-index", "--add", "--cacheinfo", f"160000,{first},vendor")
        git(tree, "commit", "-q", "-m", "chore: pin the vendored library")
        git(tree, "rm", "-q", "--cached", "work.txt")
        git(tree, "commit", "-q", "-m", "revert: hold the reader")
        head = git(tree, "rev-parse", "HEAD")
        self.assertEqual(sd_operations.cited(tree, "origin/main", head, "Words.\n"), set())
        git(tree, "update-index", "--cacheinfo", f"160000,{second},vendor")
        git(tree, "commit", "-q", "-m", f"chore: move the vendored library\n\nCloses: sd:{b}")
        git(tree, "update-index", "--cacheinfo", f"160000,{first},vendor")
        git(tree, "commit", "-q", "-m", "revert: the vendored library goes back")
        head = git(tree, "rev-parse", "HEAD")
        self.assertEqual(sd_operations.cited(tree, "origin/main", head, "Words.\n"), set())

    def on_main(self, tree: pathlib.Path, files: dict[str, str]) -> None:
        """`files` committed on the branch and pushed as `origin/main`, the merge base."""
        for name, text in files.items():
            (tree / name).write_text(text, encoding="utf-8")
        git(tree, "add", *files)
        git(tree, "commit", "-q", "-m", "docs: the base")
        git(tree, "push", "-q", "origin", "HEAD:main")
        git(tree, "fetch", "-q", "origin")

    def test_the_revert_walk_reads_each_object_once(self) -> None:
        """pack sd:14252: the walk read one commit's tree for the same file, one rename diff and one blob again
        for every revert, read and parent, about 28 `ls-tree` children a test of this class. Each names a
        commit or a blob, which never changes, so one read each answers the walk, and the answer is unchanged."""
        import sd_operations
        a, *_ = self.open
        tree, _ = self.committed("topic-reads-once")
        git(tree, "fetch", "-q", "origin")
        git(tree, "reset", "-q", "--hard", "origin/main")
        self.on_main(tree, {"one.txt": "one\n", "two.txt": "two\n"})
        (tree / "one.txt").write_text("one fixed\n", encoding="utf-8")
        (tree / "two.txt").write_text("two fixed\n", encoding="utf-8")
        git(tree, "commit", "-q", "-am", f"fix: both\n\nCloses: sd:{a}")
        for step in range(3):
            (tree / f"side-{step}.txt").write_text("side\n", encoding="utf-8")
            git(tree, "add", f"side-{step}.txt")
            git(tree, "commit", "-q", "-m", f"docs: side {step}")
        (tree / "one.txt").write_text("one\n", encoding="utf-8")
        git(tree, "commit", "-q", "-am", "revert: one")
        (tree / "two.txt").write_text("two\n", encoding="utf-8")
        git(tree, "commit", "-q", "-am", "revert: two")
        head = git(tree, "rev-parse", "HEAD")
        reads: list[tuple[str, ...]] = []
        real = subprocess.run

        def recorded(argv: Any, *args: Any, **kwargs: Any) -> Any:
            words = [str(word) for word in argv] if isinstance(argv, (list, tuple)) else []
            if words[:1] == ["git"]:
                words = [word for word in words[1:] if word != "--literal-pathspecs"]
                if words[:2] == ["ls-tree", "-z"]:
                    reads.extend(("ls-tree", words[2], path) for path in words[4:])
                elif words[:3] == ["diff", "-M", "--raw"]:
                    reads.append(("renames", *words[4:6]))
                elif words[:2] == ["cat-file", "blob"]:
                    reads.append(("blob", words[2]))
            return real(argv, *args, **kwargs)
        with mock.patch.object(subprocess, "run", recorded):
            cited = sd_operations.cited(tree, "origin/main", head, "Words.\n")
        self.assertEqual(cited, set(), "both files reverted: the close drops")
        self.assertTrue(reads, "the walk read the commits")
        self.assertEqual(sorted({read for read in reads if reads.count(read) > 1}), [])

    def reverted_reader(self, name: str, before: bytes, fixed: bytes, caller: bytes) -> set[int]:
        """What stays cited when a cited fix turns a base reader from `before` into `fixed`, and a revert puts
        the reader back and leaves the base caller as `caller`: `{0}` for the cited item, else nothing."""
        import sd_operations
        a, *_ = self.open
        tree, _ = self.committed(name)
        git(tree, "fetch", "-q", "origin")
        git(tree, "reset", "-q", "--hard", "origin/main")  # a second case in one test builds on the first's main
        (tree / "reader.txt").write_bytes(before)
        (tree / "caller.txt").write_bytes(b"the caller\n")
        git(tree, "add", "reader.txt", "caller.txt")
        git(tree, "commit", "-q", "--allow-empty", "-m", "docs: the base")
        git(tree, "push", "-q", "origin", "HEAD:main")
        git(tree, "fetch", "-q", "origin")
        (tree / "reader.txt").write_bytes(fixed)
        git(tree, "commit", "-q", "-am", f"fix: the reader\n\nCloses: sd:{a}")
        (tree / "reader.txt").write_bytes(before)
        (tree / "caller.txt").write_bytes(caller)
        git(tree, "commit", "-q", "-am", "revert: the reader")
        head = git(tree, "rev-parse", "HEAD")
        return {0 for item in sd_operations.cited(tree, "origin/main", head, "Words.\n") if item == a}

    def test_a_line_of_the_fix_in_another_file_does_not_keep_the_close(self) -> None:
        """sd:10214 class pass 7: the cited text found elsewhere is not the work. A revert restores the
        reader and adds, on its own, a line the fix also added to a caller: the close drops. So does one that
        leaves every fixed line in the caller, scattered, re-indented or whole: no path proves that reverted
        work still ships (class pass 12)."""
        lines = [f"reader line {n}\n" for n in range(6)]
        before = "".join(lines) + "    return True\n"
        fixed = "".join(lines) + "    return False\n"
        for label, caller, kept in (
                ("one-line", "the caller\n    return False\n", set()),
                ("scattered", "the caller\n" + "between\n".join(lines) + "    return False\n", set()),
                ("re-indented", "the caller\n" + fixed.replace("    return", "return"), set()),
                ("whole", "the caller\n" + fixed + "more\n", set())):
            with self.subTest(label):
                self.assertEqual(self.reverted_reader(f"topic-partial-{label}", before.encode(), fixed.encode(),
                                                      caller.encode()), kept)

    def test_a_one_line_file_matched_by_chance_keeps_no_reverted_close(self) -> None:
        """sd:10777: a revert deletes a cited one-line file while another file holds the same line: one
        main already had, one the revert adds, or one git pairs with the deleted file as an exact rename.
        A chance match of one line keeps no close: a revert moves no work (class pass 12)."""
        import sd_operations
        a, *_ = self.open
        line = "enabled=1\n"
        for case in ("on-main", "added-beside", "renamed"):
            with self.subTest(case=case):
                tree, _ = self.committed(f"topic-one-line-{case}")
                if case == "on-main":
                    self.on_main(tree, {"defaults.sh": "# defaults\n" + line})
                (tree / "flag.sh").write_text(line, encoding="utf-8")
                git(tree, "add", "flag.sh")
                git(tree, "commit", "-q", "-m", f"feat: the flag\n\nCloses: sd:{a}")
                cited = git(tree, "rev-parse", "HEAD")
                if case == "renamed":
                    git(tree, "mv", "flag.sh", "other.sh")
                else:
                    git(tree, "rm", "-q", "flag.sh")
                    if case == "added-beside":
                        (tree / "other.sh").write_text("# other\n" + line, encoding="utf-8")
                        git(tree, "add", "other.sh")
                git(tree, "commit", "-q", "-m", "revert: drop the flag")
                head = git(tree, "rev-parse", "HEAD")
                if case == "renamed":
                    self.assertIn("R100", git(tree, "diff", "-M", "--name-status", cited, head))
                self.assertEqual(sd_operations.cited(tree, "origin/main", head, "Words.\n"), set())

    def test_a_revert_of_a_file_git_cannot_decode_closes_nothing(self) -> None:
        """sd:10214 class pass 7: a file that is not UTF-8 is read like any other: its revert drops the
        close, with or without its whole text in another file (class pass 12)."""
        before, fixed = b"caf\xe9 one\n", b"caf\xe9 one\ncaf\xe9 two\n"
        self.assertEqual(self.reverted_reader("topic-latin-reverted", before, fixed, b"the caller\nmore\n"), set())
        self.assertEqual(self.reverted_reader("topic-latin-moved", before, fixed, b"the caller\n" + fixed), set())

    def test_a_revert_that_restores_a_deleted_base_file_closes_nothing(self) -> None:
        """sd:10214 review: a draft deletes a base file, the cited commit adds its text under a new name, and a
        revert puts the tree back as main has it. Git pairs the new name with the restored file as a rename;
        a file that reads as before holds no moved work, so the close drops."""
        import sd_operations
        a, *_ = self.open
        tree, _ = self.committed("topic-restored-base-file")
        text = "".join(f"template line {n}\n" for n in range(20))
        self.on_main(tree, {"template.txt": text})
        git(tree, "rm", "-q", "template.txt")
        git(tree, "commit", "-q", "-m", "feat: drop the template")
        (tree / "reader.txt").write_text(text, encoding="utf-8")
        git(tree, "add", "reader.txt")
        git(tree, "commit", "-q", "-m", f"feat: the reader\n\nCloses: sd:{a}")
        cited = git(tree, "rev-parse", "HEAD")
        git(tree, "rm", "-q", "reader.txt")
        (tree / "template.txt").write_text(text, encoding="utf-8")
        git(tree, "add", "template.txt")
        git(tree, "commit", "-q", "-m", "revert: back to the template")
        head = git(tree, "rev-parse", "HEAD")
        self.assertEqual(git(tree, "diff", "--name-only", "origin/main", head), "")
        self.assertIn("R100", git(tree, "diff", "-M", "--name-status", cited, head))
        self.assertEqual(sd_operations.cited(tree, "origin/main", head, "Words.\n"), set())

    def test_a_move_back_of_a_rewritten_file_keeps_the_close(self) -> None:
        """sd:10214 class pass 5: the cited commit moves a file and rewrites it, so git sees a delete and an
        add, no rename. A revert that only moves it back keeps the rewrite: the work is read where it went."""
        import sd_operations
        a, *_ = self.open
        tree, _ = self.committed("topic-rewrite-moved-back")
        (tree / "old.txt").write_text("".join(f"draft {n}\n" for n in range(20)), encoding="utf-8")
        git(tree, "add", "old.txt")
        git(tree, "commit", "-q", "-m", "docs: the draft")
        git(tree, "rm", "-q", "old.txt")
        (tree / "new.txt").write_text("".join(f"reader {n}\n" for n in range(20)), encoding="utf-8")
        git(tree, "add", "new.txt")
        git(tree, "commit", "-q", "-m", f"feat: the reader\n\nCloses: sd:{a}")
        git(tree, "mv", "new.txt", "old.txt")
        git(tree, "commit", "-q", "-m", "revert: keep the old name")
        head = git(tree, "rev-parse", "HEAD")
        self.assertEqual(sd_operations.cited(tree, "origin/main", head, "Words.\n"), {a})

    def test_a_revert_that_swaps_two_cited_files_keeps_the_close(self) -> None:
        """sd:10214 class pass 5: a revert-titled commit swaps the names of two files the cited commit added.
        Each name holds the other's work: nothing was taken out."""
        import sd_operations
        a, *_ = self.open
        tree, _ = self.committed("topic-swapped-names")
        (tree / "one.txt").write_text("".join(f"reader {n}\n" for n in range(20)), encoding="utf-8")
        (tree / "two.txt").write_text("".join(f"writer {n}\n" for n in range(20)), encoding="utf-8")
        git(tree, "add", "one.txt", "two.txt")
        git(tree, "commit", "-q", "-m", f"feat: reader and writer\n\nCloses: sd:{a}")
        git(tree, "mv", "one.txt", "hold.txt")
        git(tree, "mv", "two.txt", "one.txt")
        git(tree, "mv", "hold.txt", "two.txt")
        git(tree, "commit", "-q", "-m", "revert: swap the names back")
        head = git(tree, "rev-parse", "HEAD")
        self.assertEqual(sd_operations.cited(tree, "origin/main", head, "Words.\n"), {a})

    def test_a_partial_revert_after_a_refactor_keeps_the_close(self) -> None:
        """sd:10214 review: a refactor moves one file's work out and a revert removes the other file. The set
        reads as the base only after the revert, but the refactor, no revert, took the first file out."""
        import sd_operations
        a, b, *_ = self.open
        tree, _ = self.committed("topic-refactor-partial-revert")
        (tree / "a.txt").write_text("draft a\n", encoding="utf-8")
        (tree / "b.txt").write_text("draft b\n", encoding="utf-8")
        git(tree, "add", "a.txt", "b.txt")
        git(tree, "commit", "-q", "-m", "docs: drafts")
        (tree / "a.txt").write_text("the reader\n", encoding="utf-8")
        (tree / "b.txt").write_text("provisional docs\n", encoding="utf-8")
        git(tree, "commit", "-q", "-am", f"feat: the reader\n\nCloses: sd:{a}")
        git(tree, "rm", "-q", "a.txt")
        (tree / "caller.txt").write_text("a caller\nthat holds the reader\nnow\n", encoding="utf-8")
        git(tree, "add", "caller.txt")
        git(tree, "commit", "-q", "-m", "refactor: fold the reader into its caller")
        git(tree, "rm", "-q", "b.txt")
        git(tree, "commit", "-q", "-m", "revert: drop the provisional docs")
        head = git(tree, "rev-parse", "HEAD")
        self.assertEqual(sd_operations.cited(tree, "origin/main", head, "Words.\n"), {a})

    def test_a_revert_of_a_file_named_like_pathspec_magic_closes_nothing(self) -> None:
        """sd:10214 review: git reads `:(unknown)x` as pathspec magic and fails; the lookup reads names
        literally, so a revert that removes such a file undid the work."""
        import sd_operations
        a, b, *_ = self.open
        tree, _ = self.committed("topic-magic-name")
        (tree / ":(unknown)x").write_text("the reader\n", encoding="utf-8")
        git(tree, "--literal-pathspecs", "add", ":(unknown)x")
        git(tree, "commit", "-q", "-m", f"feat: implement\n\nCloses: sd:{a}")
        git(tree, "--literal-pathspecs", "rm", "-q", ":(unknown)x")
        git(tree, "commit", "-q", "-m", "revert: hold the reader")
        git(tree, "commit", "-q", "--allow-empty", "-m", f"fix: the gate\n\nCloses: sd:{b}")
        head = git(tree, "rev-parse", "HEAD")
        self.assertEqual(sd_operations.cited(tree, "origin/main", head, "Words.\n"), {b})

    def test_a_merge_that_drops_a_reapplied_fix_keeps_its_close(self) -> None:
        """sd:10214 class pass 3: after a revert and a reapply, a merge whose other parent never took the work back
        takes it out itself. It is no revert, so the close stays, as for any later change that is none (sd:8373)."""
        import sd_operations
        a, b, *_ = self.open
        tree, _ = self.committed("topic-merge-drops-reapply")
        (tree / "notes.txt").write_text("notes\n", encoding="utf-8")
        git(tree, "add", "notes.txt")
        git(tree, "commit", "-q", "-m", "docs: notes")
        (tree / "work.txt").write_text("the reader\n", encoding="utf-8")
        git(tree, "add", "work.txt")
        git(tree, "commit", "-q", "-m", f"feat: implement\n\nCloses: sd:{a}")
        git(tree, "rm", "-q", "work.txt")
        git(tree, "commit", "-q", "-m", "revert: hold the reader")
        held = git(tree, "rev-parse", "HEAD")
        (tree / "work.txt").write_text("the reader\n", encoding="utf-8")
        git(tree, "add", "work.txt")
        git(tree, "commit", "-q", "-m", "feat: the reader again")
        again = git(tree, "rev-parse", "HEAD")
        git(tree, "checkout", "-q", "--detach", held)
        (tree / "other.txt").write_text("other\n", encoding="utf-8")
        git(tree, "add", "other.txt")
        git(tree, "commit", "-q", "-m", "docs: other")
        git(tree, "merge", "-q", "--no-ff", "--no-commit", again)
        (tree / "notes.txt").write_text("notes\nthe reader\n", encoding="utf-8")
        git(tree, "rm", "-q", "-f", "work.txt")
        git(tree, "add", "notes.txt")
        git(tree, "commit", "-q", "-m", "Merge the two lines")
        git(tree, "commit", "-q", "--allow-empty", "-m", f"fix: the gate\n\nCloses: sd:{b}")
        head = git(tree, "rev-parse", "HEAD")
        self.assertEqual(sd_operations.cited(tree, "origin/main", head, "Words.\n"), {a, b})
        kept = sd_lane.unreverted(tree, head, sd_lane.branch_commits(tree, "main", head, sd_lane.imported(tree, "main", head, self.environ)), "main")
        self.assertEqual(len([sha for sha, message in kept if f"sd:{a}" in message]), 1)

    def test_a_revert_of_work_put_back_after_a_plain_removal_closes_nothing_it_undid(self) -> None:
        """sd:10214 class pass 3: who undid the work is the commit the head's reading comes from. A plain removal
        a later commit put back decides nothing; the revert after it took the work out."""
        import sd_operations
        a, b, *_ = self.open
        tree, _ = self.committed("topic-restored-then-reverted")
        for subject in (f"feat: implement\n\nCloses: sd:{a}", "chore: take the reader out", "feat: the reader again",
                        "revert: hold the reader"):
            if (tree / "work.txt").exists():
                git(tree, "rm", "-q", "work.txt")
            else:
                (tree / "work.txt").write_text("the reader\n", encoding="utf-8")
                git(tree, "add", "work.txt")
            git(tree, "commit", "-q", "-m", subject)
        git(tree, "commit", "-q", "--allow-empty", "-m", f"fix: the gate\n\nCloses: sd:{b}")
        head = git(tree, "rev-parse", "HEAD")
        self.assertFalse((tree / "work.txt").exists())
        self.assertEqual(sd_operations.cited(tree, "origin/main", head, "Words.\n"), {b})
        self.body.write_text("Words.\n", encoding="utf-8")
        entry = sd_lane.enqueue_entry(tree, self.own, "fix: a slice", self.body, self.environ, claim="deliver")
        self.assertEqual(entry["closes"], [b])

    def test_an_associate_only_claim_closes_nothing_it_cites(self) -> None:
        entry = self.enqueue("Words.\n", f"fix: the slice\n\nCloses: sd:{self.open[0]}", claim="associate-only")
        self.assertEqual(entry["closes"], [])

    def bundle(self, lead: int, *members: int) -> tuple[str, list[int]]:
        """A build bundle `lead` leads with `members`, queued, and its run; its branch, the lane entry's own record
        of the bundle, and each build, the lead's first (pack sd:9222)."""
        import sd_db
        from sd_db import build
        connection = sd_db.connect(home=self.tmp)
        try:
            head, *rest = (sd_db.create_build(connection, item=item, role="author", status="queued",
                                                   lane="parallel") for item in (lead, *members))
            for ident in (head, *rest):
                connection.execute("UPDATE build SET scope = ?, parent = ? WHERE id = ?",
                                   (build.SCOPE, None if ident == head else head, ident))
            connection.execute(
                "INSERT INTO runner_run (id, build, run, repo, branch, owner, work_path, retained_path, "
                "created_at, updated_at) VALUES (?, ?, 1, ?, ?, 'fixture', '/w', '/w', ?, ?)",
                (f"run-{head}", head, str(self.repo), build.branch(head), "2026-11-17T00:00:00+00:00",
                 "2026-11-17T00:00:00+00:00"))
            connection.commit()
            return build.branch(head), [head, *rest]
        finally:
            connection.close()

    def cancel_alone(self, build: int) -> None:
        """The operator's Cancel of one bundle member, on its own."""
        import sd_db
        from sd_db import operations
        connection = sd_db.connect(home=self.tmp)
        try:
            state = operations.build_state(connection, build)
            operations.cancel_build(connection, build, expected_revision=state["revision"], who="operator")
        finally:
            connection.close()

    def cancelled_alone(self, lead: int, alone: int, *others: int) -> str:
        """A bundle `lead` leads with `alone` and `others`, `alone` cancelled on its own; its branch."""
        branch, (_, child, *_rest) = self.bundle(lead, alone, *others)
        self.cancel_alone(child)
        return branch

    def enqueue_on(self, branch: str, item: int, title: str, body: str, *subjects: str) -> dict:
        tree, _ = self.committed(branch, *subjects)
        self.body.write_text(body, encoding="utf-8")
        return sd_lane.enqueue_entry(tree, item, title, self.body, self.environ, claim="deliver")

    def test_a_member_cancelled_alone_is_no_cited_close_of_its_bundle(self) -> None:
        """Review round 4 of pack sd:9222: data, not text, keeps the member open. An older run's trailer and a
        review fix line cite it, with no `Refs:` line, and the bundle's entry still leaves it open."""
        a, b, *_ = self.open
        branch = self.cancelled_alone(self.own, a)
        entry = self.enqueue_on(branch, self.own, "fix: a slice",
                                f"## Summary\n\nWords.\n\nLane review fix, pack sd:{a}: x.\n",
                                f"fix(lane): the slice\n\nCloses: sd:{a}\nCloses: sd:{b}")
        self.assertEqual(entry["closes"], [b])

    def test_a_member_cancelled_alone_is_not_demanded_by_title_or_summary(self) -> None:
        """Review round 4 of pack sd:9222: a retry reverted the closing commit, yet the title and a Summary
        heading still name the member; the bundle's entry queues without it."""
        a = self.open[0]
        branch = self.cancelled_alone(self.own, a)
        entry = self.enqueue_on(branch, self.own, f"fix: sd:{self.own} and sd:{a}",
                                f"## Summary\n\n- pack sd:{self.own}: the lead\n- pack sd:{a}: the member\n",
                                f"fix(lane): the slice\n\nCloses: sd:{self.own}")
        self.assertEqual((entry["status"], entry["closes"]), ("pending", []))

    def test_a_retry_that_skips_the_lead_still_leaves_the_lone_member_open(self) -> None:
        """Review round 5 of pack sd:9222: a retry that delivers no lead (no trailer, or a question holds it)
        enqueues under a member. The bundle is the entry's branch, not its item: the sibling cancelled alone is
        neither closed by an old trailer nor demanded by the title."""
        a, *_, lead = self.open
        branch = self.cancelled_alone(lead, a, self.own)
        entry = self.enqueue_on(branch, self.own, f"fix: sd:{self.own} and sd:{a}", "## Summary\n\nWords.\n",
                                f"fix(lane): the slice\n\nCloses: sd:{self.own}\nCloses: sd:{a}")
        self.assertEqual((entry["status"], entry["closes"]), ("pending", []))

    def test_a_fresh_build_of_the_lone_member_keeps_it_open_on_the_old_bundle(self) -> None:
        """Review round 5 of pack sd:9222: the operator presses the detached member again while the old bundle
        retries. Its newer build does not hide the cancel from the old bundle's entry."""
        import sd_db
        from sd_db import build
        a = self.open[0]
        branch = self.cancelled_alone(self.own, a)
        connection = sd_db.connect(home=self.tmp)
        try:
            fresh = sd_db.create_build(connection, item=a, role="author", status="queued", lane="parallel")
            connection.execute("UPDATE build SET scope = ? WHERE id = ?", (build.SCOPE, fresh))
            connection.commit()
        finally:
            connection.close()
        entry = self.enqueue_on(branch, self.own, "fix: a slice", "## Summary\n\nWords.\n",
                                f"fix(lane): the slice\n\nCloses: sd:{self.own}\nCloses: sd:{a}")
        self.assertEqual(entry["closes"], [])

    def test_enqueue_refuses_a_member_cancelled_alone_as_its_item_or_an_extra_item(self) -> None:
        """Review round 6 of pack sd:9222: an entry on the bundle's branch may not claim, or name with --item,
        a member the operator cancelled on its own; the refusal names it and queues nothing."""
        a, b, *_ = self.open
        branch = self.cancelled_alone(self.own, a)
        tree, _ = self.committed(branch, f"fix(lane): the slice\n\nCloses: sd:{self.own}")
        self.body.write_text("## Summary\n\nWords.\n", encoding="utf-8")
        for item, closes in ((a, ()), (self.own, (b, a))):
            with self.subTest(item=item):
                with self.assertRaises(sd_lane.LaneError) as refused:
                    sd_lane.enqueue_entry(tree, item, "fix: a slice", self.body, self.environ, claim="deliver",
                                          closes=closes)
                self.assertEqual(refused.exception.code, "member_cancelled_alone")
                self.assertIn(f"sd:{a} was cancelled on its own", str(refused.exception))
        self.assertEqual(self.rows(), [])

    def test_a_dropped_citation_of_a_lone_member_is_listed_in_the_body(self) -> None:
        """Review round 6 of pack sd:9222: the citation the bundle's entry leaves open is visible, on the entry
        and in the body a reader sees."""
        a, b, *_ = self.open
        branch = self.cancelled_alone(self.own, a)
        entry = self.enqueue_on(branch, self.own, "fix: a slice", "## Summary\n\nWords.\n",
                                f"fix(lane): the slice\n\nCloses: sd:{a}\nCloses: sd:{b}")
        self.assertEqual((entry["closes"], entry["left_open"]), ([b], [a]))
        self.assertIn(f"## Left open\n\n- sd:{a}: cancelled on its own out of this build\n", entry["body"])

    def test_retry_refuses_a_saved_close_of_a_member_cancelled_since(self) -> None:
        """Review round 6 of pack sd:9222: retry copied the saved closes and citations, so a member cancelled on
        its own after the enqueue still closed. It refuses, naming the member: enqueue again reads it afresh."""
        a = self.open[0]
        branch, (_, child) = self.bundle(self.own, a)
        entry = self.enqueue_on(branch, self.own, "fix: a slice", "## Summary\n\nWords.\n",
                                f"fix(lane): the slice\n\nCloses: sd:{self.own}\nCloses: sd:{a}")
        self.assertEqual(entry["closes"], [a])
        self.answers[(self.own, "prepare")] = {"ok": False, "phase": "review_blocked", "error": "a finding"}
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.cancel_alone(child)
        before = len(self.entries())
        with self.assertRaises(sd_lane.LaneError) as refused:
            sd_lane.retry(self.repo, self.own, self.environ)
        self.assertEqual(refused.exception.code, "member_cancelled_alone")
        self.assertIn(f"sd:{a} was cancelled on its own", str(refused.exception))
        self.assertEqual(len(self.entries()), before)

    def test_the_runner_stops_an_entry_whose_member_was_cancelled_after_enqueue(self) -> None:
        """Review round 7 of pack sd:9222: the runner passed the saved closes to prepare and merge unchecked, so a
        member cancelled after the enqueue still closed. It checks again before prepare and before merge; the entry
        fails `member_cancelled_alone`, naming the member, and nothing closes it."""
        for when in ("before the run", "during prepare"):
            with self.subTest(when=when):
                a = self.open[0] if when == "before the run" else self.open[1]
                branch, (_, child) = self.bundle(self.own, a)
                entry = self.enqueue_on(branch, self.own, "fix: a slice", "## Summary\n\nWords.\n",
                                        f"fix(lane): the slice\n\nCloses: sd:{self.own}\nCloses: sd:{a}")
                self.assertEqual(entry["closes"], [a])
                self.calls.clear()

                def cancel_in_prepare(argv: list[str], log: pathlib.Path, child: int = child) -> dict:
                    if "prepare" in argv[2:4]:
                        self.cancel_alone(child)
                    return self.ship(argv, log)
                if when == "before the run":
                    self.cancel_alone(child)
                sd_lane.run_lane(self.repo, self.environ, cancel_in_prepare)
                ended = self.entries()[-1]
                self.assertEqual((ended["status"], ended["code"]), ("failed", "member_cancelled_alone"), ended)
                self.assertIn(f"sd:{a} was cancelled on its own", ended["reason"])
                self.assertNotIn("merge", [call[2] for call in self.calls])
                self.assertEqual("prepare" in [call[2] for call in self.calls], when == "during prepare")

    def test_a_body_that_leaves_a_fence_or_comment_open_is_refused_before_a_section_goes_in_it(self) -> None:
        """Review round 8 of pack sd:9222: `## Closed by citation` and `## Left open` went after the body, so an
        unclosed fence or HTML comment in it hid them from a reader. Both refuse the same way; nothing is queued."""
        a, b, *_ = self.open
        for opened in ("```\nsome code\n", "<!-- a note\n"):
            for cites, section in ((f"Closes: sd:{b}", "Closed by citation"), (f"Closes: sd:{a}", "Left open")):
                with self.subTest(opened=opened, section=section):
                    branch = self.cancelled_alone(self.own, a)  # a fresh bundle, so a fresh branch and worktree
                    with self.assertRaises(sd_lane.LaneError) as refused:
                        self.enqueue_on(branch, self.own, "fix: a slice", f"## Summary\n\nWords.\n\n{opened}",
                                        f"fix(lane): the slice\n\n{cites}")
                    self.assertEqual(refused.exception.code, "body_block_open")
                    self.assertIn(section, str(refused.exception))
        self.assertEqual(self.rows(), [])

    def test_a_member_cancelled_alone_still_closes_on_another_branch(self) -> None:
        """Evidence: the exclusion holds for the entry of the member's own bundle only, read from its branch.
        An entry on another branch that delivers it, even the same item's, closes it as before."""
        a = self.open[0]
        self.cancelled_alone(self.own, a)
        entry = self.enqueue("## Summary\n\nWords.\n", f"fix(lane): the slice\n\nCloses: sd:{a}")
        self.assertEqual(entry["closes"], [a])

    def test_a_failed_hub_read_queues_and_pushes_nothing(self) -> None:
        """Failures: the cited items' read did not answer; that is no "nothing to close"."""
        unanswered = patch_family(sd_lane, "cited_closes", side_effect=sqlite3.OperationalError("disk I/O error"))
        with unanswered, self.assertRaises(sd_lane.LaneError) as refused:
            self.enqueue("Words.\n", f"fix: the slice\n\nCloses: sd:{self.open[0]}")
        self.assertEqual((refused.exception.code, self.rows(), "push" in self.git_verbs),
                         (sd_lane.HUB_UNAVAILABLE, [], False))


class CommitConvention(SharedQueue):
    """sd:6715, run 210 blocker: enqueue applies the repository's declared `commit_convention` to the title
    and each branch commit, before anything is pushed or queued. A lane merge commit is exempt."""

    CONVENTION = {"types": ["feat", "fix", "doc"], "aliases": {"docs": "doc"}, "body": "required",
                  "footer": r"^Ref: LOG-\d+$"}

    def declare(self, convention: dict) -> None:
        import sd_db
        from sd_db.repos import set_declaration
        self.register_items(0)
        connection = sd_db.connect(home=self.tmp)
        try:
            set_declaration(connection, str(self.repo), "policy", {"mode": "org", "commit_convention": convention})
        finally:
            connection.close()

    def enqueue(self, tree: pathlib.Path, title: str, item: int = 1) -> dict:
        return sd_lane.enqueue_entry(tree, item, title, self.body, self.environ, claim="deliver")

    def test_a_commit_the_convention_refuses_is_named_before_any_push(self) -> None:
        self.declare(self.CONVENTION)
        tree, [bare, alias, _] = self.committed(
            "topic", "fix: no body", "docs: words\n\nWhy.\n\nRef: LOG-1", "fix: good\n\nWhy.\n\nRef: LOG-2")
        with self.assertRaises(sd_lane.LaneError) as refused:
            self.enqueue(tree, "chore: the slice")
        self.assertEqual((refused.exception.code, self.rows(), "push" in self.git_verbs, self.remote_tip("topic")),
                         ("commit_convention", [], False, None))
        message = str(refused.exception)
        self.assertIn("the title: type 'chore' is not one of feat, fix, doc", message)
        self.assertIn(f"commit {bare[:12]}: no footer line matches", message)
        self.assertIn(f"commit {alias[:12]}: reword its subject to 'doc: words'", message)

    def test_conforming_commits_and_a_lane_merge_are_queued(self) -> None:
        self.declare(self.CONVENTION)
        tree, _ = self.committed("topic", "fix: good\n\nWhy.\n\nRef: LOG-2")
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "main moves")
        git(self.repo, "push", "-q", "origin", "main")
        git(tree, "merge", "-q", "--no-ff", "-m", "chore: merge origin/main", "origin/main")
        entry = self.enqueue(tree, "docs: the slice")
        self.assertEqual(entry["status"], "pending")

    def test_a_required_trailer_names_the_items_jira_key_and_the_commits_author(self) -> None:
        """sd:11436: `Ref: {jira}` takes the enqueued item's key, not any key, and `Signed-off-by: {author}` the
        commit's own git author, not anyone's."""
        import sd_db
        self.declare({"trailers": ["Ref: {jira}", "Signed-off-by: {author}"]})
        connection = sd_db.connect(home=self.tmp)
        try:
            item = sd_db.create_item(connection, kind="task", title="keyed", status="in_progress", repo=str(self.repo))
            connection.execute("UPDATE item SET external_id = 'jira:LOG-12' WHERE id = ?", (item,))
            connection.commit()
        finally:
            connection.close()
        me = "Signed-off-by: t <t@example.test>"
        tree, [other_key, other_author] = self.committed(
            "topic", f"fix: one\n\nWhy.\n\nRef: OTHER-88\n{me}",
            "fix: two\n\nWhy.\n\nRef: LOG-12\nSigned-off-by: Someone <someone@example.test>")
        with self.assertRaises(sd_lane.LaneError) as refused:
            self.enqueue(tree, "fix: the slice", item=item)
        self.assertEqual((refused.exception.code, self.rows()), ("commit_convention", []))
        message = str(refused.exception)
        self.assertIn(f"commit {other_key[:12]}: no trailer matches Ref: {{jira}} (jira: LOG-12)", message)
        self.assertIn(f"commit {other_author[:12]}: no trailer matches Signed-off-by: {{author}} "
                      "(author: t <t@example.test>)", message)
        good, _ = self.committed("good", f"fix: one\n\nWhy.\n\nRef: LOG-12\n{me}")
        self.assertEqual(self.enqueue(good, "fix: the slice", item=item)["status"], "pending")

    def test_a_required_jira_trailer_takes_a_key_of_any_item_the_entry_closes(self) -> None:
        """sd:11436 review: enqueue reads the bundle, the item and each it closes, as sd-ship prepare and merge
        do; a commit citing the second item's key is queued, a key of no bundle item refused."""
        import sd_db
        self.declare({"trailers": ["Ref: {jira}"]})
        connection = sd_db.connect(home=self.tmp)
        try:
            first, second = (sd_db.create_item(connection, kind="task", title=f"keyed {n}", status="in_progress",
                                               repo=str(self.repo)) for n in (1, 2))
            for item, key in ((first, "LOG-1"), (second, "LOG-2")):
                connection.execute("UPDATE item SET external_id = ? WHERE id = ?", (f"jira:{key}", item))
            connection.commit()
        finally:
            connection.close()
        stray, _ = self.committed("stray", "fix: one\n\nWhy.\n\nRef: LOG-3")
        with self.assertRaises(sd_lane.LaneError) as refused:
            sd_lane.enqueue_entry(stray, first, "fix: the slice", self.body, self.environ, claim="deliver",
                                  closes=(second,))
        self.assertIn("(jira: LOG-1, LOG-2)", str(refused.exception))
        tree, _ = self.committed("topic", "fix: one\n\nWhy.\n\nRef: LOG-2")
        entry = sd_lane.enqueue_entry(tree, first, "fix: the slice", self.body, self.environ, claim="deliver",
                                      closes=(second,))
        self.assertEqual(entry["status"], "pending")

    def test_no_declared_convention_changes_nothing(self) -> None:
        tree, _ = self.committed("topic", "chore: no body")
        self.assertEqual(self.enqueue(tree, "chore: the slice")["status"], "pending")

    def preset(self, owner: str, value: dict | None) -> None:
        import json

        import sd_db
        from sd_db.writes import set_setting
        connection = sd_db.connect(home=self.tmp)
        try:
            set_setting(connection, f"policy.owner.{owner}", None if value is None else json.dumps(value))
        finally:
            connection.close()

    def test_an_owner_preset_refuses_a_type_it_does_not_list(self) -> None:
        """sd:11308 slice 1: the owner's preset row holds the convention; a
        repository with no policy of its own takes it, and the refusal lists
        the allowed types."""
        self.register_items(0)
        self.preset("example", {"commit_convention": {
            "types": ["feat", "fix", "doc", "chore", "pkg", "svc"]}})
        tree, [docs] = self.committed("topic", "docs: x")
        with self.assertRaises(sd_lane.LaneError) as refused:
            self.enqueue(tree, "fix: the slice")
        self.assertEqual((refused.exception.code, self.rows(), "push" in self.git_verbs),
                         ("commit_convention", [], False))
        self.assertIn(f"commit {docs[:12]}: type 'docs' is not one of feat, fix, doc, chore, pkg, svc",
                      str(refused.exception))

    def test_a_repository_policy_overrides_its_owner_preset_key_by_key(self) -> None:
        self.preset("example", {"commit_convention": {"types": ["feat"], "body": "required"}})
        self.declare({"types": ["feat", "docs"]})
        tree, _ = self.committed("topic", "docs: x\n\nWhy.")
        self.assertEqual(self.enqueue(tree, "docs: the slice")["status"], "pending")
        tree, [bare] = self.committed("other", "docs: y")
        with self.assertRaises(sd_lane.LaneError) as refused:
            self.enqueue(tree, "docs: the other", 2)
        self.assertIn(f"commit {bare[:12]}: the convention requires a body", str(refused.exception))

    def test_a_required_trailer_is_not_asked_of_the_title(self) -> None:
        """sd:11308 review: the title check dropped `footer` and `body`
        but kept `trailers`, so every title failed under a Ref trailer."""
        self.declare({"trailers": ["Ref: {jira}"]})
        tree, _ = self.committed("topic", "fix: good\n\nRef: LOG-2")
        self.assertEqual(self.enqueue(tree, "fix: the slice")["status"], "pending")

    def test_a_trailer_in_prose_does_not_meet_a_required_trailer(self) -> None:
        """sd:11308 lead review, at enqueue: git reads a mixed last
        paragraph as no trailer block, so its `Ref:` line is prose."""
        self.declare({"trailers": ["Ref: {jira}"]})
        tree, [prose] = self.committed("topic", "fix: retry\n\nExplain the retry.\nIt keeps the request.\nRef: LOG-12")
        with self.assertRaises(sd_lane.LaneError) as refused:
            self.enqueue(tree, "fix: the slice")
        self.assertEqual((refused.exception.code, self.rows()), ("commit_convention", []))
        self.assertIn(f"commit {prose[:12]}: no trailer matches Ref: {{jira}}", str(refused.exception))

    def test_an_imported_history_is_not_held_to_the_convention(self) -> None:
        """pack sd:11941: another repository's history, imported whole, was not written to
        this repository's convention; the branch's own commits are."""
        self.declare(self.CONVENTION)
        tree, _ = self.committed("topic", "fix: good\n\nWhy.\n\nRef: LOG-2")
        fetched_history(self.tmp, tree, "Add notes", "wip")
        git(tree, "merge", "-q", "--no-ff", "--allow-unrelated-histories", "-m", "feat: import", "FETCH_HEAD")
        self.assertEqual(self.enqueue(tree, "feat: import the poc")["status"], "pending")

    def test_a_sign_off_does_not_stand_for_a_required_footer(self) -> None:
        """sd:11308 review round 3, at enqueue: the footer and a trailer
        template are each required; one does not answer for the other."""
        self.declare({"footer": r"^Ref: LOG-\d+$", "trailers": ["Signed-off-by: {author}"]})
        tree, [bare] = self.committed("topic", "fix: x\n\nSigned-off-by: Operator <operator@example.test>")
        with self.assertRaises(sd_lane.LaneError) as refused:
            self.enqueue(tree, "fix: the slice")
        self.assertEqual((refused.exception.code, self.rows()), ("commit_convention", []))
        self.assertIn(f"commit {bare[:12]}: no footer line matches", str(refused.exception))

    def test_a_preset_holds_only_keys_every_reader_takes_from_it(self) -> None:
        """sd:11308 review: prepare and merge read ci, merge and the other
        policy keys from the row, not the preset, so a preset `ci: local`
        changed enqueue's view and not the gate's. sd:12018 routes the
        library's readers of issues, issues_scope, merge_method and
        runtime_data through the preset; ci, merge, mode and review stay
        row settings their raw readers take from the row alone."""
        self.register_items(0)
        for number, (key, value) in enumerate((("issues", "read"), ("issues_scope", "mine"),
                                               ("merge_method", "rebase"), ("runtime_data", ["x/*"]),
                                               ("test", {"setup": "make db"})), start=1):
            with self.subTest(key=key):
                self.preset("example", {key: value})
                tree, _ = self.committed(f"taken-{key}", "chore: no body")
                self.assertEqual(self.enqueue(tree, "chore: the slice", number)["status"], "pending")
        for key, value in (("ci", {"provider": "local"}), ("merge", "ask"), ("mode", "org"),
                           ("review", {"human": 1})):
            with self.subTest(key=key):
                self.preset("example", {key: value})
                tree, _ = self.committed(f"topic-{key}", "chore: no body")
                queued = self.rows()
                with self.assertRaises(sd_lane.LaneError) as refused:
                    self.enqueue(tree, "chore: the slice", 9)
                self.assertEqual((refused.exception.code, self.rows()), (sd_lane.HUB_UNAVAILABLE, queued))
                self.assertIn(f"policy.owner.example holds {key}", str(refused.exception))

    def contribute(self, contribution: dict) -> None:
        import sd_db
        from sd_db.repos import set_declaration
        self.register_items(0)
        connection = sd_db.connect(home=self.tmp)
        try:
            set_declaration(connection, str(self.repo), "policy", {"contribution": contribution})
        finally:
            connection.close()

    def test_a_contribution_policy_refuses_before_the_lane_pushes(self) -> None:
        """sd:12016 review: enqueue pushed the branch to origin, and only prepare read the
        contribution policy, so a fork-only, issue-first or template rule was met after the push."""
        template = "## Summary\n\n## Test plan\n"
        cases = (({"via": "fork"}, "fork_unsupported"), ({"issue_first": True}, "issue_first"),
                 ({"pr_template": ".github/pull_request_template.md"}, "pr_template"),
                 ({"pr_template": ".github/absent.md"}, "pr_template"))
        for number, (contribution, code) in enumerate(cases):
            with self.subTest(contribution=contribution):
                self.contribute(contribution)
                tree, _ = self.committed(f"topic-{number}", "fix: x")
                (tree / ".github").mkdir(exist_ok=True)
                (tree / ".github/pull_request_template.md").write_text(template, encoding="utf-8")
                git(tree, "add", ".github")
                git(tree, "commit", "-q", "-m", "chore: template")
                self.body.write_text("## Summary\n\nWords.\n", encoding="utf-8")
                self.git_verbs.clear()
                with self.assertRaises(sd_lane.LaneError) as refused:
                    self.enqueue(tree, "fix: the slice")
                self.assertEqual((refused.exception.code, self.rows(), "push" in self.git_verbs),
                                 (code, [], False))
        self.contribute({"pr_template": ".github/pull_request_template.md"})
        self.body.write_text("## Summary\n\nWords.\n\n## Test plan\n\nRan.\n", encoding="utf-8")
        self.assertEqual(self.enqueue(tree, "fix: the slice")["status"], "pending")

    def test_another_owners_preset_and_an_unreadable_one(self) -> None:
        self.register_items(0)
        self.preset("other_org", {"commit_convention": {"types": ["feat"]}})
        tree, _ = self.committed("topic", "chore: no body")
        self.assertEqual(self.enqueue(tree, "chore: the slice")["status"], "pending")
        self.preset("example", {"commit_convention": {"types": "feat"}})
        tree, _ = self.committed("other", "chore: no body")
        with self.assertRaises(sd_lane.LaneError) as refused:
            self.enqueue(tree, "chore: the other", 2)
        self.assertEqual((refused.exception.code, len(self.rows())), (sd_lane.HUB_UNAVAILABLE, 1))
        self.assertIn("policy.owner.example", str(refused.exception))


class LineLimits(SharedQueue):
    """sd:5793: enqueue refuses a title over 63 characters, or a body or commit line over 72.

    Some repositories lint every commit line at 72; the squash subject is
    the title and ` (#NNNNN)`. The refusal names each line before anything
    is pushed or queued.
    """

    def refused(self, tree: pathlib.Path, title: str) -> sd_lane.LaneError:
        with self.assertRaises(sd_lane.LaneError) as refused:
            sd_lane.enqueue_entry(tree, 1, title, self.body, self.environ, claim="deliver")
        self.assertEqual((self.rows(), "push" in self.git_verbs, self.remote_tip(tree.name)), ([], False, None))
        return refused.exception

    def test_long_title_body_and_commit_lines_are_named_before_any_push(self) -> None:
        tree, [first, _] = self.committed("topic", "s" * 73 + "\n\n" + "w" * 72 + "\n" + "b" * 80, "fine")
        self.body.write_text("## Summary\n\n" + "x" * 75 + "\n", encoding="utf-8")
        refused = self.refused(tree, "t" * 64)
        self.assertEqual(refused.code, "line_too_long")
        self.assertIn(f"the title is 64 characters (limit 63); body line 3 is 75 characters (limit 72); "
                      f"commit {first[:12]} line 1 is 73 characters (limit 72); "
                      f"commit {first[:12]} line 4 is 80 characters (limit 72); nothing was queued", str(refused))

    def test_an_agent_attribution_line_is_refused_before_any_push(self) -> None:
        """sd:11282: the operator's no-attribution rule, held by enqueue in every repository."""
        tree, [first] = self.committed("topic", "fix: x\n\nCo-Authored-By: Claude <noreply@anthropic.com>")
        refused = self.refused(tree, "fix: x")
        self.assertEqual(refused.code, "attribution_line")
        self.assertIn(f"commit {first[:12]} line 3", str(refused))

    def test_a_long_comment_line_git_kept_is_refused(self) -> None:
        """pack sd:10220: under -m git keeps a `#` line; the commit-msg hook cannot tell, so this check does."""
        tree, [head] = self.committed("topic", "fix: a subject\n\n# " + "k" * 75)
        self.assertIn(f"commit {head[:12]} line 3 is 77 characters (limit 72)", str(self.refused(tree, "fix: a title")))

    def test_lines_at_the_limit_a_fence_and_a_bare_url_are_queued(self) -> None:
        url = "https://example.test/" + "p" * 80
        tree, _ = self.committed("topic", "s" * 72 + "\n\n" + url + "\n\n```\n" + "c" * 90 + "\n```")
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "main moves")
        git(self.repo, "push", "-q", "origin", "main")
        git(tree, "merge", "-q", "--no-ff", "-m", "m" * 72, "origin/main")
        self.body.write_text("b" * 72 + f"\n{url}\n~~~\n" + "c" * 90 + "\n", encoding="utf-8")
        entry = sd_lane.enqueue_entry(tree, 1, "fix: " + "t" * 58, self.body, self.environ, claim="deliver")
        self.assertEqual((entry["status"], self.remote_tip("topic")), ("pending", entry["expected_head"]))

    DEPENDABOT = "build(deps): bump example from 1.0 to 1.1\n\n" + "r" * 140

    def test_a_dependabot_commit_is_exempt(self) -> None:
        """sd:8191: a Dependabot body runs to 140 and the branch cannot be rewritten."""
        tree = self.worktree("topic")
        git(tree, "commit", "-q", "--allow-empty", "-m", self.DEPENDABOT,
            "--author", "dependabot[bot] <49699333+dependabot[bot]@users.noreply.github.com>")
        entry = sd_lane.enqueue_entry(tree, 1, "chore: bump example", self.body, self.environ, claim="deliver")
        self.assertEqual(entry["status"], "pending")

    def test_the_same_lines_from_another_author_are_refused(self) -> None:
        tree, [head] = self.committed("topic", self.DEPENDABOT)
        self.assertIn(f"commit {head[:12]} line 3 is 140 characters", str(self.refused(tree, "t")))

    def test_a_merge_commit_is_a_branch_commit_too(self) -> None:
        """Codex review: `--no-merges` let a 90-character merge subject through; only two exemptions exist."""
        tree, _ = self.committed("topic", "fine")
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "main moves")
        git(self.repo, "push", "-q", "origin", "main")
        git(tree, "merge", "-q", "--no-ff", "-m", "m" * 90, "origin/main")
        merge = git(tree, "rev-parse", "HEAD")
        refused = self.refused(tree, "t")
        self.assertIn(f"commit {merge[:12]} line 1 is 90 characters (limit 72)", str(refused))

    IMPORTED = ("feat: poc start\n\n" + "i" * 415, "Add notes\n\nCo-Authored-By: Claude <noreply@anthropic.com>")

    def imported_history(self, tree: pathlib.Path, *messages: str) -> str:
        """Another repository's `main`, holding `messages`, fetched into `tree`; its tip (pack sd:11941)."""
        return fetched_history(self.tmp, tree, *messages)

    def import_into(self, tree: pathlib.Path, subject: str = "feat: import poc") -> str:
        tip = self.imported_history(tree, *self.IMPORTED)
        git(tree, "merge", "-q", "--no-ff", "--allow-unrelated-histories", "-m", subject, "FETCH_HEAD")
        return tip

    def test_an_imported_unrelated_history_is_not_the_branchs(self) -> None:
        """pack sd:11941: a `git subtree add` of another repository with its history. Its
        commits were written and published there: their lines, titles and trailers are
        not the branch's. The import's own merge commit stays checked."""
        tree, _ = self.committed("topic", "fix: own work")
        self.import_into(tree)
        entry = sd_lane.enqueue_entry(tree, 1, "feat: import poc", self.body, self.environ, claim="deliver")
        self.assertEqual(entry["status"], "pending")

    def declare_method(self, method: str) -> None:
        import sd_db
        from sd_db.repos import set_declaration
        self.register_items(0)
        connection = sd_db.connect(home=self.tmp)
        try:
            set_declaration(connection, str(self.repo), "policy", {"merge_method": method})
        finally:
            connection.close()

    def test_a_rebase_repo_checks_an_imported_history_too(self) -> None:
        """Lead review round 4: rebase replays every commit onto the base, the imported
        ones too, so they stay checked as at base."""
        self.declare_method("rebase")
        tree, _ = self.committed("topic", "fix: own work")
        self.import_into(tree)
        self.assertIn("line 3 is 415 characters", str(self.refused(tree, "feat: import poc")))

    def test_a_merge_repo_keeps_an_imported_history_unchecked(self) -> None:
        """Merge keeps the imported commits as written; squash, the default, drops them."""
        self.declare_method("merge")
        tree, _ = self.committed("topic", "fix: own work")
        self.import_into(tree)
        entry = sd_lane.enqueue_entry(tree, 1, "feat: import poc", self.body, self.environ, claim="deliver")
        self.assertEqual(entry["status"], "pending")

    def test_the_branchs_own_lines_around_an_import_are_still_refused(self) -> None:
        tree, [own] = self.committed("topic", "fix: own\n\n" + "o" * 80)
        tip = self.import_into(tree, "m" * 90)
        merge = git(tree, "rev-parse", "HEAD")
        refused = str(self.refused(tree, "feat: import poc"))
        self.assertIn(f"commit {own[:12]} line 3 is 80 characters", refused)
        self.assertIn(f"commit {merge[:12]} line 1 is 90 characters", refused)
        self.assertNotIn(tip[:12], refused)
        self.assertNotIn("is 415 characters", refused)

    def test_the_branchs_own_attribution_line_around_an_import_is_still_refused(self) -> None:
        """pack sd:11941 lead ruling: only the imported commits skip the attribution check;
        an own commit and the import's merge commit keep it."""
        tree, [own] = self.committed("topic", "fix: own\n\nCo-Authored-By: Claude <noreply@anthropic.com>")
        tip = self.imported_history(tree, "feat: poc start", "Add notes\n\nClaude-Session: https://example.test/s")
        git(tree, "merge", "-q", "--no-ff", "--allow-unrelated-histories", "-m",
            "feat: import poc\n\nClaude-Session: https://example.test/m", "FETCH_HEAD")
        merge = git(tree, "rev-parse", "HEAD")
        refused = self.refused(tree, "feat: import poc")
        self.assertEqual(refused.code, "attribution_line")
        self.assertIn(f"commit {own[:12]} line 3", str(refused))
        self.assertIn(f"commit {merge[:12]} line 3", str(refused))
        self.assertNotIn(tip[:12], str(refused))

    def test_a_merged_branch_sharing_history_is_still_checked(self) -> None:
        """A later parent with a common ancestor, as another build branch, imports nothing."""
        _, [long] = self.committed("side", "fix: side\n\n" + "s" * 80)
        tree, _ = self.committed("topic", "fix: own")
        git(tree, "merge", "-q", "--no-ff", "-m", "chore: merge side", "side")
        self.assertIn(f"commit {long[:12]} line 3 is 80 characters", str(self.refused(tree, "fix: t")))

    def test_a_shallow_clone_imports_nothing(self) -> None:
        """Failures: a shallow clone's cut history reads as unrelated; every commit stays checked."""
        tree, _ = self.committed("topic", "fix: own")
        self.import_into(tree)
        real = sd_lane.lane_git

        def shallow(root: pathlib.Path, *args: str) -> str | None:
            return "true" if args == ("rev-parse", "--is-shallow-repository") else real(root, *args)
        with patch_family(sd_lane, "lane_git", shallow):
            self.assertIn("is 415 characters", str(self.refused(tree, "feat: import poc")))

    def test_an_unknown_merge_base_imports_nothing(self) -> None:
        """Failures: a merge-base read that fails is no answer that the histories are unrelated."""
        tree, _ = self.committed("topic", "fix: own")
        self.import_into(tree)
        real = sd_lane.publish_git

        def failing(root: pathlib.Path, *args: str) -> subprocess.CompletedProcess | None:
            return None if args[0] == "merge-base" else real(root, *args)
        with patch_family(sd_lane, "publish_git", failing):
            self.assertIn("is 415 characters", str(self.refused(tree, "feat: import poc")))

    def test_commits_main_already_has_are_not_the_branchs(self) -> None:
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "m" * 90)
        git(self.repo, "push", "-q", "origin", "main")
        tree, _ = self.committed("topic", "fine")
        self.assertEqual(sd_lane.enqueue_entry(tree, 1, "fix: t", self.body, self.environ, claim="deliver")["status"],
                         "pending")

    def test_an_unreadable_branch_range_is_unknown_and_queues_nothing(self) -> None:
        """Failures: a branch range git cannot read is no pass. Enqueue fetches `origin/main` first
        (sd:12837), so a deleted local ref no longer stands for the unreadable range."""
        tree, _ = self.committed("topic", "fine")
        real = sd_lane.lane_git
        with patch_family(sd_lane, "lane_git",
                               lambda root, *args: None if args[0] == "log" else real(root, *args)):
            self.assertEqual(self.refused(tree, "t").code, sd_lane.PUBLISH_UNKNOWN)

    def test_an_entry_already_queued_is_not_checked_again(self) -> None:
        """Older state: an entry queued before the limit retries with its long title and body."""
        tree, _ = self.committed("topic", "fine")
        sd_lane.enqueue_entry(tree, 1, "fix: t", self.body, self.environ, claim="deliver")
        sd_lane.update(self.store(), lambda rows: rows[0].update(status="failed", title="t" * 80, body="b" * 80))
        self.assertEqual(sd_lane.retry(self.repo, 1, self.environ)["title"], "t" * 80)


class ConventionalTitles(SharedQueue):
    """sd:6059: enqueue refuses a title that is not a Conventional Commits header, before any push.

    The title is the squash subject, and semantic-release counts only such
    subjects (operator ruling 2026-10-24).
    """

    def test_a_plain_title_is_refused_before_any_push(self) -> None:
        tree, _ = self.committed("topic", "fine")
        for title in ("Lane retry refuses a moved head", "Fix: capital type", "fix:no space", "wip: draft"):
            with self.subTest(title=title), self.assertRaises(sd_lane.LaneError) as refused:
                sd_lane.enqueue_entry(tree, 1, title, self.body, self.environ, claim="deliver")
            self.assertEqual(refused.exception.code, "title_not_conventional")
            self.assertIn(f'the title "{title}" is not a Conventional Commits header', str(refused.exception))
        self.assertEqual((self.rows(), "push" in self.git_verbs, self.remote_tip("topic")), ([], False, None))

    def test_a_conventional_title_is_queued(self) -> None:
        for number, title in enumerate(("fix(lane): retry refuses a moved head", "feat!: drop a verb",
                                        "chore: bump the pin"), start=1):
            tree, _ = self.committed(f"topic-{number}", "fine")
            with self.subTest(title=title):
                entry = sd_lane.enqueue_entry(tree, number, title, self.body, self.environ, claim="deliver")
                self.assertEqual((entry["status"], entry["title"]), ("pending", title))

    def test_an_entry_queued_before_the_rule_retries_with_its_title(self) -> None:
        """Older state: retry does not check the title again, as it does not check line lengths."""
        tree, _ = self.committed("topic", "fine")
        sd_lane.enqueue_entry(tree, 1, "fix: one", self.body, self.environ, claim="deliver")
        sd_lane.update(self.store(), lambda rows: rows[0].update(status="failed", title="Lane fix"))
        self.assertEqual(sd_lane.retry(self.repo, 1, self.environ)["title"], "Lane fix")


class ClaimAndLease(SharedQueue):
    def test_a_claim_that_lands_with_its_answer_lost_is_put_back_by_the_next_run(self) -> None:
        """Failure table, claim: the hub fails after the claim landed; no step starts, and reclaim puts it back."""
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        real = sd_lane.on_hub

        def claim_lands_then_hub_goes(queue: sd_lane.Queue, work: Any, **options: Any) -> Any:
            answer = real(queue, work, **options)
            if any(body["status"] == "running" for _, body in self.rows()):
                raise sd_lane.LaneError("the session dropped", code=sd_lane.HUB_UNAVAILABLE)
            return answer
        with patch_family(sd_lane, "on_hub", claim_lands_then_hub_goes):
            answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertIn("session dropped", answer["stopped"])
        self.assertEqual((self.calls, self.entries()[0]["status"]), ([], "running"))
        self.make_dead()
        answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual([row["status"] for row in answer["reclaimed"]], ["pending"])
        self.assertEqual([(row["item"], row["status"]) for row in self.entries()], [(1, "merged")])

    def test_a_move_between_the_host_read_and_the_claim_claims_nothing(self) -> None:
        """Failure table, claim: the lane moved after the runner's last read; the claim reads the host itself."""
        self.repo_row()
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        settle = sd_lane.settle_checkout

        def then_moved(root: pathlib.Path, queue: sd_lane.Queue) -> dict:
            self.repo_row("build-2")
            return settle(root, queue)
        with patch_family(sd_lane, "settle_checkout", then_moved):
            answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertIn("runs on build-2", answer["stopped"])
        self.assertEqual((self.calls, self.entries()[0]["status"]), ([], "pending"))

    def test_two_hosts_claim_and_one_wins(self) -> None:
        """Failure table, claim: old and new host claim at once; the second sees a running entry and stops."""
        self.repo_row()
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, claim="deliver")
        sd_lane.enqueue_entry(self.worktree("second"), 2, "fix: two", self.body, self.environ, claim="deliver")
        first = sd_lane.claim_entry(self.store(), "hub-token")
        self.repo_row("build-2")
        with mock.patch("sd_db.ship.this_host", lambda: "build-2"), self.assertRaises(sd_lane.LaneError) as busy:
            sd_lane.claim_entry(self.store(), "satellite-token")
        self.assertEqual((first["item"], busy.exception.code), (1, "lane_busy"))
        self.assertEqual([row["status"] for row in self.entries()], ["running", "pending"])

    def test_another_hosts_entry_gets_no_speculative_gate_and_says_why(self) -> None:
        """Failure table, speculation (sd:3283): the next entry has no worktree on this host; nothing is gated."""
        self.repo_row()
        sd_lane.enqueue_entry(self.worktree("second"), 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        with mock.patch("sd_db.ship.this_host", lambda: "build-2"):
            sd_lane.enqueue_entry(self.feature, 2, "fix: two", self.body, self.environ, claim="deliver")
        claimed = sd_lane.claim_entry(self.store(), "token")
        self.assertEqual((claimed or {}).get("item"), 1)
        gate = mock.Mock()
        self.assertEqual(sd_lane.speculate(claimed, self.store(), gate), [])
        gate.assert_not_called()
        speculation = self.entries()[1]["speculation"]
        self.assertEqual((speculation["after"], speculation["status"]), (1, "skipped"))
        self.assertIn("no worktree on this host", speculation["reason"])

    def test_a_kill_mid_prepare_puts_the_entry_back_and_the_third_fails_it(self) -> None:
        """Failure table, prepare: the runner dies; pid gone, back to pending; the third reclaim fails it."""
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        seen: list[Any] = []

        def killed_in_prepare(argv: list[str], log: pathlib.Path) -> dict:
            seen.append(self.entries()[0].get("reclaims"))
            raise Killed
        for _ in range(sd_lane.RECLAIMS):
            with self.assertRaises(Killed):
                sd_lane.run_lane(self.repo, self.environ, killed_in_prepare)
            self.make_dead()
        answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        [entry] = self.entries()
        self.assertEqual((seen, answer["reclaimed"][0]["status"], entry["status"], entry["reclaims"], self.calls),
                         ([None, 1, 2], "failed", "failed", sd_lane.RECLAIMS, []))
        self.assertIn("in prepare", entry["reason"])

    def test_release_voids_the_token_and_refuses_a_live_local_holder(self) -> None:
        """Failure table, release (D3): a released holder's writes are refused; a live pid here is not released."""
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        entry = sd_lane.claim_entry(self.store(), "mine")
        with self.assertRaises(sd_lane.LaneError) as alive:
            sd_lane.cancel(self.repo, 1, self.environ)
        self.assertEqual((alive.exception.code, self.entries()[0]["status"]), ("holder_alive", "running"))
        sd_lane.update(self.store(), lambda rows: rows[0]["holder"].update(host="build-2"))
        released = sd_lane.cancel(self.repo, 1, self.environ)
        self.assertEqual((released["status"], released["released"], "holder" in released), ("pending", True, False))
        before = self.rows()
        for write in (lambda: sd_lane.advance(self.store(), entry, "mine"),
                      lambda: sd_lane.finish_entry(self.store(), entry, "mine", {"status": "merged"})):
            with self.assertRaises(sd_lane.Stop) as lost:
                write()
            self.assertEqual(lost.exception.code, sd_lane.CLAIM_LOST)
        self.assertEqual(self.rows(), before)
        # At `step: merge` a release fails the entry: a merge may have landed.
        entry = sd_lane.claim_entry(self.store(), "again")
        sd_lane.advance(self.store(), entry, "again")
        sd_lane.update(self.store(), lambda rows: rows[0]["holder"].update(host="build-2"))
        released = sd_lane.cancel(self.repo, 1, self.environ)
        self.assertEqual(released["status"], "failed")
        self.assertIn("a merge may have landed", released["reason"])

    def elsewhere(self) -> None:
        """The running entry's holder is on another machine, so a release counts it stuck on the operator's word."""
        sd_lane.update(self.store(), lambda rows: [row["holder"].update(host="build-2") for row in rows
                                                   if row.get("status") == "running"])

    def test_a_bound_release_refuses_a_step_the_caller_did_not_see(self) -> None:
        """Failure table, release (sd:3330): prepare moved to merge between the read and the cancel."""
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        entry = sd_lane.claim_entry(self.store(), "seen")
        seen = f"{self.entries()[0]['holder']['token']}:{self.entries()[0]['step']}"
        sd_lane.advance(self.store(), entry, "seen")
        self.elsewhere()
        before = self.rows()
        with self.assertRaises(sd_lane.LaneError) as stale:
            sd_lane.cancel(self.repo, 1, self.environ, expected_claim=seen)
        self.assertEqual((stale.exception.code, self.rows()), (sd_lane.STALE_CLAIM, before))
        with self.assertRaisesRegex(sd_lane.LaneError, "<holder token>:<step>"):  # a token alone names no step
            sd_lane.cancel(self.repo, 1, self.environ, expected_claim="seen")
        released = sd_lane.cancel(self.repo, 1, self.environ, expected_claim="seen:merge")
        self.assertEqual((released["status"], released["released"]), ("failed", True))

    def test_a_bound_release_refuses_a_reclaimed_entry_at_the_same_revision(self) -> None:
        """Failure table, release (sd:3330): recovery put the entry back and a new runner claimed it again."""
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        sd_lane.enqueue_entry(self.worktree("second"), 2, "fix: two", self.body, self.environ, claim="deliver")
        sd_lane.claim_entry(self.store(), "seen")
        revision = sd_lane.queue_revision(self.entries())
        self.make_dead()
        reclaimed = sd_lane.runner_write(self.store(), sd_lane.reclaim_dead)
        again = sd_lane.claim_entry(self.store(), "new")
        self.elsewhere()
        self.assertEqual((reclaimed[0]["status"], again["item"], sd_lane.queue_revision(self.entries())),
                         ("pending", 1, revision))  # the revision alone cannot tell the two claims apart
        before = self.rows()
        with self.assertRaises(sd_lane.LaneError) as stale:
            sd_lane.cancel(self.repo, 1, self.environ, expected_revision=revision, expected_claim="seen:prepare")
        self.assertEqual((stale.exception.code, self.rows()), (sd_lane.STALE_CLAIM, before))
        self.assertEqual(self.entries()[0]["holder"]["token"], "new")

    def test_a_bound_release_refuses_a_finished_entry_and_another_items_entry(self) -> None:
        """Failure table, release (sd:3330): the claim ended before the cancel, and its item was queued again."""
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        sd_lane.enqueue_entry(self.worktree("second"), 2, "fix: two", self.body, self.environ, claim="deliver")
        entry = sd_lane.claim_entry(self.store(), "seen")
        self.elsewhere()
        before = self.rows()
        with self.assertRaises(sd_lane.LaneError) as other:  # item 1's claim names no entry of item 2
            sd_lane.cancel(self.repo, 2, self.environ, expected_claim="seen:prepare")
        self.assertEqual((other.exception.code, self.rows()), (sd_lane.STALE_CLAIM, before))
        sd_lane.finish_entry(self.store(), entry, "seen", {"status": "failed", "step": "prepare", "reason": "red"})
        sd_lane.retry(self.repo, 1, self.environ)
        before = self.rows()
        with self.assertRaises(sd_lane.LaneError) as finished:
            sd_lane.cancel(self.repo, 1, self.environ, expected_claim="seen:prepare")
        self.assertEqual((finished.exception.code, self.rows()), (sd_lane.STALE_CLAIM, before))
        self.assertEqual([row["status"] for row in self.entries() if row["item"] == 1], ["failed", "pending"])

    def test_the_claim_is_compared_under_the_queue_lock(self) -> None:
        """A step write that lands while the cancel waits for the hub's write lock is caught (sd:3330)."""
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        sd_lane.claim_entry(self.store(), "seen")
        self.elsewhere()
        refused: list[str | None] = []

        def bound_cancel() -> None:
            try:
                sd_lane.cancel(self.repo, 1, self.environ, expected_claim="seen:prepare")
            except sd_lane.LaneError as error:
                refused.append(error.code)
        import sd_db
        writer = sd_db.connect(home=self.tmp)
        self.addCleanup(writer.close)
        with sd_db.database.transaction(writer):  # BEGIN IMMEDIATE: the cancel waits for it
            canceller = threading.Thread(target=bound_cancel)
            canceller.start()
            time.sleep(0.5)
            [row] = sd_lane.stored(writer, "example/pack")
            sd_lane.store(writer, "example/pack", {**row, "step": "merge"})
        canceller.join(30)
        self.assertEqual((refused, self.entries()[0]["status"], self.entries()[0]["step"]),
                         ([sd_lane.STALE_CLAIM], "running", "merge"))

    def test_cancel_takes_the_claim_list_prints_and_unbound_keeps_todays_behaviour(self) -> None:
        """`--expected-claim <holder.token>:<step>` from `lane list`; a stale one exits 3 with its code (sd:3330)."""
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        sd_lane.claim_entry(self.store(), "seen")
        self.elsewhere()

        def lane(*args: str) -> tuple[int, dict]:
            done = subprocess.run([sys.executable, str(REPO_ROOT / "bin/sd-ship"), "-C", str(self.repo), "lane", *args],
                                  env=clean_environment(**self.environ), capture_output=True, text=True, timeout=120)
            return done.returncode, json.loads(done.stdout)
        [row] = lane("list")[1]["entries"]
        code, refused = lane("cancel", "1", "--expected-claim", f"{row['holder']['token']}:merge")
        self.assertEqual((code, refused["code"]), (3, sd_lane.STALE_CLAIM))
        code, released = lane("cancel", "1", "--expected-claim", f"{row['holder']['token']}:{row['step']}")
        self.assertEqual((code, released["status"]), (0, "pending"))
        self.assertEqual(lane("cancel", "1")[1]["status"], "cancelled")  # unbound: a pending entry, as before

    def test_an_expired_lease_with_a_live_pid_on_this_host_keeps_the_entry_running(self) -> None:
        """Failure table, prepare: the lease passed while the holder slept; same host, live pid: no reclaim."""
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        sd_lane.claim_entry(self.store(), "sleeper")
        sd_lane.update(self.store(), lambda rows: rows[0].update(lease_until="2020-01-01T00:00:00Z"))
        answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertNotIn("reclaimed", answer)
        self.assertIn("one entry of a repository runs at a time", answer["stopped"])
        self.assertEqual((self.calls, self.entries()[0]["status"]), ([], "running"))

    def test_a_step_write_that_fails_stops_the_runner_and_reclaim_puts_it_back(self) -> None:
        """Failure table, before merge: the hub fails for the whole retry; no merge, and the rerun runs it."""
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        with self.failing_store(lambda entry: entry.get("step") == "merge"):
            answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertIn("the hub went away", answer["stopped"])
        self.assertEqual(([c[2] for c in self.calls], self.entries()[0]["step"]), (["prepare"], "prepare"))
        self.make_dead()
        answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual((answer["reclaimed"][0]["status"], self.entries()[0]["status"]), ("pending", "merged"))

    def test_a_slot_wait_put_back_that_fails_to_write_is_settled_by_the_next_run(self) -> None:
        """pack sd:7412, failure table row 2b: the hub fails the write of `slot_waits`; the entry stays running,
        the next run's reclaim puts it back, and the run after ships it."""
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        self.answers[(1, "prepare")] = Runner.SLOT_WAIT
        with self.failing_store(lambda entry: "slot_waits" in entry):
            answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertIn("the hub went away", answer["stopped"])
        self.assertEqual((self.entries()[0]["status"], "slot_waits" in self.entries()[0]), ("running", False))
        self.make_dead()
        answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual(answer["reclaimed"][0]["status"], "pending")
        del self.answers[(1, "prepare")]
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual(self.entries()[0]["status"], "merged")

    def test_a_retryable_put_back_that_fails_to_write_is_reclaimed_and_counts_nothing(self) -> None:
        """Failure table, sd:3478 put-back: the write of the count fails; the entry stays running, a reclaim
        puts it back with no count, and the next prepare still has its one retry."""
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        self.answers[(1, "prepare")] = Runner.NO_PLAN
        with self.failing_store(lambda entry: "retryable_retries" in entry):
            answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertIn("the hub went away", answer["stopped"])
        self.assertEqual((self.entries()[0]["status"], "retryable_retries" in self.entries()[0]), ("running", False))
        self.make_dead()
        answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        entry = self.entries()[0]
        self.assertEqual((answer["reclaimed"][0]["status"], entry["status"], entry["retryable_retries"]),
                         ("pending", "pending", 1))
        del self.answers[(1, "prepare")]
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual((self.entries()[0]["status"], [c[2] for c in self.calls]),
                         ("merged", ["prepare", "prepare", "prepare", "merge"]))

    def test_a_runner_write_is_tried_again_until_the_hub_answers(self) -> None:
        """The 10-minute write retry: two faults, then the write lands and the entry merges."""
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        faults = [1, 1]
        with patch_family(sd_lane, "WRITE_RETRY_SECONDS", 600), \
                self.failing_store(lambda entry: entry.get("step") == "merge" and faults and faults.pop()):
            sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual((faults, self.entries()[0]["status"]), ([], "merged"))

    def test_a_hub_that_refuses_this_build_stops_the_runner_at_once(self) -> None:
        """sd:3359. Prepare met a hub fault, and the hub then refused the satellite's build.

        The runner retried the put-back for 10 minutes under its lock. Only `repo-sync.sh follow` clears
        that refusal, and `follow` waits for every runner lock: each waited on the other. A process keeps
        the build it loaded, so no retry in it can pass. It stops without a sleep, the entry stays running
        under a holder that is gone, and the next run reclaims it.
        """
        import sd_db.database
        from sd_db import remote
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        refusing: list[bool] = []
        connect = sd_db.database.connect

        def hub(*args: Any, **kwargs: Any) -> Any:
            if refusing:
                raise remote.BuildMismatch("build", "0000aaaa", "1111bbbb")
            return connect(*args, **kwargs)

        def prepare_then_upgrade(argv: list[str], log: pathlib.Path) -> dict:
            self.ship(argv, log)
            refusing.append(True)
            return Runner.HUB_FAULT

        class Slept(BaseException):
            pass

        clock = mock.Mock(wraps=time)
        clock.sleep.side_effect = Slept
        with patch_family(sd_lane, "WRITE_RETRY_SECONDS", 600), patch_family(sd_lane, "WRITE_PAUSE", 30), \
                patch_family(sd_lane, "time", clock), mock.patch("sd_db.database.connect", hub):
            answer = sd_lane.run_lane(self.repo, self.environ, prepare_then_upgrade)
        self.assertEqual(clock.sleep.call_count, 0)
        self.assertIn("BuildMismatch", answer["stopped"])
        self.assertIn("`repo-sync follow`", answer["stopped"])
        with open(self.store().lock_file, "a", encoding="utf-8") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)  # free for `follow`
        self.assertEqual((self.entries()[0]["status"], self.entries()[0]["step"]), ("running", "prepare"))
        self.make_dead()
        self.calls.clear()
        answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual((answer["reclaimed"][0]["status"], self.entries()[0]["status"]), ("pending", "merged"))
        self.assertEqual([c[2] for c in self.calls], ["prepare", "merge"])

    def test_a_finish_write_that_fails_after_a_merge_is_merged_by_reclaim(self) -> None:
        """Failure table, finish: the hub fails after a merge; the run stops, and reclaim writes the outcome it
        kept (sd:4184). A runner that died without a record still fails it: see the mid-merge test above."""
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        with self.failing_store(lambda entry: entry.get("status") == "merged"):
            answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual((answer["ran"][0]["recorded"], self.entries()[0]["step"]), (False, "merge"))
        self.make_dead()
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        [entry] = self.entries()
        self.assertEqual((entry["status"], entry["merge_commit"], len(self.calls)), ("merged", "merged-1", 2))

    def test_a_late_finish_after_a_reclaim_writes_nothing(self) -> None:
        """Failure table, finish: the token was reclaimed while the holder slept; it reports claim_lost."""
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        entry = sd_lane.claim_entry(self.store(), "sleeper")
        self.make_dead()
        sd_lane.runner_write(self.store(), sd_lane.reclaim_dead)
        before = self.rows()
        with self.assertRaises(sd_lane.Stop) as lost:
            sd_lane.finish_entry(self.store(), entry, "sleeper", {"status": "merged"})
        self.assertEqual((lost.exception.code, self.rows()), (sd_lane.CLAIM_LOST, before))

    def test_a_double_finish_writes_one_outcome_row(self) -> None:
        """Failure table, finish: a retried outcome write finds its own outcome under its token."""
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        entry = sd_lane.claim_entry(self.store(), "mine")
        for _ in range(2):
            sd_lane.finish_entry(self.store(), entry, "mine", {"status": "merged", "merge_commit": "c0ffee"})
        merged = [body for _, body in self.rows() if body["status"] == "merged"]
        self.assertEqual(len(merged), 1)


class RefusingHub(SharedQueue):
    """A hub that refuses this machine's build once `refusing` holds a value, as after an upgrade (sd:4184)."""

    def setUp(self) -> None:
        self.authority = sd_lane.default_runner_merge  # the real reader, before the suite replaces it
        super().setUp()
        import sd_db.database
        from sd_db import remote
        self.refusing: list[bool] = []
        connect = sd_db.database.connect

        def hub(*args: Any, **kwargs: Any) -> Any:
            if self.refusing:
                raise remote.BuildMismatch("schema", 32, 33)
            return connect(*args, **kwargs)
        patcher = mock.patch("sd_db.database.connect", hub)
        patcher.start()
        self.addCleanup(patcher.stop)
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")

    def refused(self, step: str) -> dict:
        """`sd-ship`'s answer when the hub refused its build in `step`, as its `main` prints it."""
        from sd_db import remote
        return sd_lane.sd_ship_workflow.failure(step, remote.BuildMismatch("schema", 32, 33))

    def upgrade_after(self, verb: str, answer: dict | None = None) -> Any:
        """An `sd-ship` whose `verb` answers `answer`, else the recorder's; the hub refuses this build from then."""
        def ship(argv: list[str], log: pathlib.Path) -> dict:
            answered = self.ship(argv, log)
            if argv[2] != verb:
                return answered
            self.refusing.append(True)
            return answer if answer is not None else answered
        return ship

    def follow(self) -> None:
        """`repo-sync.sh follow`: this machine loads the hub's build, and the runner that stopped is gone."""
        self.refusing.clear()
        self.make_dead()

    def records(self) -> list[pathlib.Path]:
        return sorted((self.store().lane / "queue").glob("hub-stop-*.json"))


class HubSkew(RefusingHub):
    """sd:4184. The hub's `sd_db` moved past this machine's mid-run five times on 2026-10-14.

    `sd-ship` answered `hub_unavailable`, but the runner's own write that settles the entry met the same
    refusal, so the entry stayed `running` under a runner that had stopped. The next run reclaimed it as
    dead: eight prepares spent a reclaim, and a merge failed. One test per failure-table row.
    """

    def test_a_prepare_that_meets_the_upgrade_goes_back_to_pending_with_a_hub_retry(self) -> None:
        """Failure table, put-back after prepare: sd:3695 and seven more spent a reclaim as a dead runner's."""
        answer = sd_lane.run_lane(self.repo, self.environ, self.upgrade_after("prepare", self.refused("prepare")))
        self.assertIn("BuildMismatch", answer["stopped"])
        self.follow()
        self.calls.clear()
        answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual(answer["reclaimed"], [{"item": 1, "runner_pid": mock.ANY, "step": "prepare",
                                                "status": "pending", "hub_stop": True}])
        [entry] = self.entries()
        self.assertEqual((entry["status"], entry["hub_retries"], entry["hub_fault"]["step"], entry.get("reclaims")),
                         ("merged", 1, "prepare", None))
        self.assertIn("build mismatch", entry["hub_fault"]["reason"])
        self.assertEqual(([c[2] for c in self.calls], self.records()), (["prepare", "merge"], []))

    def test_a_merge_that_meets_the_upgrade_goes_back_to_pending_and_is_not_failed(self) -> None:
        """Failure table, put-back after merge: sd:4019 met schema 32 against 33 at 08:10 local time; reclaim failed it."""
        sd_lane.run_lane(self.repo, self.environ, self.upgrade_after("merge", self.refused("merge")))
        self.follow()
        answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual([(row["step"], row["status"]) for row in answer["reclaimed"]], [("merge", "pending")])
        [entry] = self.entries()
        self.assertEqual((entry["status"], entry["hub_retries"], entry["hub_fault"]["step"]), ("merged", 1, "merge"))
        self.assertEqual([c[2] for c in self.calls], ["prepare", "merge", "prepare", "merge"])

    def test_a_merge_whose_outcome_the_hub_refused_is_merged_by_the_next_run(self) -> None:
        """Failure table, finish: the merge landed, then the outcome write was refused; reclaim failed it."""
        answer = sd_lane.run_lane(self.repo, self.environ, self.upgrade_after("merge"))
        self.assertEqual(answer["ran"][0]["recorded"], False)
        self.follow()
        answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual([row["status"] for row in answer["reclaimed"]], ["merged"])
        [entry] = self.entries()
        self.assertEqual((entry["status"], entry["merge_commit"], len(self.calls), entry.get("reclaims")),
                         ("merged", "merged-1", 2, None))

    def test_a_before_merge_write_the_hub_refused_puts_the_entry_back_with_a_hub_retry(self) -> None:
        """Failure table, before merge: prepare reached ready_to_send, and `step: merge` was refused."""
        sd_lane.run_lane(self.repo, self.environ, self.upgrade_after("prepare"))
        self.follow()
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        [entry] = self.entries()
        self.assertEqual((entry["status"], entry["hub_retries"], entry.get("reclaims")), ("merged", 1, None))
        self.assertEqual([c[2] for c in self.calls], ["prepare", "prepare", "merge"])

    def test_a_renew_the_hub_refused_puts_the_entry_back_with_a_hub_retry(self) -> None:
        """Failure table, renew: the review was incomplete, and the lease before its retry was refused."""
        incomplete = {"ok": False, "error": "incomplete", "workflow": {"blocker": {"code": "review_incomplete"}}}
        sd_lane.run_lane(self.repo, self.environ, self.upgrade_after("prepare", incomplete))
        self.follow()
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        [entry] = self.entries()
        self.assertEqual((entry["status"], entry["hub_retries"], entry.get("reclaims")), ("merged", 1, None))

    def test_an_upgrade_right_after_the_claim_raises_nothing_and_loses_nothing(self) -> None:
        """Failure table, claim to prepare: the speculation's queue read met the refusal, and the run raised."""
        sd_lane.enqueue_entry(self.worktree("second"), 2, "fix: two", self.body, self.environ, manual=True, claim="deliver")
        claim = sd_lane.claim_entry

        def then_upgraded(*args: Any, **kwargs: Any) -> Any:
            claimed = claim(*args, **kwargs)
            self.refusing.append(True)
            return claimed
        self.answers[(1, "prepare")] = self.refused("prepare")
        with patch_family(sd_lane, "claim_entry", then_upgraded):
            answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertIn("BuildMismatch", answer["stopped"])
        del self.answers[(1, "prepare")]
        self.follow()
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual([(row["item"], row["status"], row.get("hub_retries")) for row in self.entries()],
                         [(1, "merged", 1), (2, "merged", None)])

    def dropped(self, connection: Any) -> Any:
        """`connection` whose next read meets a dropped session, as `sd_db.ship`'s host read sees it."""
        from sd_db import remote

        class Dropped:
            def execute(self, *args: Any) -> Any:
                raise remote.TransactionLost("r-1")

            def __getattr__(self, name: str) -> Any:
                return getattr(connection, name)
        return Dropped()

    def test_a_session_drop_in_the_before_merge_host_read_is_a_hub_fault(self) -> None:
        """Failure table, before merge: a dropped session read as `lane_unknown`, and reclaim counted a death.

        The drop goes through `sd_db.ship`'s own host read, which wraps it in `LaneUnknown`.
        """
        dropping: list[bool] = []
        real = sd_lane.sd_lib.lane_elsewhere

        def lane_elsewhere(connection: Any, *args: Any) -> Any:
            return real(self.dropped(connection) if dropping else connection, *args)

        def prepared_then_dropped(argv: list[str], log: pathlib.Path) -> dict:
            dropping.append(True)
            return self.ship(argv, log)
        with mock.patch.object(sd_lane.sd_lib, "lane_elsewhere", lane_elsewhere):
            answer = sd_lane.run_lane(self.repo, self.environ, prepared_then_dropped)
        self.assertIn("did not commit", answer["stopped"])
        self.make_dead()
        answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        [entry] = self.entries()
        self.assertEqual((answer["reclaimed"][0]["status"], entry["status"], entry.get("hub_retries"),
                          entry.get("reclaims")), ("pending", "merged", 1, None))

    def test_a_claim_that_landed_unseen_then_met_a_drop_in_its_host_read_is_retried(self) -> None:
        """Failure table, claim: the retry's host read met a dropped session; `lane_unknown` left it running."""
        real_hub, real_read = sd_lane.on_hub, sd_lane.sd_lib.lane_elsewhere
        lost, drops = [True], [True]

        def claim_lands_answer_lost(queue: sd_lane.Queue, work: Any, **options: Any) -> Any:
            answer = real_hub(queue, work, **options)
            if lost and any(body["status"] == "running" for _, body in self.rows()):
                lost.clear()
                raise sd_lane.LaneError("the session dropped", code=sd_lane.HUB_UNAVAILABLE)
            return answer

        def lane_elsewhere(connection: Any, *args: Any) -> Any:
            if not lost and drops:
                drops.clear()
                return real_read(self.dropped(connection), *args)
            return real_read(connection, *args)
        with patch_family(sd_lane, "on_hub", claim_lands_answer_lost), \
                mock.patch.object(sd_lane.sd_lib, "lane_elsewhere", lane_elsewhere), \
                patch_family(sd_lane, "WRITE_RETRY_SECONDS", 600):
            answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        [entry] = self.entries()
        self.assertEqual((answer.get("stopped"), drops, entry["status"], entry.get("reclaims")),
                         (None, [], "merged", None))

    def test_a_merge_authority_read_the_hub_refused_puts_the_entry_back(self) -> None:
        """Failure table, authority: `repo.runner_merge` met the refusal, and the entry stopped `prepared`."""
        sd_lane.update(self.store(), lambda rows: rows[0].pop("authority", None))
        with patch_family(sd_lane, "default_runner_merge", self.authority), \
                mock.patch.dict(os.environ, {"HOME": str(self.tmp)}):
            answer = sd_lane.run_lane(self.repo, self.environ, self.upgrade_after("prepare"))
        self.assertIn("BuildMismatch", answer["stopped"])
        self.follow()
        with patch_family(sd_lane, "default_runner_merge", lambda root: "auto"):
            sd_lane.run_lane(self.repo, self.environ, self.ship)
        [entry] = self.entries()
        self.assertEqual((entry["status"], entry["hub_retries"], entry["hub_fault"]["step"], entry.get("reclaims")),
                         ("merged", 1, "prepare", None))

    def test_a_kill_during_the_catch_up_read_after_a_hub_stop_keeps_the_record(self) -> None:
        """Failure table, record: the head lookup asks `origin`, which can take minutes; the record comes first."""
        real = sd_lane.pushed_catch_up

        def killed_once_recorded(*args: Any) -> Any:
            if self.records():
                raise Killed
            return real(*args)
        with patch_family(sd_lane, "pushed_catch_up", killed_once_recorded), self.assertRaises(Killed):
            sd_lane.run_lane(self.repo, self.environ, self.upgrade_after("prepare", self.refused("prepare")))
        self.follow()
        answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        [entry] = self.entries()
        self.assertEqual((answer["reclaimed"][0].get("hub_stop"), entry["status"], entry["hub_retries"],
                          entry.get("reclaims")), (True, "merged", 1, None))

    def test_a_hub_stop_past_the_retries_holds_the_entry_and_release_runs_it(self) -> None:
        """Bound: the entry is never failed for a hub fault; past `HUB_RETRIES` it waits, held, for the operator."""
        sd_lane.update(self.store(), lambda rows: rows[0].update(hub_retries=sd_lane.HUB_RETRIES))
        sd_lane.run_lane(self.repo, self.environ, self.upgrade_after("merge", self.refused("merge")))
        self.follow()
        self.calls.clear()
        answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        [entry] = self.entries()
        self.assertEqual((answer["reclaimed"][0]["status"], entry["status"], entry.get("held"), entry["hub_retries"],
                          self.calls), ("pending", "pending", True, sd_lane.HUB_RETRIES + 1, []))
        sd_lane.set_hold(self.repo, 1, self.environ, held=False)
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual(self.entries()[0]["status"], "merged")

    def test_a_run_before_the_follow_keeps_the_record_for_the_run_after(self) -> None:
        """Failure table, reclaim: the next run starts before `follow`, and the hub refuses its reclaim too."""
        sd_lane.run_lane(self.repo, self.environ, self.upgrade_after("prepare", self.refused("prepare")))
        self.follow()
        self.refusing.append(True)  # the runner died; this machine has not followed yet
        with self.assertRaises(sd_lane.LaneError) as refused:
            sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual((refused.exception.code, len(self.records())), (sd_lane.HUB_UNAVAILABLE, 1))
        self.refusing.clear()
        host = sd_lane.refuse_elsewhere

        def then_upgraded(*args: Any) -> Any:
            host(*args)
            self.refusing.append(True)  # the hub moves between the host read and the reclaim
        with patch_family(sd_lane, "refuse_elsewhere", then_upgraded), self.assertRaises(sd_lane.Stop) as stopped:
            sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual((stopped.exception.code, len(self.records())), (sd_lane.HUB_UNAVAILABLE, 1))
        self.follow()
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        [entry] = self.entries()
        self.assertEqual((entry["status"], entry["hub_retries"], entry.get("reclaims"), self.records()),
                         ("merged", 1, None, []))

    def test_a_kill_after_the_reclaim_write_leaves_a_record_the_next_run_drops(self) -> None:
        """Failure table, record removal: the reclaim landed and the run died before the record went."""
        sd_lane.run_lane(self.repo, self.environ, self.upgrade_after("prepare", self.refused("prepare")))
        self.follow()
        [record] = self.records()
        with patch_family(sd_lane, "drop_hub_stops", side_effect=Killed), self.assertRaises(Killed):
            sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual((self.entries()[0]["status"], self.entries()[0]["hub_retries"], record.exists()),
                         ("pending", 1, True))
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        [entry] = self.entries()
        self.assertEqual((entry["status"], entry["hub_retries"], record.exists()), ("merged", 1, False))

    def test_a_record_of_a_claim_that_holds_nothing_changes_nothing_and_goes(self) -> None:
        """Failure table, record removal: a record whose claim no running entry holds is old state."""
        path = self.store().lane / "queue" / "hub-stop-gone.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"token": "gone", "outcome": {"status": "merged"}}), encoding="utf-8")
        before = self.rows()
        self.assertEqual(sd_lane.settle_checkout(self.repo, self.store()), {})
        self.assertEqual((self.rows(), path.exists()), (before, False))

    def test_a_record_that_cannot_be_written_leaves_the_reclaim_of_a_dead_runner(self) -> None:
        """Failure table, record: the lane folder refused the file; the next run reclaims as before, and says why."""
        queue_dir = self.store().lane / "queue"

        def read_only_after_prepare(argv: list[str], log: pathlib.Path) -> dict:
            queue_dir.chmod(0o555)
            return self.upgrade_after("prepare", self.refused("prepare"))(argv, log)
        try:
            answer = sd_lane.run_lane(self.repo, self.environ, read_only_after_prepare)
        finally:
            queue_dir.chmod(0o755)
        self.assertIn("could not be written", answer["stopped"])
        self.follow()
        answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual((answer["reclaimed"][0].get("hub_stop"), self.entries()[0]["reclaims"]), (None, 1))

    def test_an_unreadable_record_leaves_the_reclaim_of_a_dead_runner_and_goes(self) -> None:
        """Failure table, record: a record that does not parse is unknown, so the entry is reclaimed as before."""
        sd_lane.run_lane(self.repo, self.environ, self.upgrade_after("prepare", self.refused("prepare")))
        self.follow()
        [record] = self.records()
        record.write_text("{", encoding="utf-8")
        answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual((answer["reclaimed"][0].get("hub_stop"), self.entries()[0].get("reclaims"), record.exists()),
                         (None, 1, False))


class PostMergeOwed(RefusingHub):
    """sd:4630. `post_merge` read only its own run's merged rows, so a run killed between a merge and its
    `make post-merge` never ran the target for that merge, and no later run did. One test per failure-table row.
    """

    def setUp(self) -> None:
        super().setUp()
        git(self.repo, "switch", "-q", "--detach")  # a deploying checkout is pinned (sd:3647)
        (self.repo / "Makefile").write_text("post-merge:\n\t@echo ran >> post-merge.out\n", encoding="utf-8")

    def runs(self) -> int:
        """How many times the target ran."""
        out = self.repo / "post-merge.out"
        return len(out.read_text(encoding="utf-8").splitlines()) if out.exists() else 0

    def noted(self) -> list[int]:
        return [item for item, body, _ in self.notes if body.startswith("Post-merge: ")]

    def killed_before_the_target(self, ship: Any = None) -> None:
        """A run that merges, then dies before `post_merge`: the last step `run_lane` takes before it."""
        with patch_family(sd_lane, "finish_speculation", side_effect=Killed), self.assertRaises(Killed):
            sd_lane.run_lane(self.repo, self.environ, ship or self.ship)

    def claim_dead(self) -> None:
        """The run that claimed the target died: its claim names a pid that is gone."""
        runner = subprocess.Popen([sys.executable, "-c", ""])
        runner.wait()
        sd_lane.update(self.store(), lambda rows: [row["post_merge"].update(pid=runner.pid) for row in rows
                                                   if isinstance(row.get("post_merge"), dict)])

    def test_a_kill_after_the_merge_runs_the_target_in_the_next_run_and_only_there(self) -> None:
        """Failure table, between the outcome write and the target: the merge was recorded, the target lost."""
        self.killed_before_the_target()
        self.assertEqual((self.entries()[0]["status"], self.runs()), ("merged", 0))
        answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual((answer.get("post_merge"), self.runs(), self.noted()),
                         (f"make post-merge passed in {self.repo}", 1, [1]))
        self.assertEqual(self.entries()[0]["post_merge"]["ran"], f"make post-merge passed in {self.repo}")
        answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual(("post_merge" in answer, self.runs(), self.noted()), (False, 1, [1]))

    def test_a_kill_in_the_landing_leaves_the_target_owed_on_the_reclaimed_entry(self) -> None:
        """Failure table, landing: the merge landed, the outcome write never came; reclaim fails the entry."""
        with patch_family(sd_lane, "land", side_effect=Killed), self.assertRaises(Killed):
            sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.make_dead()
        answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        [entry] = self.entries()
        self.assertEqual((answer["reclaimed"][0]["step"], entry["status"], self.runs(), self.noted()),
                         ("merge", "failed", 1, [1]))

    def test_a_kill_in_the_target_runs_it_again_once_its_runner_is_gone_and_not_before(self) -> None:
        """Failure table, target: the claim's runner died mid-target; a live claim is another run's, left alone."""
        with patch_family(sd_lane, "make_post_merge", side_effect=Killed), self.assertRaises(Killed):
            sd_lane.run_lane(self.repo, self.environ, self.ship)
        sd_lane.run_lane(self.repo, self.environ, self.ship)  # this process holds the claim: it is alive
        self.assertEqual(self.runs(), 0)
        self.claim_dead()
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual((self.runs(), self.noted()), (1, [1]))

    def test_a_kill_after_the_result_write_loses_only_the_notes_and_never_runs_the_target_again(self) -> None:
        """Failure table, notes: the result landed, then the run died before the notes; once, not twice."""
        def killed_at_the_post_merge_note(item: int, body: str, *args: Any) -> str:
            if body.startswith("Post-merge: "):
                raise Killed
            return self.note(item, body, *args)
        with patch_family(sd_lane, "default_note", killed_at_the_post_merge_note), self.assertRaises(Killed):
            sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.claim_dead()
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual((self.runs(), self.noted(), self.entries()[0]["post_merge"]["ran"]),
                         (1, [], f"make post-merge passed in {self.repo}"))

    def open_followups(self) -> list[int]:
        import sd_db
        connection = sd_db.connect(home=self.tmp)
        try:
            return [row[0] for row in connection.execute(
                "SELECT id FROM note WHERE kind = 'action' AND resolved_at IS NULL ORDER BY id")]
        finally:
            connection.close()

    def an_earlier_failure(self) -> int:
        """An open lane followup on another item of this repository, for a merge the pinned checkout holds."""
        import sd_db
        self.assertEqual(self.register_items(1), [1])  # the queued entry's item, in this repository
        held = git(self.repo, "rev-parse", "HEAD")
        connection = sd_db.connect(home=self.tmp)
        try:
            earlier = sd_db.create_item(connection, kind="task", title="earlier", status="done", repo=str(self.repo))
            failed = sd_db.add_note(connection, earlier, "action",
                                    f"Post-merge: make post-merge failed (exit 2)\nMerged at {held}",
                                    session=sd_lane.LANE_SESSION)
            connection.commit()
        finally:
            connection.close()
        return failed

    def git_cannot(self, *verb: str) -> Any:
        """`publish_git` with no answer for `git <verb> ...`, as a timeout gives; every other read is real."""
        real = sd_lane.publish_git
        return patch_family(sd_lane, "publish_git", lambda root, *args: (
            None if args[:len(verb)] == verb else real(root, *args)))

    def test_a_git_that_cannot_say_what_a_pass_holds_keeps_the_settle_for_the_next_run(self) -> None:
        """Failure table, coverage (sd:10407 class pass: an unknown read as an answer): a git that could not
        answer was read as "not held", and the settle mark was cleared with the followup still open."""
        failed = self.an_earlier_failure()
        for verb in (("cat-file",), ("merge-base",)):
            with self.subTest(verb=verb), self.git_cannot(*verb):
                answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
                self.assertIn("earlier post-merge followups stay open", answer["post_merge"])
                self.assertEqual((self.runs(), self.open_followups()), (1, [failed]))
        answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual((self.runs(), self.open_followups()), (1, []))
        self.assertIn(f"resolved earlier post-merge followups #{failed}", answer["post_merge"])
        self.assertNotIn("settle", self.entries()[0]["post_merge"])

    def test_a_target_whose_commit_git_cannot_read_does_not_start_and_stays_owed(self) -> None:
        """Failure table, pass commit (sd:10529): with HEAD unread before the target, a pass would have no
        commit to settle against. The target does not start; it stays owed and runs in the next run."""
        failed = self.an_earlier_failure()
        with self.git_cannot("rev-parse", "--verify", "HEAD"):
            answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertTrue(answer["post_merge"].startswith(sd_lane.NOT_STARTED), answer["post_merge"])
        self.assertEqual((self.runs(), self.open_followups(), self.entries()[0]["post_merge"]),
                         (0, [failed], sd_lane.POST_MERGE_OWED))
        answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual((self.runs(), self.open_followups()), (1, []))
        self.assertIn(f"resolved earlier post-merge followups #{failed}", answer["post_merge"])

    def test_a_failed_rerun_keeps_the_settle_an_earlier_pass_owed(self) -> None:
        """Failure table, rerun (sd:10529, sd:10407 round 3): a pass whose HEAD read timed out after the target
        stored only `owed`; the rerun failed, recorded a failure and no settle, and the followup the pass
        covered stayed open for good. The pass settles at the commit it started from."""
        failed = self.an_earlier_failure()
        self.assertEqual(self.open_followups(), [failed])
        real, out = sd_lane.publish_git, self.repo / "post-merge.out"
        with patch_family(sd_lane, "publish_git", lambda root, *args: (
                None if args[:1] == ("rev-parse",) and out.exists() else real(root, *args))):
            sd_lane.run_lane(self.repo, self.environ, self.ship)
        (self.repo / "Makefile").write_text("post-merge:\n\t@echo ran >> post-merge.out; exit 2\n", encoding="utf-8")
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual((self.runs(), self.open_followups()), (1, []))

    def test_a_settle_mark_that_is_no_commit_is_left_alone(self) -> None:
        """Stored data, not trusted: a mark that names no full commit settles nothing and is not cleared."""
        for mark in ("HEAD", "", "--all", 7, None, "ab" * 19):
            with self.subTest(mark=mark):
                self.assertIsNone(sd_lane.unsettled({"post_merge": {"ran": "x", "settle": mark}}))
        self.assertIsNone(sd_lane.unsettled({"post_merge": "owed"}))
        self.assertEqual(sd_lane.unsettled({"post_merge": {"settle": "ab" * 20}}), "ab" * 20)

    def test_the_settle_runs_git_with_no_hub_write_lock_and_keeps_a_mark_set_meanwhile(self) -> None:
        """Failure table, settle git (sd:10529 review): the settle ran `cat-file` and `merge-base` for each
        followup inside the hub's `BEGIN IMMEDIATE`, so a slow git held every hub writer. Git now runs
        between a read and a write; a mark another run set meanwhile is a new pass, left for its own settle."""
        failed = self.an_earlier_failure()
        real, locked, newer = sd_lane.read_git, [], "cd" * 20

        def git_free_of_the_lock(tree: Any, *args: str, **kwargs: Any) -> Any:
            if args[0] in ("cat-file", "merge-base"):
                probe = sqlite3.connect(sd_lane.hub_database(self.environ), timeout=0)
                try:
                    probe.execute("BEGIN IMMEDIATE")
                    probe.execute("ROLLBACK")
                    locked.append(False)
                except sqlite3.OperationalError:
                    locked.append(True)
                finally:
                    probe.close()
                if args[0] == "merge-base" and len(locked) == 2:  # another run's pass lands meanwhile
                    sd_lane.update(self.store(), lambda rows: [row["post_merge"].update(settle=newer) for row in rows
                                                               if isinstance(row.get("post_merge"), dict)])
            return real(tree, *args, **kwargs)

        with patch_family(sd_lane, "read_git", git_free_of_the_lock):
            answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual(locked, [False, False])
        self.assertIn(f"resolved earlier post-merge followups #{failed}", answer["post_merge"])
        self.assertEqual((self.open_followups(), self.entries()[0]["post_merge"].get("settle")), ([], newer))

    def test_a_followup_filed_while_git_ran_keeps_the_settle_for_the_next_run(self) -> None:
        """Failure table, settle write (sd:10529 class pass: a value read, then used after it changed): a
        followup filed between the read and the write had no ancestry answer, yet the write cleared the
        pass's mark, so no later run settled it. A mark with an unchecked followup stays."""
        import sd_db
        parent = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "a later merge")  # the pin holds two merges
        failed = self.an_earlier_failure()
        real, late = sd_lane.read_git, []

        def a_followup_lands_meanwhile(tree: Any, *args: str, **kwargs: Any) -> Any:
            if args[0] == "merge-base" and not late:
                connection = sd_db.connect(home=self.tmp)
                try:
                    late.append(sd_db.add_note(connection, 1, "action",
                                               f"Post-merge: make post-merge failed (exit 2)\nMerged at {parent}",
                                               session=sd_lane.LANE_SESSION))
                    connection.commit()
                finally:
                    connection.close()
            return real(tree, *args, **kwargs)

        with patch_family(sd_lane, "read_git", a_followup_lands_meanwhile):
            answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertIn(f"resolved earlier post-merge followups #{failed}", answer["post_merge"])
        self.assertEqual((self.open_followups(), "settle" in self.entries()[0]["post_merge"]), (late, True))
        answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual((self.runs(), self.open_followups()), (1, []))
        self.assertIn(f"resolved earlier post-merge followups #{late[0]}", answer["post_merge"])
        self.assertNotIn("settle", self.entries()[0]["post_merge"])

    def test_a_settle_the_hub_refused_is_done_by_the_next_run_without_running_the_target(self) -> None:
        """Failure table, settle (sd:10407 round 2): the pass was recorded, then the write that resolves the
        followups it answered failed; no entry owed the target again, so no later run resolved them."""
        from sd_db import workflow
        failed = self.an_earlier_failure()
        locked = sqlite3.OperationalError("database is locked")
        with mock.patch.object(workflow, "resolve_post_merge", side_effect=locked):
            answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertIn("stay open", answer["post_merge"])
        self.assertEqual((self.runs(), self.open_followups()), (1, [failed]))
        answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual((self.runs(), self.open_followups()), (1, []))
        self.assertIn(f"resolved earlier post-merge followups #{failed}", answer["post_merge"])
        answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual(("post_merge" in answer, self.runs()), (False, 1))

    def test_a_merge_the_next_run_applies_from_a_hub_stop_record_runs_the_target_there(self) -> None:
        """Failure table, hub stop (sd:4184): the outcome write was refused, then the run died before the target."""
        self.killed_before_the_target(self.upgrade_after("merge"))
        self.follow()
        answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual(([row["status"] for row in answer["reclaimed"]], self.runs(), self.noted()),
                         (["merged"], 1, [1]))

    def test_a_hub_stop_record_an_older_version_wrote_still_owes_the_target(self) -> None:
        """Failure table, older state: a record from before the mark has a merged outcome without it."""
        self.killed_before_the_target(self.upgrade_after("merge"))
        [record] = self.records()
        written = json.loads(record.read_text(encoding="utf-8"))
        written["outcome"].pop("post_merge", None)
        record.write_text(json.dumps(written), encoding="utf-8")
        self.follow()
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual((self.entries()[0]["status"], self.runs(), self.noted()), ("merged", 1, [1]))

    def test_a_hub_that_refuses_the_claim_leaves_the_target_to_the_next_run(self) -> None:
        """Failure table, claim: the claim write met the refusal; unknown runs nothing, and the next run runs it."""
        answer = sd_lane.run_lane(self.repo, self.environ, self.upgrade_after("merge"))
        self.assertEqual((answer["ran"][0]["recorded"], self.runs()), (False, 0))
        self.assertIn("the next run", answer["post_merge"])
        self.follow()
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual((self.runs(), self.noted()), (1, [1]))

    def test_a_result_the_hub_refused_is_said_and_the_target_runs_again_after_its_runner(self) -> None:
        """Failure table, result: the target ran, its result write failed; at least once, never lost."""
        real = sd_lane.update

        def refused_after_the_target(queue: Any, change: Any, check: Any = None) -> Any:
            if self.runs():
                raise sd_lane.LaneError("the hub went away", code=sd_lane.HUB_UNAVAILABLE)
            return real(queue, change, check)
        with patch_family(sd_lane, "update", refused_after_the_target):
            answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertIn("could not be recorded", answer["post_merge"])
        self.assertEqual((self.runs(), self.noted()), (1, [1]))
        self.claim_dead()
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual(self.runs(), 2)

    def test_a_mark_write_that_failed_then_a_kill_in_the_landing_still_owes_the_target(self) -> None:
        """Failure table, mark: the hub refused the mark after the merge, and the run died in the landing."""
        real = sd_lane.update

        def refused_after_the_merge(queue: Any, change: Any, check: Any = None) -> Any:
            if self.calls and self.calls[-1][2] == "merge":
                raise sd_lane.LaneError("the hub went away", code=sd_lane.HUB_UNAVAILABLE)
            return real(queue, change, check)
        with patch_family(sd_lane, "update", refused_after_the_merge), \
                patch_family(sd_lane, "land", side_effect=Killed), self.assertRaises(Killed):
            sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.make_dead()
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        [entry] = self.entries()
        self.assertEqual((entry["status"], self.runs(), self.noted(), self.records()), ("merged", 1, [1], []))

    def test_a_target_that_could_not_start_stays_owed_and_only_its_first_try_notes(self) -> None:
        """Failure table, unknown: the Makefile or origin could not be read; that is no run, so the mark stays."""
        unknown = "make post-merge unknown: the Makefile could not be read"
        with patch_family(sd_lane, "make_post_merge", return_value=unknown):
            answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
            self.assertEqual((answer["post_merge"], self.entries()[0]["post_merge"], self.noted(), self.note_kinds[-1]),
                             (unknown, sd_lane.POST_MERGE_OWED, [1], "action"))
            sd_lane.run_lane(self.repo, self.environ, self.ship)  # a retry that meets it again notes nothing
        self.assertEqual(self.noted(), [1])
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual((self.runs(), self.noted()), (1, [1, 1]))

    def refused_with(self, why: str) -> None:
        """A target whose `repo-sync.sh refresh` refuses with `why`, as `refresh_drain.py` prints it, and moves
        nothing; make adds its own error line after it."""
        (self.repo / "Makefile").write_text(
            "post-merge:\n\t@echo ran >> post-merge.out; echo 'waiting for lane system' ; "
            f"echo 'repo-sync.sh refresh: refused, nothing moved: {why}' >&2; exit 1\n", encoding="utf-8")

    def test_a_refresh_a_busy_lane_refused_stays_owed_and_the_next_run_runs_it_again(self) -> None:
        """Failure table, busy lane (sd:11538): the refresh waited out its bound on another lane's runner and
        moved nothing. That is no run: the entry stays owed, only the first try notes, and each next run tries
        again until one passes."""
        self.refused_with("still waiting for lane system (its runner holds /lanes/system/lane/runner.lock) after 420s")
        answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertTrue(answer["post_merge"].startswith(f"make post-merge waited for a busy lane in {self.repo}: "
                                                        "repo-sync.sh refresh: refused, nothing moved: still "
                                                        "waiting for lane system"), answer["post_merge"])
        self.assertEqual((self.entries()[0]["post_merge"], self.runs(), self.noted(), self.note_kinds[-1]),
                         (sd_lane.POST_MERGE_OWED, 1, [1], "action"))
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual((self.entries()[0]["post_merge"], self.runs(), self.noted()),
                         (sd_lane.POST_MERGE_OWED, 2, [1]))
        (self.repo / "Makefile").write_text("post-merge:\n\t@echo ran >> post-merge.out\n", encoding="utf-8")
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual((self.entries()[0]["post_merge"]["ran"], self.runs(), self.noted()),
                         (f"make post-merge passed in {self.repo}", 3, [1, 1]))
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual(self.runs(), 3, "a pass is not run again")

    def test_any_other_refusal_or_failure_is_recorded_once_with_a_followup(self) -> None:
        """Failure table, other failure (sd:11538): only the busy-lane wait is owed again. A refusal for another
        reason, the same words not at a line's start, or a failure that names no refusal, is recorded failed,
        its followup filed, and no run tries it again."""
        busy = "still waiting for lane system (its runner holds x) after 420s"
        makefiles = {
            "another refusal": None,
            "quoted": f"\t@echo ran >> post-merge.out; echo 'note: repo-sync.sh refresh: refused, nothing moved: "
                      f"{busy}' >&2; exit 1\n",
            "no refusal": "\t@echo ran >> post-merge.out; echo 'boom' >&2; exit 2\n",
        }
        for case, recipe in makefiles.items():
            with self.subTest(case=case):
                self.tearDown()
                self.setUp()
                if recipe is None:
                    self.refused_with("sd config get sd.lane_root did not answer in 120s")
                else:
                    (self.repo / "Makefile").write_text(f"post-merge:\n{recipe}", encoding="utf-8")
                answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
                self.assertTrue(answer["post_merge"].startswith("make post-merge failed (exit "), answer)
                self.assertEqual((self.entries()[0]["post_merge"]["ran"], self.noted(), self.note_kinds[-1]),
                                 (answer["post_merge"], [1], "action"))
                sd_lane.run_lane(self.repo, self.environ, self.ship)
                self.assertEqual((self.runs(), self.noted()), (1, [1]))

    def test_an_entry_merged_before_the_mark_never_runs_the_target(self) -> None:
        """Older state: rows an older version merged carry no mark, and a run that merges nothing runs nothing."""
        sd_lane.update(self.store(), lambda rows: rows[0].update(status="merged", finished_at=sd_lane.stamp_now()))
        answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual(("post_merge" in answer, self.runs()), (False, 0))


class AnyHost(SharedQueue):
    """sd:3283, slice 2 of the sd:3174 design: the lane host runs any entry. One test per failure-table row."""

    def enqueued_elsewhere(self, item: int, name: str, *messages: str) -> list[str]:
        """`name`'s commits, enqueued by another host; this disk keeps neither its worktree nor its branch."""
        tree, heads = self.committed(name, *messages)
        with mock.patch("sd_db.ship.this_host", lambda: "build-2"):
            sd_lane.enqueue_entry(tree, item, f"fix: {name}", self.body, self.environ, manual=True, claim="deliver")
        git(self.repo, "worktree", "remove", "--force", str(tree))
        git(self.repo, "branch", "-D", name)
        return heads

    def made(self, item: int = 1) -> pathlib.Path:
        return self.store().lane / "worktrees" / str(item)

    def pushed_on_top(self, branch: str) -> None:
        other = self.tmp / "other"
        git(self.tmp, "clone", "-q", "-b", branch, str(self.origin), str(other))
        git(other, "-c", "user.email=t@example.test", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "more")
        git(other, "push", "-q", "origin", f"HEAD:refs/heads/{branch}")

    def test_an_entry_another_host_enqueued_runs_here_from_origin(self) -> None:
        """Failure table, claim and mixed versions: the runner makes a lane worktree from origin, then removes it."""
        [head] = self.enqueued_elsewhere(1, "topic", "work")
        seen: list[tuple[str, str]] = []

        def ship(argv: list[str], log: pathlib.Path) -> dict:
            tree = pathlib.Path(argv[1])
            seen.append((git(tree, "rev-parse", "HEAD"), git(tree, "rev-parse", "--abbrev-ref", "@{upstream}")))
            return self.ship(argv, log)
        sd_lane.run_lane(self.repo, self.environ, ship)
        self.assertEqual([(c[2], c[1]) for c in self.calls], [("prepare", str(self.made())), ("merge", str(self.made()))])
        self.assertEqual((seen[0], self.entries()[0]["status"]), ((head, "origin/topic"), "merged"))
        self.assertEqual((self.made().exists(), git(self.repo, "branch", "--list", "topic")), (False, ""))

    def catch_ups(self, branch: str, head: str, count: int) -> list[str]:
        """`count` catch-up merges of a moving main onto `head`, each on the last, pushed to `origin/<branch>`."""
        scratch, merges = self.tmp / "scratch", []
        git(self.repo, "worktree", "add", "-q", "--detach", str(scratch), head)
        for number in range(count):
            git(self.repo, "commit", "-q", "--allow-empty", "-m", f"base {number}")
            git(self.repo, "push", "-q", "origin", "main")  # prepare merges `origin/<default>`
            git(scratch, "merge", "-q", "--no-ff", "-m", "Merge origin/main", "main")
            merges.append(git(scratch, "rev-parse", "HEAD"))
        git(scratch, "push", "-q", "origin", f"HEAD:refs/heads/{branch}")
        git(self.repo, "worktree", "remove", "--force", str(scratch))
        return merges

    def foreign_merge(self, tree: pathlib.Path, edited: bool = False) -> str:
        """A merge with a catch-up's message on `tree`'s HEAD that prepare did not make; the new HEAD.

        Plain, it merges a feature branch that is not on origin's default branch. `edited`, it merges
        `origin/main` but adds a file no merge makes.
        """
        if edited:
            git(self.repo, "commit", "-q", "--allow-empty", "-m", "base moved")
            git(self.repo, "push", "-q", "origin", "main")
            git(tree, "merge", "-q", "--no-ff", "--no-commit", "main")
            (tree / "unreviewed.txt").write_text("unreviewed\n", encoding="utf-8")
            git(tree, "add", "unreviewed.txt")
            git(tree, "commit", "-q", "-m", "Merge origin/main")
        else:
            other = self.tmp / f"other-{tree.name}"
            git(self.repo, "worktree", "add", "-q", "-b", other.name, str(other), "main")
            (other / "feature.txt").write_text("unreviewed\n", encoding="utf-8")
            git(other, "add", "feature.txt")
            git(other, "commit", "-q", "-m", "an unrelated feature")
            git(tree, "merge", "-q", "--no-ff", "-m", "Merge origin/main", other.name)
        return git(tree, "rev-parse", "HEAD")

    def test_a_merge_the_lane_did_not_make_is_not_a_catch_up(self) -> None:
        """Review round 1: a merge on the queued head is a catch-up only when it is prepare's own.

        That is a clean merge of a commit on origin's default branch; an unrelated feature, or an edit inside
        the merge, is scope no review saw.
        """
        tree = self.worktree("unit")
        queued = git(tree, "rev-parse", "HEAD")
        for edited in (False, True):
            with self.subTest(edited=edited):
                git(tree, "reset", "-q", "--hard", queued)
                merge = self.foreign_merge(tree, edited)
                self.assertEqual((sd_lane.catch_up_of(tree, merge, queued), sd_lane.at_head(tree, queued),
                                  sd_lane.caught_up(tree, queued)), (False, False, queued))
        git(tree, "reset", "-q", "--hard", queued)
        [merge] = self.catch_ups("unit", queued, 1)
        git(tree, "reset", "-q", "--hard", merge)
        self.assertEqual((sd_lane.at_head(tree, queued), sd_lane.caught_up(tree, queued)), (True, merge))

    def commit_file(self, tree: pathlib.Path, name: str) -> str:
        (tree / name).write_text(f"{name}\n", encoding="utf-8")
        git(tree, "add", name)
        git(tree, "commit", "-q", "-m", f"add {name}")
        return git(tree, "rev-parse", "HEAD")

    def rebased(self, tree: pathlib.Path) -> str:
        """`tree`'s branch as a rebase policy's prepare leaves it on a main that moved; the new HEAD."""
        self.commit_file(self.repo, "base.txt")
        git(self.repo, "push", "-q", "origin", "main")
        git(tree, "rebase", "-q", "main")
        git(tree, "commit", "-q", "--amend", "-m", "the tip\n\nDelivers: sd:1")
        return git(tree, "rev-parse", "HEAD")

    def test_a_rebase_of_the_queued_head_is_read_by_what_it_holds(self) -> None:
        """Class pass of sd:9923: a rebase policy's prepare rewrites the branch, so no parent links the heads.

        `rebase_of` reads the rewrite: linear on origin's default branch, holding the queued head's change
        and nothing else. Only the train asks it, after its own prepare: the lane's head rule is unchanged.
        """
        tree = self.worktree("unit")
        queued = self.commit_file(tree, "change.txt")
        head = self.rebased(tree)
        self.assertEqual((sd_lane.rebase_of(tree, head, queued), sd_lane.at_head(tree, queued)), (True, False))
        self.assertEqual(sd_lane.prepared_head(tree, "unit", queued, None), queued)  # in the worktree only
        git(tree, "push", "-q", "--force", "origin", "HEAD:refs/heads/unit")
        self.assertEqual(sd_lane.prepared_head(tree, "unit", queued, None), head)
        main = git(tree, "rev-parse", "main")
        for commit, expected in ((main, queued), (head, main), (queued, head)):
            with self.subTest(commit=commit, expected=expected):  # the base alone; another head's; the reverse
                self.assertFalse(sd_lane.rebase_of(tree, commit, expected))
        extra = self.commit_file(tree, "unreviewed.txt")  # a commit no review saw
        self.assertEqual((sd_lane.rebase_of(tree, extra, queued), sd_lane.prepared_head(tree, "unit", queued, None)),
                         (False, queued))
        self.assertEqual(sd_lane.prepared_head(tree, "unit", queued, extra), queued)  # answered, not pushed
        git(tree, "push", "-q", "--force", "origin", "HEAD:refs/heads/unit")
        self.assertEqual(sd_lane.prepared_head(tree, "unit", queued, extra), extra)  # the head prepare answered
        with patch_family(sd_lane, "catch_up_of", mock.Mock(side_effect=sd_lane.LaneError("no read"))), \
                patch_family(sd_lane, "rebase_of", lambda *args: False):
            self.assertIsNone(sd_lane.prepared_head(tree, "unit", queued, None))  # unread is not "did not move"
        git(tree, "reset", "-q", "--hard", head)
        self.assertFalse(sd_lane.rebase_of(tree, self.foreign_merge(tree), queued))  # a merge in the chain
        git(tree, "reset", "-q", "--hard", queued)
        other = self.tmp / "aside"
        git(self.repo, "worktree", "add", "-q", "-b", "aside", str(other), "main")
        self.commit_file(other, "aside.txt")  # not on the default branch
        git(tree, "rebase", "-q", "aside")
        self.assertFalse(sd_lane.rebase_of(tree, git(tree, "rev-parse", "HEAD"), queued))

    def test_a_merged_back_reviewed_catch_up_is_a_catch_up(self) -> None:
        """sd:4925: prepare merges back a reviewed catch-up the queued head lacks, then maybe the base again.

        That merge brings only the head's own history and the base, so a put-back or a retry still finds
        the entry's head. A merge back of a catch-up whose first parent the head lost (an amend) is not one.
        """
        tree = self.worktree("unit")
        start = git(tree, "rev-parse", "HEAD")
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "base moved")
        git(self.repo, "push", "-q", "origin", "main")
        git(tree, "merge", "-q", "--no-ff", "-m", "Merge origin/main", "main")
        reviewed = git(tree, "rev-parse", "HEAD")
        git(tree, "reset", "-q", "--hard", start)
        git(tree, "commit", "-q", "--allow-empty", "-m", "the fix")
        queued = git(tree, "rev-parse", "HEAD")
        git(tree, "merge", "-q", "--ff", "-m", "Merge reviewed", reviewed)
        back = git(tree, "rev-parse", "HEAD")
        self.assertEqual((sd_lane.catch_up_of(tree, back, queued), sd_lane.caught_up(tree, queued)), (True, back))
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "base moved again")
        git(self.repo, "push", "-q", "origin", "main")
        git(tree, "merge", "-q", "--no-ff", "-m", "Merge origin/main", "main")
        again = git(tree, "rev-parse", "HEAD")
        self.assertTrue(sd_lane.catch_up_of(tree, again, queued))
        # A second round: that head reviewed and dropped, and merged back onto the next fix.
        git(tree, "reset", "-q", "--hard", queued)
        git(tree, "commit", "-q", "--allow-empty", "-m", "the second fix")
        requeued = git(tree, "rev-parse", "HEAD")
        git(tree, "merge", "-q", "--no-ff", "-m", "Merge reviewed", again)
        self.assertTrue(sd_lane.catch_up_of(tree, git(tree, "rev-parse", "HEAD"), requeued))
        git(tree, "reset", "-q", "--hard", start)
        git(tree, "commit", "-q", "--allow-empty", "-m", "an amended head")
        amended = git(tree, "rev-parse", "HEAD")
        git(tree, "merge", "-q", "--no-ff", "-m", "Merge origin/main", "main")
        lost = git(tree, "rev-parse", "HEAD")
        git(tree, "reset", "-q", "--hard", queued)
        git(tree, "merge", "-q", "--no-ff", "-m", "Merge reviewed", lost)
        self.assertNotEqual(amended, queued)
        self.assertFalse(sd_lane.catch_up_of(tree, git(tree, "rev-parse", "HEAD"), queued))
        # Codex round 1: a merged-back merge of a side commit is no catch-up, though the head holds that commit.
        git(tree, "reset", "-q", "--hard", start)
        git(tree, "commit", "-q", "--allow-empty", "-m", "a side commit")
        side = git(tree, "rev-parse", "HEAD")
        git(tree, "reset", "-q", "--hard", start)
        git(tree, "merge", "-q", "--no-ff", "-m", "Merge side", side)
        side_merge = git(tree, "rev-parse", "HEAD")
        git(tree, "reset", "-q", "--hard", queued)
        git(tree, "merge", "-q", "--no-ff", "-m", "Merge side again", side)
        keeps_side = git(tree, "rev-parse", "HEAD")
        git(tree, "merge", "-q", "--no-ff", "-m", "Merge reviewed", side_merge)
        self.assertFalse(sd_lane.catch_up_of(tree, git(tree, "rev-parse", "HEAD"), keeps_side))

    def test_a_foreign_merge_on_origin_skips_head_moved(self) -> None:
        """Review round 1, remote validation: origin/<branch> holds a merge the lane did not make."""
        for edited in (False, True):
            with self.subTest(edited=edited):
                item = 1 + edited
                [head] = self.enqueued_elsewhere(item, f"topic{item}", "work")
                scratch = self.tmp / f"scratch{item}"
                git(self.repo, "worktree", "add", "-q", "--detach", str(scratch), head)
                self.foreign_merge(scratch, edited)
                git(scratch, "push", "-q", "origin", f"HEAD:refs/heads/topic{item}")
                git(self.repo, "worktree", "remove", "--force", str(scratch))
                sd_lane.run_lane(self.repo, self.environ, self.ship)
                entry = self.entries()[-1]
                self.assertEqual((entry["status"], entry.get("code"), self.calls), ("skipped", "head_moved", []))

    def test_a_foreign_merge_in_the_own_worktree_is_not_run(self) -> None:
        """Review round 1, own worktree and the head check: the entry's worktree holds a merge the lane did not make."""
        for edited in (False, True):
            with self.subTest(edited=edited):
                item = 1 + edited
                tree = self.worktree(f"own{item}")
                sd_lane.enqueue_entry(tree, item, "fix: one", self.body, self.environ, manual=True, claim="deliver")
                self.foreign_merge(tree, edited)
                sd_lane.run_lane(self.repo, self.environ, self.ship)
                self.assertEqual((self.entries()[-1]["status"], self.calls), ("skipped", []))

    def test_a_put_back_never_adopts_a_foreign_merge_origin_holds(self) -> None:
        """Review round 1, put-back and the before-merge check: origin/<branch> gained a merge the lane did not make.

        A hub fault, a merge that answers `lane_elsewhere`, and a move seen by the before-merge write each put
        the entry back; `expected_head` stays the queued head.
        """
        for case in ("hub_fault", "merge_elsewhere", "moved"):
            with self.subTest(case=case):
                item = {"hub_fault": 1, "merge_elsewhere": 2, "moved": 3}[case]
                tree = self.worktree(f"back{item}")
                queued = sd_lane.enqueue_entry(tree, item, "fix: one", self.body, self.environ, manual=True,
                                               claim="deliver")["expected_head"]
                self.answers[(item, "merge")] = {"ok": False, "phase": "merge", "error": "runs on build-2",
                                                 "workflow": {"blocker": {"code": "lane_elsewhere"}}}

                def prepare(argv: list[str], log: pathlib.Path, tree: pathlib.Path = tree, case: str = case,
                            item: int = item) -> dict:
                    if argv[2] == "prepare":
                        self.foreign_merge(tree)
                        git(tree, "push", "-q", "origin", f"HEAD:refs/heads/back{item}")
                        if case == "moved":
                            self.repo_row("build-2")
                    answer = self.ship(argv, log)
                    return Runner.HUB_FAULT if case == "hub_fault" and argv[2] == "prepare" else answer
                sd_lane.run_lane(self.repo, self.environ, prepare)
                entry = self.entries()[-1]
                self.repo_row(None)
                sd_lane.cancel(self.repo, item, self.environ)  # before the check, so a failure leaves no entry behind
                self.assertEqual((entry["item"], entry["status"], entry["expected_head"]), (item, "pending", queued))

    def saved_rebase(self, branch: str, item: int, commit: str, rewrote: str | None) -> None:
        """The ship receipt a rebase policy's prepare leaves: the tip it wrote and, `rewrote`, the head it rewrote."""
        import sd_db
        from sd_db import ship
        connection = sd_db.connect(home=self.tmp)
        try:
            key = ship.receipt_key("example/pack", branch, item)
            saved = {"commit": commit, "message": "the tip\n", **({"from": rewrote} if rewrote else {})}
            ship.save(connection, key, ship.read(connection, key)[0],
                      {"repository": "example/pack", "branch": branch, "item": item, "phase": "push_dispatch",
                       "head": commit, "rebase_tip": saved})
        finally:
            connection.close()

    def test_a_put_back_after_a_pushed_rebase_is_queued_at_the_rewrite(self) -> None:
        """sd:10223: a rebase policy's prepare force-pushed its rewrite, and a put-back kept the old head.

        A retryable refusal and a move each put the entry back; `expected_head` follows the rewrite the
        receipt names for that queued head. A receipt of another head, or one with no `from`, moves nothing.
        """
        retryable = {"ok": False, "phase": "prepare", "passes_spent": 0, "error": "no timing plan",
                     "workflow": {"blocker": {"code": "timing_plan_invalid", "retryable": True}}}
        for case in ("retryable", "moved", "other_head", "no_from"):
            with self.subTest(case=case):
                item = {"retryable": 1, "moved": 2, "other_head": 3, "no_from": 4}[case]
                tree = self.worktree(f"rebased{item}")
                self.commit_file(tree, f"work{item}.txt")
                queued = sd_lane.enqueue_entry(tree, item, "fix: one", self.body, self.environ, manual=True,
                                               claim="deliver")["expected_head"]
                if case == "moved":
                    self.answers[(item, "merge")] = {"ok": False, "phase": "merge", "error": "runs on build-2",
                                                     "workflow": {"blocker": {"code": "lane_elsewhere"}}}
                rewrites: list[str] = []

                def prepare(argv: list[str], log: pathlib.Path, tree: pathlib.Path = tree, case: str = case,
                            item: int = item, queued: str = queued, rewrites: list[str] = rewrites) -> dict:
                    if argv[2] == "prepare":
                        self.commit_file(self.repo, f"base{item}.txt")
                        git(self.repo, "push", "-q", "origin", "main")
                        git(tree, "rebase", "-q", "main")
                        git(tree, "commit", "-q", "--amend", "-m", f"the tip\n\nDelivers: sd:{item}")
                        rewrites.append(git(tree, "rev-parse", "HEAD"))
                        git(tree, "push", "-q", "--force", "origin", f"HEAD:refs/heads/rebased{item}")
                        rewrote = {"other_head": "f" * 40, "no_from": None}.get(case, queued)
                        self.saved_rebase(f"rebased{item}", item, rewrites[0], rewrote)
                        if case != "moved":
                            self.calls.append(argv)
                            return retryable
                    return self.ship(argv, log)
                sd_lane.run_lane(self.repo, self.environ, prepare)
                entry = self.entries()[-1]
                sd_lane.cancel(self.repo, item, self.environ)
                want = rewrites[0] if case in ("retryable", "moved") else queued
                self.assertEqual((entry["item"], entry["status"], entry["expected_head"]), (item, "pending", want))

    def rewritten(self, tree: pathlib.Path, branch: str, item: int) -> str:
        """`tree` rebased on a main that moved and force-pushed to `branch`, as a rebase policy's prepare does."""
        self.commit_file(self.repo, f"moved-main-{item}.txt")
        git(self.repo, "push", "-q", "origin", "main")
        git(tree, "rebase", "-q", "main")
        git(tree, "commit", "-q", "--amend", "--allow-empty", "-m", f"the tip\n\nDelivers: sd:{item}")
        git(tree, "push", "-q", "--force", "origin", f"HEAD:refs/heads/{branch}")
        return git(tree, "rev-parse", "HEAD")

    def test_a_claim_follows_the_rebase_its_prepare_pushed(self) -> None:
        """sd:10312: a rewrite prepare pushed before a reclaim, or on another host, skipped `head_moved`.

        The claim reads the receipt's `rebase_tip`, so it runs at the rewrite without the queued commit:
        in the builder's own worktree prepare left there, and in a lane clone from origin. A receipt of
        another head still skips.
        """
        for case in ("own", "elsewhere", "other_head"):
            with self.subTest(case=case):
                item = {"own": 1, "elsewhere": 2, "other_head": 3}[case]
                branch = f"claimed{item}"
                if case == "own":
                    tree, [queued] = self.committed(branch, "work")
                    sd_lane.enqueue_entry(tree, item, "fix: t", self.body, self.environ, manual=True,
                                          claim="deliver")
                else:
                    [queued] = self.enqueued_elsewhere(item, branch, "work")
                    tree = self.tmp / f"scratch{item}"
                    git(self.repo, "worktree", "add", "-q", "--detach", str(tree), queued)
                rewrite = self.rewritten(tree, branch, item)
                if case != "own":
                    git(self.repo, "worktree", "remove", "--force", str(tree))
                self.saved_rebase(branch, item, rewrite, "f" * 40 if case == "other_head" else queued)
                seen: list[str] = []

                def ship(argv: list[str], log: pathlib.Path, seen: list[str] = seen) -> dict:
                    seen.append(git(pathlib.Path(argv[1]), "rev-parse", "HEAD"))
                    return self.ship(argv, log)
                self.calls.clear()
                sd_lane.run_lane(self.repo, self.environ, ship)
                entry = self.entries()[-1]
                if case == "other_head":
                    self.assertEqual((entry["status"], entry.get("code"), seen), ("skipped", sd_lane.HEAD_MOVED, []))
                else:
                    self.assertEqual((entry["status"], entry["expected_head"], seen[:1]), ("merged", rewrite, [rewrite]))

    def test_a_followed_rebase_whose_next_read_fails_stays_at_the_rewrite(self) -> None:
        """sd:10312, class pass: the row moved to the rewrite, then the checkout read failed; the put-back
        wrote the pre-prepare head back from the claim's stale copy."""
        tree, [queued] = self.committed("refollow", "work")
        sd_lane.enqueue_entry(tree, 1, "fix: t", self.body, self.environ, manual=True, claim="deliver")
        rewrite = self.rewritten(tree, "refollow", 1)
        self.saved_rebase("refollow", 1, rewrite, queued)
        real, calls = sd_lane.checkout_for, []

        def checkout_for(*args: Any) -> dict:
            calls.append(args)
            if len(calls) == 2:
                raise sd_lane.LaneError("git rev-parse failed", code=sd_lane.PUBLISH_UNKNOWN)
            return real(*args)
        with patch_family(sd_lane, "checkout_for", checkout_for):
            sd_lane.run_lane(self.repo, self.environ, self.ship)
        entry = self.entries()[0]
        self.assertEqual((entry["status"], entry["expected_head"], self.calls), ("pending", rewrite, []))

    def test_a_claim_whose_rebase_receipt_cannot_be_read_stays_pending(self) -> None:
        """sd:10312, unknown reads: the receipt read failed; the moved entry is not skipped."""
        tree, _ = self.committed("unread", "work")
        sd_lane.enqueue_entry(tree, 1, "fix: t", self.body, self.environ, manual=True, claim="deliver")
        self.rewritten(tree, "unread", 1)

        def unread(*args: Any) -> bool:
            raise sd_lane.LaneError("the hub database did not answer", code=sd_lane.HUB_UNAVAILABLE)
        with patch_family(sd_lane, "prepared_rebase", unread):
            sd_lane.run_lane(self.repo, self.environ, self.ship)
        entry = self.entries()[0]
        self.assertEqual((entry["status"], "holder" in entry, self.calls), ("pending", False, []))

    def test_an_own_worktree_that_moved_on_its_branch_skips_head_moved(self) -> None:
        """sd:3413. The builder committed or amended after enqueue; the run never advises removing its branch."""
        for amended in (False, True):
            with self.subTest(amended=amended):
                item = 1 + amended
                tree, _ = self.committed(f"moved{item}", "work")
                sd_lane.enqueue_entry(tree, item, "fix: t", self.body, self.environ, manual=True, claim="deliver")
                git(tree, "commit", "-q", *(["--amend"] if amended else []), "--allow-empty", "-m", "more")
                sd_lane.run_lane(self.repo, self.environ, self.ship)
                entry = self.entries()[-1]
                self.assertEqual((entry["status"], entry.get("code"), self.calls), ("skipped", sd_lane.HEAD_MOVED, []))
                self.assertIn(str(tree), entry["reason"])
                self.assertFalse(self.made(item).exists())

    def test_a_failing_branch_read_of_a_moved_own_worktree_leaves_the_entry_pending(self) -> None:
        """sd:3413, unknown reads: the moved own worktree's branch read failed; not a skip, not a fall-through."""
        tree, _ = self.committed("moved", "work")
        sd_lane.enqueue_entry(tree, 1, "fix: t", self.body, self.environ, manual=True, claim="deliver")
        git(tree, "commit", "-q", "--allow-empty", "-m", "more")
        with self.failing("branch"):
            answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        entry = self.entries()[0]
        self.assertEqual((entry["status"], "holder" in entry, self.calls), ("pending", False, []))
        self.assertIn("not skipped", answer["stopped"])

    def test_an_entry_with_no_worktree_never_reads_the_runners_directory_as_its_own(self) -> None:
        """sd:3413, codex review: `Path("")` is the current directory, which may hold the branch at another head."""
        tree, [head] = self.committed("topic", "work")
        sd_lane.enqueue_entry(tree, 1, "fix: t", self.body, self.environ, manual=True, claim="deliver")
        sd_lane.update(self.store(), lambda rows: rows[0].update(worktree=""))
        git(self.repo, "worktree", "remove", "--force", str(tree))
        git(self.repo, "branch", "-D", "topic")
        decoy = self.tmp / "decoy"
        git(self.tmp, "clone", "-q", "-b", "topic", str(self.origin), str(decoy))
        git(decoy, "-c", "user.email=t@example.test", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "x")
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(decoy)
        heads: list[str] = []

        def ship(argv: list[str], log: pathlib.Path) -> dict:
            heads.append(git(pathlib.Path(argv[1]), "rev-parse", "HEAD"))
            return self.ship(argv, log)
        sd_lane.run_lane(self.repo, self.environ, ship)
        self.assertEqual((self.entries()[0]["status"], heads[:1]), ("merged", [head]))

    def test_a_retry_never_starts_from_a_foreign_merge(self) -> None:
        """Review round 1, retry: the worktree's HEAD is a merge the lane did not make; the retry never starts there.

        The runner would skip the old head too, so the retry refuses it as a
        moved head (sd:6057) and queues nothing.
        """
        tree = self.worktree("again")
        sd_lane.enqueue_entry(tree, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")

        def blocked(argv: list[str], log: pathlib.Path) -> dict:
            self.foreign_merge(tree)
            self.ship(argv, log)
            return {"ok": False, "phase": "review_blocked", "error": "a blocking finding"}
        sd_lane.run_lane(self.repo, self.environ, blocked)
        with self.assertRaises(sd_lane.LaneError) as refused:
            sd_lane.retry(self.repo, 1, self.environ)
        self.assertEqual((refused.exception.code, [row["status"] for row in self.entries()]),
                         (sd_lane.HEAD_MOVED, ["failed"]))

    def test_a_chain_of_pushed_catch_ups_after_two_reclaims_still_runs(self) -> None:
        """Codex review: prepare pushed a catch-up, died, was reclaimed, caught up again; both merges are its own."""
        [head] = self.enqueued_elsewhere(1, "topic", "work")
        [_, second] = self.catch_ups("topic", head, 2)
        seen: list[str] = []

        def ship(argv: list[str], log: pathlib.Path) -> dict:
            seen.append(git(pathlib.Path(argv[1]), "rev-parse", "HEAD"))
            return self.ship(argv, log)
        sd_lane.run_lane(self.repo, self.environ, ship)
        self.assertEqual((self.entries()[0]["status"], seen[:1]), ("merged", [second]))

    def test_a_failed_read_of_a_catch_ups_parents_leaves_the_entry_pending(self) -> None:
        """Codex review: origin holds a valid catch-up, and the read of its parents fails; unknown, not head_moved."""
        [head] = self.enqueued_elsewhere(1, "topic", "work")
        [merge] = self.catch_ups("topic", head, 1)
        real_lane, real_publish = sd_lane.lane_git, sd_lane.publish_git

        def parents_read(args: tuple[str, ...]) -> bool:
            return any(merge in arg for arg in args) and args[0] in ("rev-parse", "rev-list", "cat-file", "log")

        def lane_git(worktree: pathlib.Path, *args: str) -> str | None:
            return None if parents_read(args) else real_lane(worktree, *args)

        def publish_git(root: pathlib.Path, *args: str) -> subprocess.CompletedProcess | None:
            return None if parents_read(args) else real_publish(root, *args)
        with patch_family(sd_lane, "lane_git", lane_git), patch_family(sd_lane, "publish_git", publish_git):
            answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        entry = self.entries()[0]
        self.assertEqual((entry["status"], "holder" in entry, self.calls), ("pending", False, []))
        self.assertIn("stopped", answer)

    def test_a_lane_worktree_landing_names_the_builders_worktree_and_host(self) -> None:
        """Codex review: the builder's worktree stays on the host that enqueued it; the note says where and how."""
        self.enqueued_elsewhere(1, "topic", "work")
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        [(_, body, _)] = self.notes
        kept = self.tmp / "topic"
        self.assertIn(f"{kept} stays on build-2", body)
        self.assertTrue(body.endswith(f"Remove on build-2: git -C {kept} worktree remove {kept}"), body)

    def test_a_lane_worktree_is_removed_when_its_entry_fails(self) -> None:
        """Failure table, end: the runner removes the lane worktree and the branch it made, whatever the outcome."""
        self.enqueued_elsewhere(1, "topic", "work")
        self.answers[(1, "prepare")] = {"ok": False, "phase": "prepare", "error": "review blocked"}
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual(self.entries()[0]["status"], "failed")
        self.assertEqual((self.made().exists(), git(self.repo, "branch", "--list", "topic")), (False, ""))

    def test_a_lane_worktree_whose_delivery_is_pending_is_kept(self) -> None:
        """Review of sd:9923: the runner removed the lane worktree `sd-ship reconcile` runs in."""
        self.enqueued_elsewhere(1, "topic", "work")
        self.answers[(1, "merge")] = DELIVERY_HELD
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual((self.entries()[0]["status"], self.entries()[0].get("delivery_pending")), ("merged", True))
        self.assertTrue(self.made().exists())

    def test_a_lane_worktree_is_kept_when_its_train_may_have_landed(self) -> None:
        """Review of sd:9923: the retry of an entry whose train may have landed removed the lane worktree,
        though only a reconcile ends that entry: a prepare's `train_landed` refusal, and a row the lane
        marked `train_landed` that fails another way."""
        self.enqueued_elsewhere(1, "topic", "work")
        self.answers[(1, "prepare")] = {"ok": False, "phase": "prepare", "passes_spent": 0,
                                        "error": "this member's train may be in origin/main",
                                        "workflow": {"blocker": {"code": "train_landed", "retryable": True}}}
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual(self.entries()[0]["status"], "pending")
        self.assertTrue(self.made().exists())

    def test_a_lane_worktree_is_kept_when_a_landed_train_entry_fails(self) -> None:
        self.enqueued_elsewhere(1, "topic", "work")
        sd_lane.update(self.store(), lambda rows: rows[0].update({sd_lane.TRAIN_LANDED: "sd-train/abc"}))
        self.answers[(1, "prepare")] = {"ok": False, "phase": "prepare", "error": "review blocked"}
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual(self.entries()[0]["status"], "pending")
        self.assertTrue(self.made().exists())

    def test_a_lane_worktree_is_kept_when_the_run_stops_after_a_held_merge(self) -> None:
        """Class pass of sd:9923: a hub stop after the merge returned no row, and the worktree went."""
        self.enqueued_elsewhere(1, "topic", "work")
        self.answers[(1, "merge")] = DELIVERY_HELD
        with patch_family(sd_lane, "owe_post_merge", side_effect=sd_lane.Stop("the hub went away")):
            sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertTrue(self.made().exists())

    def test_a_lane_worktree_is_kept_when_the_merge_call_is_interrupted(self) -> None:
        """Class pass of sd:9923: the merge may have landed with its delivery pending; unknown keeps it."""
        self.enqueued_elsewhere(1, "topic", "work")

        def ship(argv: list[str], log: pathlib.Path) -> dict:
            if argv[2] == "merge":
                raise KeyboardInterrupt
            return self.ship(argv, log)
        with self.assertRaises(KeyboardInterrupt):
            sd_lane.run_lane(self.repo, self.environ, ship)
        self.assertTrue(self.made().exists())

    def test_a_remote_branch_that_moved_skips_head_moved(self) -> None:
        """Failure table, worktree: the fetched head is neither `expected_head` nor its catch-up merge."""
        self.enqueued_elsewhere(1, "topic", "work")
        self.pushed_on_top("topic")
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        entry = self.entries()[0]
        self.assertEqual((entry["status"], entry.get("code"), self.calls), ("skipped", "head_moved", []))

    def test_a_deleted_remote_branch_skips_head_gone(self) -> None:
        """Failure table, worktree: `origin/<branch>` was deleted after enqueue."""
        self.enqueued_elsewhere(1, "topic", "work")
        git(self.origin, "update-ref", "-d", "refs/heads/topic")
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        entry = self.entries()[0]
        self.assertEqual((entry["status"], entry.get("code"), self.calls), ("skipped", sd_lane.HEAD_GONE, []))
        self.assertIn("lane retry", entry["reason"])

    def test_a_failing_read_or_fetch_of_origin_leaves_the_entry_pending(self) -> None:
        """Failure table, worktree: an unknown answer is not a skip; back to pending at its place, the run stops."""
        self.enqueued_elsewhere(1, "topic", "work")
        for verb in ("ls-remote", "fetch"):
            with self.subTest(verb=verb):
                with self.failing(verb):
                    answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
                entry = self.entries()[0]
                self.assertEqual((entry["status"], "holder" in entry, self.calls), ("pending", False, []))
                self.assertIn("origin", answer["stopped"])
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual(self.entries()[0]["status"], "merged")

    def test_a_failing_local_read_leaves_the_entry_pending(self) -> None:
        """Codex class pass, unknown reads: a failed worktree list or local branch read is not a skip or a failure."""
        self.enqueued_elsewhere(1, "topic", "work")
        for verb in ("worktree", "rev-parse"):
            with self.subTest(verb=verb):
                with self.failing(verb):
                    answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
                entry = self.entries()[0]
                self.assertEqual((entry["status"], "holder" in entry, self.calls), ("pending", False, []))
                self.assertIn("not skipped", answer["stopped"])
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual(self.entries()[0]["status"], "merged")

    def test_a_head_check_with_no_answer_before_prepare_leaves_the_entry_pending(self) -> None:
        """Codex class pass, unknown reads: the head check before prepare has no answer; no skip, no failure."""
        self.enqueued_elsewhere(1, "topic", "work")

        def unknown(tree: pathlib.Path, expected: str) -> bool:
            raise sd_lane.LaneError("git rev-parse failed; the entry is not skipped.", code=sd_lane.PUBLISH_UNKNOWN)
        with patch_family(sd_lane, "at_head", unknown):
            answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        entry = self.entries()[0]
        self.assertEqual((entry["status"], "holder" in entry, self.calls), ("pending", False, []))
        self.assertIn("not skipped", answer["stopped"])
        self.assertFalse(self.made().exists())

    def test_a_local_branch_at_another_commit_skips_branch_busy(self) -> None:
        """Failure table, worktree: a local branch of that name at another commit, or checked out at another head."""
        for checked_out in (False, True):
            with self.subTest(checked_out=checked_out):
                item = 1 + checked_out
                self.enqueued_elsewhere(item, f"topic{item}", "work")
                if checked_out:
                    git(self.repo, "worktree", "add", "-q", "-b", f"topic{item}", str(self.tmp / "busy"), "main")
                else:
                    git(self.repo, "branch", f"topic{item}", "main")
                sd_lane.run_lane(self.repo, self.environ, self.ship)
                entry = self.entries()[-1]
                self.assertEqual((entry["status"], entry.get("code"), self.calls), ("skipped", "branch_busy", []))

    def test_a_leftover_lane_worktree_at_another_head_is_remade(self) -> None:
        """Failure table, worktree: a killed run left its lane worktree and branch at another head."""
        [head] = self.enqueued_elsewhere(1, "topic", "work")
        self.made().parent.mkdir(parents=True, exist_ok=True)
        git(self.repo, "worktree", "add", "-q", "-b", "topic", str(self.made()), "main")
        heads: list[str] = []

        def ship(argv: list[str], log: pathlib.Path) -> dict:
            heads.append(git(pathlib.Path(argv[1]), "rev-parse", "HEAD"))
            return self.ship(argv, log)
        sd_lane.run_lane(self.repo, self.environ, ship)
        self.assertEqual((heads[:1], self.entries()[0]["status"]), ([head], "merged"))
        self.assertFalse(self.made().exists())

    def test_a_leftover_lane_worktree_at_the_head_is_reused_and_its_branch_kept(self) -> None:
        """sd:3483: a killed run's lane worktree at the head runs the entry; this run did not make its branch."""
        [head] = self.enqueued_elsewhere(1, "topic", "work")
        self.made().parent.mkdir(parents=True, exist_ok=True)
        git(self.repo, "fetch", "-q", "origin", "topic")
        git(self.repo, "worktree", "add", "-q", "-b", "topic", str(self.made()), head)
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual(self.entries()[0]["status"], "merged")
        self.assertEqual((self.made().exists(), git(self.repo, "rev-parse", "refs/heads/topic")), (False, head))

    def test_a_leftover_lane_worktree_keeps_a_branch_origin_lacks(self) -> None:
        """sd:3483. A killed run's lane worktree went with `git branch -D`, though the lane may not have made the branch."""
        self.enqueued_elsewhere(1, "topic", "work")
        self.made().parent.mkdir(parents=True, exist_ok=True)
        git(self.repo, "worktree", "add", "-q", "-b", "topic", str(self.made()), "main")
        git(self.made(), "commit", "-q", "--allow-empty", "-m", "on no remote")
        unpushed = git(self.made(), "rev-parse", "HEAD")
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        entry = self.entries()[0]
        self.assertEqual((entry["status"], entry.get("code"), self.calls), ("skipped", sd_lane.BRANCH_BUSY, []))
        self.assertEqual(git(self.repo, "rev-parse", "refs/heads/topic"), unpushed)
        self.assertFalse(self.made().exists())

    def test_a_pending_entry_with_no_branch_fails_and_does_not_loop(self) -> None:
        """Failure table, worktree: an entry another host left with no branch has nothing to fetch; it fails once."""
        self.enqueued_elsewhere(1, "topic", "work")
        sd_lane.update(self.store(), lambda rows: rows[0].update(branch=None))
        answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        entry = self.entries()[0]
        self.assertEqual((entry["status"], entry.get("code"), self.calls), ("failed", "no_branch", []))
        self.assertNotIn("stopped", answer)

    def test_a_leftover_lane_folder_git_no_longer_knows_is_replaced(self) -> None:
        """Failure table, worktree: the lane folder exists but is no registered worktree; the runner remakes it.

        Gate round 1: the stale folder is renamed aside, never deleted, so no new deletion path exists.
        """
        self.enqueued_elsewhere(1, "topic", "work")
        self.made().mkdir(parents=True)
        (self.made() / "stale.txt").write_text("left by a killed run\n", encoding="utf-8")
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        [aside] = self.made().parent.glob(f"{self.made().name}.stale-*")
        self.assertEqual((self.entries()[0]["status"], (aside / "stale.txt").read_text(encoding="utf-8")),
                         ("merged", "left by a killed run\n"))

    def test_an_expired_lease_on_another_host_is_no_proof_that_it_stopped(self) -> None:
        """Failure table, claim (sd:4660): a holder on another host may be asleep, not dead, once its lease passed.

        The lane host used to reclaim it at claim, so a satellite that woke could merge beside the lane host.
        Now the claim refuses and writes nothing; the sleeper's token still holds, and only a stop proof,
        here the operator's release, lets the lane host run the entry.
        """
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        entry = sd_lane.claim_entry(self.store(), "sleeper")
        sd_lane.update(self.store(), lambda rows: rows[0]["holder"].update(host="build-2")
                       or rows[0].update(lease_until="2020-01-01T00:00:00Z"))
        before = self.rows()
        answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertNotIn("reclaimed", answer)
        self.assertIn("is no proof that build-2 stopped", answer["stopped"])
        self.assertIn("sd-ship lane cancel 1 --expected-claim sleeper:prepare", answer["stopped"])
        self.assertEqual((self.calls, self.rows()), ([], before))
        sd_lane.renew(self.store(), entry, "sleeper")  # the sleeper wakes: its claim still holds, so it alone runs
        sd_lane.cancel(self.repo, 1, self.environ, expected_claim="sleeper:prepare")
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual(self.entries()[0]["status"], "merged")

    def test_a_holder_on_another_host_is_settled_by_its_own_host_once_its_pid_is_gone(self) -> None:
        """Failure table, claim (sd:4660): the holder's own machine proves the death by its pid, and settles it."""
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        sd_lane.claim_entry(self.store(), "gone")
        runner = subprocess.Popen([sys.executable, "-c", ""])
        runner.wait()
        sd_lane.update(self.store(), lambda rows: rows[0]["holder"].update(host="build-2", pid=runner.pid))
        self.assertEqual(sd_lane.runner_write(self.store(), sd_lane.reclaim_dead), [])  # not this machine's to judge
        with mock.patch("sd_db.ship.this_host", lambda: "build-2"):
            settled = sd_lane.runner_write(self.store(), sd_lane.reclaim_dead)
        self.assertEqual(([row["status"] for row in settled], self.entries()[0]["status"]), (["pending"], "pending"))

    def test_a_move_during_prepare_puts_the_entry_back_and_the_new_host_claims_it(self) -> None:
        """Failure table, before merge: the lane moved mid-prepare; no merge here, the entry keeps its place."""
        self.repo_row()
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        sd_lane.enqueue_entry(self.worktree("second"), 2, "fix: two", self.body, self.environ, manual=True, claim="deliver")

        def prepared_then_moved(argv: list[str], log: pathlib.Path) -> dict:
            answer = self.ship(argv, log)
            self.repo_row("build-2")
            return answer
        answer = sd_lane.run_lane(self.repo, self.environ, prepared_then_moved)
        self.assertEqual([c[2] for c in self.calls], ["prepare"])
        self.assertIn("runs on build-2", answer["stopped"])
        one = self.entries()[0]
        self.assertEqual((one["status"], "holder" in one, one["moved_off"]["host"]), ("pending", False, sd_lane.this_host()))
        with mock.patch("sd_db.ship.this_host", lambda: "build-2"):
            self.assertEqual((sd_lane.claim_entry(self.store(), "new-host") or {}).get("item"), 1)

    def test_a_demotion_during_prepare_puts_the_entry_back(self) -> None:
        """sd:4044, codex pass: the fence refuses before the merge; the entry keeps its place, as on a move."""
        self.repo_row()
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")

        def prepared_then_demoted(argv: list[str], log: pathlib.Path) -> dict:
            import sd_db
            from sd_db import writes
            connection = sd_db.connect(home=self.tmp)
            try:
                writes.set_setting(connection, "sd.hub_name", "hub.example.test")
            finally:
                connection.close()
            return self.ship(argv, log)
        with mock.patch("sd_db.tailnet.this_name", lambda: "old-hub.example.test"):
            answer = sd_lane.run_lane(self.repo, self.environ, prepared_then_demoted)
        self.assertEqual([c[2] for c in self.calls], ["prepare"])
        self.assertIn("runs on the hub, hub.example.test, not on this machine", answer["stopped"])
        one = self.entries()[0]
        self.assertEqual((one["status"], "holder" in one), ("pending", False))

    def test_a_lane_host_that_cannot_be_read_before_the_merge_stops_with_no_merge(self) -> None:
        """Failure table, before merge: clones that disagree on the host; no merge starts and the run stops."""
        self.repo_row()
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")

        def prepared_then_unknown(argv: list[str], log: pathlib.Path) -> dict:
            import sd_db
            connection = sd_db.connect(home=self.tmp)
            try:
                sd_db.upsert_repo(connection, str(self.tmp / "clone-2"), remote="https://github.com/example/pack.git",
                                  managed=1)
                connection.execute("UPDATE repo SET lane_host = 'build-2' WHERE path = ?", (str(self.tmp / "clone-2"),))
            finally:
                connection.close()
            return self.ship(argv, log)
        answer = sd_lane.run_lane(self.repo, self.environ, prepared_then_unknown)
        self.assertEqual([c[2] for c in self.calls], ["prepare"])
        self.assertIn("Cannot read the lane host before the merge", answer["stopped"])
        self.assertEqual((self.entries()[0]["status"], self.entries()[0]["step"]), ("running", "prepare"))

    def test_a_merge_that_answers_lane_elsewhere_puts_the_entry_back(self) -> None:
        """Failure table, merge: `sd-ship merge` refused `lane_elsewhere`; the runner treats it as a move."""
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        self.answers[(1, "merge")] = {"ok": False, "phase": "merge", "error": "The lane for example/pack runs on build-2",
                                      "workflow": {"blocker": {"code": "lane_elsewhere"}}}
        answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        entry = self.entries()[0]
        self.assertEqual((entry["status"], "holder" in entry, entry["moved_off"]["host"]),
                         ("pending", False, sd_lane.this_host()))
        self.assertIn("runs on build-2", answer["stopped"])

    def test_the_ship_locks_lane_elsewhere_reaches_the_runner_as_that_code(self) -> None:
        """Failure table, merge: the lock's `LaneElsewhere` is a `WorkflowError`; its JSON names `lane_elsewhere`."""
        from sd_db.ship import LaneElsewhere
        answer = sd_lane.sd_ship_workflow.failure("merge", LaneElsewhere("example/pack", "build-2", None))
        self.assertEqual(answer["workflow"]["blocker"]["code"], "lane_elsewhere")

    def test_enqueue_off_the_lane_host_forwards_to_it(self) -> None:
        """Failure table, lane host routing: enqueue elsewhere records the entry for the lane host (sd:6884)."""
        self.repo_row("build-2")
        entry = sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, claim="deliver")
        self.assertEqual((entry["status"], entry["forwarded_to"]), ("pending", "build-2"))
        self.assertEqual(self.entries()[0]["forwarded_to"], "build-2")

    def test_enqueue_on_the_lane_host_forwards_nothing(self) -> None:
        self.repo_row(sd_lane.this_host())
        entry = sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, claim="deliver")
        self.assertNotIn("forwarded_to", entry)

    def test_every_verb_but_run_works_off_the_lane_host(self) -> None:
        """Failure table, verbs: with the lane on another host, the queue verbs work here; only `run` refuses."""
        import argparse
        self.repo_row("build-2")
        tree, _ = self.committed("topic", "work")
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, claim="deliver")
        sd_lane.update(self.store(), lambda rows: rows[0].update(status="failed"))
        parser = argparse.ArgumentParser()
        sd_lane.add_lane_verbs(parser.add_subparsers(dest="command"))
        verbs = (["enqueue", "--item", "2", "--title", "fix: t", "--body-file", str(self.body), "--deliver"], ["list"],
                 ["move", "2", "top"], ["hold", "2"], ["release", "2"], ["cancel", "2"], ["retry", "1"], ["run"])
        codes = []
        for argv in verbs:
            with contextlib.chdir(tree), mock.patch.dict(os.environ, self.environ), \
                    contextlib.redirect_stdout(io.StringIO()) as said:
                code = sd_lane.lane_main(parser.parse_args(["lane", *argv]))
            codes.append((argv[0], code, json.loads(said.getvalue()).get("code")))
        self.assertEqual(codes, [(verb[0], 0, None) for verb in verbs[:-1]] + [("run", 3, "lane_elsewhere")])


class Retrying(SharedQueue):
    def imported_blocked(self, tree: pathlib.Path, head: str) -> None:
        """Item 1, failed at `head` by a run on this host, its commit not on origin; `retry` takes it from there."""
        row = {"id": "entry-blocked", "repository": self.store().repository, "item": 1, "worktree": str(tree),
               "branch": git(tree, "branch", "--show-current") or None, "expected_head": head, "title": "t",
               "body": "Item: sd:1\n", "acceptance": None, "authority": "manual", "claim": "deliver",
               "status": "failed", "enqueued_on": sd_lane.this_host(), "enqueued_at": "2026-10-01T00:00:00Z",
               "finished_at": "2026-10-01T01:00:00Z", "position": 1}
        sd_lane.update(self.store(), lambda rows: rows.append(row))

    def test_retry_of_an_imported_blocked_entry_publishes_its_head(self) -> None:
        """Failure table, retry: the commit is in this checkout, not on origin; retry publishes it, then queues."""
        tree, [head] = self.committed("topic", "work")
        self.imported_blocked(tree, head)
        self.assertEqual((self.remote_tip("topic"), self.git_verbs), (None, []))  # history is not published
        retried = sd_lane.retry(self.repo, 1, self.environ)
        self.assertEqual((retried["status"], retried["branch"], self.remote_tip("topic")), ("pending", "topic", head))

    def test_retry_of_an_entry_on_the_default_branch_refuses_before_any_push(self) -> None:
        """Failure table, retry: an older version queued a main checkout; retry pushes nothing to main."""
        before = self.remote_tip("main")
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "unreviewed")
        self.imported_blocked(self.repo, git(self.repo, "rev-parse", "HEAD"))
        rows = self.rows()
        with self.assertRaises(sd_lane.LaneError) as refused:
            sd_lane.retry(self.repo, 1, self.environ)
        # The local head and branch reads are not publish steps.
        remote = [verb for verb in self.git_verbs if verb not in ("rev-parse", "branch")]
        self.assertEqual((refused.exception.code, self.rows(), self.remote_tip("main"), remote),
                         (sd_lane.DEFAULT_BRANCH, rows, before, ["ls-remote"]))

    def test_retry_after_the_branch_and_worktree_went_refuses_and_writes_no_row(self) -> None:
        """Failure table, retry: the commit is gone here and on origin; `head_gone` names where it was queued."""
        tree, [head] = self.committed("topic", "work")
        self.imported_blocked(tree, head)
        git(self.repo, "worktree", "remove", "--force", str(tree))
        git(self.repo, "branch", "-D", "topic")
        git(self.repo, "reflog", "expire", "--expire=now", "--all")
        git(self.repo, "gc", "-q", "--prune=now")
        before = self.rows()
        with self.assertRaises(sd_lane.LaneError) as refused:
            sd_lane.retry(self.repo, 1, self.environ)
        self.assertEqual(refused.exception.code, sd_lane.HEAD_GONE)
        self.assertIn(f"run the retry on {sd_lane.this_host()}", str(refused.exception))
        self.assertEqual((self.rows(), self.entries()[0]["status"]), (before, "failed"))

    def test_a_rerun_after_a_kill_between_the_retry_push_and_its_row_queues_one_entry(self) -> None:
        """Failure table, retry: killed between the push and the row write."""
        tree, [head] = self.committed("topic", "work")
        self.imported_blocked(tree, head)
        with patch_family(sd_lane, "add_entry", side_effect=Killed), self.assertRaises(Killed):
            sd_lane.retry(self.repo, 1, self.environ)
        self.assertEqual(self.remote_tip("topic"), head)
        self.git_verbs.clear()
        sd_lane.retry(self.repo, 1, self.environ)
        self.assertNotIn("push", self.git_verbs)
        self.assertEqual([row["status"] for row in self.entries()], ["failed", "pending"])


class RetryCancelled(SharedQueue):
    """sd:3389. `lane retry` takes a cancelled entry, bound to the head the caller read; one test per failure-table row."""

    def cancelled(self, item: int = 1) -> tuple[pathlib.Path, str]:
        """Item `item` enqueued from its own worktree with one commit, then cancelled; the worktree and its head."""
        tree, [head] = self.committed(f"topic-{item}", "work")
        sd_lane.enqueue_entry(tree, item, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        sd_lane.cancel(self.repo, item, self.environ)
        self.git_verbs.clear()  # the enqueue's own publish
        return tree, head

    def test_a_cancelled_entry_joins_the_queue_last_at_its_head(self) -> None:
        """Failure table, write: the retried entry is a plain pending entry after every other one; it jumps nothing."""
        self.cancelled(1)
        for item in (2, 3):
            sd_lane.enqueue_entry(self.committed(f"topic-{item}", "work")[0], item, "fix: t", self.body, self.environ,
                                  claim="deliver")
        head = self.entries()[0]["expected_head"]
        retried = sd_lane.retry(self.repo, 1, self.environ, expected_head=head)
        self.assertEqual((retried["status"], retried["expected_head"], retried["authority"], retried["retried"]["status"]),
                         ("pending", head, "manual", "cancelled"))
        pending = [row["item"] for row in self.entries() if row["status"] == "pending"]
        self.assertEqual(pending, [2, 3, 1])
        self.assertEqual([(row["item"], row["status"]) for row in self.entries() if row["item"] == 1],
                         [(1, "cancelled"), (1, "pending")])
        self.assertNotIn("held", retried)
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual([int(call[call.index("--item") + 1]) for call in self.calls if call[2] == "prepare"], [2, 3, 1])

    def test_a_cancelled_entry_needs_the_expected_head_and_a_stale_one_is_refused(self) -> None:
        """Failure table, read: without the head the caller showed, or with another one, nothing is pushed or written."""
        _, head = self.cancelled()
        before = self.rows()
        with self.assertRaisesRegex(sd_lane.LaneError, "--expected-head"):
            sd_lane.retry(self.repo, 1, self.environ)
        with self.assertRaises(sd_lane.LaneError) as refused:
            sd_lane.retry(self.repo, 1, self.environ, expected_head="0" * 40)
        self.assertEqual(refused.exception.code, sd_lane.STALE_HEAD)
        self.assertEqual((self.rows(), [verb for verb in self.git_verbs if verb == "push"]), (before, []))

    def test_a_cancelled_entry_whose_branch_moved_on_origin_is_refused(self) -> None:
        """Failure table, read: the builder pushed past the cancelled head; a retry would ship scope nobody saw."""
        tree, head = self.cancelled()
        git(tree, "commit", "-q", "--allow-empty", "-m", "more")
        git(tree, "push", "-q", "origin", "topic-1")
        before = self.rows()
        with self.assertRaises(sd_lane.LaneError) as refused:
            sd_lane.retry(self.repo, 1, self.environ, expected_head=head)
        self.assertEqual(refused.exception.code, sd_lane.HEAD_MOVED)
        self.assertIn(git(tree, "rev-parse", "HEAD"), str(refused.exception))
        self.assertEqual((self.rows(), self.remote_tip("topic-1"), "push" in self.git_verbs),
                         (before, git(tree, "rev-parse", "HEAD"), False))

    def test_a_cancelled_entry_whose_worktree_moved_is_refused(self) -> None:
        """Failure table, read: the builder committed past the cancelled head but has not pushed."""
        tree, head = self.cancelled()
        git(tree, "commit", "-q", "--allow-empty", "-m", "more")
        before = self.rows()
        with self.assertRaises(sd_lane.LaneError) as refused:
            sd_lane.retry(self.repo, 1, self.environ, expected_head=head)
        self.assertEqual(refused.exception.code, sd_lane.HEAD_MOVED)
        self.assertEqual((self.rows(), self.remote_tip("topic-1")), (before, head))

    def test_a_cancelled_entry_whose_head_already_merged_is_refused(self) -> None:
        """Failure table, read: `sd-ship` merged a head that holds the cancelled one; a retry would ship it twice."""
        tree, head = self.cancelled()
        child = git(tree, "commit-tree", f"{head}^{{tree}}", "-p", head, "-m", "prepare's catch-up")
        for merged, phase in ((head, "merged"), (child, "merged"), (child, "merge_dispatch")):
            self.merged_receipt("topic-1", 1, merged, phase)
            before = self.rows()
            with self.assertRaises(sd_lane.LaneError) as refused:
                sd_lane.retry(self.repo, 1, self.environ, expected_head=head)
            self.assertEqual(refused.exception.code, sd_lane.ALREADY_MERGED, phase)
            self.assertIn("1" * 40, str(refused.exception))
            self.assertEqual((self.rows(), "push" in self.git_verbs), (before, False))
        # A merged head this checkout cannot read is unknown, not "not merged".
        self.merged_receipt("topic-1", 1, "2" * 40)
        with self.assertRaises(sd_lane.LaneError) as refused:
            sd_lane.retry(self.repo, 1, self.environ, expected_head=head)
        self.assertEqual(refused.exception.code, sd_lane.PUBLISH_UNKNOWN)
        # A later head on the same branch is a follow-up nobody merged yet; it is queued again.
        self.merged_receipt("topic-1", 1, head)
        git(tree, "commit", "-q", "--allow-empty", "-m", "follow-up")
        later = git(tree, "rev-parse", "HEAD")
        sd_lane.enqueue_entry(tree, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        sd_lane.cancel(self.repo, 1, self.environ)
        self.assertEqual(sd_lane.retry(self.repo, 1, self.environ, expected_head=later)["expected_head"], later)

    def test_a_branch_that_moves_after_the_check_is_skipped_by_the_runner(self) -> None:
        """Failure table, publish: the builder pushes between the publish and the write; the run skips it.

        A push before the publish is refused there (`tip_past`, sd:6057).
        """
        tree, head = self.cancelled()
        real = sd_lane.require_published

        def builder_pushes_after(*args: Any) -> None:
            real(*args)
            git(tree, "commit", "-q", "--allow-empty", "-m", "more")
            git(tree, "push", "-q", "origin", "topic-1")
        with patch_family(sd_lane, "require_published", builder_pushes_after):
            self.assertEqual(sd_lane.retry(self.repo, 1, self.environ, expected_head=head)["expected_head"], head)
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual((self.entries()[-1]["status"], self.entries()[-1]["code"], self.calls),
                         ("skipped", sd_lane.HEAD_MOVED, []))

    def test_an_entry_fix_handed_back_to_its_builder_is_not_retried(self) -> None:
        """pack sd:8584 round 1: Fix cancels a failed entry and hands its worktree to a builder (`handed_back`).

        A Retry or Re-queue from a page read before the Fix would put that worktree back in the lane while the
        builder edits it; it is refused at the read and again in the write's transaction, and queues nothing.
        """
        _, head = self.cancelled()

        def hand_back(rows: list[dict[str, Any]]) -> None:
            for row in rows:
                if row["item"] == 1:
                    row["handed_back"] = {"run": "run-1"}
        real = sd_lane.require_published

        def fix_lands_first(*args: Any) -> None:
            real(*args)
            sd_lane.update(self.store(), hand_back)
        before = self.rows()
        with patch_family(sd_lane, "require_published", fix_lands_first), \
                self.assertRaises(sd_lane.LaneError) as refused:
            sd_lane.retry(self.repo, 1, self.environ, expected_head=head)
        self.assertEqual(refused.exception.code, "handed_back")
        self.assertEqual(len(self.rows()), len(before) + 1, "only the hand-back's own row was written")
        with self.assertRaises(sd_lane.LaneError) as refused:
            sd_lane.retry(self.repo, 1, self.environ, expected_head=head)
        self.assertEqual(refused.exception.code, "handed_back")
        self.assertIn("handed back to its builder", str(refused.exception))
        self.assertEqual([row["status"] for row in self.entries() if row["item"] == 1], ["cancelled"])

    def test_a_successor_moved_above_a_cancelled_entry_is_the_one_retried(self) -> None:
        """Failure table, read: a newer entry of the item ended at a position above the cancelled one.

        The retry takes that newer entry, the item's last by enqueue order (sd:3412), never the cancelled one.
        """
        sd_lane.enqueue_entry(self.committed("topic-2", "work")[0], 2, "fix: t", self.body, self.environ, claim="deliver")
        _, head = self.cancelled(1)
        sd_lane.enqueue_entry(self.tmp / "topic-1", 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        sd_lane.move(self.repo, 1, "top", self.environ)
        sd_lane.update(self.store(), lambda rows: [row.update(status="failed") for row in rows
                                                   if row["item"] == 1 and row["status"] == "pending"])
        self.assertEqual([(row["item"], row["status"]) for row in self.entries() if row["item"] == 1][-1],
                         (1, "cancelled"))
        retried = sd_lane.retry(self.repo, 1, self.environ, expected_head=head)
        self.assertEqual((retried["retried"]["status"], retried["expected_head"]), ("failed", head))
        self.assertEqual([row["status"] for row in self.entries() if row["item"] == 1],
                         ["failed", "cancelled", "pending"])

    def test_a_successor_written_between_the_read_and_the_write_is_refused(self) -> None:
        """Failure table, write: the transaction finds the item's entry it read is no longer its newest."""
        _, head = self.cancelled()
        real = sd_lane.require_published

        def another_entry_lands_first(*args: Any) -> None:
            real(*args)
            sd_lane.update(self.store(), lambda rows: rows.append(
                {**rows[0], "id": "later", "position": 9, "status": "merged", "merge_commit": "merged-1"}))
        with patch_family(sd_lane, "require_published", another_entry_lands_first):
            with self.assertRaises(sd_lane.LaneError) as refused:
                sd_lane.retry(self.repo, 1, self.environ, expected_head=head)
        self.assertEqual(refused.exception.code, sd_lane.SUPERSEDED)
        self.assertEqual([row["status"] for row in self.entries()], ["cancelled", "merged"])

    def test_a_failed_branch_read_is_unknown_and_writes_nothing(self) -> None:
        """Failure table, read: `ls-remote` did not answer; that is not "the branch did not move"."""
        _, head = self.cancelled()
        before = self.rows()
        with self.failing("ls-remote"), self.assertRaises(sd_lane.LaneError) as refused:
            sd_lane.retry(self.repo, 1, self.environ, expected_head=head)
        self.assertEqual((refused.exception.code, self.rows(), "push" in self.git_verbs),
                         (sd_lane.PUBLISH_UNKNOWN, before, False))

    def test_a_rerun_after_a_kill_between_the_push_and_the_row_queues_one_entry(self) -> None:
        """Failure table, publish: origin lost the branch after the cancel; killed after the push, before the row."""
        tree, head = self.cancelled()
        git(tree, "push", "-q", "origin", "--delete", "topic-1")
        with patch_family(sd_lane, "add_entry", side_effect=Killed), self.assertRaises(Killed):
            sd_lane.retry(self.repo, 1, self.environ, expected_head=head)
        self.assertEqual((self.remote_tip("topic-1"), [row["status"] for row in self.entries()]), (head, ["cancelled"]))
        self.git_verbs.clear()
        sd_lane.retry(self.repo, 1, self.environ, expected_head=head)
        self.assertNotIn("push", self.git_verbs)
        self.assertEqual([row["status"] for row in self.entries()], ["cancelled", "pending"])


class RetryMoved(SharedQueue):
    """sd:6057. `lane retry` refuses a failed entry whose branch moved, as enqueue does (sd:5989).

    The lane skipped such an entry as head_moved once it reached the head of
    the queue; the retry now refuses it before anything is pushed or queued.
    """

    def failed(self) -> tuple[pathlib.Path, str]:
        """Item 1 enqueued from its own worktree with one commit, then failed in prepare."""
        tree, [head] = self.committed("topic-1", "work")
        sd_lane.enqueue_entry(tree, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        self.answers[(1, "prepare")] = {"ok": False, "phase": "review_blocked", "error": "a blocking finding"}
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual(self.entries()[-1]["status"], "failed")
        self.git_verbs.clear()
        return tree, head

    def test_a_failed_entry_whose_worktree_moved_is_refused(self) -> None:
        tree, head = self.failed()
        git(tree, "commit", "-q", "--allow-empty", "-m", "review fix")
        before = self.rows()
        with self.assertRaises(sd_lane.LaneError) as refused:
            sd_lane.retry(self.repo, 1, self.environ)
        self.assertEqual(refused.exception.code, sd_lane.HEAD_MOVED)
        self.assertIn("Enqueue the new head", str(refused.exception))
        self.assertEqual((self.rows(), self.remote_tip("topic-1"), "push" in self.git_verbs), (before, head, False))

    def test_a_failed_entry_whose_branch_moved_on_origin_is_refused(self) -> None:
        tree, head = self.failed()
        git(tree, "commit", "-q", "--allow-empty", "-m", "review fix")
        git(tree, "push", "-q", "origin", "topic-1")
        git(tree, "reset", "-q", "--hard", head)  # the worktree is back at the head; origin is not
        before = self.rows()
        with self.assertRaises(sd_lane.LaneError) as refused:
            sd_lane.retry(self.repo, 1, self.environ)
        self.assertEqual(refused.exception.code, sd_lane.HEAD_MOVED)
        self.assertEqual((self.rows(), "push" in self.git_verbs), (before, False))

    def test_a_failed_entry_at_its_head_is_queued_again(self) -> None:
        _, head = self.failed()
        self.assertEqual(sd_lane.retry(self.repo, 1, self.environ)["expected_head"], head)


class CancelMerged(SharedQueue):
    """sd:5743. `lane cancel` clears a prepared entry whose head a ship receipt shows merged; nothing else changes."""

    def setUp(self) -> None:
        """GitHub answers no read unless a test fakes one (`github`): the closed-PR fallback never runs `gh`."""
        super().setUp()
        import sd_ship_remote

        class Offline:
            def __init__(self, *args: Any) -> None:
                self.prefix, self.repository = "repos/example/pack", "example/pack"

            def api(self, path: str) -> Any:
                raise RuntimeError("no GitHub in this test")
        patcher = mock.patch.object(sd_ship_remote, "GitHub", Offline)
        patcher.start()
        self.addCleanup(patcher.stop)

    def prepared(self) -> str:
        """Item 1 enqueued without merge authority from its own worktree, run to `prepared`; its queued head."""
        tree, [head] = self.committed("topic-1", "work")
        sd_lane.enqueue_entry(tree, 1, "fix: one", self.body, self.environ, claim="deliver")
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual([row["status"] for row in self.entries()], ["prepared"])
        return head

    def test_a_prepared_entry_whose_head_merged_by_hand_is_cancelled(self) -> None:
        """sd:5743: merged by a manual `sd-ship merge` on another branch than its imported entry names."""
        head = self.prepared()
        self.merged_receipt("brief-by-hand", 1, head)
        cancelled = sd_lane.cancel(self.repo, 1, self.environ)
        self.assertEqual((cancelled["status"], [row["status"] for row in self.entries()]), ("cancelled", ["cancelled"]))
        self.assertIn(f"merged at {'1' * 40}", cancelled["reason"])
        self.assertIn(sd_lane.this_host(), cancelled["reason"])

    def test_a_prepared_entry_whose_catch_up_merged_is_cancelled(self) -> None:
        """A receipt at a later head that holds the queued one, such as prepare's catch-up, is the same work landed."""
        head = self.prepared()
        tree = self.tmp / "topic-1"
        git(tree, "commit", "-q", "--allow-empty", "-m", "catch-up")
        self.merged_receipt("topic-1", 1, git(tree, "rev-parse", "HEAD"))
        self.assertEqual(sd_lane.cancel(self.repo, 1, self.environ)["status"], "cancelled")
        self.assertEqual(self.entries()[0]["expected_head"], head)

    def test_a_refusal_runs_no_live_gh(self) -> None:
        """Lane review of sd:12634: the closed-PR fallback reads GitHub; a refusal test stubs it, never `gh` on PATH."""
        self.prepared()
        bin_dir = self.tmp / "gh-bin"
        bin_dir.mkdir()
        marker = self.tmp / "gh-ran"
        (bin_dir / "gh").write_text(f"#!/bin/sh\ntouch '{marker}'\nexit 1\n")
        (bin_dir / "gh").chmod(0o755)
        with mock.patch.dict(os.environ, {"PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"}), \
                self.assertRaises(sd_lane.LaneError):
            sd_lane.cancel(self.repo, 1, self.environ)
        self.assertFalse(marker.exists(), "a refusal test ran the live gh")

    def test_a_prepared_entry_without_a_merged_receipt_holding_its_head_is_refused(self) -> None:
        """Evidence: no receipt, a dispatch only, another item's receipt, and a merge of other work each refuse."""
        head = self.prepared()
        main = git(self.repo, "rev-parse", "main")
        for receipt in ((), ("topic-1", 1, head, "merge_dispatch"), ("topic-1", 2, head), ("main", 1, main)):
            if receipt:
                self.merged_receipt(*receipt)
            before = self.rows()
            with self.assertRaises(sd_lane.LaneError) as refused:
                sd_lane.cancel(self.repo, 1, self.environ)
            self.assertIn("no merged ship receipt", str(refused.exception), receipt)
            self.assertEqual(self.rows(), before, receipt)
        # A merged head this checkout cannot read is unknown, not "not merged".
        self.merged_receipt("other", 1, "2" * 40)
        with self.assertRaises(sd_lane.LaneError) as refused:
            sd_lane.cancel(self.repo, 1, self.environ)
        self.assertEqual(refused.exception.code, sd_lane.PUBLISH_UNKNOWN)
        self.assertEqual(self.entries()[0]["status"], "prepared")

    def test_a_done_items_prepared_entry_whose_head_is_absent_here_is_cancelled(self) -> None:
        """pack sd:6805: a head another machine queued, never fetched here, cannot be read; a done item's
        merged receipt is the proof. While the item is open the absent head stays unknown and refuses."""
        import sd_db
        self.prepared()
        absent = "3" * 40
        sd_lane.update(self.store(), lambda rows: rows[0].update(expected_head=absent))
        self.merged_receipt("topic-1", 1, "2" * 40)
        with self.assertRaises(sd_lane.LaneError) as refused:
            sd_lane.cancel(self.repo, 1, self.environ)
        self.assertEqual(refused.exception.code, sd_lane.PUBLISH_UNKNOWN)
        connection = sd_db.connect(home=self.tmp)
        try:
            if connection.execute("SELECT 1 FROM item WHERE id = 1").fetchone():
                connection.execute("UPDATE item SET status = 'done' WHERE id = 1")
            else:
                connection.execute("INSERT INTO item(id, kind, title, status, created_at, updated_at) VALUES "
                                   "(1, 'task', 'one', 'done', '2026-10-09T00:00:00Z', '2026-10-09T00:00:00Z')")
            connection.commit()
        finally:
            connection.close()
        cancelled = sd_lane.cancel(self.repo, 1, self.environ)
        self.assertEqual((cancelled["status"], [row["status"] for row in self.entries()]), ("cancelled", ["cancelled"]))
        self.assertIn(f"sd:1 is done; its receipt merged at {'1' * 40}", cancelled["reason"])

    def test_a_done_items_imported_entry_without_a_receipt_is_cancelled(self) -> None:
        """sd:10381: the old file queue kept no ship receipt, and a satellite merge writes none on the hub.
        A done item's imported entry is cancelled; an open item's, or a done item's own entry, refuses."""
        import sd_db
        self.prepared()

        def refused() -> None:
            before = self.rows()
            with self.assertRaisesRegex(sd_lane.LaneError, "no merged ship receipt"):
                sd_lane.cancel(self.repo, 1, self.environ)
            self.assertEqual(self.rows(), before)

        sd_lane.update(self.store(), lambda rows: rows[0].update(imported_from="queue.json"))
        refused()  # the item is open
        connection = sd_db.connect(home=self.tmp)
        try:
            connection.execute("INSERT OR REPLACE INTO item(id, kind, title, status, created_at, updated_at) VALUES "
                               "(1, 'task', 'one', 'done', '2026-10-09T00:00:00Z', '2026-10-09T00:00:00Z')")
            connection.commit()
        finally:
            connection.close()
        sd_lane.update(self.store(), lambda rows: rows[0].update(imported_from=None))
        refused()  # done, but an entry this lane queued has a receipt to show
        sd_lane.update(self.store(), lambda rows: rows[0].update(imported_from="queue.json"))
        cancelled = sd_lane.cancel(self.repo, 1, self.environ)
        self.assertEqual((cancelled["status"], [row["status"] for row in self.entries()]), ("cancelled", ["cancelled"]))
        self.assertIn("sd:1 is done; the old file queue kept no ship receipt", cancelled["reason"])

    def test_a_done_items_imported_entry_whose_receipt_excludes_its_head_is_refused(self) -> None:
        """sd:10381 review: a receipt this clone reads, at a head that does not hold the queued one, says
        other work merged; the done item's file-queue fallback is only for an item with no receipt."""
        import sd_db
        self.prepared()
        sd_lane.update(self.store(), lambda rows: rows[0].update(imported_from="queue.json"))
        connection = sd_db.connect(home=self.tmp)
        try:
            connection.execute("INSERT OR REPLACE INTO item(id, kind, title, status, created_at, updated_at) VALUES "
                               "(1, 'task', 'one', 'done', '2026-10-09T00:00:00Z', '2026-10-09T00:00:00Z')")
            connection.commit()
        finally:
            connection.close()
        self.merged_receipt("main", 1, git(self.repo, "rev-parse", "main"))
        before = self.rows()
        with self.assertRaisesRegex(sd_lane.LaneError, "no merged ship receipt"):
            sd_lane.cancel(self.repo, 1, self.environ)
        self.assertEqual(self.rows(), before)

    def item_at(self, status: str, fields: dict | None = None) -> None:
        """Item 1's row at `status`, with `fields` as its JSON fields."""
        import sd_db
        connection = sd_db.connect(home=self.tmp)
        try:
            connection.execute("INSERT OR REPLACE INTO item(id, kind, title, status, fields, created_at, updated_at) "
                               "VALUES (1, 'task', 'one', ?, ?, '2026-10-09T00:00:00Z', '2026-10-09T00:00:00Z')",
                               (status, json.dumps(fields or {})))
            connection.commit()
        finally:
            connection.close()

    def lane_rows(self) -> tuple[list[int], list[int]]:
        """Item ids Landing now lists, and the ids of the Queues panel's lane rows."""
        import sd_db
        from sd_db import today
        connection = sd_db.connect(home=self.tmp, write=False)
        try:
            return ([entry["id"] for entry in today.landing(connection)["entries"]],
                    [row["id"] for row in today.queues(connection) if row["queue"] == "lane"])
        finally:
            connection.close()

    def test_a_set_aside_items_prepared_entry_is_cancelled_and_leaves_landing(self) -> None:
        """sd:14539: a parked or cancelled item's stale prepared entry, with no merge proof, is cancelled;
        Landing now and Queues drop it, and the branch on origin stays for a later retry."""
        cancelled = {"completion": {"outcome": "cancelled", "item": 1, "reason": "not needed"}}
        for status, fields, word in (("parked", None, "parked"), ("done", cancelled, "cancelled")):
            with self.subTest(status=word):
                self.setUp()
                head = self.prepared()
                self.item_at(status, fields)
                # A done item's prepared entry already leaves Landing; a parked one's lists until the cancel.
                self.assertEqual(self.lane_rows(), ([], []) if status == "done" else ([1], [1]))
                self.git_verbs.clear()
                row = sd_lane.cancel(self.repo, 1, self.environ)
                self.assertEqual((row["status"], [each["status"] for each in self.entries()]),
                                 ("cancelled", ["cancelled"]))
                self.assertIn(f"sd:1 is {word}", row["reason"])
                self.assertEqual(self.lane_rows(), ([], []))
                self.assertEqual((self.remote_tip("topic-1"), "push" in self.git_verbs), (head, False))

    def test_an_open_items_prepared_entry_without_proof_still_refuses(self) -> None:
        """sd:14539: only parking or a cancel sets the entry aside; an in_progress or done item refuses."""
        self.prepared()
        for status in ("in_progress", "blocked", "done"):
            with self.subTest(status=status):
                self.item_at(status, {"completion": {"outcome": "delivered"}} if status == "done" else None)
                before = self.rows()
                with self.assertRaisesRegex(sd_lane.LaneError, "no merged ship receipt"):
                    sd_lane.cancel(self.repo, 1, self.environ)
                self.assertEqual(self.rows(), before)

    def test_a_parked_items_cancelled_entry_is_queued_again_by_a_manual_retry(self) -> None:
        """sd:14539: the cancel keeps the branch, so `lane retry --manual` at the head queues the work again."""
        head = self.prepared()
        self.item_at("parked")
        sd_lane.cancel(self.repo, 1, self.environ)
        self.item_at("in_progress")  # unparked
        retried = sd_lane.retry(self.repo, 1, self.environ, manual=True, expected_head=head)
        self.assertEqual((retried["status"], retried["expected_head"], retried["authority"]),
                         ("pending", head, "manual"))
        self.assertEqual([row["status"] for row in self.entries()], ["cancelled", "pending"])

    def github(self, answer: Any) -> Any:
        """GitHub answering every pull-request read with `answer`, an exception raising."""
        import sd_ship_remote

        class Api:
            prefix, repository = "repos/example/pack", "example/pack"

            def __init__(self, *args: Any) -> None:
                pass

            def api(self, path: str) -> Any:
                if isinstance(answer, Exception):
                    raise answer
                return answer
        stack = contextlib.ExitStack()
        stack.enter_context(mock.patch.object(sd_ship_remote, "GitHub", Api))
        stack.enter_context(mock.patch.object(sd_ship_remote, "slug", lambda url: "example/pack"))
        return stack

    @staticmethod
    def pull(head: str, number: int = 7, **fields: Any) -> dict[str, Any]:
        return {"number": number, "head": {"ref": "topic-1", "sha": head}, "state": "closed",
                "merged_at": None, **fields}

    def refused(self, answer: Any) -> None:
        before = self.rows()
        with self.github(answer), self.assertRaisesRegex(sd_lane.LaneError, "no merged ship receipt"):
            sd_lane.cancel(self.repo, 1, self.environ)
        self.assertEqual(self.rows(), before)

    def test_a_prepared_entry_whose_pull_request_closed_unmerged_is_cancelled(self) -> None:
        """sd:12634: no merged receipt, but GitHub shows the branch's pull request at its head closed unmerged."""
        head = self.prepared()
        with self.github([self.pull(head, 7)]):
            cancelled = sd_lane.cancel(self.repo, 1, self.environ)
        self.assertEqual((cancelled["status"], [row["status"] for row in self.entries()]), ("cancelled", ["cancelled"]))
        self.assertIn("pull request #7 from topic-1 closed unmerged", cancelled["reason"])

    def test_a_closed_entry_is_cancelled_beside_a_live_one_that_stays(self) -> None:
        """sd:12793: a build's pull request #7 closed unmerged, and the item went on from another branch
        whose pull request is open. The closed entry goes; the live one stays prepared, as before."""
        head = self.prepared()
        tree, [live] = self.committed("topic-2", "redo")
        sd_lane.enqueue_entry(tree, 1, "fix: one", self.body, self.environ, claim="deliver")
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual([row["status"] for row in self.entries()], ["prepared", "prepared"])
        open_pull = {**self.pull(live, 9, state="open"), "head": {"ref": "topic-2", "sha": live}}
        with self.github([self.pull(head, 7), open_pull]):
            cancelled = sd_lane.cancel(self.repo, 1, self.environ)
        self.assertEqual([(row["branch"], row["status"]) for row in self.entries()],
                         [("topic-1", "cancelled"), ("topic-2", "prepared")])
        self.assertIn("pull request #7 from topic-1 closed unmerged", cancelled["reason"])
        self.refused([open_pull])  # the live entry alone has no proof

    def test_a_closed_entry_newer_than_a_live_one_is_refused(self) -> None:
        """sd:12793 review: an older entry's pull request is open and the newer one's closed. Cancelling
        the newer would leave a cancelled entry as the item's newest, so retry would read it and Landing hide
        the live one; the cancel refuses and nothing changes."""
        head = self.prepared()
        tree, [newer] = self.committed("topic-2", "redo")
        sd_lane.enqueue_entry(tree, 1, "fix: one", self.body, self.environ, claim="deliver")
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        closed_pull = {**self.pull(newer, 9), "head": {"ref": "topic-2", "sha": newer}}
        self.refused([self.pull(head, 7, state="open"), closed_pull])
        self.assertEqual([(row["branch"], row["status"]) for row in self.entries()],
                         [("topic-1", "prepared"), ("topic-2", "prepared")])

    def test_a_closed_pull_request_at_a_head_that_holds_the_entrys_is_proof(self) -> None:
        """sd:12634: the branch moved on past the queued head (a catch-up), then its pull request closed."""
        self.prepared()
        tree = self.tmp / "topic-1"
        git(tree, "commit", "-q", "--allow-empty", "-m", "catch-up")
        with self.github([self.pull(git(tree, "rev-parse", "HEAD"), 8)]):
            self.assertEqual(sd_lane.cancel(self.repo, 1, self.environ)["status"], "cancelled")

    def rebased(self) -> str:
        """Prepare's rebase of item 1's queued head onto main: the same tree, not a descendant, kept as `head`."""
        tree = self.tmp / "topic-1"
        new = git(tree, "commit-tree", "HEAD^{tree}", "-p", git(self.repo, "rev-parse", "main"), "-m", "rebased")
        sd_lane.update(self.store(), lambda rows: rows[0].update(head=new))
        return new

    def test_a_closed_pull_request_at_the_head_prepare_published_is_proof(self) -> None:
        """sd:12634 review round 2: prepare rebased the queued head and pushed that; the pull request closed at
        the published head, which does not hold the queued one, is the entry's own."""
        self.prepared()
        new = self.rebased()
        with self.github([self.pull(new, 11)]):
            cancelled = sd_lane.cancel(self.repo, 1, self.environ)
        self.assertEqual((cancelled["status"], [row["status"] for row in self.entries()]), ("cancelled", ["cancelled"]))
        self.assertIn(f"pull request #11 from topic-1 closed unmerged at {new}", cancelled["reason"])

    def test_a_closed_pull_request_past_the_head_prepare_published_is_proof(self) -> None:
        """A later push on the rebased branch, then the close: its head holds the published one."""
        self.prepared()
        new = self.rebased()
        later = git(self.tmp / "topic-1", "commit-tree", f"{new}^{{tree}}", "-p", new, "-m", "later")
        with self.github([self.pull(later, 12)]):
            self.assertEqual(sd_lane.cancel(self.repo, 1, self.environ)["status"], "cancelled")

    def test_a_published_head_that_moved_since_the_read_is_not_used(self) -> None:
        """The proof read at one published head is stale once the entry names another; a head that is no
        commit name, as an old row may keep, is never matched."""
        import sd_ship_remote
        self.prepared()
        new = self.rebased()
        with self.github([self.pull(new)]):
            class Moving(sd_ship_remote.GitHub):  # type: ignore[misc, valid-type]
                def api(inner, path: str) -> Any:
                    sd_lane.update(self.store(), lambda rows: rows[0].update(head="6" * 40))
                    return super().api(path)
            with mock.patch.object(sd_ship_remote, "GitHub", Moving), \
                    self.assertRaisesRegex(sd_lane.LaneError, "no merged ship receipt"):
                sd_lane.cancel(self.repo, 1, self.environ)
        self.assertEqual(self.entries()[0]["status"], "prepared")
        sd_lane.update(self.store(), lambda rows: rows[0].update(head="topic-1"))
        self.refused([self.pull("topic-1")])

    def test_an_unrelated_closed_pull_request_is_no_proof(self) -> None:
        """sd:12634 review: a closed pull request from the branch at a head that does not hold the entry's,
        such as an earlier one, says nothing of the queued work; neither does one at an unreadable head."""
        self.prepared()
        main = git(self.repo, "rev-parse", "main")
        self.refused([self.pull(main)])
        self.refused([self.pull("5" * 40)])  # absent here: unknown, not proof

    def test_a_prepared_entry_whose_pull_request_is_open_merged_or_unread_is_refused(self) -> None:
        """sd:12634: an open or merged pull request from the branch, beside the closed one, or an answer of
        another shape, or none, is no proof; nothing changes."""
        head = self.prepared()
        closed = self.pull(head)
        for answer in ([closed, self.pull(head, 9, state="open")],
                       [closed, self.pull(head, 9, merged_at="2026-12-01T00:00:00Z")],
                       [], {}, [closed, "text"], [{**closed, "head": {"ref": "topic-1"}}],
                       [{**closed, "number": "7"}], [{**closed, "head": {"ref": "topic-1-old", "sha": head}}],
                       RuntimeError("no answer")):
            with self.subTest(answer=answer):
                self.refused(answer)

    def test_a_closed_read_for_another_head_is_not_used(self) -> None:
        """sd:12634: the entry moved to another head after GitHub was read; the stale answer refuses."""
        head = self.prepared()
        import sd_ship_remote
        real = sd_ship_remote.GitHub

        with self.github([self.pull(head)]):
            fake = sd_ship_remote.GitHub

            class Moving(fake):  # type: ignore[misc, valid-type]
                def api(inner, path: str) -> Any:
                    sd_lane.update(self.store(), lambda rows: rows[0].update(expected_head="4" * 40))
                    return super().api(path)
            with mock.patch.object(sd_ship_remote, "GitHub", Moving), \
                    self.assertRaisesRegex(sd_lane.LaneError, "no merged ship receipt"):
                sd_lane.cancel(self.repo, 1, self.environ)
        self.assertIs(sd_ship_remote.GitHub, real)
        self.assertEqual(self.entries()[0]["status"], "prepared")

    def test_an_unreadable_receipt_proves_no_merge_and_blocks_no_other_cancel(self) -> None:
        """Failures: a receipt that cannot be read is no proof, so it refuses, and a pending cancel is as before."""
        import sd_db
        self.prepared()
        connection = sd_db.connect(home=self.tmp)
        try:
            connection.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', 'ship:bad', "
                               "'2026-10-22T00:00:00Z', 'not json')")
        finally:
            connection.close()
        with self.assertRaisesRegex(sd_lane.LaneError, "no merged ship receipt"):
            sd_lane.cancel(self.repo, 1, self.environ)
        self.assertEqual(self.entries()[0]["status"], "prepared")
        sd_lane.enqueue_entry(self.committed("topic-2", "work")[0], 2, "fix: two", self.body, self.environ, claim="deliver")
        self.assertEqual(sd_lane.cancel(self.repo, 2, self.environ)["status"], "cancelled")



class CancelEnded(SharedQueue):
    """pack sd:5838. `lane cancel` clears an item's newest failed or skipped entries, so Landing drops the item."""

    def ended(self, *statuses: str) -> None:
        """Item 1 enqueued once per status, each entry ended at its status before the next enqueue."""
        tree, _ = self.committed("topic-1", "work")
        for index, status in enumerate(statuses):
            sd_lane.enqueue_entry(tree, 1, "fix: one", self.body, self.environ, claim="deliver")
            sd_lane.update(self.store(), lambda rows, status=status, index=index: rows[-1].update(
                status=status, reason=f"{status} {index}", finished_at="2026-10-22T00:00:00Z"))

    def landing(self) -> list[int]:
        import sd_db
        from sd_db import today
        connection = sd_db.connect(home=self.tmp, write=False)
        try:
            return [entry["id"] for entry in today.landing(connection)["entries"]]
        finally:
            connection.close()

    def test_a_failed_entry_is_cancelled_and_leaves_landing(self) -> None:
        """Every failed entry since the item's last merge goes, else the older one would show in Landing."""
        self.ended("failed", "failed")
        self.assertEqual(self.landing(), [1])
        cancelled = sd_lane.cancel(self.repo, 1, self.environ)
        self.assertEqual((cancelled["status"], [row["status"] for row in self.entries()]),
                         ("cancelled", ["cancelled", "cancelled"]))
        self.assertIn(sd_lane.this_host(), cancelled["reason"])
        self.assertIn("it was failed: failed 1", cancelled["reason"])  # the failure stays readable
        self.assertEqual(self.landing(), [])

    def test_a_fault_between_two_cancelled_rows_lands_neither(self) -> None:
        """Steps: the rows are one hub transaction; a fault after the first leaves both failed, and a rerun ends it."""
        self.ended("failed", "failed")
        real, written = sd_lane.store, []

        def store(connection: Any, repository: str, entry: dict) -> None:
            if written:
                raise sqlite3.OperationalError("the hub went away")
            written.append(entry["id"])
            real(connection, repository, entry)
        with patch_family(sd_lane, "store", store), self.assertRaises(sd_lane.LaneError) as refused:
            sd_lane.cancel(self.repo, 1, self.environ)
        self.assertEqual((refused.exception.code, len(written), [row["status"] for row in self.entries()]),
                         (sd_lane.HUB_UNAVAILABLE, 1, ["failed", "failed"]))
        sd_lane.cancel(self.repo, 1, self.environ)
        self.assertEqual(self.landing(), [])

    def test_a_skipped_entry_is_cancelled(self) -> None:
        self.ended("skipped")
        self.assertEqual(sd_lane.cancel(self.repo, 1, self.environ)["status"], "cancelled")
        self.assertEqual(self.landing(), [])

    def test_a_failed_entry_under_a_cancelled_retry_is_cancelled(self) -> None:
        """A retry cancelled while pending sits above the failure; Landing skips it and shows the failure."""
        self.ended("failed", "cancelled")
        self.assertEqual(self.landing(), [1])
        cancelled = sd_lane.cancel(self.repo, 1, self.environ)
        self.assertIn("it was failed: failed 0", cancelled["reason"])
        self.assertEqual([row["status"] for row in self.entries()], ["cancelled", "cancelled"])
        self.assertEqual(self.landing(), [])

    def test_a_failed_entry_before_a_merge_or_a_prepared_one_stays(self) -> None:
        """History before the item's newest merged or prepared entry is not rewritten; prepared keeps its proof."""
        self.ended("failed", "merged", "skipped")
        sd_lane.cancel(self.repo, 1, self.environ)
        self.assertEqual([row["status"] for row in self.entries()], ["failed", "merged", "cancelled"])
        self.assertEqual(self.landing(), [])

    def test_a_failed_entry_after_a_prepared_one_is_cancelled_alone(self) -> None:
        self.ended("prepared", "failed")
        sd_lane.cancel(self.repo, 1, self.environ)
        self.assertEqual([row["status"] for row in self.entries()], ["prepared", "cancelled"])

    def test_an_item_with_only_merged_or_cancelled_entries_is_refused(self) -> None:
        self.ended("merged", "cancelled")
        before = self.rows()
        with self.assertRaisesRegex(sd_lane.LaneError, "no pending entry"):
            sd_lane.cancel(self.repo, 1, self.environ)
        self.assertEqual(self.rows(), before)

    def bundle_failed_then_owner_merged(self, closes: tuple[int, ...] = (2,)) -> None:
        """Item 1's bundle entry, closing `closes`, failed twice on topic-1; then item 1 merged alone on topic-3."""
        tree, _ = self.committed("topic-1", "work")
        for index in range(2):
            sd_lane.enqueue_entry(tree, 1, "fix: one", self.body, self.environ, claim="deliver", closes=closes)
            sd_lane.update(self.store(), lambda rows, index=index: rows[-1].update(
                status="failed", reason=f"failed {index}", finished_at="2026-10-22T00:00:00Z"))
        sd_lane.enqueue_entry(self.committed("topic-3", "alone")[0], 1, "fix: one", self.body, self.environ,
                              claim="deliver")
        sd_lane.update(self.store(), lambda rows: rows[-1].update(status="merged"))

    def held(self, item: int) -> bool:
        import sd_db
        from sd_db import build_queue
        connection = sd_db.connect(home=self.tmp, write=False)
        try:
            return build_queue.held_elsewhere(connection, item, "topic-9")
        finally:
            connection.close()

    def test_a_close_cancels_the_failed_bundle_entries_that_hold_it(self) -> None:
        """sd:14949. Item 2 rode only in item 1's `closes`: neither cancel matched, and the failures held its
        work for good, so a bundle drop of it refused. Cancelling item 2 ends them, the owner's merge kept."""
        self.bundle_failed_then_owner_merged()
        self.assertTrue(self.held(2))
        cancelled = sd_lane.cancel(self.repo, 2, self.environ)
        self.assertEqual([row["status"] for row in self.entries()], ["cancelled", "cancelled", "merged"])
        self.assertIn("for sd:2; it was failed: failed 1", cancelled["reason"])
        self.assertFalse(self.held(2))

    def item_row(self, item: int, status: str, fields: dict | None = None) -> None:
        import sd_db
        connection = sd_db.connect(home=self.tmp)
        try:
            connection.execute("INSERT OR REPLACE INTO item(id, kind, title, status, fields, created_at, updated_at) "
                               "VALUES (?, 'task', 'member', ?, ?, '2026-10-09T00:00:00Z', '2026-10-09T00:00:00Z')",
                               (item, status, json.dumps(fields or {})))
            connection.commit()
        finally:
            connection.close()

    def test_a_close_leaves_failures_that_hold_another_open_member(self) -> None:
        """sd:14949 review. The bundle entries close item 3 too: cancelling item 2 would release item 3's
        work with no word, so it refuses, naming item 3, while item 3 is open or has no row."""
        self.bundle_failed_then_owner_merged(closes=(2, 3))
        for status in (None, "in_progress", "blocked"):
            with self.subTest(status=status):
                if status:
                    self.item_row(3, status)
                before = self.rows()
                with self.assertRaisesRegex(sd_lane.LaneError, r"hold sd:3's work too"):
                    sd_lane.cancel(self.repo, 2, self.environ)
                self.assertEqual(self.rows(), before)
                self.assertTrue(self.held(3))

    def test_a_close_cancels_failures_whose_other_members_are_done_or_parked(self) -> None:
        """sd:14949 review: a done or parked member has no work left for the entries to hold."""
        for status in ("done", "parked"):
            with self.subTest(status=status):
                self.setUp()
                self.bundle_failed_then_owner_merged(closes=(2, 3))
                self.item_row(3, status)
                sd_lane.cancel(self.repo, 2, self.environ)
                self.assertEqual([row["status"] for row in self.entries()], ["cancelled", "cancelled", "merged"])

    def test_a_close_leaves_a_failure_its_owner_still_reads(self) -> None:
        """sd:14949. Item 1's newest entry is the failure: its own Fix or Retry reads it, so cancelling item 2
        refuses and names the cancel of item 1 instead."""
        tree, _ = self.committed("topic-1", "work")
        sd_lane.enqueue_entry(tree, 1, "fix: one", self.body, self.environ, claim="deliver", closes=(2,))
        sd_lane.update(self.store(), lambda rows: rows[-1].update(status="failed", reason="red"))
        before = self.rows()
        with self.assertRaisesRegex(sd_lane.LaneError, r"sd:1's newest entry.*lane cancel 1"):
            sd_lane.cancel(self.repo, 2, self.environ)
        self.assertEqual(self.rows(), before)

    def test_a_parked_close_cancels_its_own_prepared_entry_before_the_bundle_failure(self) -> None:
        """sd:14949 lane prepare: item 2's own prepared entry comes first; a newer failed bundle of item 1
        that closes item 2 made the owner guard refuse the parked item's cancel before it was reached."""
        sd_lane.enqueue_entry(self.committed("topic-2", "own")[0], 2, "fix: two", self.body, self.environ,
                              claim="deliver")
        sd_lane.update(self.store(), lambda rows: rows[-1].update(status="prepared"))
        tree, _ = self.committed("topic-1", "work")
        sd_lane.enqueue_entry(tree, 1, "fix: one", self.body, self.environ, claim="deliver", closes=(2,))
        sd_lane.update(self.store(), lambda rows: rows[-1].update(status="failed", reason="red"))
        self.item_row(2, "parked")
        row = sd_lane.cancel(self.repo, 2, self.environ)
        self.assertIn("sd:2 is parked", row["reason"])
        self.assertEqual([each["status"] for each in self.entries()], ["cancelled", "failed"])

    def test_a_close_cancels_bundle_failures_under_its_owners_newer_one(self) -> None:
        """sd:14949. Item 1's newest failure is on a split branch that does not close item 2; the older bundle
        failures are history to item 1, so cancelling item 2 ends them and leaves item 1's newest as it is."""
        tree, _ = self.committed("topic-1", "work")
        sd_lane.enqueue_entry(tree, 1, "fix: one", self.body, self.environ, claim="deliver", closes=(2,))
        sd_lane.update(self.store(), lambda rows: rows[-1].update(status="failed", reason="bundle"))
        sd_lane.enqueue_entry(self.committed("topic-3", "split")[0], 1, "fix: one", self.body, self.environ,
                              claim="deliver")
        sd_lane.update(self.store(), lambda rows: rows[-1].update(status="failed", reason="split"))
        sd_lane.cancel(self.repo, 2, self.environ)
        self.assertEqual([row["status"] for row in self.entries()], ["cancelled", "failed"])
        self.assertFalse(self.held(2))

    def test_a_bound_cancel_of_a_failed_entry_is_refused(self) -> None:
        """`--expected-claim` names a running claim; a failed entry has none, so it refuses as before (sd:3330)."""
        self.ended("failed")
        before = self.rows()
        with self.assertRaises(sd_lane.LaneError) as stale:
            sd_lane.cancel(self.repo, 1, self.environ, expected_claim="seen:prepare")
        self.assertEqual((stale.exception.code, self.rows()), (sd_lane.STALE_CLAIM, before))


class HubDown(SharedQueue):
    def setUp(self) -> None:
        self.authority = sd_lane.default_runner_merge  # the real reader, before the suite replaces it
        super().setUp()

    def test_a_manual_enqueue_on_a_coowned_repository_refuses_hub_unavailable_too(self) -> None:
        """Lane review of sd:14073. With the database down nobody read the row, which may say `auto`; the
        ownership question came before the queue read and refused the enqueue as ownership_refused."""
        tree, _ = self.committed("topic", "work")
        others = sd_lib.RemoteAnswer(False, True, "example/pack lets operator-two push too",
                                     sd_lib.COOWNED_QUESTION, ("operator-two",))
        before = self.rows()
        self.git_verbs.clear()
        with patch_family(sd_lane, "default_ownership", lambda root: others), \
                patch_family(sd_lane, "default_runner_merge", self.authority), \
                mock.patch.dict(os.environ, self.environ), \
                mock.patch("sd_db.database.connect", side_effect=OSError(61, "Connection refused")), \
                self.assertRaises(sd_lane.LaneError) as caught:
            sd_lane.enqueue_entry(tree, 2, "fix: t", self.body, self.environ, manual=True, claim="deliver")
        self.assertEqual(caught.exception.code, sd_lane.HUB_UNAVAILABLE, caught.exception)
        self.assertEqual((self.rows(), "push" in self.git_verbs), (before, False))

    def test_every_verb_refuses_hub_unavailable_and_writes_nothing(self) -> None:
        """Failure table, hub down: an unreachable hub refuses each lane verb with `hub_unavailable`."""
        import argparse
        tree, _ = self.committed("topic", "work")
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, claim="deliver")
        before = self.rows()
        self.git_verbs.clear()
        parser = argparse.ArgumentParser()
        sd_lane.add_lane_verbs(parser.add_subparsers(dest="command"))
        verbs = (["enqueue", "--item", "2", "--title", "fix: t", "--body-file", str(self.body), "--deliver"], ["list"],
                 ["retry", "1"], ["cancel", "1"], ["move", "1", "top"], ["hold", "1"], ["release", "1"], ["run"])
        for argv in verbs:
            with self.subTest(verb=argv[0]), contextlib.chdir(tree), mock.patch.dict(os.environ, self.environ), \
                    mock.patch("sd_db.database.connect", side_effect=OSError(61, "Connection refused")), \
                    contextlib.redirect_stdout(io.StringIO()) as said:
                code = sd_lane.lane_main(parser.parse_args(["lane", *argv]))
                answer = json.loads(said.getvalue())
            self.assertEqual((code, answer.get("code")), (3, sd_lane.HUB_UNAVAILABLE), answer)
        self.assertEqual((self.rows(), "push" in self.git_verbs), (before, False))


class ShipProcess(Lane):
    def test_the_answer_is_parsed_and_the_whole_output_kept(self) -> None:
        from unittest import mock

        log = self.tmp / "logs/step.log"
        with mock.patch.dict(os.environ, self.environ):
            answer = sd_lane.ship_process(["-C", str(self.repo), "lane", "list"], log, 120)
        self.assertEqual((answer["ok"], answer["entries"]), (True, []))
        self.assertTrue(log.read_text(encoding="utf-8").startswith(f"$ sd-ship -C {self.repo} lane list\n{{"))

    def test_every_sd_ship_it_starts_carries_the_lane_mark(self) -> None:
        """Lead review of sd:9335: `sd-ship` told a lane prepare from one by hand by its parent pid, which a
        forced runner stop changes. The runner marks each child at launch instead."""
        from unittest import mock
        seen = {}

        def run_group(argv, cwd, env, timeout, started=None):
            seen.update(env)
            return mock.Mock(stdout="{}", stderr="")
        with mock.patch.object(sd_lane.sd_lib, "run_group", run_group):
            sd_lane.ship_process(["prepare", "--json"], self.tmp / "logs/step.log", 120)
        self.assertEqual(seen.get("SD_LANE_CHILD"), "1")

    def test_the_timeout_ends_what_sd_ship_started(self) -> None:
        """sd:3480. The timeout killed `sd-ship` alone; its gate's children ran on and held the gate slot."""
        fake, child = self.tmp / "bin", self.tmp / "child.pid"
        fake.mkdir()
        (fake / "sd-ship").write_text(
            "import pathlib, subprocess, sys, time\n"
            "spawned = subprocess.Popen(['sleep', '60'])\n"
            f"pathlib.Path({str(child)!r}).write_text(str(spawned.pid))\n"
            "print('started', flush=True)\n"
            "time.sleep(60)\n", encoding="utf-8")
        log = self.tmp / "logs/step.log"
        with patch_family(sd_lane, "BIN", fake):
            answer = sd_lane.ship_process(["prepare", "--json"], log, 2)
        pid = int(child.read_text(encoding="utf-8"))
        alive = True
        for _ in range(50):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                alive = False
                break
            time.sleep(0.1)
        if alive:
            os.kill(pid, signal.SIGKILL)
        self.assertFalse(alive, "sd-ship's child outlived the step's timeout")
        self.assertEqual(answer["ok"], False)
        self.assertIn("timed out after 2", log.read_text(encoding="utf-8"))
        self.assertIn("started", log.read_text(encoding="utf-8"))


    def test_a_hub_that_refuses_this_build_stops_the_prepare_at_once(self) -> None:
        """sd:12064. A hub migration mid-gate: the satellite's gate ran 43 min, then lost its result at the hub
        write, twice, and follow waited behind it. A probe that hears the hub refuse this build ends the
        child's group and answers hub_unavailable, so the entry goes back and follow runs now."""
        fake, child = self.tmp / "bin", self.tmp / "child.pid"
        fake.mkdir()
        (fake / "sd-ship").write_text(
            "import pathlib, subprocess, time\n"
            "spawned = subprocess.Popen(['sleep', '60'])\n"
            f"pathlib.Path({str(child)!r}).write_text(str(spawned.pid))\n"
            "time.sleep(60)\n", encoding="utf-8")
        started = time.monotonic()
        with patch_family(sd_lane, "BIN", fake), patch_family(sd_lane, "HUB_PROBE_SECONDS", 0.2), \
                patch_family(sd_lane, "build_refused", lambda: "BuildMismatch: hub build cced8d43"):
            answer = sd_lane.ship_process(["prepare", "--json"], self.tmp / "logs/step.log", 50)
        self.assertLess(time.monotonic() - started, 30)
        self.assertTrue(sd_lane.answered_hub_fault(answer), answer)
        self.assertIn("BuildMismatch", answer["error"])
        pid = int(child.read_text(encoding="utf-8"))
        for _ in range(50):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.1)
        else:
            os.kill(pid, signal.SIGKILL)
            self.fail("the gate's child outlived the stop")

    def test_a_hub_that_answers_lets_the_prepare_run(self) -> None:
        with patch_family(sd_lane, "HUB_PROBE_SECONDS", 0.05), \
                patch_family(sd_lane, "build_refused", lambda: None), mock.patch.dict(os.environ, self.environ):
            answer = sd_lane.ship_process(["-C", str(self.repo), "lane", "list"], self.tmp / "logs/step.log", 120)
        self.assertEqual((answer["ok"], answer["entries"]), (True, []))


class Resolution(unittest.TestCase):
    def test_a_git_that_gave_no_answer_is_reported_as_itself(self) -> None:
        """sd:2986: a satellite lane run under load reported a git timeout as 'cwd is not inside a Git repository'."""
        import argparse  # noqa: PLC0415
        out = io.StringIO()
        stalled = subprocess.TimeoutExpired(["git"], sd_lane.sd_lib.GIT_TIMEOUT_SECONDS)
        with mock.patch.object(sd_lane.sd_lib.subprocess, "run", side_effect=stalled), contextlib.redirect_stdout(out):
            code = sd_lane.lane_main(argparse.Namespace(lane_command="list"))
        error = json.loads(out.getvalue())["error"]
        self.assertEqual(code, 3)
        self.assertIn("git rev-parse --show-toplevel did not finish within", error)


class Watch(Lane):
    def test_each_gate_end_is_printed_once(self) -> None:
        log = self.root / "pack/lane/make-check.log"
        log.parent.mkdir(parents=True)
        log.write_text("run-tests: start head=abc\nrun-tests: end head=abc exit=0\n", encoding="utf-8")
        seen: set[str] = set()
        self.assertEqual(sd_lane.gate_ends(self.root, seen), ["GATE-END lane/make-check.log: run-tests: end head=abc exit=0"])
        self.assertEqual(sd_lane.gate_ends(self.root, seen), [])
        with log.open("a", encoding="utf-8") as handle:
            handle.write("make: *** [test] Error 1\n")
        self.assertEqual(sd_lane.gate_ends(self.root, seen), ["GATE-END lane/make-check.log: make: *** [test] Error 1"])

    def watch_items(self, cwd: pathlib.Path, *items: int) -> tuple[int, list[str]]:
        import argparse  # noqa: PLC0415
        parser = argparse.ArgumentParser()
        sd_lane.add_lane_verbs(parser.add_subparsers(dest="command"))
        argv = ["lane", "watch", *[word for item in items for word in ("--item", str(item))]]
        with contextlib.chdir(cwd), mock.patch.dict(os.environ, self.environ), \
                contextlib.redirect_stdout(io.StringIO()) as said:
            code = sd_lane.lane_main(parser.parse_args(argv))
        return code, said.getvalue().splitlines()

    def test_watch_item_waits_for_each_item_and_outlives_the_worktree_it_started_in(self) -> None:
        """sd:3565. A hand-run loop of `lane list` from a builder worktree broke once the merge removed it."""
        one, two = self.worktree("one"), self.worktree("two")
        sd_lane.enqueue_entry(one, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        self.answers[(1, "prepare")] = {"ok": False, "phase": "review_blocked", "error": "a blocking finding"}
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        del self.answers[(1, "prepare")]
        sd_lane.retry(self.repo, 1, self.environ)  # the failed entry is older: it ends nothing
        sd_lane.enqueue_entry(two, 2, "fix: two", self.body, self.environ, manual=True, claim="deliver")
        self.answers[(2, "prepare")] = {"ok": False, "phase": "review_blocked", "error": "a blocking finding"}
        pauses: list[int] = []

        def pause() -> None:
            pauses.append(len(pauses))
            sd_lane.run_lane(self.repo, self.environ, self.ship)
            git(self.repo, "worktree", "remove", "--force", str(one))
        with patch_family(sd_lane, "watch_pause", pause):
            code, lines = self.watch_items(one, 1, 2)
        self.assertEqual((code, pauses), (1, [0]))
        self.assertEqual(lines, ["pack sd:1 merged at merged-1", "pack sd:2 failed: a blocking finding"])
        self.assertEqual(self.watch_items(self.repo, 1), (0, ["pack sd:1 merged at merged-1"]))

    def test_watch_item_prints_a_failure_at_once_while_another_item_waits(self) -> None:
        """sd:11184: three failures sat unseen while a watch waited on a fourth item, its log empty."""
        class Flushes(io.StringIO):
            seen = ""

            def flush(self) -> None:
                self.seen = self.getvalue()
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        self.answers[(1, "prepare")] = {"ok": False, "phase": "review_blocked", "error": "a blocking finding"}
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        sd_lane.enqueue_entry(self.feature, 2, "fix: two", self.body, self.environ, manual=True, claim="deliver")
        stream = Flushes()
        with patch_family(sd_lane, "watch_pause", side_effect=AssertionError("waited")), \
                contextlib.redirect_stdout(stream):
            code = sd_lane.watch_items(sd_lane.queue_for(self.repo, self.environ), [1, 2])
        self.assertEqual((code, stream.seen.splitlines()), (1, ["pack sd:1 failed: a blocking finding"]))

    def test_the_workflow_restarts_a_watch_without_its_failed_item(self) -> None:
        """Lead review of sd:11184: a failed entry ends a watch at its first read, the test above, so a restart
        that names it again never polls the others. Help drops it until it is queued again."""
        text = (REPO_ROOT / "dashboard" / "sd_dashboard" / "v2" / "help.md").read_text(encoding="utf-8")
        bullet = text.split("- Keep one `sd-ship lane watch", 1)[1].split("\n- ", 1)[0]
        self.assertIn("naming every item the lead has pending in that lane", bullet)
        self.assertIn("restart it naming the items still pending", bullet)
        self.assertIn("name the failed item again once it is queued again", bullet)
        self.assertNotIn("handle it, then restart the watch.", bullet)

    def test_the_workflow_states_the_watch_exits_the_lane_rules_state(self) -> None:
        """sd:14963: a watch prints no `ok: true` on any exit, so "restart after any exit whose output lacks
        `ok: true`" meant every exit; and `--mine` exits 1 again at once on a prior failure."""
        text = (REPO_ROOT / "dashboard" / "sd_dashboard" / "v2" / "help.md").read_text(encoding="utf-8")
        bullet = text.split("- Keep one `sd-ship lane watch", 1)[1].split("\n- ", 1)[0]
        self.assertNotIn("lacks `ok: true`", bullet)
        for exit_line in ("exits 0 once every item merged", "1 at the first end that is not a delivered merge",
                          "3 with `ok: false`", "exits 1 again at once"):
            self.assertIn(exit_line, " ".join(bullet.split()))

    def test_watch_item_of_a_merge_whose_delivery_is_pending_says_so_and_exits_1(self) -> None:
        """Review of sd:9923: the watch printed `merged` and exited 0 while the item's delivery was pending."""
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        self.answers[(1, "merge")] = DELIVERY_HELD
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        code, lines = self.watch_items(self.repo, 1)
        self.assertEqual(code, 1, lines)
        self.assertIn("delivery pending: Verify the combined tree", lines[0])

    def test_watch_item_skips_cancelled_entries_and_ends_an_item_with_none_at_once(self) -> None:
        sd_lane.enqueue_entry(self.feature, 3, "fix: three", self.body, self.environ, manual=True, claim="deliver")
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        sd_lane.enqueue_entry(self.feature, 3, "fix: three", self.body, self.environ, manual=True, claim="deliver")
        sd_lane.cancel(self.repo, 3, self.environ)
        sd_lane.enqueue_entry(self.feature, 4, "fix: four", self.body, self.environ, manual=True, claim="deliver")
        sd_lane.cancel(self.repo, 4, self.environ)
        with patch_family(sd_lane, "watch_pause", side_effect=AssertionError("waited")):
            code, lines = self.watch_items(self.repo, 3, 4, 5)
        self.assertEqual(code, 1)
        self.assertEqual(lines, ["pack sd:3 merged at merged-3", "pack sd:4 none: no lane entry that is not cancelled",
                                 "pack sd:5 none: no lane entry that is not cancelled"])

    def build(self, item: int, status: str, result: str | None = None, ended: str | None = None) -> int:
        """A build of `item`, as the build dispatcher writes one."""
        import sd_db
        connection = sd_db.connect(home=self.tmp)
        try:
            with connection:
                return connection.execute(
                    "INSERT INTO build (item, role, status, scope, result, ended) "
                    "VALUES (?, 'build', ?, 'build', ?, ?)", (item, status, result, ended)).lastrowid
        finally:
            connection.close()

    def end_build(self, build: int, status: str, result: str) -> None:
        import sd_db
        connection = sd_db.connect(home=self.tmp)
        try:
            with connection:
                connection.execute("UPDATE build SET status = ?, result = ?, ended = ? WHERE id = ?",
                                   (status, result, "2999-01-01T00:00:00+00:00", build))
        finally:
            connection.close()

    def test_watch_item_waits_on_a_running_build_and_ends_on_its_block(self) -> None:
        """sd:10908: a build that blocked after round 3 sat parked; no lane watch saw it."""
        [item] = self.register_items(1)
        build = self.build(item, "running")
        pauses: list[int] = []

        def pause() -> None:
            pauses.append(len(pauses))
            if len(pauses) == 2:
                self.end_build(build, "blocked", "3 review rounds left blockers:\nround 3")
        with patch_family(sd_lane, "watch_pause", pause):
            code, lines = self.watch_items(self.repo, item)
        self.assertEqual((code, pauses), (1, [0, 1]))
        self.assertEqual(lines, [f"pack sd:{item} build blocked: 3 review rounds left blockers: round 3"])

    def test_watch_item_waits_on_a_build_then_on_the_entry_it_enqueued(self) -> None:
        [item] = self.register_items(1)
        build = self.build(item, "queued")

        def pause() -> None:
            self.end_build(build, "done", "build run r1 enqueued in the lane")
            sd_lane.enqueue_entry(self.feature, item, "fix: one", self.body, self.environ, manual=True,
                                  claim="deliver")
            sd_lane.run_lane(self.repo, self.environ, self.ship)
        with patch_family(sd_lane, "watch_pause", pause):
            code, lines = self.watch_items(self.repo, item)
        self.assertEqual((code, lines), (0, [f"pack sd:{item} merged at merged-{item}"]))

    def test_watch_item_follows_a_bundle_member_to_the_entry_that_closes_it(self) -> None:
        """Review of sd:10908: a bundle's entry is keyed by its lead; a member rides in `closes`."""
        lead, member = self.register_items(2)
        builds = [self.build(lead, "running"), self.build(member, "running")]

        def pause() -> None:
            for build in builds:
                self.end_build(build, "done", "build run r1 enqueued in the lane")
            sd_lane.enqueue_entry(self.feature, lead, "fix: both", self.body, self.environ, manual=True,
                                  claim="deliver", closes=(member,))
            sd_lane.run_lane(self.repo, self.environ, self.ship)
        with patch_family(sd_lane, "watch_pause", pause):
            code, lines = self.watch_items(self.repo, member)
        self.assertEqual((code, lines), (0, [f"pack sd:{member} merged at merged-{lead}"]))

    def test_watch_item_names_the_newer_of_a_blocked_build_and_an_ended_entry(self) -> None:
        one, two = self.register_items(2)
        for item in (one, two):
            sd_lane.enqueue_entry(self.feature, item, "fix: it", self.body, self.environ, manual=True,
                                  claim="deliver")
            self.answers[(item, "prepare")] = {"ok": False, "phase": "review_blocked", "error": "a finding"}
            sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.build(one, "blocked", "a retried build blocked", "2999-01-01T00:00:00+00:00")
        self.build(two, "blocked", "an older build blocked", "2000-01-01T00:00:00+00:00")
        with patch_family(sd_lane, "watch_pause", side_effect=AssertionError("waited")):
            code, lines = self.watch_items(self.repo, one, two)
        self.assertEqual(code, 1)
        self.assertEqual(lines, [f"pack sd:{one} build blocked: a retried build blocked",
                                 f"pack sd:{two} failed: a finding"])

    def test_watch_items_exit_when_one_items_build_blocks(self) -> None:
        """Review of sd:10908: a blocked build sat behind another item's running one."""
        one, two = self.register_items(2)
        build, _ = self.build(one, "running"), self.build(two, "running")
        pauses: list[int] = []

        def pause() -> None:
            pauses.append(len(pauses))
            if len(pauses) == 1:
                self.end_build(build, "blocked", "round 3 left blockers")
            if len(pauses) > 3:
                raise AssertionError("waited on the other item")
        with patch_family(sd_lane, "watch_pause", pause):
            code, lines = self.watch_items(self.repo, one, two)
        self.assertEqual((code, lines), (1, [f"pack sd:{one} build blocked: round 3 left blockers"]))

    def test_watch_item_names_a_blocked_build_over_a_pending_entry(self) -> None:
        """Review of sd:10908: a pending entry hid the build that blocked after it."""
        [item] = self.register_items(1)
        sd_lane.enqueue_entry(self.feature, item, "fix: it", self.body, self.environ, manual=True,
                              claim="deliver")
        self.build(item, "blocked", "a fix round blocked", "2999-01-01T00:00:00+00:00")
        with patch_family(sd_lane, "watch_pause", side_effect=AssertionError("waited")):
            code, lines = self.watch_items(self.repo, item)
        self.assertEqual((code, lines), (1, [f"pack sd:{item} build blocked: a fix round blocked"]))

    def test_watch_item_reports_a_merge_over_a_build_cancelled_after_it(self) -> None:
        """Review of sd:10908: a build cancelled after the merge made a landed item exit 1."""
        one, two = self.register_items(2)
        for item in (one, two):
            sd_lane.enqueue_entry(self.feature, item, "fix: it", self.body, self.environ, manual=True,
                                  claim="deliver")
            sd_lane.run_lane(self.repo, self.environ, self.ship)
            self.build(item, "cancelled", "the item merged", "2999-01-01T00:00:00+00:00")
        with patch_family(sd_lane, "watch_pause", side_effect=AssertionError("waited")):
            code, lines = self.watch_items(self.repo, one, two)
        self.assertEqual((code, lines), (0, [f"pack sd:{one} merged at merged-{one}",
                                             f"pack sd:{two} merged at merged-{two}"]))

    def test_watch_item_follows_a_pending_entry_over_a_build_cancelled_after_it(self) -> None:
        """sd:13179: the lead enqueued a hand branch, then cancelled the item's queued build. The watch ended
        at once on "build cancelled" while the entry stayed pending; it follows the entry to its merge."""
        [item] = self.register_items(1)
        sd_lane.enqueue_entry(self.feature, item, "fix: it", self.body, self.environ, manual=True,
                              claim="deliver")
        self.build(item, "cancelled", "", "2999-01-01T00:00:00+00:00")
        with patch_family(sd_lane, "watch_pause", lambda: sd_lane.run_lane(self.repo, self.environ, self.ship)):
            code, lines = self.watch_items(self.repo, item)
        self.assertEqual((code, lines), (0, [f"pack sd:{item} merged at merged-{item}"]))

    def test_watch_item_names_a_build_blocked_after_a_partial_merge(self) -> None:
        """Review of sd:10908: an associate-only merge is an earlier pull request, not the item's end."""
        one, two = self.register_items(2)
        for item in (one, two):
            sd_lane.enqueue_entry(self.feature, item, "fix: part", self.body, self.environ, manual=True,
                                  claim="associate-only")
            sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.build(one, "blocked", "the last part blocked", "2999-01-01T00:00:00+00:00")
        with patch_family(sd_lane, "watch_pause", side_effect=AssertionError("waited")):
            code, lines = self.watch_items(self.repo, one, two)
        self.assertEqual((code, lines), (1, [f"pack sd:{one} build blocked: the last part blocked",
                                             f"pack sd:{two} merged at merged-{two}"]))

    def test_watch_item_names_a_build_blocked_in_the_second_of_the_enqueue(self) -> None:
        """Review of sd:10908: stamps hold whole seconds; a tie waited on the pending entry."""
        [item] = self.register_items(1)
        with patch_family(sd_lane, "stamp_now", return_value="2030-01-01T00:00:00Z"):
            sd_lane.enqueue_entry(self.feature, item, "fix: it", self.body, self.environ, manual=True,
                                  claim="deliver")
        self.build(item, "blocked", "blocked that second", "2030-01-01T00:00:00+00:00")
        with patch_family(sd_lane, "watch_pause", side_effect=AssertionError("waited")):
            code, lines = self.watch_items(self.repo, item)
        self.assertEqual((code, lines), (1, [f"pack sd:{item} build blocked: blocked that second"]))

    def test_watch_item_reads_again_after_a_hub_fault(self) -> None:
        """A read the hub did not answer is unknown, not an end."""
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        on_hub, faults = sd_lane.on_hub, [sd_lane.LaneError("down", code=sd_lane.HUB_UNAVAILABLE)]

        def flaky(queue: sd_lane.Queue, work: Any, **options: Any) -> Any:
            if faults:
                raise faults.pop()
            return on_hub(queue, work, **options)
        with patch_family(sd_lane, "on_hub", flaky), patch_family(sd_lane, "watch_pause", lambda: sd_lane.run_lane(self.repo, self.environ, self.ship)):
            code, lines = self.watch_items(self.repo, 1)
        self.assertEqual(code, 0)
        self.assertEqual(lines, ["hub unavailable: down; reading again", "pack sd:1 merged at merged-1"])

    def refusing(self, count: int, fault: Exception | None = None) -> Any:
        """A hub that refuses the next `count` opens for this process's build, as one ahead of this
        satellite's follow does; `fault` in place of the mismatch."""
        from sd_db import database, remote  # noqa: PLC0415
        connect = database.connect
        left = [fault or remote.BuildMismatch("build", "0000aaaa", "1111bbbb", hub_build="1111bbbb")] * count

        def refused(*args: Any, **options: Any) -> Any:
            if left:
                raise left.pop()
            return connect(*args, **options)
        return mock.patch("sd_db.database.connect", refused)

    def replaced(self, cwd: pathlib.Path, *items: int, mine: bool = False) -> list[str]:
        """The command a watch of `items` from `cwd` replaced itself with: the exec is recorded, not run."""
        from sd_db import follow  # noqa: PLC0415

        class Replaced(Exception):
            pass

        def exec_(argv: list[str], env: dict[str, str]) -> None:
            raise Replaced(argv)
        import argparse  # noqa: PLC0415
        parser = argparse.ArgumentParser()
        sd_lane.add_lane_verbs(parser.add_subparsers(dest="command"))
        argv = ["lane", "watch", *(["--mine"] if mine else [w for item in items for w in ("--item", str(item))])]
        with mock.patch.object(follow, "_exec", exec_), contextlib.chdir(cwd), \
                mock.patch.dict(os.environ, self.environ), contextlib.redirect_stdout(io.StringIO()) as said, \
                self.assertRaises(Replaced) as raised:
            sd_lane.lane_main(parser.parse_args(argv))
        self.said = said.getvalue().splitlines()
        return raised.exception.args[0]

    def test_a_watch_a_hub_refused_for_its_build_starts_again_on_the_followed_build(self) -> None:
        """sd:14471. A hub ahead of this satellite's follow refused the watch's read (`BuildMismatch`), and the
        watch ended `ok: false`, `hub_unavailable`, though the follow job cleared it minutes later. It reads
        again until the disk holds the hub's build, then replaces itself with the same watch, which loads that
        build and ends on the merge."""
        import sd_ship_cli  # noqa: PLC0415
        from sd_db import remote  # noqa: PLC0415
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        held, pauses = [False, True], []
        with self.refusing(2), mock.patch.object(remote, "disk_holds", lambda fault: held.pop(0)), \
                patch_family(sd_lane, "watch_pause", lambda: pauses.append(1)):
            again = self.replaced(self.feature, 1)
        self.assertEqual(again, [str(sd_lane.BIN / "sd-ship"), "-C", str(self.repo), "lane", "watch", "--item", "1"])
        self.assertEqual((held, pauses), ([], [1]))
        self.assertEqual(len(self.said), 2, self.said)
        self.assertIn("BuildMismatch", self.said[0])
        self.assertIn("`repo-sync follow`", self.said[0])
        self.assertIn("1111bbbb", self.said[1])
        # The command it became, parsed as `sd-ship` parses it, in the folder its `-C` names.
        args = sd_ship_cli.parser().parse_args(again[1:])
        self.assertEqual((args.chdir, args.command, args.lane_command, args.items), (str(self.repo), "lane", "watch", [1]))
        with patch_family(sd_lane, "watch_pause", lambda: sd_lane.run_lane(self.repo, self.environ, self.ship)), \
                contextlib.chdir(args.chdir), mock.patch.dict(os.environ, self.environ), \
                contextlib.redirect_stdout(io.StringIO()) as said:
            code = sd_lane.lane_main(args)
        self.assertEqual((code, said.getvalue().splitlines()), (0, ["pack sd:1 merged at merged-1"]))

    def test_a_watch_that_starts_again_names_only_the_items_still_running(self) -> None:
        """sd:14471. An item that ended before the refusal is not watched again: its line would print twice,
        and its merged worktree be reaped twice. The worktree the watch started in may be gone by then, so
        the command names the main checkout."""
        from sd_db import remote  # noqa: PLC0415
        one, two = self.worktree("one"), self.worktree("two")
        sd_lane.enqueue_entry(one, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        sd_lane.enqueue_entry(two, 2, "fix: two", self.body, self.environ, manual=True, claim="deliver")
        refusing = self.refusing(1)

        def pause() -> None:
            git(self.repo, "worktree", "remove", "--force", str(one))
            refusing.start()
            self.addCleanup(refusing.stop)
        with mock.patch.object(remote, "disk_holds", lambda fault: True), patch_family(sd_lane, "watch_pause", pause):
            again = self.replaced(one, 1, 2)
        self.assertEqual(again[1:], ["-C", str(self.repo), "lane", "watch", "--item", "2"])
        self.assertEqual(self.said[0], "pack sd:1 merged at merged-1")

    def test_a_refused_watch_whose_follow_never_comes_ends_hub_unavailable(self) -> None:
        """sd:14471. The wait is bounded: with no follow on this satellite the refusal ends the watch as
        before, `hub_unavailable`, so the session's restart rule sees it, after `FOLLOW_READS` refused reads."""
        from sd_db import remote  # noqa: PLC0415
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        pauses: list[int] = []
        with self.refusing(9), mock.patch.object(remote, "disk_holds", lambda fault: False), \
                patch_family(sd_lane, "FOLLOW_READS", 3), patch_family(sd_lane, "watch_pause", lambda: pauses.append(1)):
            code, lines = self.watch_items(self.feature, 1)
        answer = json.loads("\n".join(lines[1:]))
        self.assertEqual((code, len(pauses), answer["ok"], answer["code"]), (3, 3, False, sd_lane.HUB_UNAVAILABLE))
        self.assertIn("BuildMismatch", lines[0])

    def test_a_refusal_no_follow_passes_still_ends_the_watch_at_once(self) -> None:
        """sd:14471. Only a build mismatch is followed: a database newer than this library (`SchemaTooNew`)
        names no build the disk could hold, so it ends the watch as before. So does an exec that fails."""
        from sd_db import follow, remote  # noqa: PLC0415
        from sd_db.errors import SchemaTooNew  # noqa: PLC0415
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        waited = AssertionError("the watch waited on a refusal no follow passes")
        with self.refusing(1, SchemaTooNew(99, 61)), \
                patch_family(sd_lane, "watch_pause", side_effect=waited):
            code, lines = self.watch_items(self.feature, 1)
        self.assertEqual((code, json.loads("\n".join(lines))["code"]), (3, sd_lane.HUB_UNAVAILABLE))
        with self.refusing(1), mock.patch.object(remote, "disk_holds", lambda fault: True), \
                mock.patch.object(follow, "_exec", side_effect=FileNotFoundError("no interpreter")), \
                patch_family(sd_lane, "watch_pause", side_effect=waited):
            code, lines = self.watch_items(self.feature, 1)
        answer = json.loads("\n".join(lines[1:]))
        self.assertEqual((code, answer["code"]), (3, sd_lane.HUB_UNAVAILABLE))
        self.assertIn("no interpreter", answer["error"])


class HostedOrder(Lane):
    def test_the_lane_that_waited_longest_runs_first(self) -> None:
        """sd:3481. Lanes ran in path order; one that kept refilling held a later lane's entries for 90 minutes."""
        later = self.tmp / "zeta"
        later.mkdir()
        git(later, "init", "-q", "-b", "main")
        git(later, "remote", "add", "origin", "https://github.com/example/zeta.git")
        import sd_db
        connection = sd_db.connect(home=self.tmp)
        try:
            for path, remote in ((self.repo, "pack"), (later, "zeta")):
                sd_db.upsert_repo(connection, str(path), remote=f"https://github.com/example/{remote}.git", managed=1)
        finally:
            connection.close()
        for checkout, item, stamp in ((self.repo, 1, "2026-10-12T21:00:00Z"), (later, 2, "2026-10-12T20:35:00Z")):
            sd_lane.add_entry(sd_lane.queue_for(checkout, self.environ),
                              {"id": f"e{item}", "item": item, "status": "pending", "enqueued_at": stamp})
        order: list[pathlib.Path] = []

        def recorded(checkout: pathlib.Path, *args: Any) -> dict:
            order.append(checkout)
            return {"ran": []}
        with patch_family(sd_lane, "run_lane", recorded):
            sd_lane.run_hosted(self.environ, self.ship)
        self.assertEqual(order, [later, self.repo])

    def test_a_lane_that_ran_last_tick_starts_after_one_that_did_not(self) -> None:
        """sd:13939. A lane with an older entry led each tick and took the free room, so the other lane,
        deferred tick after tick, waited 80 min with a hot entry. A lane whose runner ended since the
        last tick now goes after a lane that did not run, whatever its wait."""
        later = self.tmp / "zeta"
        later.mkdir()
        git(later, "init", "-q", "-b", "main")
        git(later, "remote", "add", "origin", "https://github.com/example/zeta.git")
        import sd_db
        connection = sd_db.connect(home=self.tmp)
        try:
            for path, remote in ((self.repo, "pack"), (later, "zeta")):
                sd_db.upsert_repo(connection, str(path), remote=f"https://github.com/example/{remote}.git", managed=1)
        finally:
            connection.close()
        for checkout, item, stamp in ((self.repo, 1, "2026-10-12T21:00:00Z"), (later, 2, "2026-10-12T20:35:00Z")):
            sd_lane.add_entry(sd_lane.queue_for(checkout, self.environ),
                              {"id": f"e{item}", "item": item, "status": "pending", "enqueued_at": stamp})
        ended = subprocess.Popen([sys.executable, "-c", "pass"])
        ended.wait()
        folder = sd_lane.lane_dir(later, self.environ) / sd_lane.RUNNER_ANSWERS
        folder.mkdir(parents=True)
        (folder / f"{ended.pid}-feed.out").write_text(json.dumps({"ok": True, "ran": []}))
        order: list[pathlib.Path] = []

        def recorded(checkout: pathlib.Path, *args: Any) -> dict:
            order.append(checkout)
            return {"ran": []}
        with patch_family(sd_lane, "run_lane", recorded):
            answer = sd_lane.run_hosted(self.environ, self.ship)
        self.assertEqual(order, [self.repo, later])
        self.assertIn({"path": str(later), "runner": ended.pid, "ran": []},
                      [{key: value for key, value in row.items() if key != sd_lane.TAKEN} for row in answer["lanes"]])

    def second_lane(self, *stamps: str) -> pathlib.Path:
        """A managed lane `zeta` beside the pack's, each of `stamps` a pending entry enqueued then (sd:14064)."""
        later = self.tmp / "zeta"
        later.mkdir()
        git(later, "init", "-q", "-b", "main")
        git(later, "remote", "add", "origin", "https://github.com/example/zeta.git")
        import sd_db
        connection = sd_db.connect(home=self.tmp)
        try:
            for path, remote in ((self.repo, "pack"), (later, "zeta")):
                sd_db.upsert_repo(connection, str(path), remote=f"https://github.com/example/{remote}.git", managed=1)
        finally:
            connection.close()
        for number, stamp in enumerate(stamps, 90):
            sd_lane.add_entry(sd_lane.queue_for(later, self.environ),
                              {"id": f"e{number}", "item": number, "status": "pending", "enqueued_at": stamp})
        return later

    def three_entries(self) -> None:
        """Three pack entries, enqueued at 20:00, 20:10 and 20:20."""
        for item, stamp in ((1, "2026-12-13T20:00:00Z"), (2, "2026-12-13T20:10:00Z"), (3, "2026-12-13T20:20:00Z")):
            with patch_family(sd_lane, "stamp_now", return_value=stamp):
                sd_lane.enqueue_entry(self.worktree(f"b{item}"), item, f"fix: {item}", self.body, self.environ,
                                      manual=True, claim="deliver")

    def merged_items(self) -> list[int]:
        return [int(argv[argv.index("--item") + 1]) for argv in self.calls if argv[2] == "merge"]

    def test_a_runner_yields_to_a_lane_that_waits_with_an_older_entry(self) -> None:
        """sd:14064. Two runners that kept refilling held both gate slots tick after tick, so lane_room
        deferred sd-writing's one entry from 17:09 to after 20:25. After an entry, a runner now ends when
        another hosted lane waits with an entry older than its next; the next tick runs that lane."""
        later = self.second_lane("2026-12-13T20:05:00Z")
        self.three_entries()
        ran: list[object] = []

        def start(checkout: pathlib.Path, budget: float) -> sd_lane.StartedLane:
            if checkout != later:  # run here to its end, as the hosted run's default start does
                before = len(self.merged_items())
                answer = sd_lane.run_lane(checkout, self.environ, self.ship, deadline=sd_lane.clock() + budget)
                ran.extend(self.merged_items()[before:])
                return sd_lane.StartedLane(lambda: answer)

            def merge(entries: list[dict]) -> None:  # one gate slot: this lane runs only while the pack's does not
                for entry in entries:
                    if sd_lane.runnable(entry):
                        ran.append("zeta")
                        entry["status"] = "merged"
            sd_lane.update(sd_lane.queue_for(later, self.environ), merge)
            return sd_lane.StartedLane(lambda: {"ran": []})
        first = sd_lane.run_hosted(self.environ, self.ship, start=start)
        sd_lane.run_hosted(self.environ, self.ship, start=start)
        self.assertEqual(ran, [1, "zeta", 2, 3])
        [pack] = [row for row in first["lanes"] if row["path"] == str(self.repo)]
        self.assertTrue(pack["stopped"].startswith(f"yielded: {later} waits with an entry enqueued "
                                                   "2026-12-13T20:05:00Z"), pack["stopped"])

    def test_a_runner_drains_its_queue_while_no_other_lane_waits(self) -> None:
        """sd:14064 control: with no other lane waiting, one runner drains all three entries."""
        self.second_lane()
        self.three_entries()
        answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual((self.merged_items(), answer.get("stopped")), ([1, 2, 3], None))

    def test_a_lane_whose_entry_is_newer_than_the_next_does_not_make_a_runner_yield(self) -> None:
        """sd:14064: only an entry enqueued before this lane's next one waits longer. Zeta's 20:15 entry is
        newer than the pack's 20:10 second entry, so the runner claims it; it is older than the 20:20 third."""
        self.second_lane("2026-12-13T20:15:00Z")
        self.three_entries()
        answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual(self.merged_items(), [1, 2])
        self.assertIn("waits with an entry enqueued 2026-12-13T20:15:00Z, before this lane's next "
                      "(2026-12-13T20:20:00Z)", answer["stopped"])

    def test_a_lane_whose_runner_runs_does_not_make_a_runner_yield(self) -> None:
        """sd:14064: a lane with a runner drains itself; two busy lanes would yield to each other."""
        later = self.second_lane("2026-12-13T20:05:00Z")
        self.three_entries()
        with sd_lane.runner_lock(sd_lane.queue_for(later, self.environ)) as held:
            self.assertTrue(held)
            answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual((self.merged_items(), answer.get("stopped")), ([1, 2, 3], None))

    def test_a_frozen_lane_does_not_make_a_runner_yield(self) -> None:
        """sd:14064: a frozen lane claims nothing, so a runner that yielded to it would run one entry a tick."""
        self.second_lane("2026-12-13T20:05:00Z")
        self.three_entries()
        import sd_db
        connection = sd_db.connect(home=self.tmp)
        try:
            sd_db.set_freeze(connection, "example/zeta", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 86400)), "release")
        finally:
            connection.close()
        answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual((self.merged_items(), answer.get("stopped")), ([1, 2, 3], None))

    def test_a_runner_claims_on_when_it_cannot_read_the_other_lanes(self) -> None:
        """sd:14064: a failed read is unknown, not a waiting lane: the runner claims on as before."""
        self.second_lane("2026-12-13T20:05:00Z")
        self.three_entries()
        with mock.patch("sd_db.repos.registered", side_effect=OSError("the hub is gone")):
            answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual((self.merged_items(), answer.get("stopped")), ([1, 2, 3], None))

    def test_a_skipped_lane_does_not_make_a_hosted_runner_yield(self) -> None:
        """sd:14109. The hosted tick never starts a `--skip` lane: its own job does, whatever room a hosted
        runner holds. A runner that yielded to it ended after one entry, tick after tick, for nothing."""
        later = self.second_lane("2026-12-13T20:05:00Z")
        self.three_entries()
        answer = sd_lane.run_hosted(self.environ, self.ship, skip=[later])
        [pack] = [row for row in answer["lanes"] if row["path"] == str(self.repo)]
        self.assertEqual((self.merged_items(), pack.get("stopped")), ([1, 2, 3], None))

    def test_a_skip_that_cannot_be_read_stops_the_run_before_any_claim(self) -> None:
        """sd:14109: a `--skip` whose `~name` is no account raises where it is resolved. That is before the
        runner lock and the first claim, not between two entries, so every entry stays pending."""
        self.second_lane("2026-12-13T20:05:00Z")
        self.three_entries()
        with self.assertRaises(RuntimeError):
            sd_lane.run_lane(self.repo, self.environ, self.ship, skip=[pathlib.Path("~no-such-account-14109/zeta")])
        self.assertEqual((self.merged_items(), [row["status"] for row in self.entries()]), ([], ["pending"] * 3))

    def linked(self, checkout: pathlib.Path, name: str) -> pathlib.Path:
        """A linked worktree of `checkout`, which shares its lane: `lane_dir` and the queue key on the main one."""
        git(checkout, "-c", "user.email=t@example.test", "-c", "user.name=t", "commit", "-q", "--allow-empty",
            "-m", "a")
        path = self.tmp / name
        git(checkout, "worktree", "add", "-q", "-b", name, str(path))
        return path

    def test_a_runner_whose_skip_names_its_lane_by_a_linked_worktree_refuses(self) -> None:
        """sd:14109 lane review: a linked worktree is the same lane as its main checkout, so a run from
        either, whose `--skip` names the other, runs the lane its own job runs. It refuses before the lock."""
        self.three_entries()
        for root, named in ((self.repo, self.feature), (self.feature, self.repo)):
            with self.subTest(root=root, skip=named), \
                    self.assertRaisesRegex(sd_lane.LaneError, "--skip names this lane"):
                sd_lane.run_lane(root, self.environ, self.ship, skip=[named])
        self.assertEqual((self.merged_items(), [row["status"] for row in self.entries()]), ([], ["pending"] * 3))

    def test_a_lane_skipped_by_a_linked_worktree_does_not_make_a_runner_yield(self) -> None:
        """sd:14109 lane review: `--skip` naming a worktree of a hosted lane leaves that lane to its own job,
        so a runner yields to it no more than to one named by its main checkout."""
        later = self.second_lane("2026-12-13T20:05:00Z")
        self.three_entries()
        answer = sd_lane.run_lane(self.repo, self.environ, self.ship, skip=[self.linked(later, "zeta-wt")])
        self.assertEqual((self.merged_items(), answer.get("stopped")), ([1, 2, 3], None))

    def test_a_hosted_run_leaves_a_lane_its_skip_names_by_a_linked_worktree(self) -> None:
        """sd:14109 lane review: the tick matched `--skip` by path, so a worktree's path started the lane, and
        its runner, told the same skip, refused it each tick. The tick leaves the lane to its own job."""
        later = self.second_lane("2026-12-13T20:05:00Z")
        order: list[pathlib.Path] = []

        def recorded(checkout: pathlib.Path, *args: Any) -> dict:
            order.append(checkout)
            return {"ran": []}
        with patch_family(sd_lane, "run_lane", recorded):
            answer = sd_lane.run_hosted(self.environ, self.ship, skip=[self.linked(later, "zeta-wt")])
        self.assertEqual(order, [self.repo])
        self.assertIn({"path": str(later), "skipped": "its own job runs this lane (--skip)"}, answer["lanes"])
        self.assertEqual([row for row in answer["lanes"] if row.get("code") == "skip_unknown"], [])

    def subfolder(self, checkout: pathlib.Path) -> pathlib.Path:
        """A folder inside `checkout`: `--skip .` run from there names it, not the checkout's root."""
        path = checkout / "src"
        path.mkdir(exist_ok=True)
        return path

    def test_a_runner_whose_skip_names_its_lane_by_a_subfolder_refuses(self) -> None:
        """sd:14109 lane review: `sd-ship -C /repo/src lane run --skip .` runs the lane at `/repo`, its
        root, while `--skip` named `/repo/src`. A path inside a checkout names its lane. It refuses."""
        self.three_entries()
        for named in (self.subfolder(self.repo), self.subfolder(self.feature)):
            with self.subTest(skip=named), self.assertRaisesRegex(sd_lane.LaneError, "--skip names this lane"):
                sd_lane.run_lane(self.repo, self.environ, self.ship, skip=[named])
        self.assertEqual((self.merged_items(), [row["status"] for row in self.entries()]), ([], ["pending"] * 3))

    def test_a_lane_skipped_by_a_subfolder_does_not_make_a_runner_yield(self) -> None:
        """sd:14109 lane review: `--skip` naming a folder inside a hosted lane leaves it to its own job."""
        later = self.second_lane("2026-12-13T20:05:00Z")
        self.three_entries()
        answer = sd_lane.run_lane(self.repo, self.environ, self.ship, skip=[self.subfolder(later)])
        self.assertEqual((self.merged_items(), answer.get("stopped")), ([1, 2, 3], None))

    def test_a_hosted_run_leaves_a_lane_its_skip_names_by_a_subfolder(self) -> None:
        """sd:14109 lane review: the tick leaves a lane named by a folder inside it to its own job."""
        later = self.second_lane("2026-12-13T20:05:00Z")
        order: list[pathlib.Path] = []

        def recorded(checkout: pathlib.Path, *args: Any) -> dict:
            order.append(checkout)
            return {"ran": []}
        with patch_family(sd_lane, "run_lane", recorded):
            answer = sd_lane.run_hosted(self.environ, self.ship, skip=[self.subfolder(later)])
        self.assertEqual(order, [self.repo])
        self.assertIn({"path": str(later), "skipped": "its own job runs this lane (--skip)"}, answer["lanes"])
        self.assertEqual([row for row in answer["lanes"] if row.get("code") == "skip_unknown"], [])

    @contextlib.contextmanager
    def git_silent(self, path: pathlib.Path, how: str) -> Iterator[None]:
        """git gives no answer in `path`, as under lane load: `repo_root` times out, or `git_dirs` says None,
        at once or only after its first answer (`git_dirs_later`, a second read that times out, sd:14932)."""
        silent = path.resolve()
        real_root, real_dirs = sd_lib.repo_root, sd_lib.git_dirs
        answered: list[Any] = []

        def repo_root(start: Any = None) -> Any:
            if how == "repo_root" and pathlib.Path(start).resolve() == silent:
                raise sd_lib.GitUnavailable(f"git rev-parse --show-toplevel did not finish within 3s in {start}")
            return real_root(start)

        def git_dirs(root: Any) -> Any:
            if pathlib.Path(root).resolve() != silent or how not in {"git_dirs", "git_dirs_later"}:
                return real_dirs(root)
            if how == "git_dirs_later" and not answered:
                answered.append(root)
                return real_dirs(root)
            return None
        with mock.patch.object(sd_lib, "repo_root", repo_root), mock.patch.object(sd_lib, "git_dirs", git_dirs):
            yield

    def silent_skips(self, checkout: pathlib.Path) -> list[tuple[str, pathlib.Path]]:
        """Each way git's silence once left a `--skip` naming nothing: a timed-out `repo_root` kept a folder
        inside the checkout, and a `git_dirs` with no answer kept a linked worktree, not the main checkout."""
        return [("repo_root", self.subfolder(checkout)), ("git_dirs", self.linked(checkout, f"{checkout.name}-wt"))]

    def test_a_runner_whose_skip_git_cannot_read_refuses_before_any_claim(self) -> None:
        """sd:14109 lane review: `sd-ship -C /repo/src lane run --skip .` under load. The skip's git lookup
        timed out, the lookup kept `/repo/src`, the run missed its own lane, claimed and merged. A skip git
        cannot read may name this lane: the run refuses before the lock, and every entry stays pending."""
        self.three_entries()
        for how, named in self.silent_skips(self.repo):
            with self.subTest(how=how), self.git_silent(named, how), \
                    self.assertRaisesRegex(sd_lane.LaneError, "git gave no answer"):
                sd_lane.run_lane(self.repo, self.environ, self.ship, skip=[named])
        self.assertEqual((self.merged_items(), [row["status"] for row in self.entries()]), ([], ["pending"] * 3))

    def test_a_hosted_run_whose_skip_git_cannot_read_starts_no_lane(self) -> None:
        """sd:14109 lane review: the tick resolves its skips once; one git cannot read named no lane, so
        the tick started the lane its own job runs. It refuses before any lane starts; the next tick retries."""
        later = self.second_lane("2026-12-13T20:05:00Z")
        order: list[pathlib.Path] = []

        def recorded(checkout: pathlib.Path, *args: Any) -> dict:
            order.append(checkout)
            return {"ran": []}
        for how, named in self.silent_skips(later):
            with self.subTest(how=how), self.git_silent(named, how), patch_family(sd_lane, "run_lane", recorded), \
                    self.assertRaisesRegex(sd_lane.LaneError, "git gave no answer"):
                sd_lane.run_hosted(self.environ, self.ship, skip=[named])
        self.assertEqual(order, [])

    def test_a_runner_whose_skip_git_reads_once_names_its_lane(self) -> None:
        """sd:14932: `lane_checkout` read `git_dirs` and then `main_worktree_root` read it again; a second
        read that timed out kept a linked worktree, the skip named no lane, and the run merged its own
        lane's entries. One read names the main checkout: the run refuses, every entry stays pending."""
        self.three_entries()
        named = self.linked(self.repo, "pack-wt-14932")
        with self.git_silent(named, "git_dirs_later"), \
                self.assertRaisesRegex(sd_lane.LaneError, "--skip names this lane"):
            sd_lane.run_lane(self.repo, self.environ, self.ship, skip=[named])
        self.assertEqual((self.merged_items(), [row["status"] for row in self.entries()]), ([], ["pending"] * 3))

    def test_a_hosted_run_whose_skip_git_reads_once_leaves_its_lane(self) -> None:
        """sd:14932: the tick's skip, a linked worktree whose second `git_dirs` read timed out, named no
        lane, so the tick started the lane its own job runs. One read names it: the tick leaves it alone."""
        later = self.second_lane("2026-12-13T20:05:00Z")
        named = self.linked(later, "zeta-wt-14932")
        order: list[pathlib.Path] = []

        def recorded(checkout: pathlib.Path, *args: Any) -> dict:
            order.append(checkout)
            return {"ran": []}
        with self.git_silent(named, "git_dirs_later"), patch_family(sd_lane, "run_lane", recorded):
            answer = sd_lane.run_hosted(self.environ, self.ship, skip=[named])
        self.assertEqual(order, [self.repo])
        self.assertIn({"path": str(later), "skipped": "its own job runs this lane (--skip)"}, answer["lanes"])

    def test_a_hosted_lane_git_cannot_read_is_neither_started_nor_waited_for(self) -> None:
        """sd:14109 lane review: with skips set, a hosted lane whose own checkout git cannot read may be one
        of them. The tick leaves it out with a row, the next tick retries, and a runner does not yield to it."""
        later = self.second_lane("2026-12-13T20:05:00Z")
        skipped = self.tmp / "skipped-14109"
        skipped.mkdir()
        order: list[pathlib.Path] = []

        def recorded(checkout: pathlib.Path, *args: Any) -> dict:
            order.append(checkout)
            return {"ran": []}
        with self.git_silent(later, "repo_root"), patch_family(sd_lane, "run_lane", recorded):
            answer = sd_lane.run_hosted(self.environ, self.ship, skip=[skipped])
        self.assertEqual(order, [self.repo])
        [row] = [row for row in answer["lanes"] if row["path"] == str(later)]
        self.assertEqual(row["code"], "lane_unknown")
        self.assertIn("git gave no answer", row["skipped"])
        self.three_entries()
        with self.git_silent(later, "repo_root"):
            answer = sd_lane.run_lane(self.repo, self.environ, self.ship, skip=[skipped])
        self.assertEqual((self.merged_items(), answer.get("stopped")), ([1, 2, 3], None))

    def test_a_hosted_run_names_the_lanes_it_skips_to_each_runner(self) -> None:
        """sd:14109: a runner is its own process, so the tick's `--skip` reaches it on its command line."""
        later = self.second_lane("2026-12-13T20:05:00Z")
        started: list[tuple[pathlib.Path, dict]] = []

        def recorded(checkout: pathlib.Path, budget: float, **named: Any) -> sd_lane.StartedLane:
            started.append((checkout, named))
            return sd_lane.StartedLane(lambda: {"ran": []})
        args = mock.Mock(lane_command="run", hosted=True, skip=[later])
        with mock.patch.dict(os.environ, self.environ), patch_family(sd_lane, "child_lane", recorded), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(sd_lane.lane_main(args), 0)
        self.assertEqual(started, [(self.repo, {"skip": [later]})])

    def running_in(self, later: pathlib.Path, host: str, pid: int) -> None:
        """An entry of `later`'s lane running under a holder on `host` with `pid`, beside its pending ones."""
        sd_lane.add_entry(sd_lane.queue_for(later, self.environ),
                          {"id": "e80", "item": 80, "status": "running", "step": "prepare",
                           "enqueued_at": "2026-12-13T19:00:00Z", "holder": {"host": host, "pid": pid, "token": "t"}})

    def test_a_lane_held_on_another_machine_does_not_make_a_runner_yield(self) -> None:
        """sd:14109. `claim_entry` refuses while an entry runs under a holder on another machine, which only
        that machine settles. The lane's runner lock is free here, and its next run claims nothing."""
        later = self.second_lane("2026-12-13T20:05:00Z")
        self.running_in(later, "build-2", 1)
        self.three_entries()
        answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual((self.merged_items(), answer.get("stopped")), ([1, 2, 3], None))

    def test_a_lane_held_by_a_pid_that_lives_here_does_not_make_a_runner_yield(self) -> None:
        """sd:14109: `reclaim_dead` leaves a holder here whose pid lives, a reused pid among them, so the
        claim refuses as it does for a holder elsewhere."""
        later = self.second_lane("2026-12-13T20:05:00Z")
        self.running_in(later, sd_lane.this_host(), os.getpid())
        self.three_entries()
        answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual((self.merged_items(), answer.get("stopped")), ([1, 2, 3], None))

    def test_a_lane_whose_dead_holder_its_next_run_settles_makes_a_runner_yield(self) -> None:
        """sd:14109 control: a holder here whose pid is gone is reclaimed by the lane's next run
        (`reclaim_dead`), which then claims, so the lane waits and the runner yields to it."""
        later = self.second_lane("2026-12-13T20:05:00Z")
        ended = subprocess.Popen([sys.executable, "-c", "pass"])
        ended.wait()
        self.running_in(later, sd_lane.this_host(), ended.pid)
        self.three_entries()
        answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual(self.merged_items(), [1])
        self.assertTrue(answer["stopped"].startswith(f"yielded: {later} waits"), answer["stopped"])

    def test_a_holder_of_any_shape_is_a_doubt_unless_its_pid_here_is_gone(self) -> None:
        """sd:14109: a runner now reads other lanes' holders between its entries (`dead_here`, which
        `reclaim_dead` settles by). A holder that is no mapping, or a pid no kernel call takes, is a doubt:
        the entry stays running, and nothing raises."""
        host = sd_lane.this_host()
        ended = subprocess.Popen([sys.executable, "-c", "pass"])
        ended.wait()
        pids = (None, "12", "", 0, -1, True, 2 ** 31, 2 ** 63, -2 ** 63, 10 ** 30, float("inf"), float("nan"),
                5e-324, [ended.pid], {"pid": ended.pid}, os.getpid())
        for holder in (None, "text", 7, [], [{"host": host}], {}, {"host": host}, {"host": "build-2", "pid": ended.pid},
                       {"host": [host], "pid": ended.pid}, *({"host": host, "pid": pid} for pid in pids)):
            with self.subTest(holder=holder):
                row = {"id": "e1", "item": 1, "status": "running", "holder": holder}
                self.assertEqual((sd_lane.reclaim_dead([row]), row["status"]), ([], "running"))
        row = {"id": "e1", "item": 1, "status": "running", "step": "prepare", "expected_head": "a" * 40,
               "holder": {"host": host, "pid": ended.pid, "token": "t"}}
        self.assertEqual(([settled["item"] for settled in sd_lane.reclaim_dead([row])], row["status"]), ([1], "pending"))

    def test_a_skipped_lane_never_runs_in_the_hosted_run(self) -> None:
        """pack sd:9668. One long lane kept the shared run alive past its budget, so launchd started no tick
        and every other lane waited. That lane gets its own job; the hosted run leaves it to that job."""
        later = self.tmp / "zeta"
        later.mkdir()
        git(later, "init", "-q", "-b", "main")
        git(later, "remote", "add", "origin", "https://github.com/example/zeta.git")
        import sd_db
        connection = sd_db.connect(home=self.tmp)
        try:
            for path, remote in ((self.repo, "pack"), (later, "zeta")):
                sd_db.upsert_repo(connection, str(path), remote=f"https://github.com/example/{remote}.git", managed=1)
        finally:
            connection.close()
        for checkout, item in ((self.repo, 1), (later, 2)):
            sd_lane.add_entry(sd_lane.queue_for(checkout, self.environ),
                              {"id": f"e{item}", "item": item, "status": "pending",
                               "enqueued_at": "2026-11-20T01:00:00Z"})
        order: list[pathlib.Path] = []

        def recorded(checkout: pathlib.Path, *args: Any) -> dict:
            order.append(checkout)
            return {"ran": []}
        with patch_family(sd_lane, "run_lane", recorded):
            answer = sd_lane.run_hosted(self.environ, self.ship, skip=[self.repo])
        self.assertEqual(order, [later])
        self.assertIn({"path": str(self.repo), "skipped": "its own job runs this lane (--skip)"}, answer["lanes"])

    def test_a_skip_that_names_no_managed_checkout_gets_a_row(self) -> None:
        """pack sd:9669. A mistyped --skip matched no lane and the run said nothing, so the lane it
        meant ran here as well as in its own job."""
        import sd_db
        connection = sd_db.connect(home=self.tmp)
        try:
            sd_db.upsert_repo(connection, str(self.repo), remote="https://github.com/example/pack.git", managed=1)
        finally:
            connection.close()
        typo = self.tmp / "no-such-checkout"
        with patch_family(sd_lane, "run_lane", return_value={"ran": []}):
            answer = sd_lane.run_hosted(self.environ, self.ship, skip=[typo])
        self.assertIn({"path": str(typo.resolve()), "skipped": "--skip names no managed checkout",
                       "code": "skip_unknown"}, answer["lanes"])

    def test_a_skipped_lane_another_machine_hosts_is_still_settled_here(self) -> None:
        """pack sd:9668 review. The skip ran before the host check, so a machine that does not host the
        lane stopped importing its file queue and reclaiming its dead holders; its own job refuses there."""
        import sd_db
        connection = sd_db.connect(home=self.tmp)
        try:
            sd_db.upsert_repo(connection, str(self.repo), remote="https://github.com/example/pack.git", managed=1)
        finally:
            connection.close()
        settled: list[pathlib.Path] = []

        def recorded(others: list, environ: dict) -> list:
            settled.extend(checkout for _, checkout in others)
            return []
        with mock.patch.object(sd_lane.sd_lib, "hosts_lane", return_value=False), \
                patch_family(sd_lane, "settle_others", recorded):
            sd_lane.run_hosted(self.environ, self.ship, skip=[self.repo])
        self.assertEqual([path.resolve() for path in settled], [self.repo.resolve()])

    def test_a_plain_run_reads_skip_as_the_lanes_it_yields_to_never(self) -> None:
        """pack sd:9668 review: `lane run -C X --skip Y` ran as if the flag were absent, so it refused.
        sd:14109: the runner now reads it, as the lanes the hosted tick that started it leaves alone."""
        import argparse  # noqa: PLC0415
        parser = argparse.ArgumentParser()
        sd_lane.add_lane_verbs(parser.add_subparsers(dest="command"))
        later = self.second_lane("2026-12-13T20:05:00Z")
        skips: list[object] = []

        def recorded(root: pathlib.Path, environ: dict, **named: Any) -> dict:
            skips.append(named.get("skip"))
            return {"ran": []}
        with contextlib.chdir(self.repo), mock.patch.dict(os.environ, self.environ), \
                patch_family(sd_lane, "run_lane", recorded), \
                contextlib.redirect_stdout(io.StringIO()) as said, contextlib.redirect_stderr(said):
            code = sd_lane.lane_main(parser.parse_args(["lane", "run", "--skip", str(later)]))
        self.assertEqual((code, skips), (0, [[later]]), said.getvalue())

    def test_a_plain_run_that_skips_its_own_lane_claims_nothing(self) -> None:
        """sd:14109 lane review: `lane run -C X --skip X` names X's lane as one its own job runs, yet the
        run reached its first claim and merged it. It refuses with exit 3, and every entry stays pending."""
        import argparse  # noqa: PLC0415
        parser = argparse.ArgumentParser()
        sd_lane.add_lane_verbs(parser.add_subparsers(dest="command"))
        self.three_entries()
        with contextlib.chdir(self.repo), mock.patch.dict(os.environ, self.environ), \
                contextlib.redirect_stdout(io.StringIO()) as said, contextlib.redirect_stderr(said):
            code = sd_lane.lane_main(parser.parse_args(["lane", "run", "--skip", str(self.repo)]))
        self.assertEqual((code, [row["status"] for row in self.entries()]), (3, ["pending"] * 3), said.getvalue())
        self.assertIn("--skip names this lane", said.getvalue())

    def test_a_runner_whose_skip_names_its_own_checkout_refuses_before_any_claim(self) -> None:
        """sd:14109 lane review: `run_lane` is the one place every run reaches, plain, inline or a hosted
        child. Its own checkout among its skips, by any path that resolves to it, refuses before the lock."""
        self.three_entries()
        alias = self.repo.parent / "alias-14109"
        alias.symlink_to(self.repo)
        with contextlib.chdir(self.repo.parent):
            for named in (self.repo, alias, pathlib.Path(self.repo.name), self.repo / "."):
                with self.subTest(skip=named), self.assertRaisesRegex(sd_lane.LaneError, "--skip names this lane"):
                    sd_lane.run_lane(self.repo, self.environ, self.ship, skip=[named])
        self.assertEqual((self.merged_items(), [row["status"] for row in self.entries()]), ([], ["pending"] * 3))

    def test_a_build_mismatch_skips_the_tick_and_exits_0(self) -> None:
        """sd:6425. Between a hub refresh and the satellite's follow, the repo-table read met a
        build mismatch, exited 3, and the health check read the job as failed. The tick skips."""
        import sd_db.database
        from sd_db import remote

        def refused(*args: Any, **kwargs: Any) -> Any:
            raise remote.BuildMismatch("build", "0000aaaa", "1111bbbb")
        args = mock.Mock(lane_command="run", hosted=True, skip=[])
        with mock.patch.object(sd_db.database, "connect", refused), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            code = sd_lane.lane_main(args)
        self.assertEqual(code, 0, out.getvalue())
        answer = json.loads(out.getvalue())
        self.assertEqual(answer["lanes"], [])
        self.assertIn("build mismatch", answer["skipped"])


def thread_lane(run: Any) -> sd_lane.StartedLane:
    """A lane run on a thread, so a suite's stub ships reach it; `run_hosted` runs a `child_lane` from the CLI."""
    row: list[dict] = []

    def work() -> None:
        try:
            row.append(run())
        except sd_lane.LaneError as error:
            row.append(sd_lane.refusal(error))
    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    return sd_lane.StartedLane(lambda: None if thread.is_alive() else row[0])


class LaneParallel(unittest.TestCase):
    """sd:9323: three lanes at once was one constant; a machine's sd.lane_parallel now sets its own, 1 to 8."""

    def setUp(self) -> None:
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.home = pathlib.Path(scratch.name)
        self.environ = {"HOME": str(self.home)}

    def set(self, value) -> None:
        folder = self.home / ".config" / "sd-ai-command-pack"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "config.json").write_text(json.dumps({"config": {"sd": {"lane_parallel": value}}}))

    def peak(self, cap: int, lanes: int = 6) -> int:
        """The most of `lanes` lanes `run_parallel` held running at once under `cap`."""
        live: set[pathlib.Path] = set()
        most = [0]

        def start(checkout: pathlib.Path, budget: float) -> sd_lane.StartedLane:
            live.add(checkout)
            most[0] = max(most[0], len(live))
            polls = [0]

            def answer() -> dict | None:
                polls[0] += 1
                if polls[0] <= 20:
                    return None
                live.discard(checkout)
                return {"ran": []}
            return sd_lane.StartedLane(answer)
        order = [(f"lane{n}", self.home / f"lane{n}") for n in range(lanes)]
        with patch_family(sd_lane, "START_POLL_SECONDS", 0):
            rows = sd_lane.run_parallel(order, start, sd_lane.clock() + 60, lambda: None, cap=cap)
        self.assertEqual(len(rows), lanes)
        return most[0]

    def test_unset_reads_five_and_runs_a_fourth_and_fifth_lane_but_not_a_sixth(self) -> None:
        self.assertEqual(sd_lane.lane_parallel(self.environ), 5)
        self.assertEqual(self.peak(sd_lane.lane_parallel(self.environ)), 5)

    def test_a_set_value_of_two_refuses_a_third_lane(self) -> None:
        self.set("2")
        self.assertEqual(sd_lane.lane_parallel(self.environ), 2)
        self.assertEqual(self.peak(sd_lane.lane_parallel(self.environ)), 2)

    def test_a_bad_value_reads_the_default(self) -> None:
        for bad in ("0", "9", "abc", 3):
            with self.subTest(value=bad):
                self.set(bad)
                self.assertEqual(sd_lane.lane_parallel(self.environ), sd_lane.MAX_PARALLEL_LANES)

    def test_the_setting_is_a_core_config_key(self) -> None:
        self.assertEqual(sd_lane.sd_lib.CORE_CONFIG["lane_parallel"]["pattern"], "[1-8]")


class HostedParallel(Lane):
    """sd:5774. `lane run --hosted` ran its lanes one after another: a 4-entry lane held every other one 80 minutes."""

    def setUp(self) -> None:
        super().setUp()
        self.zeta = self.tmp / "zeta"
        self.zeta.mkdir()
        git(self.zeta, "init", "-q", "-b", "main")
        git(self.zeta, "config", "user.email", "t@example.test")
        git(self.zeta, "config", "user.name", "t")
        git(self.zeta, "commit", "-q", "--allow-empty", "-m", "a")
        origin = self.tmp / "zeta.git"
        git(self.tmp, "init", "-q", "--bare", "-b", "main", str(origin))
        git(self.zeta, "remote", "add", "origin", "https://github.com/example/zeta.git")
        git(self.zeta, "config", f"url.{origin}.insteadOf", "https://github.com/example/zeta.git")
        git(self.zeta, "push", "-q", "origin", "main")
        self.zeta_feature = self.zeta.parent / "zeta-feature"
        git(self.zeta, "worktree", "add", "-q", "-b", "zeta-feature", str(self.zeta_feature))
        import sd_db
        connection = sd_db.connect(home=self.tmp)
        try:
            for path, remote in ((self.repo, "pack"), (self.zeta, "zeta")):
                sd_db.upsert_repo(connection, str(path), remote=f"https://github.com/example/{remote}.git", managed=1)
        finally:
            connection.close()
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        sd_lane.enqueue_entry(self.zeta_feature, 2, "fix: two", self.body, self.environ, manual=True, claim="deliver")
        for name, value in (("START_POLL_SECONDS", 0.01), ("load_stop", lambda environ: None)):
            patcher = patch_family(sd_lane, name, value, create=True)  # create: the suite fails first, not its setUp
            patcher.start()
            self.addCleanup(patcher.stop)
        self.slots(free=True)

    def slots(self, *, free: bool) -> None:
        import sd_gate_slots
        lanes = [] if free else [{"state": "holding", "slot": 1, "pid": 1, "label": "lane", "cwd": "", "since": ""}]
        found = {"slots": 1, "holders": [] if free else [{"slot": 1}], "waiters": [], "lane_gates": lanes}
        patcher = mock.patch.object(sd_gate_slots, "machine_snapshot", lambda environ: found)
        patcher.start()
        self.addCleanup(patcher.stop)

    def threaded(self, ship: Any) -> Any:
        return lambda checkout, budget: thread_lane(
            lambda: sd_lane.run_lane(checkout, self.environ, ship, deadline=sd_lane.clock() + budget))

    def statuses(self) -> list[str]:
        return [sd_lane.read_queue(sd_lane.queue_for(root, self.environ))[0]["status"] for root in (self.repo, self.zeta)]

    def test_two_lanes_with_work_run_at_once(self) -> None:
        """Each prepare waits for the other at a barrier: one after another, the first breaks it and fails."""
        barrier = threading.Barrier(2, timeout=20)

        def ship(argv: list[str], log: pathlib.Path) -> dict:
            if argv[2] == "prepare":
                barrier.wait()
            return self.ship(argv, log)
        answer = sd_lane.run_hosted(self.environ, ship, start=self.threaded(ship))
        self.assertEqual(self.statuses(), ["merged", "merged"], answer)
        self.assertEqual(sorted(row["path"] for row in answer["lanes"]), sorted([str(self.repo), str(self.zeta)]))

    def test_a_lane_that_gets_work_while_another_runs_starts_before_it_ends(self) -> None:
        """sd:5809. An empty lane's worker ends at once; its later entry waited for the whole run, then a slot."""
        sd_lane.cancel(self.zeta, 2, self.environ)
        late = threading.Event()
        seen: list[str] = []

        def ship(argv: list[str], log: pathlib.Path) -> dict:
            if argv[2] == "prepare":
                seen.append(f"start {argv[4]}")
                if argv[4] == "1":
                    sd_lane.enqueue_entry(self.zeta_feature, 3, "fix: three", self.body, self.environ, manual=True,
                                          claim="deliver")
                    late.wait(60)  # bounds a hang, not a speed: a loaded gate starts item 3 late
                else:
                    late.set()
                seen.append(f"end {argv[4]}")
            return self.ship(argv, log)
        with patch_family(sd_lane, "RESCAN_SECONDS", 0.01, create=True):
            answer = sd_lane.run_hosted(self.environ, ship, start=self.threaded(ship))
        self.assertEqual(seen, ["start 1", "start 3", "end 3", "end 1"], answer)
        zeta = [[ran["item"] for ran in row["ran"]] for row in answer["lanes"] if row["path"] == str(self.zeta)]
        self.assertEqual(zeta, [[], [3]], answer)

    def test_work_a_lane_had_when_its_worker_started_starts_no_second_worker(self) -> None:
        """An entry its worker left pending is no new work: the run ends once the other lane does, no restart loop."""
        ended = threading.Event()
        starts: list[pathlib.Path] = []

        def start(checkout: pathlib.Path, budget: float) -> sd_lane.StartedLane:
            starts.append(checkout)
            if checkout == self.zeta:
                return sd_lane.StartedLane(lambda: {"ran": [], "stopped": "load"})  # its entry stays pending
            return sd_lane.StartedLane(lambda: {"ran": []} if ended.is_set() else None)
        timer = threading.Timer(0.3, ended.set)
        timer.start()
        self.addCleanup(timer.cancel)
        with patch_family(sd_lane, "RESCAN_SECONDS", 0.01, create=True):
            sd_lane.run_hosted(self.environ, self.ship, start=start)
        self.assertEqual(sorted(starts), sorted([self.repo, self.zeta]))

    def test_a_lane_that_ends_after_the_last_scan_read_is_read_again(self) -> None:
        """A scan that read A running, then saw A and B end, ended the run: A's new entry waited for a later run."""
        a, b = self.tmp / "a", self.tmp / "b"
        queues: dict[pathlib.Path, frozenset[str]] = {a: frozenset(), b: frozenset()}
        starts: list[str] = []

        def start(checkout: pathlib.Path, budget: float) -> sd_lane.StartedLane:
            starts.append(checkout.name)
            if starts == ["a"]:
                return sd_lane.StartedLane(lambda: {"ran": []} if starts.count("b") == 2 else None)
            if starts == ["a", "b"]:
                queues[b] = frozenset({"x"})  # enqueued once B's first worker read its queue
            elif starts == ["a", "b", "b"]:
                queues[a] = frozenset({"y"})  # enqueued after A's worker last read its queue
            return sd_lane.StartedLane(lambda: {"ran": []})

        def pending(seen: dict[pathlib.Path, frozenset[str]]) -> dict[pathlib.Path, frozenset[str]]:
            return {lane: queues[lane] for lane, ids in seen.items() if queues[lane] - ids}
        with patch_family(sd_lane, "RESCAN_SECONDS", 0.0, create=True):
            sd_lane.run_parallel([("a", a), ("b", b)], start, sd_lane.clock() + 60, lambda: None, pending)
        self.assertEqual(starts, ["a", "b", "b", "a"])

    def test_an_empty_lane_starts_without_gate_room(self) -> None:
        """sd:11984. A lane with no runnable entry gates nothing: it waited for room behind the slow lane A."""
        a, empty = self.tmp / "a", self.tmp / "empty"
        events: list[str] = []
        ended = threading.Event()

        def start(checkout: pathlib.Path, budget: float) -> sd_lane.StartedLane:
            events.append(f"start {checkout.name}")
            if checkout == a:
                timer = threading.Timer(1.0, ended.set)  # bounds the test, not a speed
                timer.start()
                self.addCleanup(timer.cancel)

                def answer() -> dict | None:
                    if not ended.is_set():
                        return None
                    events.append("end a")
                    return {"ran": []}
                return sd_lane.StartedLane(answer)
            return sd_lane.StartedLane(lambda: {"ran": []})

        def pending(seen: dict[pathlib.Path, frozenset[str]]) -> dict[pathlib.Path, frozenset[str]]:
            return {lane: frozenset({"x"}) for lane, ids in seen.items() if lane == a and not ids}
        sd_lane.run_parallel([("a", a), ("empty", empty)], start, sd_lane.clock() + 60,
                             lambda: None if ended.is_set() else "busy", pending)
        self.assertEqual(events, ["start a", "start empty", "end a"])

    def test_phase_one_starts_an_ended_lanes_new_entry_before_a_later_lane(self) -> None:
        """sd:11984. Lane B ended, then got an entry, while the run still waited to start lane D: B goes first."""
        a, b, d = self.tmp / "a", self.tmp / "b", self.tmp / "d"
        queues = {a: frozenset({"1"}), b: frozenset(), d: frozenset({"4"})}
        starts: list[str] = []
        gating: set[pathlib.Path] = set()
        limit = [1]
        ended = threading.Event()
        timer = threading.Timer(1.0, ended.set)  # bounds the test, not a speed
        timer.start()
        self.addCleanup(timer.cancel)

        def start(checkout: pathlib.Path, budget: float) -> sd_lane.StartedLane:
            starts.append(checkout.name)
            if checkout == b and starts.count("b") == 1:
                def first() -> dict:
                    queues[b] = frozenset({"2"})  # enqueued once B's worker read its queue and ended
                    limit[0] = 2  # one more gate may start: B's new entry or D's
                    return {"ran": []}
                return sd_lane.StartedLane(first)
            if not queues[checkout]:
                return sd_lane.StartedLane(lambda: {"ran": []})
            gating.add(checkout)

            def answer() -> dict | None:
                if checkout == b or ended.is_set():
                    gating.discard(checkout)
                    queues[checkout] = frozenset()
                    if checkout == b:
                        ended.set()
                    return {"ran": []}
                return None
            return sd_lane.StartedLane(answer)

        def pending(seen: dict[pathlib.Path, frozenset[str]]) -> dict[pathlib.Path, frozenset[str]]:
            return {lane: queues[lane] for lane, ids in seen.items() if queues[lane] - ids}
        with patch_family(sd_lane, "RESCAN_SECONDS", 0.0, create=True):
            sd_lane.run_parallel([("a", a), ("b", b), ("d", d)], start, sd_lane.clock() + 60,
                                 lambda: None if len(gating) < limit[0] else "busy", pending)
        self.assertEqual(starts[:3], ["a", "b", "b"], starts)

    def test_no_free_gate_slot_defers_the_next_lane_until_one_ends(self) -> None:
        """With every gate slot held, the second lane starts only once the first ended; unknown is no room too."""
        self.slots(free=False)
        seen: list[str] = []

        def ship(argv: list[str], log: pathlib.Path) -> dict:
            if argv[2] == "prepare":
                seen.append(f"start {argv[4]}")
                time.sleep(0.3)
                seen.append(f"end {argv[4]}")
            return self.ship(argv, log)
        sd_lane.run_hosted(self.environ, ship, start=self.threaded(ship))
        self.assertEqual(seen, ["start 1", "end 1", "start 2", "end 2"])
        self.assertEqual(self.statuses(), ["merged", "merged"])
        import sd_gate_slots
        with mock.patch.object(sd_gate_slots, "machine_snapshot", lambda environ: "no gate directory"):
            self.assertIn("cannot read the gate slots", sd_lane.lane_room(self.environ))

    def test_builder_gates_leave_room_for_a_second_lane(self) -> None:
        """Builder test runs hold every slot and queue more: only lane gates count against the slots (sd:9331)."""
        import sd_gate_slots
        builders = [{"slot": slot} for slot in (1, 2)]
        found = {"slots": 2, "holders": builders, "waiters": [{"place": 1}], "lane_gates": []}
        with mock.patch.object(sd_gate_slots, "machine_snapshot", lambda environ: found), \
                patch_family(sd_lane, "load_stop", lambda environ: None):
            self.assertIsNone(sd_lane.lane_room(self.environ))
            found["lane_gates"] = [{"state": "holding", "slot": 1}, {"state": "waiting", "place": 1}]
            self.assertIn("2 lane gates", sd_lane.lane_room(self.environ))
            found["lane_gates"] = [{"state": "unknown", "reason": "cannot read slot.1.lane"}]
            self.assertIn("cannot read slot.1.lane", sd_lane.lane_room(self.environ))

    def test_a_lane_waiting_past_the_budget_settles_and_claims_nothing(self) -> None:
        """The budget ends while the second lane waits for room: it starts, claims nothing, and its entry stays."""
        self.slots(free=False)
        now = [0.0]

        def ship(argv: list[str], log: pathlib.Path) -> dict:
            now[0] += sd_lane.run_budget_seconds() + 1
            return self.ship(argv, log)
        with patch_family(sd_lane, "clock", lambda: now[0]):
            answer = sd_lane.run_hosted(self.environ, ship, start=self.threaded(ship))
        self.assertEqual(self.statuses(), ["merged", "pending"])
        later = next(row for row in answer["lanes"] if row["path"] == str(self.zeta))
        self.assertIn("budget", later["stopped"])

    def test_a_busy_lane_is_skipped_and_the_other_runs(self) -> None:
        lock = sd_lane.queue_for(self.zeta, self.environ).lock_file
        lock.parent.mkdir(parents=True, exist_ok=True)
        with open(lock, "a", encoding="utf-8") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            answer = sd_lane.run_hosted(self.environ, self.ship, start=self.threaded(self.ship))
        self.assertEqual(self.statuses(), ["merged", "pending"])
        zeta = [row for row in answer["lanes"] if row["path"] == str(self.zeta)]
        self.assertEqual(len(zeta), 1, "a held lock starts no second worker")
        self.assertIn("another runner holds", zeta[0]["busy"])

    def test_one_lanes_failure_leaves_the_other_merged(self) -> None:
        """A hub fault in one lane is that lane's row; the other lane still merges."""
        def start(checkout: pathlib.Path, budget: float) -> sd_lane.StartedLane:
            if checkout == self.repo:
                def down() -> dict:
                    raise sd_lane.LaneError("the hub went away", code=sd_lane.HUB_UNAVAILABLE)
                return thread_lane(down)
            return self.threaded(self.ship)(checkout, budget)
        answer = sd_lane.run_hosted(self.environ, self.ship, start=start)
        self.assertEqual(self.statuses(), ["pending", "merged"])
        failed = next(row for row in answer["lanes"] if row["path"] == str(self.repo))
        self.assertEqual((failed["error"], failed["code"]), ("the hub went away", sd_lane.HUB_UNAVAILABLE))

    def test_the_hosted_run_reads_the_machine_s_lane_parallel(self) -> None:
        """sd:9323: the runner's start rule reads sd.lane_parallel, not the constant."""
        folder = self.tmp / ".config" / "sd-ai-command-pack"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "config.json").write_text(json.dumps({"config": {"sd": {"lane_parallel": "2"}}}))
        with patch_family(sd_lane, "run_parallel", return_value=[]) as ran:
            sd_lane.run_hosted(self.environ, self.ship)
        self.assertEqual(ran.call_args.kwargs["cap"], 2)

    def test_a_termed_parent_ends_its_children(self) -> None:
        """An interruption while lanes run stops every lane it waits for; a detached child runs on (sd:13467)."""
        stopped: list[pathlib.Path] = []

        def hanging(checkout: pathlib.Path, budget: float) -> sd_lane.StartedLane:
            def answer() -> dict | None:
                if checkout == self.zeta:
                    raise KeyboardInterrupt
                return None
            return sd_lane.StartedLane(answer, lambda: stopped.append(checkout))
        order = [("a", self.repo), ("b", self.zeta)]
        with self.assertRaises(KeyboardInterrupt):
            sd_lane.run_parallel(order, hanging, sd_lane.clock() + 60, lambda: None)
        self.assertEqual(stopped, [self.repo, self.zeta])

    def test_a_tick_ends_while_a_long_lane_runs_and_the_next_tick_starts_a_new_entry(self) -> None:
        """sd:13467. The tick waited for its slowest lane, so launchd started no next tick and an entry
        enqueued in an idle lane waited up to 157 min. A lane child now runs in its own session; the tick
        ends once each lane started, and the next tick starts the idle lane's new entry."""
        self.enterContext(mock.patch.dict(os.environ, self.environ))  # `child_lane` reads os.environ's lane root
        sleepers: list[subprocess.Popen[bytes]] = []

        def start(checkout: pathlib.Path, budget: float) -> sd_lane.StartedLane:
            if checkout == self.repo:  # the long lane: a child that runs on past the tick
                lane = sd_lane.child_lane(checkout, budget, argv=[sys.executable, "-c", "import time; time.sleep(60)"])
                assert lane.process is not None
                sleepers.append(lane.process)
                self.addCleanup(lane.process.wait)
                self.addCleanup(lane.process.kill)
                return lane
            return self.threaded(self.ship)(checkout, budget)

        def tick() -> dict:
            answer: list[dict] = []
            thread = threading.Thread(target=lambda: answer.append(sd_lane.run_hosted(self.environ, self.ship,
                                                                                      start=start)), daemon=True)
            thread.start()
            thread.join(20)  # bounds a hang, not a speed: before the fix it waited out the long lane
            self.assertFalse(thread.is_alive(), "the tick waited for the long lane")
            return answer[0]
        first = tick()
        self.assertIsNone(sleepers[0].poll(), "the tick ended its long lane")
        self.assertNotEqual(os.getsid(sleepers[0].pid), os.getsid(0))
        self.assertIn({"path": str(self.repo), "detached": sleepers[0].pid}, first["lanes"])
        self.assertEqual(self.statuses(), ["pending", "merged"])
        sd_lane.enqueue_entry(self.zeta_feature, 3, "fix: three", self.body, self.environ, manual=True,
                              claim="deliver")
        tick()
        entries = sd_lane.read_queue(sd_lane.queue_for(self.zeta, self.environ))
        self.assertEqual([row["status"] for row in entries if row["item"] == 3], ["merged"])

    def test_a_lane_with_no_room_but_runners_it_does_not_wait_for_is_deferred(self) -> None:
        """Review of build/sd-3508: with the cap full of an earlier tick's runners, or the room taken by
        its own detached lane's gate, the tick waited; the lane it then started got what was left of the
        tick's budget, none past it. It now leaves such a lane to the next tick at once."""
        a, b, c = self.tmp / "a", self.tmp / "b", self.tmp / "c"
        starts: list[tuple[str, float]] = []

        def start(checkout: pathlib.Path, budget: float) -> sd_lane.StartedLane:
            starts.append((checkout.name, budget))
            return sd_lane.StartedLane(lambda: None, detached=True)  # runs on past the tick
        deadline = sd_lane.clock() + 3600

        def bounded(*args: Any, **kwargs: Any) -> list[dict]:
            answer: list[list[dict]] = []
            thread = threading.Thread(target=lambda: answer.append(sd_lane.run_parallel(*args, **kwargs)),
                                      daemon=True)
            thread.start()
            thread.join(10)  # bounds a hang, not a speed: before the fix the tick waited on lanes it does not own
            self.assertFalse(thread.is_alive(), "the tick waited on a lane it does not own")
            return answer[0]
        rows = bounded([("b", b)], start, deadline, lambda: None,
                       lambda seen: {b: frozenset({"x"})} if not seen.get(b) else {},
                       cap=1, held=lambda running: {a})
        self.assertEqual(starts, [])
        self.assertIn("deferred", rows[0])
        rows = bounded([("b", b), ("c", c)], start, deadline, lambda: "1 lane gate holds the slot",
                       lambda seen: {lane: frozenset({"x"}) for lane, ids in seen.items() if not ids})
        self.assertEqual([name for name, _ in starts], ["b"], "c waited on b's gate")
        self.assertGreater(starts[0][1], 3500, "b got the tick's budget, not what a wait left")
        self.assertIn("deferred", next(row for row in rows if row["path"] == "c"))

    def test_a_runner_that_fails_after_its_tick_ended_is_reported_by_the_next_tick(self) -> None:
        """Review of build/sd-3508: a detached runner's answer went to a file only its tick read, so a
        failure after that tick ended reached no report. The next tick reports it, once."""
        late = ("import json, sys, time; time.sleep(1); "
                "print(json.dumps({'ok': False, 'error': 'late failure'})); sys.exit(3)")
        children: list[subprocess.Popen[bytes]] = []

        def start(checkout: pathlib.Path, budget: float) -> sd_lane.StartedLane:
            if checkout == self.repo and not children:
                lane = sd_lane.child_lane(checkout, budget, argv=[sys.executable, "-c", late])
                assert lane.process is not None
                children.append(lane.process)
                self.addCleanup(lane.process.kill)
                return lane
            return sd_lane.StartedLane(lambda: {"ran": []})
        first = self.tick_printed(start)
        self.assertIn({"path": str(self.repo), "detached": children[0].pid}, first["lanes"])
        children[0].wait(60)
        second, third = self.tick_printed(start), self.tick_printed(start)
        reported = {"path": str(self.repo), "runner": children[0].pid, "error": "late failure"}
        self.assertIn(reported, second["lanes"])
        self.assertNotIn(reported, third["lanes"])

    def tick_printed(self, start: Callable[..., sd_lane.StartedLane]) -> dict:
        """One hosted tick as the CLI runs it: run, then publish; its printed answer."""
        with mock.patch.dict(os.environ, self.environ), mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(sd_lane.publish_hosted(sd_lane.run_hosted(self.environ, self.ship, start=start)), 0)
        return json.loads(out.getvalue())

    def test_a_tick_that_fails_after_reading_a_runner_answer_leaves_it_for_the_next(self) -> None:
        """Lead review of build 3508: a tick unlinked a runner's answer when it read it, so an OSError
        later in that tick (a lane folder it could not make) lost the report. It now goes once printed."""
        ended = subprocess.Popen([sys.executable, "-c", "pass"])
        ended.wait(60)
        folder = sd_lane.lane_dir(self.repo, self.environ) / sd_lane.RUNNER_ANSWERS
        folder.mkdir(parents=True, exist_ok=True)
        answer = folder / f"{ended.pid}-dddd.out"
        answer.write_text(json.dumps({"ok": False, "error": "late failure"}), encoding="utf-8")

        def unmakeable(checkout: pathlib.Path, budget: float) -> sd_lane.StartedLane:
            raise OSError("cannot make the lane folder")
        with mock.patch.dict(os.environ, self.environ), self.assertRaises(OSError):
            sd_lane.run_hosted(self.environ, self.ship, start=unmakeable)
        self.assertTrue(answer.exists(), "the failed tick lost the runner's answer")
        reported = {"path": str(self.repo), "runner": ended.pid, "error": "late failure"}
        self.assertIn(reported, self.tick_printed(lambda checkout, budget: sd_lane.StartedLane(lambda: {"ran": []}))
                      ["lanes"])
        self.assertFalse(answer.exists())

    def test_a_report_that_cannot_be_flushed_keeps_the_runner_answers(self) -> None:
        """Review of build/sd-3508: the tick removed the answer files while its report sat in the stdout
        buffer, so a flush that failed at exit lost the report. The files go once the report is flushed."""
        folder = sd_lane.lane_dir(self.repo, self.environ) / sd_lane.RUNNER_ANSWERS
        folder.mkdir(parents=True, exist_ok=True)
        out, err = folder / "1-ffff.out", folder / "1-ffff.err"
        for path in (out, err):
            path.write_text("{}", encoding="utf-8")

        class Unflushable(io.StringIO):
            def flush(self) -> None:
                raise OSError("disk full")
        with mock.patch("sys.stdout", new_callable=Unflushable), self.assertRaises(OSError):
            sd_lane.publish_hosted({"lanes": [{"runner": 1, sd_lane.TAKEN: [out, err]}]})
        self.assertTrue(out.exists() and err.exists(), "the answers went before the report was flushed")

    def test_a_pair_half_renamed_keeps_its_stderr(self) -> None:
        """Review of build/sd-3508: a tick stopped between the two renames left `<pid>-<token>.out` beside
        `new-<token>.err`; the later read looked for `<pid>-<token>.err`, so the runner's stderr was lost
        and its file stayed for good. The read finds the err by its token."""
        ended = subprocess.Popen([sys.executable, "-c", "pass"])
        ended.wait(60)
        folder = sd_lane.lane_dir(self.repo, self.environ) / sd_lane.RUNNER_ANSWERS
        folder.mkdir(parents=True, exist_ok=True)
        out, err = folder / f"{ended.pid}-eeee.out", folder / "new-eeee.err"
        out.write_text("half", encoding="utf-8")
        err.write_text("Traceback: boom", encoding="utf-8")
        rows = sd_lane.earlier_answers(self.repo, self.environ)
        self.assertEqual(len(rows), 1, rows)
        self.assertIn("boom", rows[0]["error"])
        with mock.patch("sys.stdout", new_callable=io.StringIO):
            sd_lane.publish_hosted({"lanes": rows})
        self.assertEqual(list(folder.iterdir()), [])

    def test_an_answer_pair_with_no_pid_is_read_only_past_the_job_limit(self) -> None:
        """A tick that died between the start and the rename left `new-` files: read once no runner can
        still write them, and a living runner's pair is left."""
        folder = sd_lane.lane_dir(self.repo, self.environ) / sd_lane.RUNNER_ANSWERS
        folder.mkdir(parents=True, exist_ok=True)
        stale, fresh, living = folder / "new-aaaa.out", folder / "new-bbbb.out", folder / f"{os.getpid()}-cccc.out"
        for path in (stale, fresh, living):
            path.write_text('{"ok": true, "ran": []}', encoding="utf-8")
        past = time.time() - sd_lane.JOB_SECONDS - 60
        os.utime(stale, (past, past))
        rows = sd_lane.earlier_answers(self.repo, self.environ)
        self.assertEqual(rows, [{"runner": None, "ran": [], sd_lane.TAKEN: [stale, stale.with_suffix(".err")]}])
        with mock.patch("sys.stdout", new_callable=io.StringIO):
            sd_lane.publish_hosted({"lanes": rows})
        self.assertEqual(sorted(path.name for path in folder.iterdir()), sorted([fresh.name, living.name]))

    def test_a_lane_run_terms_itself_at_the_job_limit(self) -> None:
        """sd:13467. The job's TERM at its limit no longer reaches a runner in its own session, so a
        plain `lane run` sets that limit itself, as SIGTERM to itself, and clears it when it ends."""
        args = mock.Mock(lane_command="run", hosted=False, budget=None, skip=[])
        alarms: list[int] = []
        with contextlib.chdir(self.repo), mock.patch.dict(os.environ, self.environ), \
                mock.patch.object(sd_lane.signal, "alarm", alarms.append), \
                patch_family(sd_lane, "run_lane", return_value={"ran": []}), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(sd_lane.lane_main(args), 0)
        self.assertEqual(alarms, [sd_lane.JOB_SECONDS, 0])
        with mock.patch.object(sd_lane.os, "kill") as kill:
            handler = sd_lane.signal.getsignal(sd_lane.signal.SIGALRM)
            sd_lane.term_self(sd_lane.signal.SIGALRM, None)
        kill.assert_called_once_with(os.getpid(), sd_lane.signal.SIGTERM)
        self.assertIsNot(handler, sd_lane.term_self, "the handler outlived the run")

    def test_a_worker_child_runs_the_lane_and_answers_its_row(self) -> None:
        """The CLI's lane: `sd-ship -C <checkout> lane run --budget`, whose answer is the row; no answer is an error."""
        with mock.patch.dict(os.environ, self.environ):
            child = sd_lane.child_lane(self.zeta, 0)
            child.process.wait(120)
            row = child.answer()
            self.assertEqual((row["ran"], "budget" in row["stopped"]), ([], True), row)
            broken = sd_lane.child_lane(self.zeta, 0, argv=[sys.executable, "-c", "print('half')"])
            broken.process.wait(60)
        self.assertIn("exited 0 without an answer: half", broken.answer()["error"])

    def test_a_worker_child_is_told_the_skipped_lanes_by_absolute_path(self) -> None:
        """sd:14109: the child runs `sd-ship -C <checkout>`, so a relative `--skip` would name another
        folder there; the tick resolves it first, and a plain `lane run` takes the flag."""
        with mock.patch.dict(os.environ, self.environ), contextlib.chdir(self.repo.parent):
            child = sd_lane.child_lane(self.zeta, 0, skip=[pathlib.Path(self.repo.name)])
            child.process.wait(120)
            row = child.answer()
        self.assertEqual(child.process.args[-2:], ["--skip", str(self.repo.resolve())])
        self.assertEqual((row["ran"], "budget" in row["stopped"]), ([], True), row)


class Bounds(unittest.TestCase):
    def test_an_entry_started_inside_the_budget_ends_before_the_job_limit(self) -> None:
        """sd:3481, sd:12683. An entry runs its gate's bound and five minutes; the lane-run job TERMs at 180
        minutes. At every gate bound the setting reads, one claimed at the budget's end still ends first."""
        job_limit = 180 * 60
        for gate in (600, sd_lane.sd_lib.GATE_CHECK_SECONDS, sd_lane.sd_lib.GATE_CHECK_MAX, 10 ** 6 - 1):
            with mock.patch.object(sd_lane.sd_lib, "core_setting", return_value=str(gate)):
                budget = sd_lane.run_budget_seconds()
                self.assertGreater(budget, 0, gate)
                self.assertLess(budget + sd_lane.entry_seconds() + sd_lane.POST_MERGE_SECONDS, job_limit, gate)

    def test_prepare_and_merge_bounds_cover_a_gates_slot_wait(self) -> None:
        """sd:2611: the gate under them queues for up to `GATE_SLOT_SECONDS` before its check starts."""
        for bound in (sd_lane.PREPARE_SECONDS, sd_lane.MERGE_SECONDS):
            self.assertGreaterEqual(bound, 3 * 3600 + sd_lane.sd_lib.GATE_SLOT_SECONDS)

    def test_the_slot_wait_bound_is_a_whole_second_count_inside_its_limits_at_any_magnitude(self) -> None:
        """pack sd:7412. `sd-check --slot-timeout` takes a whole number of seconds above 0; the bound never passes
        `GATE_SLOT_SECONDS`, and an unknown time left (NaN) waits the least, since the job TERMs on its own clock."""
        cap, tiny = sd_lane.sd_lib.GATE_SLOT_SECONDS, 5e-324
        cases = {(0.0, 0.0): 1, (100.0, 0.0): 100, (100.9, 0.0): 100, (0.0, 100.0): 1, (tiny, 0.0): 1,
                 (-tiny, 0.0): 1, (math.inf, 0.0): cap, (-math.inf, 0.0): 1, (math.nan, 0.0): 1, (0.0, math.nan): 1,
                 (math.inf, math.inf): 1, (math.inf, -math.inf): cap, (1e308, -1e308): cap, (-1e308, 1e308): 1,
                 (float(cap) + 0.5, 0.0): cap, (float(cap) - 0.5, 0.0): cap - 1, (2.0 ** 63, 0.0): cap,
                 (1e15 + 30.0, 1e15): 30}
        for (deadline, now), expected in cases.items():
            with self.subTest(deadline=deadline, now=now):
                bound = sd_lane.slot_wait_seconds(deadline, now)
                self.assertIs(type(bound), int)
                self.assertEqual(bound, expected)
        for exponent in range(-1074, 1024, 7):  # every binary magnitude, both signs, against two clocks
            for sign in (1.0, -1.0):
                for now in (0.0, 1e9):
                    bound = sd_lane.slot_wait_seconds(now + sign * 2.0 ** exponent, now)
                    self.assertTrue(type(bound) is int and 1 <= bound <= cap, (exponent, sign, now, bound))

    def test_the_speculative_gate_queues_as_speculative(self) -> None:
        """sd:13046: its slot ticket stands behind the running entry's prepare, which waited out its budget."""
        import sd_gate_run
        seen: list[dict[str, Any]] = []
        with mock.patch.object(sd_gate_run, "check_in_worktree",
                               lambda *_args, **kwargs: seen.append(kwargs) or {"status": "success"}), \
                mock.patch.object(sd_lane.sd_lib, "import_sd_db", return_value=argparse.Namespace(module=mock.Mock())):
            sd_lane.default_gate(pathlib.Path.cwd(), "0" * 40, "1" * 40)
        self.assertIs(seen[0].get("speculative"), True)

    def test_a_gate_child_that_starts_after_the_cancel_is_ended_at_once(self) -> None:
        """sd:3361, the step between the cancel and the gate's `sd-check` start: the late group is ended too."""
        go, answers = threading.Event(), []

        def target() -> None:
            go.wait(10)
            answers.append(sd_lane.gate_run()([sys.executable, "-c", "import time; time.sleep(60)"],
                                              dict(os.environ), pathlib.Path.cwd(), 120))
        gate = sd_lane.SpeculativeGate(target, "late")
        gate.start()
        cancelled: list[bool] = []
        canceller = threading.Thread(target=lambda: cancelled.append(gate.cancel_gate()))
        started = time.monotonic()
        canceller.start()
        for _ in range(1000):  # bounded: a cancel that never lands fails below rather than hangs
            if gate.cancelled:
                break
            time.sleep(0.01)
        go.set()
        canceller.join(60)
        self.assertEqual(cancelled, [True])
        self.assertLess(time.monotonic() - started, sd_lane.CANCEL_SECONDS)
        self.assertNotEqual(answers[0][0], 0)

    def test_a_gate_cancelled_before_it_starts_counts_as_ended(self) -> None:
        """sd:5776: a SIGTERM can land between the runner holding the gate and its start; `join` would raise."""
        gate = sd_lane.SpeculativeGate(lambda: None, "unstarted")
        self.assertTrue(gate.cancel_gate())
        self.assertTrue(gate.cancelled)

    def test_a_gate_child_that_ignores_sigterm_is_killed(self) -> None:
        """sd:3361, the SIGKILL step: a child that ignores SIGTERM is killed one bound later."""
        child = "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"
        answers: list[Any] = []
        gate = sd_lane.SpeculativeGate(lambda: answers.append(sd_lane.gate_run()(
            [sys.executable, "-c", child], dict(os.environ), pathlib.Path.cwd(), 120)), "deaf")
        gate.start()
        for _ in range(500):  # bounded: the group is recorded once the child starts
            if gate.group is not None:
                break
            time.sleep(0.01)
        time.sleep(0.5)  # the child has installed its handler
        started = time.monotonic()
        with patch_family(sd_lane, "CANCEL_SECONDS", 1):
            self.assertTrue(gate.cancel_gate())
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(answers[0][0], -signal.SIGKILL)

    def deaf_child(self, line: str = DEAF_CHILD) -> tuple[list[str], pathlib.Path]:
        """argv for a child that ignores TERM and starts `sleep 60` in a session below it, and its pid file."""
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        mark = pathlib.Path(scratch.name) / "child.pid"
        code = line.removeprefix("CHILD = ").strip('"')
        return [sys.executable, "-c", code, str(mark)], mark

    def test_a_gate_that_ends_on_term_still_kills_what_it_left(self) -> None:
        """Class pass, rule 1: the gate's leader ended on the TERM, so `cancel_gate` returned at once and
        never killed the session read below it before the TERM."""
        argv, mark = self.deaf_child(QUITTER_CHILD)
        gate = sd_lane.SpeculativeGate(lambda: sd_lane.gate_run()(argv, dict(os.environ), pathlib.Path.cwd(), 120),
                                       "quits")
        gate.start()
        below = self.below_of(mark)
        self.assertTrue(gate.cancel_gate())
        self.assert_gone(below, "the session below a gate that ended on TERM")

    def test_a_gate_kill_after_its_group_cleared_still_kills_what_was_read(self) -> None:
        """Class pass, rule 1: the gate's `run_group` ended between the TERM wait and the SIGKILL and cleared
        `group`, so the SIGKILL step skipped the sessions read below it at the TERM."""
        gate = sd_lane.SpeculativeGate(lambda: None, "cleared")
        read = {424242: (4242, 424242, "start")}
        gate.below, gate.group = {4242: read}, None
        with mock.patch.object(sd_lane.sd_lib, "kill_below") as kill:
            gate.signal_gate(signal.SIGKILL)
        kill.assert_called_once_with(4242, read, mock.ANY)

    def late_gate(self, argv: list[str], until: Any) -> tuple[Any, list[Any]]:
        """A gate cancelled before its group registers, which it does once `until` returns; its answers."""
        go, answers = threading.Event(), []
        gate = sd_lane.SpeculativeGate(lambda: go.wait(10) and answers.append(sd_lane.gate_run()(
            argv, dict(os.environ), pathlib.Path.cwd(), 120)), "late")
        release = sd_lane.sd_lib.release_term

        def late() -> None:
            release()
            until()
        patch = mock.patch.object(sd_lane.sd_lib, "release_term", late)
        patch.start()
        self.addCleanup(patch.stop)
        gate.start()
        cancelled: list[bool] = []
        canceller = threading.Thread(target=lambda: cancelled.append(gate.cancel_gate()))
        canceller.start()
        for _ in range(1000):  # bounded: a cancel that never lands fails below rather than hangs
            if gate.cancelled:
                break
            time.sleep(0.01)
        go.set()
        canceller.join(60)
        self.assertEqual(cancelled, [True])
        return gate, answers

    def test_a_gate_registered_after_the_cancel_still_kills_the_detached_check(self) -> None:
        """Round 3, rule B: `started` TERMed a group that registered after the cancel with no read before
        it; the leader quit on the TERM, and the session it left ran on with ppid 1."""
        argv, mark = self.deaf_child(QUITTER_CHILD)
        self.late_gate(argv, lambda: self.below_of(mark))
        self.assert_gone(int(pathlib.Path(f"{mark}.below").read_text()), "the session below a late gate group")

    def test_a_gate_registered_late_gets_the_full_term_grace(self) -> None:
        """Round 3, rule B: the TERM wait counted from the cancel, not from the late group's TERM, so a
        leader that ends in its grace was KILLed first."""
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        mark = pathlib.Path(scratch.name) / "child.pid"
        code = ("import pathlib, signal, sys, time; "
                "signal.signal(signal.SIGTERM, lambda *_: (time.sleep(2), sys.exit(3))); "
                "pathlib.Path(sys.argv[1]).write_text('ready'); time.sleep(60)")
        began = time.monotonic()

        def until() -> None:  # registers 1.5 s into the 3 s wait, once the child's handler is in
            for _ in range(400):
                if mark.exists():
                    break
                time.sleep(0.01)
            time.sleep(max(0.0, began + 1.5 - time.monotonic()))
        with patch_family(sd_lane, "CANCEL_SECONDS", 3):
            _, answers = self.late_gate([sys.executable, "-c", code, str(mark)], until)
        self.assertEqual(answers[0][0], 3, "the late group was KILLed inside its TERM grace")

    def deaf_gate(self) -> tuple[Any, int]:
        """A started gate whose `sd-check` stand-in ignores TERM, and that stand-in's pid."""
        argv, mark = self.deaf_child()
        gate = sd_lane.SpeculativeGate(lambda: sd_lane.gate_run()(argv, dict(os.environ), pathlib.Path.cwd(), 120),
                                       "deaf")
        gate.start()
        self.below_of(mark)
        child = int(mark.read_text())
        self.addCleanup(end_group, child)
        self.addCleanup(gate.join, 30)
        return gate, child

    def test_an_interrupted_gate_cancel_still_kills(self) -> None:
        """Round 5, R2: a KeyboardInterrupt in `signal_gate`'s read or in the TERM wait left the TERMed
        gate group with no SIGKILL."""
        for where in ("read", "wait"):
            with self.subTest(where=where):
                gate, child = self.deaf_gate()
                if where == "read":
                    patch = mock.patch.object(sd_lane.sd_lib, "process_table",
                                              side_effect=interrupt_first(sd_lane.sd_lib.process_table))
                else:
                    patch = mock.patch.object(gate, "join", side_effect=[KeyboardInterrupt, None, None])
                with patch, self.assertRaises(KeyboardInterrupt):
                    gate.cancel_gate()
                self.assert_gone(child, "the TERM-deaf gate child after an interrupted cancel")

    def below_of(self, mark: pathlib.Path) -> int:
        below = pathlib.Path(f"{mark}.below")
        for _ in range(400):  # bounded: a child that never writes fails on the read
            if mark.exists() and mark.read_text():
                break
            time.sleep(0.05)
        time.sleep(0.3)  # the child has installed its handler
        self.addCleanup(end_group, int(below.read_text()))
        return int(below.read_text())

    def assert_gone(self, pid: int, what: str) -> None:
        for _ in range(60):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.05)
        self.fail(f"{what} ran on with ppid 1")

    def test_a_gate_kill_ends_the_sessions_below_its_group(self) -> None:
        """pack sd:9392, failure table row 2: `cancel_gate`'s SIGKILL reached the gate's group only."""
        argv, mark = self.deaf_child()
        gate = sd_lane.SpeculativeGate(lambda: sd_lane.gate_run()(argv, dict(os.environ), pathlib.Path.cwd(), 120),
                                       "deaf")
        gate.start()
        below = self.below_of(mark)
        with patch_family(sd_lane, "CANCEL_SECONDS", 1):
            self.assertTrue(gate.cancel_gate())
        self.assert_gone(below, "the session below the gate's group")

    def test_a_drained_run_waits_for_its_speculative_gate_only_until_its_deadline(self) -> None:
        """pack sd:7412, failure table row 4: a run that ran out of entries joined its speculative gate with no
        bound, so a gate queued behind builders held the runner lock past the job's TERM."""
        release = threading.Event()
        gate = sd_lane.SpeculativeGate(lambda: release.wait(60), "queued")
        gate.start()
        try:
            started = time.monotonic()
            with patch_family(sd_lane, "CANCEL_SECONDS", 0.2):
                answer = sd_lane.finish_speculation([gate], {}, sd_lane.clock() + 0.5)
            self.assertLess(time.monotonic() - started, 10)
            self.assertEqual(answer["speculative_gate"], "still ending 0.4s after SIGKILL; the lock is freed anyway")
        finally:
            release.set()
            gate.join(10)
        done = sd_lane.SpeculativeGate(lambda: None, "done")
        done.start()
        self.assertEqual(sd_lane.finish_speculation([done], {}, sd_lane.clock() + 60), {})

    def test_a_gate_that_outlives_both_signals_is_reported_and_left(self) -> None:
        """sd:3361, the last step: a gate still running after SIGKILL does not hold the run; the answer says so."""
        release = threading.Event()
        gate = sd_lane.SpeculativeGate(lambda: release.wait(60), "stuck")
        gate.start()
        try:
            with patch_family(sd_lane, "CANCEL_SECONDS", 0.2):
                answer = sd_lane.finish_speculation([gate], {"stopped": "BuildMismatch"})
            self.assertEqual(answer["speculative_gate"], "still ending 0.4s after SIGKILL; the lock is freed anyway")
        finally:
            release.set()
            gate.join(10)


class FailureNotes(SharedQueue):
    """pack sd:5963: an entry that ends failed or skipped notes each item it carries; the entry holds the state."""

    def lane_notes(self) -> list[tuple[int, str]]:
        return [(item, body) for item, body, _ in self.notes if body.startswith("Lane ")]

    def test_a_failed_prepare_notes_each_item_with_its_step_reason_and_head(self) -> None:
        head = sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, claim="deliver",
                                     closes=(2,))["expected_head"]
        self.answers[(1, "prepare")] = {"ok": False, "phase": "review_blocked", "error": "a blocking finding\nmore"}
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        [entry] = self.entries()
        body = f"Lane failed in prepare at {head[:12]}: a blocking finding; full text: {entry['prepare_log']}"
        self.assertEqual((self.lane_notes(), set(self.note_kinds)), ([(1, body), (2, body)], {"comment"}))
        self.assertEqual((entry["status"], entry["note"]), ("failed", {"sd:1": "written", "sd:2": "written"}))

    def test_a_failed_prepare_note_points_at_the_prepare_log(self) -> None:
        """pack sd:7133. The note's reason is cut; the log holds the whole finding, so the note names it."""
        row = {"status": "failed", "step": "prepare", "item": 1, "expected_head": "a" * 40,
               "reason": "a blocking finding", "prepare_log": "/logs/prepare-1-x.log", "log_host": "hub"}
        notes: list[str] = []
        sd_lane.note_ended(row, self.repo, lambda item, body, main, kind: notes.append(body) or "written",
                           queue=self.store())
        self.assertEqual(notes, [f"Lane failed in prepare at {'a' * 12}: a blocking finding; full text: "
                                 "/logs/prepare-1-x.log"])

    def test_a_merge_held_for_approval_notes_that_it_waits_on_review(self) -> None:
        """sd:12011: a merge GitHub's protection holds for an approval waits on review; it did not fail."""
        row = {"status": "failed", "step": "merge", "item": 1, "expected_head": "a" * 40,
               "code": "approval_required", "merge_log": "/logs/merge-1-x.log",
               "reason": "waits on review: GitHub's branch protection requires 1 human approval of aaaa; 0 approve it"}
        notes: list[str] = []
        sd_lane.note_ended(row, self.repo, lambda item, body, main, kind: notes.append(body) or "written",
                           queue=self.store())
        self.assertEqual(notes, [f"Lane failed in merge at {'a' * 12}: {row['reason']}; full text: "
                                 "/logs/merge-1-x.log"])

    def test_a_skip_notes_its_item(self) -> None:
        tree = self.worktree("topic")
        head = sd_lane.enqueue_entry(tree, 1, "fix: one", self.body, self.environ, claim="deliver")["expected_head"]
        git(tree, "commit", "-q", "--allow-empty", "-m", "moved")
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        [(item, body)] = self.lane_notes()
        self.assertEqual((self.entries()[0]["status"], item), ("skipped", 1))
        self.assertTrue(body.startswith(f"Lane skipped in prepare at {head[:12]}: {tree} moved on topic"), body)

    def test_a_note_that_fails_is_reported_and_the_entry_still_fails(self) -> None:
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, claim="deliver")
        self.answers[(1, "prepare")] = {"ok": False, "phase": "review_blocked", "error": "a blocking finding"}

        def broken(item: int, body: str, main: pathlib.Path, kind: str) -> str:
            raise RuntimeError("the hub refused the note")
        answer = sd_lane.run_lane(self.repo, self.environ, self.ship, note=broken)
        [entry] = self.entries()
        self.assertEqual((entry["status"], entry["reason"], "stopped" in answer),
                         ("failed", "a blocking finding", False))
        self.assertEqual(entry["note"], {"sd:1": "failed: RuntimeError: the hub refused the note"})

    def test_a_merge_failure_notes_its_item(self) -> None:
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        self.answers[(1, "merge")] = {"ok": False, "phase": "merging", "error": "the merge was refused"}
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        [entry] = self.entries()
        self.assertEqual(self.lane_notes(), [(1, "Lane failed in merge at head-1: the merge was refused; "
                                                 f"full text: {entry['merge_log']}")])

    def test_a_merge_held_for_approval_keeps_the_reviewers_it_names(self) -> None:
        """sd:12463: Queue names the reviewers a held merge waits on; the entry keeps `sd-ship`'s list, its text
        entries only, and none for any other refusal."""
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        self.answers[(1, "merge")] = {"ok": False, "phase": "merging", "error": "waits on review: 0 approve it",
                                      "reviewers": ["@reviewer-a", "team core", 7],
                                      "workflow": {"blocker": {"code": "approval_required"}}}
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        [entry] = self.entries()
        self.assertEqual((entry["code"], entry["reviewers"]), ("approval_required", ["@reviewer-a", "team core"]))

    def merge_answers(self, *answers: dict) -> list[float]:
        """`sd-ship merge` answers `answers` in turn, then merges; the pauses the lane took between them."""
        queued, pauses = list(answers), []

        def ship(argv: list[str], log: pathlib.Path) -> dict:
            if argv[2] == "merge" and queued:
                self.calls.append(argv)
                log.parent.mkdir(parents=True, exist_ok=True)
                log.write_text("try\n", encoding="utf-8")
                return queued.pop(0)
            return self.ship(argv, log)
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        with mock.patch.object(sd_lane.time, "sleep", pauses.append):
            sd_lane.run_lane(self.repo, self.environ, ship)
        return [pause for pause in pauses if pause >= 1]  # the run's own polls sleep for less

    GITHUB_500 = {"ok": False, "phase": "merging", "error": "gh: diff temporarily unavailable (HTTP 500)",
                  "workflow": {"blocker": {"code": "command_failed", "retryable": True}}}

    def test_a_transient_github_merge_error_retries_in_place_and_lands(self) -> None:
        """sd:12215: a 500 sent the entry to the queue's back; it retries in place and lands at the same head."""
        pauses = self.merge_answers(self.GITHUB_500)
        [entry] = self.entries()
        self.assertEqual((entry["status"], entry["merge_commit"]), ("merged", "merged-1"))
        merges = [argv for argv in self.calls if argv[2] == "merge"]
        self.assertEqual((len(merges), pauses), (2, [sd_lane.MERGE_RETRY_PAUSES[0]]))
        self.assertEqual(merges[0], merges[1])
        self.assertTrue(entry["merge_log"].endswith("-retry1.log"), entry["merge_log"])
        self.assertEqual([c[2] for c in self.calls].count("prepare"), 1)

    def test_a_transient_github_merge_error_on_every_try_fails_after_the_bound(self) -> None:
        tries = len(sd_lane.MERGE_RETRY_PAUSES) + 1
        pauses = self.merge_answers(*[self.GITHUB_500] * (tries + 1))
        [entry] = self.entries()
        self.assertEqual((entry["status"], entry["step"], entry.get("code")), ("failed", "merge", "command_failed"))
        self.assertEqual(([c[2] for c in self.calls].count("merge"), pauses), (tries, list(sd_lane.MERGE_RETRY_PAUSES)))

    def test_a_merge_error_that_is_not_transient_fails_at_once(self) -> None:
        for answer in ({**self.GITHUB_500, "error": "gh: Required status check is expected (HTTP 422)"},
                       {**self.GITHUB_500, "workflow": {"blocker": {"code": "base_moved", "retryable": True}}},
                       {**self.GITHUB_500, "workflow": {"blocker": {"code": "command_failed", "retryable": False}}}):
            with self.subTest(answer=answer):
                self.calls.clear()
                pauses = self.merge_answers(answer)
                entry = self.entries()[-1]
                self.assertEqual((entry["status"], [c[2] for c in self.calls].count("merge"), pauses),
                                 ("failed", 1, []))

    def test_the_transient_test_reads_each_shape_sd_ship_answers(self) -> None:
        """Class pass of sd:12215: the lane read one synthetic shape. Each row is a text `sd-ship merge` answers
        with, from gh, git or its own wrappers, and whether a rerun in place may pass."""
        def answer(code: str, error: str, retryable: bool = True) -> dict:
            return {"ok": False, "error": error, "workflow": {"blocker": {"code": code, "retryable": retryable}}}
        for case, wanted in (
                (answer("command_failed", "gh: diff temporarily unavailable (HTTP 500)"), True),
                (answer("command_failed", "gh: Bad Gateway (HTTP 502)"), True),
                (answer("command_failed", "Service Unavailable (HTTP 503)"), True),
                (answer("command_failed", "fatal: unable to access 'https://example.test/pack.git/': "
                                          "The requested URL returned error: 503"), True),
                (answer("command_failed", "gh: API rate limit exceeded for installation (HTTP 403)"), True),
                (answer("command_unavailable", "gh could not finish: Command '['gh', 'api']' timed out after 60 seconds"),
                 True),
                (answer("review_threads_unread", "the review threads on #7 could not be read: gh: Bad Gateway (HTTP 502)"),
                 True),
                # A pull request numbered like a status is no fault of GitHub's.
                (answer("review_threads_unread", "the review threads on #502 could not be read: GitHub answered "
                                                 "without them"), False),
                (answer("command_failed", "gh: Pull Request is not mergeable (HTTP 405)"), False),
                (answer("command_failed", "pull request #500 has 503 changed lines"), False),
                # A gate that timed out ran: its rerun is the operator's call (`NOT_PUT_BACK`).
                (answer("gate_failed", "the gate timed out after 3600 seconds"), False),
                (answer("base_moved", "the default branch advanced; timeout waiting"), False),
                (answer("prerequisite_failed", "Service Unavailable (HTTP 503)", retryable=False), False),
                ({"ok": True, "phase": "merged", "error": "HTTP 500"}, False)):
            with self.subTest(case=case):
                self.assertEqual(sd_lane.transient_github(case), wanted)

    def test_a_review_thread_read_github_failed_retries_in_place(self) -> None:
        pauses = self.merge_answers({"ok": False, "phase": "merging", "error": "the review threads on #1 could not be "
                                     "read: gh: Bad Gateway (HTTP 502)",
                                     "workflow": {"blocker": {"code": "review_threads_unread", "retryable": True}}})
        [entry] = self.entries()
        self.assertEqual((entry["status"], pauses), ("merged", [sd_lane.MERGE_RETRY_PAUSES[0]]))

    def test_a_retry_that_would_end_past_the_deadline_is_not_taken(self) -> None:
        merged = sd_lane.merge_step({"item": 1}, self.repo, lambda argv, log: self.GITHUB_500, "h" * 40, None,
                                    self.tmp / "merge-1.log", deadline=sd_lane.clock() + 1)
        self.assertEqual((merged["status"], merged["code"]), ("failed", "command_failed"))

    def test_a_merge_refused_for_a_member_cancelled_alone_keeps_its_code(self) -> None:
        """pack sd:9303: a cancel that lands during the merge makes `sd-ship merge` refuse `member_cancelled_alone`;
        the lane dropped the code, so Queue showed a generic merge failure. The entry keeps it, as `left_stop`'s does."""
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
        self.answers[(1, "merge")] = {"ok": False, "phase": "merging", "error": "sd:2 was cancelled on its own",
                                      "workflow": {"blocker": {"code": "member_cancelled_alone", "retryable": False}}}
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        [entry] = self.entries()
        self.assertEqual((entry["status"], entry["step"], entry.get("code")), ("failed", "merge", "member_cancelled_alone"))

    def test_a_failed_step_keeps_the_blocker_code_sd_ship_answered(self) -> None:
        """Lead review of sd:9303: the prepare step dropped its blocker code as the merge step did, so Queue and
        Metrics read a prepare refusal, such as a missing delivery claim, from its text alone. Each step keeps
        the code."""
        for step, code in (("prepare", "delivery_claim_required"), ("merge", "ci_not_passing")):
            with self.subTest(step=step):
                self.answers.clear()
                sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")
                self.answers[(1, step)] = {"ok": False, "phase": "refused", "error": f"{step} refused",
                                           "workflow": {"blocker": {"code": code, "retryable": False}}}
                sd_lane.run_lane(self.repo, self.environ, self.ship)
                entry = self.entries()[-1]
                self.assertEqual((entry["status"], entry["step"], entry.get("code")), ("failed", step, code))

    def test_an_exception_in_the_merge_step_notes_merge(self) -> None:
        """pack sd:5968: a raise after `advance` names merge in the note and the finish record, not prepare."""
        for error in (OSError("the merge log did not write"), sd_lane.LaneError("the merge read failed")):
            with self.subTest(error=type(error).__name__):
                self.notes.clear()
                sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, manual=True, claim="deliver")

                def ship(argv: list[str], log: pathlib.Path, error: Exception = error) -> dict:
                    if argv[2] == "merge":
                        raise error
                    return self.ship(argv, log)
                sd_lane.run_lane(self.repo, self.environ, ship)
                entry = self.entries()[-1]
                [(item, body)] = self.lane_notes()
                self.assertEqual((entry["status"], entry["step"], item), ("failed", "merge", 1))
                self.assertTrue(body.startswith(f"Lane failed in merge at {entry['expected_head'][:12]}: "
                                                f"{type(error).__name__}: "), body)

    def test_a_dead_runner_at_merge_notes_its_item_once(self) -> None:
        """Steps: the runner died with the entry at merge; the reclaim fails it and notes it, and no later run does."""
        head = sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, claim="deliver")["expected_head"]
        entry = sd_lane.claim_entry(self.store(), "dead")
        sd_lane.advance(self.store(), entry, "dead")
        self.make_dead()
        answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        [(item, body)] = self.lane_notes()
        self.assertEqual((answer["reclaimed"][0]["status"], item), ("failed", 1))
        self.assertTrue(body.startswith(f"Lane failed in runner at {head[:12]}: runner pid "), body)
        self.assertEqual(answer["noted"], [{"sd:1": "written"}])

    def test_an_operator_release_at_merge_notes_its_item(self) -> None:
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, claim="deliver")
        entry = sd_lane.claim_entry(self.store(), "stuck")
        sd_lane.advance(self.store(), entry, "stuck")
        sd_lane.update(self.store(), lambda rows: rows[0]["holder"].update(host="build-2"))
        released = sd_lane.cancel(self.repo, 1, self.environ)
        [(item, body)] = self.lane_notes()
        self.assertEqual((released["status"], released["note"], item), ("failed", {"sd:1": "written"}, 1))
        self.assertIn("the operator released it from build-2", body)

    def test_a_failure_whose_finish_write_fails_is_noted_once(self) -> None:
        """Steps: the note lands, the finish write does not; the next run applies the record and notes nothing."""
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, claim="deliver")
        self.answers[(1, "prepare")] = {"ok": False, "phase": "review_blocked", "error": "a blocking finding"}
        with self.failing_store(lambda entry: entry.get("status") == "failed"):
            answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual((answer["ran"][0]["recorded"], len(self.lane_notes())), (False, 1))
        self.make_dead()
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual((self.entries()[0]["status"], len(self.lane_notes())), ("failed", 1))

    def as_satellite(self) -> None:
        """This machine hosts the lane and is not the hub: a hub serves its database (sd:7357)."""
        self.repo_row(sd_lane.this_host())
        patcher = mock.patch("sd_db.database.served_by", lambda target, home=None: "hub.example.test:8765",
                             create=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def failing_prepare(self) -> str:
        head = sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, claim="deliver",
                                     closes=(2,))["expected_head"]
        self.answers[(1, "prepare")] = {"ok": False, "phase": "review_blocked", "error": "a blocking finding"}
        return head

    def test_a_satellite_hosted_failure_writes_an_open_followup_on_each_item(self) -> None:
        """pack sd:7357, failure table S2 lane ends failed: the lane host's sessions see it in `sd today`."""
        self.as_satellite()
        self.failing_prepare()
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        [entry] = self.entries()
        self.assertEqual(([item for item, _ in self.lane_notes()], self.note_kinds), ([1, 2], ["action", "action"]))
        self.assertEqual((entry["status"], entry["note"]), ("failed", {"sd:1": "written", "sd:2": "written"}))

    def test_a_hub_hosted_failure_writes_a_comment(self) -> None:
        """Failure table S2 hub lane fails: NULL or this hub's own name; neither gets a followup."""
        for host in (None, sd_lane.this_host()):
            with self.subTest(host=host):
                self.notes.clear()
                self.note_kinds.clear()
                self.repo_row(host)
                row = {"status": "failed", "step": "prepare", "item": 1, "head": "a" * 40, "reason": "no"}
                self.assertEqual(sd_lane.note_ended(row, self.repo, queue=self.store()), {"sd:1": "written"})
                self.assertEqual(self.note_kinds, ["comment"])

    def test_another_machines_lane_writes_a_followup_from_the_hub(self) -> None:
        """A cancel on the hub of a satellite lane's entry: the satellite's sessions must still see it."""
        self.repo_row("build-2")
        row = {"status": "failed", "step": "merge", "item": 1, "head": "a" * 40, "reason": "released"}
        sd_lane.note_ended(row, self.repo, queue=self.store())
        self.assertEqual(self.note_kinds, ["action"])

    def test_a_lane_host_that_does_not_read_writes_a_followup(self) -> None:
        """Failures: an unread host is unknown, not the hub's; the failure stays open rather than lost."""
        row = {"status": "failed", "step": "prepare", "item": 1, "head": "a" * 40, "reason": "no"}
        with mock.patch.object(sd_lane.sd_lib, "lane_host", side_effect=sqlite3.OperationalError("the hub went away")):
            self.assertEqual(sd_lane.note_ended(row, self.repo, queue=self.store()), {"sd:1": "written"})
        self.assertEqual(self.note_kinds, ["action"])

    def test_a_followup_that_fails_to_write_is_named_and_the_entry_still_fails(self) -> None:
        """Failure table S2 lane ends failed, the note write fails: the entry stays failed; the answer names it."""
        self.as_satellite()
        self.failing_prepare()
        kinds: list[str] = []

        def broken(item: int, body: str, main: pathlib.Path, kind: str) -> str:
            kinds.append(kind)
            raise RuntimeError("the hub refused the note")
        sd_lane.run_lane(self.repo, self.environ, self.ship, note=broken)
        [entry] = self.entries()
        self.assertEqual((entry["status"], entry["reason"], kinds), ("failed", "a blocking finding", ["action"] * 2))
        self.assertEqual(entry["note"], {"sd:1": "failed: RuntimeError: the hub refused the note",
                                         "sd:2": "failed: RuntimeError: the hub refused the note"})

    def followups(self) -> tuple[list[int], dict[int, str | None]]:
        """Items 1 and 2, each with a lane followup from an earlier failed run and one another session wrote."""
        import sd_db
        items = self.register_items(2)
        connection = sd_db.connect(home=self.tmp)
        try:
            # The lane's note carries its session; the other repeats its text by hand (build/sd-1423 review).
            notes = [sd_db.add_note(connection, item, "action", body, session=session) for item in items
                     for body, session in (("Lane failed in prepare at aaaaaaaaaaaa: a blocking finding",
                                            sd_lane.LANE_SESSION),
                                           ("Lane failed in prepare at aaaaaaaaaaaa: a separate repair", None))]
        finally:
            connection.close()
        return items, dict.fromkeys(notes)

    def resolved(self, notes: dict[int, str | None]) -> dict[int, bool]:
        import sd_db
        connection = sd_db.connect(home=self.tmp)
        try:
            return {number: connection.execute("SELECT resolved_at FROM note WHERE id = ?",
                                               (number,)).fetchone()[0] is not None for number in notes}
        finally:
            connection.close()

    def test_a_note_the_lane_writes_reads_back_as_the_lanes(self) -> None:
        """Round trip (build/sd-1423 review): `note_ended` through the real `sd task note`, with no head
        recorded, reads back as the lane's; the same text written by hand does not."""
        import sd_db
        [item] = self.register_items(1)
        row = {"status": "failed", "step": "runner", "reason": "runner pid 7 is gone", "item": item}
        with mock.patch.dict(os.environ, {"HOME": str(self.tmp)}), \
                patch_family(sd_lane, "ended_kind", lambda queue: "action"):
            self.assertEqual(sd_lane.note_ended(row, self.repo, REAL_NOTE, queue=None), {f"sd:{item}": "written"})
        connection = sd_db.connect(home=self.tmp)
        try:
            [(body, session)] = connection.execute("SELECT body, session FROM note WHERE item = ? AND kind = "
                                                   "'action'", (item,)).fetchall()
            sd_db.add_note(connection, item, "action", body)
            written = connection.execute(
                "SELECT session, body FROM note WHERE item = ? AND kind = 'action' ORDER BY id", (item,)).fetchall()
        finally:
            connection.close()
        self.assertIn("at an unrecorde", body)
        self.assertEqual([sd_lane.lane_note(*found) for found in written], [True, False])

    def test_an_approval_wait_followup_resolves_on_the_retry_that_passes(self) -> None:
        """sd:12011 review: the lane's note for a merge held for approval kept the lane's opening, so the
        retry that passes resolves it and a plain close is not refused for an open action."""
        import sd_db
        from sd_db import workflow
        [item] = self.register_items(1)
        row = {"status": "failed", "step": "merge", "item": item, "code": "approval_required",
               "expected_head": "a" * 40, "reason": "1 human approval of aaaa required; 0 approve it"}
        with mock.patch.dict(os.environ, {"HOME": str(self.tmp)}), \
                patch_family(sd_lane, "ended_kind", lambda queue: "action"):
            self.assertEqual(sd_lane.note_ended(row, self.repo, REAL_NOTE, queue=None), {f"sd:{item}": "written"})
        connection = sd_db.connect(home=self.tmp)
        try:
            [note] = connection.execute("SELECT id, kind, session, body FROM note WHERE item = ? AND kind = "
                                        "'action'", (item,)).fetchall()
        finally:
            connection.close()
        self.assertIn("waits on review: 1 human approval", note["body"])
        self.assertTrue(workflow.machine_followup(note), note["body"])
        sd_lane.enqueue_entry(self.feature, item, "fix: one", self.body, self.environ, claim="deliver")
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertIn(self.entries()[0]["status"], sd_lane.GATE_PASSED)
        self.assertEqual(self.resolved({note["id"]: None}), {note["id"]: True})

    def test_a_passing_run_leaves_the_lanes_post_merge_and_release_followups_open(self) -> None:
        """build/sd-1423 review: `default_note` also writes `Post-merge:` and `Release:` followups as the lane;
        a later pass answers neither, so only `note_ended`'s blockers resolve."""
        import sd_db
        items = self.register_items(1)
        connection = sd_db.connect(home=self.tmp)
        try:
            kept = {sd_db.add_note(connection, items[0], "action", body, session=sd_lane.LANE_SESSION): False
                    for body in ("Post-merge: make deploy failed", "Release: the tag push was refused")}
        finally:
            connection.close()
        sd_lane.enqueue_entry(self.feature, items[0], "fix: one", self.body, self.environ, claim="deliver")
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertIn(self.entries()[0]["status"], sd_lane.GATE_PASSED)
        self.assertEqual(self.resolved(dict.fromkeys(kept)), kept)

    def test_a_passing_run_resolves_only_the_lanes_open_followups(self) -> None:
        """Failure table S2 session resolves: a later pass closes the lane's followups on each item it carries."""
        items, notes = self.followups()
        lane, other, lane_2, other_2 = notes
        sd_lane.enqueue_entry(self.feature, items[0], "fix: one", self.body, self.environ, claim="deliver",
                              closes=(items[1],))
        answer = sd_lane.run_lane(self.repo, self.environ, self.ship)
        [entry] = self.entries()
        self.assertIn(entry["status"], sd_lane.GATE_PASSED)
        self.assertEqual(self.resolved(notes), {lane: True, other: False, lane_2: True, other_2: False})
        self.assertEqual(entry["resolved"], {f"sd:{items[0]}": f"resolved #{lane}", f"sd:{items[1]}": f"resolved #{lane_2}"})
        self.assertEqual(answer["ran"][0]["resolved"], entry["resolved"])

    def test_a_resolve_that_fails_leaves_the_followups_open_and_the_entry_passed(self) -> None:
        """Failures: the resolve write fails; the followup stays open on every machine, and the answer names it."""
        items, notes = self.followups()
        sd_lane.enqueue_entry(self.feature, items[0], "fix: one", self.body, self.environ, claim="deliver")
        import sd_db.writes
        with mock.patch.object(sd_db.writes, "resolve_note", side_effect=sqlite3.OperationalError("the hub went away")):
            sd_lane.run_lane(self.repo, self.environ, self.ship)
        [entry] = self.entries()
        self.assertIn(entry["status"], sd_lane.GATE_PASSED)
        self.assertEqual(entry["resolved"], {f"sd:{items[0]}": "failed: OperationalError: the hub went away"})
        self.assertFalse(any(self.resolved(notes).values()))

    def test_a_failed_run_resolves_nothing(self) -> None:
        """A failure after a failure keeps the earlier followup open beside the new note."""
        items, notes = self.followups()
        sd_lane.enqueue_entry(self.feature, items[0], "fix: one", self.body, self.environ, claim="deliver")
        self.answers[(items[0], "prepare")] = {"ok": False, "phase": "review_blocked", "error": "again"}
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual((self.entries()[0]["status"], "resolved" in self.entries()[0]), ("failed", False))
        self.assertFalse(any(self.resolved(notes).values()))

    def test_a_failure_an_older_version_recorded_is_noted_when_applied(self) -> None:
        """Older state: a hub-stop record from before sd:5963 holds a failure no note was written for."""
        sd_lane.enqueue_entry(self.feature, 1, "fix: one", self.body, self.environ, claim="deliver")
        self.answers[(1, "prepare")] = {"ok": False, "phase": "review_blocked", "error": "a blocking finding"}
        with self.failing_store(lambda entry: entry.get("status") == "failed"):
            sd_lane.run_lane(self.repo, self.environ, self.ship)
        [record] = (self.store().lane / "queue").glob("hub-stop-*.json")
        older = json.loads(record.read_text(encoding="utf-8"))
        del older["outcome"]["note"]
        record.write_text(json.dumps(older), encoding="utf-8")
        self.notes.clear()
        self.make_dead()
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        self.assertEqual([item for item, _ in self.lane_notes()], [1])



#: A `dashboard.sh` whose `shots --out DIR --changed BASE` draws home in two variants, or fails with FAKE_SHOTS=fail.
FAKE_SHOTS = """#!/bin/sh
[ "$1 $2 $4" = "shots --out --changed" ] || exit 9
[ "$FAKE_SHOTS" = fail ] && { echo "shots: no Chrome found" >&2; exit 1; }
mkdir -p "$3"
for variant in dark-1440 light-375; do : > "$3/home-$variant.png"; echo "$3/home-$variant.png"; done
"""


class Shots(Lane):
    """sd:6728: the lane draws the dashboard pages a branch changed, names them in the body, records the PNGs."""

    def setUp(self) -> None:
        super().setUp()
        self.bodies: list[str] = []

    def ship(self, argv: list[str], log: pathlib.Path) -> dict:
        if argv[2] == "prepare":
            self.bodies.append(pathlib.Path(argv[argv.index("--body-file") + 1]).read_text(encoding="utf-8"))
        return super().ship(argv, log)

    def dashboard(self) -> None:
        script = self.feature / "dashboard" / "dashboard.sh"
        script.parent.mkdir()
        script.write_text(FAKE_SHOTS, encoding="utf-8")
        script.chmod(0o755)
        git(self.feature, "add", ".")
        git(self.feature, "commit", "-q", "-m", "dashboard")

    def run_one(self) -> dict:
        sd_lane.enqueue_entry(self.feature, 7, "fix: Topic", self.body, self.environ, claim="deliver")
        sd_lane.run_lane(self.repo, self.environ, self.ship)
        [entry] = self.entries()
        return entry

    def test_a_changed_page_is_named_in_the_body_and_its_pngs_on_the_entry(self) -> None:
        self.dashboard()
        entry = self.run_one()
        self.assertEqual(entry["status"], "prepared")
        self.assertEqual([pathlib.Path(file).name for file in entry["shots"]], ["home-dark-1440.png", "home-light-375.png"])
        self.assertTrue(all(pathlib.Path(file).is_file() for file in entry["shots"]))
        [body] = self.bodies
        self.assertTrue(body.startswith("Item: sd:1\n\n## Screenshots\n"), body)
        self.assertIn("\n- home: dark 1440, light 375\n", body)
        self.assertNotIn(str(self.tmp), body)

    def test_a_failed_capture_is_a_warning_and_prepare_still_runs(self) -> None:
        self.dashboard()
        with mock.patch.dict(os.environ, {"FAKE_SHOTS": "fail"}):
            entry = self.run_one()
        self.assertEqual((entry["status"], entry["shots_warning"], "shots" in entry),
                         ("prepared", "shots: no Chrome found", False))
        self.assertEqual(self.bodies, ["Item: sd:1\n"])

    def test_a_repository_without_the_dashboard_draws_nothing(self) -> None:
        entry = self.run_one()
        self.assertEqual(("shots" in entry, "shots_warning" in entry, self.bodies), (False, False, ["Item: sd:1\n"]))


class ShotsEnd(unittest.TestCase):
    """sd:8820: a timed-out `dashboard.sh shots` ends in a bounded time, whatever holds its pipe."""

    HOLDER = ("import os, pathlib, sys, time; os.setsid(); "
              "pathlib.Path(sys.argv[1]).write_text(str(os.getpid())); time.sleep(60)")

    def test_an_escaped_pipe_holder_and_a_refused_group_kill_end_in_a_bounded_time(self) -> None:
        tree = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(tree)], check=False))
        holder = tree / "holder.pid"
        script = tree / "dashboard" / "dashboard.sh"
        script.parent.mkdir()
        script.write_text(f"#!/bin/sh\n{sys.executable} -c {self.HOLDER!r} {holder} &\nexec sleep 60\n",
                          encoding="utf-8")
        script.chmod(0o755)
        children: list[subprocess.Popen] = []
        real = subprocess.Popen

        def popen(*args: Any, **kwargs: Any) -> subprocess.Popen:
            children.append(real(*args, **kwargs))
            return children[-1]

        def refused(group: int, number: int) -> None:
            raise PermissionError(1, "Operation not permitted")  # macOS for an exiting group (sd:7900)

        answer: list[dict[str, Any]] = []
        with patch_family(sd_lane, "SHOTS_SECONDS", 0.5), mock.patch.object(sd_lane.sd_lib, "GROUP_CLEANUP_SECONDS", 0.5), \
                patch_family(sd_lane, "origin_tip", lambda tree: "base"), \
                mock.patch.object(sd_lane.subprocess, "Popen", popen), mock.patch.object(os, "killpg", refused):
            worker = threading.Thread(target=lambda: answer.append(sd_lane.draw_shots(tree, tree / "out")), daemon=True)
            worker.start()
            worker.join(10)
        for pid in [int(holder.read_text())] if holder.exists() else []:
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)
        for child in children:
            with contextlib.suppress(OSError):
                child.kill()
        self.assertFalse(worker.is_alive(), "draw_shots waited on a pipe a descendant held")
        self.assertEqual(answer, [{"shots_warning": "dashboard.sh shots took over 0.5 s"}])
        self.assertIsNotNone(children[0].returncode, "the leader was not reaped")



class HandlerReentry(unittest.TestCase):
    """pack sd:9600 class pass: a SIGTERM handler re-enters what the main thread it interrupted holds."""

    def test_a_gate_signalled_in_kill_left_still_kills_every_read_group(self) -> None:
        """`kill_left` iterated `self.below` under its RLock; `signal_gate` from the handler got in and
        recorded a new group, and the iteration raised before the remaining SIGKILLs."""
        gate = sd_lane.SpeculativeGate(target=lambda: None, name="sd-gate-test")
        gate.below = {100: {}, 101: {}}
        gate.group = 300
        walked: list[int] = []

        def kill_below(group: int, *_: Any) -> bool:
            walked.append(group)
            if len(walked) == 1:
                gate.signal_gate(signal.SIGTERM)  # the handler's `term_gate`, on this thread
            return False
        with mock.patch.object(sd_lane.sd_lib, "read_after", return_value=({}, None)), \
                mock.patch.object(sd_lane.sd_lib, "process_table", return_value={}), \
                mock.patch.object(sd_lane.sd_lib, "kill_below", side_effect=kill_below), \
                patch_family(sd_lane, "end_group"):
            gate.kill_left()
        self.assertEqual(walked[:2], [100, 101])


class EnqueueFromBuild(SharedQueue):
    """sd:11280: `lane enqueue --build N` reads what the long form names from build N: its items, worktree,
    title, body and the head of its lead pass; a worktree that moved since that pass refuses `head_moved`."""

    checks_item = True

    def setUp(self) -> None:
        super().setUp()
        self.lead, self.member, self.skipped = self.register_items(3)
        import sd_db
        from sd_db import build
        connection = sd_db.connect(home=self.tmp)
        try:
            self.build, *rest = (sd_db.create_build(connection, item=item, role="author",
                                                              status="queued", lane="parallel")
                                      for item in (self.lead, self.member, self.skipped))
            for ident in (self.build, *rest):
                connection.execute("UPDATE build SET scope = ?, parent = ? WHERE id = ?",
                                   (build.SCOPE, None if ident == self.build else self.build, ident))
            connection.commit()
        finally:
            connection.close()
        self.branch = build.branch(self.build)
        self.tree, [_, self.head] = self.committed(
            self.branch, f"fix(lane): the lead\n\nCloses: sd:{self.lead}",
            f"fix(lane): the member\n\nCloses: sd:{self.member}")
        self.run_row(outcome="blocked")
        self.environ["XDG_STATE_HOME"] = str(self.tmp / "state")  # never the operator's build logs
        from sd_db import build_run
        folder = build_run.log_dir(build_run.local_root(self.environ), str(self.repo))
        folder.mkdir(parents=True)
        (folder / f"sd-{self.build}.title").write_text("fix(lane): a build\n", encoding="utf-8")
        self.body_text = "## Summary\n\nWords.\n\n## Test plan\n\nRan it.\n"
        self.body_path = folder / f"sd-{self.build}.body.md"
        self.body_path.write_text(self.body_text, encoding="utf-8")
        self.lead_pass(self.head)

    def run_row(self, *, outcome: str | None, step: str = "fixing") -> None:
        import sd_db
        connection = sd_db.connect(home=self.tmp)
        try:
            connection.execute("DELETE FROM runner_run WHERE build = ?", (self.build,))
            # An ended run is released, and its members are each it ran with, history included (`build.run`).
            released = None if outcome is None else "2026-11-30T01:00:00+00:00"
            connection.execute(
                "INSERT INTO runner_run (id, build, run, repo, branch, owner, work_path, retained_path, "
                "outcome, step, created_at, updated_at, released_at) "
                "VALUES (?, ?, 1, ?, ?, 'fixture', ?, ?, ?, ?, ?, ?, ?)",
                (f"run-{self.build}", self.build, str(self.repo), self.branch, str(self.tree),
                 str(self.tree), outcome, step, "2026-11-30T00:00:00+00:00", "2026-11-30T00:00:00+00:00", released))
            connection.execute("UPDATE build SET run_count = 1 WHERE id = ? OR parent = ?",
                               (self.build, self.build))
            connection.commit()
        finally:
            connection.close()

    def lead_pass(self, head: str, status: str = "clean", **more: str) -> None:
        import sd_db
        connection = sd_db.connect(home=self.tmp)
        try:
            sd_db.record_state(connection, "checkpoint", key=sd_lane.sd_lib.lead_review_key("example/pack",
                                                                                            self.branch),
                               body={"repository": "example/pack", "branch": self.branch, "head": head,
                                     "status": status, **more})
        finally:
            connection.close()

    def enqueue(self, *argv: str) -> dict:
        import argparse
        parser = argparse.ArgumentParser()
        sd_lane.add_lane_verbs(parser.add_subparsers(dest="command"))
        with contextlib.chdir(self.repo), mock.patch.dict(os.environ, self.environ), \
                contextlib.redirect_stdout(io.StringIO()) as said:
            code = sd_lane.lane_main(parser.parse_args(["lane", "enqueue", *argv]))
        answer = json.loads(said.getvalue())
        self.assertEqual(code, 0 if answer.get("ok") else 3)
        return answer

    def test_build_enqueues_the_items_head_and_body_the_long_form_names(self) -> None:
        answer = self.enqueue("--build", str(self.build))
        self.assertTrue(answer["ok"], answer)
        [entry] = self.entries()
        self.assertEqual((entry["item"], entry["closes"], entry["expected_head"], entry["title"], entry["body"],
                          entry["claim"], entry["branch"], entry["worktree"]),
                         (self.lead, [self.member], self.head, "fix(lane): a build", self.body_text, "deliver",
                          self.branch, str(self.tree)))
        self.assertEqual(self.remote_tip(self.branch), self.head)

    def test_build_takes_only_the_head_from_a_lens_pass(self) -> None:
        """Lead review of build/sd-3728 (sd:13401): `--build` reads the lead record for the head alone, so a lens
        pass queues with no review claim, and prepare judges its kind (`sd_ship_review.lead_review`)."""
        self.lead_pass(self.head, lens="research-brief")
        answer = self.enqueue("--build", str(self.build))
        self.assertTrue(answer["ok"], answer)
        [entry] = self.entries()
        self.assertEqual(entry["expected_head"], self.head)
        self.assertNotIn("research-brief", json.dumps(entry))

    def test_an_open_run_whose_entry_the_lane_skipped_enqueues(self) -> None:
        """sd:12643: the lane skipped the run's entry (head moved), and `--build` refused the run still open at
        `enqueued` until a tick ended it; the lead wrote the body by hand. A live entry still refuses."""
        self.run_row(outcome=None, step="enqueued")
        answer = self.enqueue("--build", str(self.build))
        self.assertTrue(answer["ok"], answer)
        self.assertEqual([entry["expected_head"] for entry in self.entries()], [self.head])
        again = self.enqueue("--build", str(self.build))
        self.assertFalse(again["ok"], again)
        self.assertEqual(len(self.entries()), 1)

    def test_a_head_moved_since_the_lead_pass_is_refused(self) -> None:
        git(self.tree, "commit", "-q", "--allow-empty", "-m", "fix: after the pass")
        answer = self.enqueue("--build", str(self.build))
        self.assertEqual((answer["ok"], answer.get("code")), (False, sd_lane.HEAD_MOVED), answer)
        self.assertEqual((self.entries(), "push" in self.git_verbs), ([], False))

    def test_a_lead_fix_commit_enqueues_with_expected_head(self) -> None:
        """sd:12115: a lead fix commit after the build's pass left the record at the old head; `--build`
        refused `head_moved` and refused `--expected-head` beside it, so the lead re-enqueued by --item."""
        git(self.tree, "commit", "-q", "--allow-empty", "-m", f"fix: the lead's fix\n\nCloses: sd:{self.lead}")
        fixed = git(self.tree, "rev-parse", "HEAD")
        answer = self.enqueue("--build", str(self.build), "--expected-head", fixed[:12])
        self.assertTrue(answer["ok"], answer)
        [entry] = self.entries()
        self.assertEqual((entry["item"], entry["closes"], entry["expected_head"], entry["body"]),
                         (self.lead, [self.member], fixed, self.body_text))

    def test_an_expected_head_the_worktree_is_not_at_refuses(self) -> None:
        for name in ("0" * 40, "nonsense"):
            with self.subTest(name):
                answer = self.enqueue("--build", str(self.build), "--expected-head", name)
                self.assertFalse(answer["ok"], answer)
                self.assertIn("names no commit", answer["error"])
                self.assertEqual(self.entries(), [])
        git(self.tree, "commit", "-q", "--allow-empty", "-m", "fix: after the pass")
        answer = self.enqueue("--build", str(self.build), "--expected-head", self.head)
        self.assertEqual((answer["ok"], answer.get("code")), (False, sd_lane.HEAD_MOVED), answer)
        self.assertEqual(self.entries(), [])

    def db(self, sql: str, *params: Any) -> None:
        import sd_db
        connection = sd_db.connect(home=self.tmp)
        try:
            connection.execute(sql, params)
            connection.commit()
        finally:
            connection.close()

    def test_a_member_cancelled_alone_is_no_item_and_the_rest_still_queue(self) -> None:
        """Review of sd:11280: the released run's members kept the one cancelled on its own, so `--item` named
        it and enqueue refused `member_cancelled_alone`; the rest of the build could not queue."""
        import sd_db
        from sd_db import operations
        connection = sd_db.connect(home=self.tmp)
        try:
            child = connection.execute("SELECT id FROM build WHERE item = ?", (self.member,)).fetchone()[0]
            state = operations.build_state(connection, child)
            operations.cancel_build(connection, child, expected_revision=state["revision"], who="operator")
        finally:
            connection.close()
        answer = self.enqueue("--build", str(self.build))
        self.assertTrue(answer["ok"], answer)
        [entry] = self.entries()
        self.assertEqual((entry["item"], entry["closes"], entry.get("left_open")), (self.lead, [], [self.member]))

    def test_a_member_kept_open_by_a_refs_line_is_no_item(self) -> None:
        """Review of sd:11280: a member the body keeps open with `Refs:` was named with --item and closed."""
        self.body_path.write_text(self.body_text + f"\nRefs: sd:{self.member}\n", encoding="utf-8")
        answer = self.enqueue("--build", str(self.build))
        self.assertTrue(answer["ok"], answer)
        [entry] = self.entries()
        self.assertEqual((entry["item"], entry["closes"]), (self.lead, []))

    def test_what_the_supervisor_would_hold_refuses(self) -> None:
        """Review of sd:11280: `--build` closed a member the builder left open with a question, an item a
        rebuilt bundle's trailers cite from outside it, and a member whose design the delivery leaves out."""
        cases = {
            "a question": lambda: self.question(self.member),
            "a design left out": lambda: (
                self.db("UPDATE item SET fields = ? WHERE id = ?", '{"work_kind": "design"}', self.skipped),
                self.db("UPDATE item SET fields = ? WHERE id = ?", json.dumps({"blocked_by": [self.skipped]}),
                        self.lead)),
            "outside a rebuild": self.outside,  # last: it moves the branch
        }
        said = {"a question": f"sd:{self.member}: a question", "outside a rebuild": "outside the rebuilt bundle",
                "a design left out": f"waits on design sd:{self.skipped}"}
        for name, arrange in cases.items():
            with self.subTest(name):
                arrange()
                answer = self.enqueue("--build", str(self.build))
                self.assertFalse(answer["ok"], answer)
                self.assertIn(said[name], answer["error"])
                self.assertEqual(self.entries(), [])
                self.db("DELETE FROM note WHERE kind = 'question'")
                self.db("UPDATE item SET fields = NULL WHERE id IN (?, ?)", self.lead, self.skipped)
                self.run_row(outcome="blocked")

    def test_a_refs_line_does_not_hide_a_design_that_waits_again(self) -> None:
        """Lead review of build/sd-2506 at ad6e1263f (lib/sd_pack/sd_lane.py:983): a `Refs:` line dropped a cited design
        before the operator-wait check, so `--build` queued its design.md written under a withdrawn ruling; the
        supervisor (`Supervisor.enqueuing`) holds that tree. Both now read one rule, `build.delivery_hold`."""
        self.db("UPDATE item SET fields = ? WHERE id = ?", '{"work_kind": "design"}', self.member)
        self.question(self.member)
        self.body_path.write_text(self.body_text + f"\nRefs: sd:{self.member}\n", encoding="utf-8")
        answer = self.enqueue("--build", str(self.build))
        self.assertFalse(answer["ok"], answer)
        self.assertIn(f"design sd:{self.member} waits on the operator again", answer["error"])
        self.assertEqual(self.entries(), [])

    def test_a_delivery_of_design_alone_refuses(self) -> None:
        """Class pass: the supervisor holds a branch that delivers only design; `--build` queued it, and the
        lane's prepare refused it later (`design_only_delivery`)."""
        for item in (self.lead, self.member):
            self.db("UPDATE item SET fields = ? WHERE id = ?", '{"work_kind": "design"}', item)
        answer = self.enqueue("--build", str(self.build))
        self.assertFalse(answer["ok"], answer)
        self.assertIn("delivers only design", answer["error"])
        self.assertEqual(self.entries(), [])

    def test_a_refs_kept_code_item_leaves_no_design_alone(self) -> None:
        """sd:11384: the design-only check read every cited member, so a `Refs:` line that kept the one code
        item open left a delivery of the design alone, which `--build` queued."""
        self.db("UPDATE item SET fields = ? WHERE id = ?", '{"work_kind": "design"}', self.member)
        self.body_path.write_text(self.body_text + f"\nRefs: sd:{self.lead}\n", encoding="utf-8")
        answer = self.enqueue("--build", str(self.build))
        self.assertFalse(answer["ok"], answer)
        self.assertIn(f"delivers only design sd:{self.member}", answer["error"])
        self.assertEqual(self.entries(), [])

    def question(self, item: int) -> None:
        import sd_db
        connection = sd_db.connect(home=self.tmp)
        try:
            sd_db.add_note(connection, item, "question", "Which one?\nOption: a (Recommended)\nOption: b")
            connection.commit()
        finally:
            connection.close()

    def outside(self) -> None:
        """The run failed in the lane, and its branch cites an item outside the bundle."""
        [stranger] = self.register_items(1)
        import sd_db
        from sd_db import build
        connection = sd_db.connect(home=self.tmp)
        try:
            earlier = sd_db.create_build(connection, item=self.lead, role="author", status="done",
                                              lane="parallel")
            connection.execute("UPDATE build SET scope = ? WHERE id = ?", (build.SCOPE, earlier))
            connection.execute(
                "INSERT INTO runner_run (id, build, run, repo, branch, owner, work_path, retained_path, "
                "outcome, step, created_at, updated_at) VALUES (?, ?, 1, ?, ?, 'fixture', '/w', '/w', "
                "'lane_failed', 'enqueued', ?, ?)",
                (f"run-{earlier}", earlier, str(self.repo), build.branch(earlier), "2026-11-29T00:00:00+00:00",
                 "2026-11-29T00:00:00+00:00"))
            connection.commit()
        finally:
            connection.close()
        git(self.tree, "commit", "-q", "--allow-empty", "-m", f"fix: carried\n\nCloses: sd:{stranger}")
        moved = git(self.tree, "rev-parse", "HEAD")
        self.lead_pass(moved)

    FINDING = {"disposition": "blocking", "severity": "high", "path": "a.py", "line": 1, "summary": "x"}

    def ruled_lead_pass(self, reviewed: str, *, rule: tuple[str, ...] = ("rebutted",), **bindings: Any) -> None:
        """A blocking lead review of `head` and the `sd-ship adjudicate` ruling of its blockers (sd:11501)."""
        import sd_db
        import sd_ship_dispositions
        findings = [dict(self.FINDING, summary=f"finding {index}") for index in range(len(rule))]
        record = {"repository": "example/pack", "branch": self.branch, "head": reviewed, "status": "blocking",
                  "findings": findings}
        proposal = {"schema_version": 1, "bindings": {
            "repository": "example/pack", "branch": self.branch, "head": reviewed,
            "source": sd_lane.sd_lib.LEAD_REVIEW_SOURCE, "lead_review_digest": sd_ship_dispositions.digest(record),
            **bindings}, "findings": [
            {"index": index, "finding_digest": sd_ship_dispositions.digest(row), "raw_finding": row,
             "response_disposition": disposition, "reason": "a reason", "test": []}
            for index, (row, disposition) in enumerate(zip(findings, rule, strict=True), 1)
            if disposition]}
        connection = sd_db.connect(home=self.tmp)
        try:
            sd_db.record_state(connection, "checkpoint", key=sd_lane.sd_lib.lead_review_key("example/pack",
                                                                                            self.branch),
                               body=record)
            sd_db.record_state(connection, "checkpoint", key=f"ship-adjudication:lead:{self.branch}", body={
                "decision": "accepted", "proposal": proposal,
                "proposal_digest": sd_ship_dispositions.digest(proposal)})
        finally:
            connection.close()

    def test_a_lead_review_whose_blockers_are_all_ruled_enqueues(self) -> None:
        """sd:11501: a blocking lead review every blocker of which `sd-ship adjudicate` ruled at that head
        is a pass there; no second review runs only to record one."""
        self.ruled_lead_pass(self.head, rule=("rebutted", "rebutted"))
        answer = self.enqueue("--build", str(self.build))
        self.assertTrue(answer["ok"], answer)
        [entry] = self.entries()
        self.assertEqual(entry["expected_head"], self.head)

    def test_a_lead_review_with_an_unruled_blocker_or_another_head_refuses(self) -> None:
        cases = {
            "an unruled blocker": lambda: self.ruled_lead_pass(self.head, rule=("rebutted", "")),
            "a ruling of another head": lambda: self.ruled_lead_pass(self.head, head="0" * 40),
            "a ruling of another record": lambda: self.ruled_lead_pass(self.head, lead_review_digest="0" * 64),
            "a ruling of another branch": lambda: self.ruled_lead_pass(self.head, branch="elsewhere"),
            "a ship ruling, not the lead's": lambda: self.ruled_lead_pass(self.head, source="ship"),
        }
        for name, arrange in cases.items():
            with self.subTest(name):
                arrange()
                answer = self.enqueue("--build", str(self.build))
                self.assertFalse(answer["ok"])
                self.assertIn("no passing lead review", answer["error"])
                self.assertEqual(self.entries(), [])

    def test_what_build_cannot_read_refuses_and_queues_nothing(self) -> None:
        cases = {
            "running": (lambda: self.run_row(outcome=None), ["--build", str(self.build)], "has not ended"),
            "no pass": (lambda: self.lead_pass(self.head, "blocking"), ["--build", str(self.build)],
                        "no passing lead review"),
            "no build": (lambda: None, ["--build", "999999"], "no build run"),
            "a long flag beside": (lambda: None, ["--build", str(self.build), "--item", str(self.lead)],
                                   "drop --item"),
            "neither": (lambda: None, ["--deliver"], "name --item, --title, --body-file"),
            "a body not UTF-8": (lambda: self.body_path.write_bytes(b"\xff\xfe"), ["--build", str(self.build)],
                                 "not UTF-8"),
        }
        for name, (arrange, argv, said) in cases.items():
            with self.subTest(name):
                arrange()
                answer = self.enqueue(*argv)
                self.assertFalse(answer["ok"])
                self.assertIn(said, answer["error"])
                self.assertEqual(self.entries(), [])
                self.run_row(outcome="blocked")
                self.lead_pass(self.head)
                self.body_path.write_text(self.body_text, encoding="utf-8")


if __name__ == "__main__":
    unittest.main()

