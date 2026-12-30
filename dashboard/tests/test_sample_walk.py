"""sd:16458: a sample walks one change from task to merge, with the pack's own commands and a local fixture remote.

`TheWalk` presses the five steps on the real child and then reads every page again, as `test_sample.TheReads` does, so a
page that would look at GitHub for the walked repository fails. `TheSteps` breaks a step and presses again. `TheStrip`
draws the control under JavaScriptCore.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

import sd_db
import test_sample  # type: ignore[import-not-found]
import test_workflow_actions  # type: ignore[import-not-found]
from sd_dashboard import sample, sample_walk
from sd_db.migrate import initialise
from sd_db.testing import patience
from test_v2_tasks import FETCH_JS, ITEM_JS, MARKUP_JS, SHELL_JS, STAND_IN  # type: ignore[import-not-found]
from test_v2_today import OSASCRIPT  # type: ignore[import-not-found]


class TheWalk(test_sample.TheReads):
    """The inherited cases run again after the merge, when the walked repository has a GitHub address."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        _, _, page = cls.read("/")
        csrf = re.findall(r'name="sd-csrf" content="([a-f0-9]+)"', page)[0]
        cls.answers = [json.loads(cls.read("/api/sample/walk")[2])]
        for step in (1, 2, 3, 4, 5, 6):
            request = urllib.request.Request(cls.address + "/api/sample/walk", json.dumps({"step": step}).encode(), {
                "Content-Type": "application/json", "Origin": cls.address, "Cookie": cls.cookie, "X-SD-CSRF": csrf})
            try:
                answer = urllib.request.urlopen(request, timeout=patience(200))  # nosec B310
            except urllib.error.HTTPError as error:
                answer = error
            with answer:
                cls.answers.append({"status": answer.status, **json.loads(answer.read())})

    def test_the_task_goes_to_its_merge(self):
        before, *pressed, past = self.answers
        self.assertEqual((before["step"], before["of"], before["command"], before["said"]), (1, 5, "git commit", ""))
        self.assertEqual([answer["status"] for answer in pressed], [200] * 5, pressed)
        self.assertEqual([answer["step"] for answer in pressed], [2, 3, 4, 5, 6])
        self.assertEqual((past["status"], past["error"]), (409, "Step 6 is not the next step."))
        item = json.loads(self.read(f"/api/tasks/{before['item']}")[2])
        self.assertIn('"done"', json.dumps(item))
        landed = subprocess.run(["git", "-C", str(self.home / "remote/remote.git"), "show", "main:sum.py"],
                                capture_output=True, text=True, check=True).stdout
        self.assertEqual(landed, sample_walk.RIGHT)

    def test_each_step_leaves_its_note_and_says_the_reviewer_is_a_stand_in(self):
        with contextlib.closing(sd_db.connect(self.home / ".local/share/sd/sd.db")) as connection:
            notes = [row[0] for row in connection.execute(
                "SELECT body FROM note WHERE item = ? AND kind = 'comment' ORDER BY id", (self.answers[0]["item"],))]
        said = [answer["said"] for answer in self.answers[1:6]]
        self.assertEqual([note for note in notes if note in said], said)
        self.assertIn("stand-in reviewer blocks the change", said[2])
        self.assertIn("No model ran", said[2])
        self.assertIn("The reviewer is a stand-in", self.answers[0]["about"])


class TheSteps(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        home = Path(scratch.name).resolve()
        given = {name: os.environ[name] for name in sample.PASSED if name in os.environ}
        # The caller's temp dir, named as a live run's: a walk that takes it over cleans up in here and not in /tmp.
        self.caller = home / f"sd-tests-{os.getpid()}-caller"
        self.caller.mkdir()
        patched = mock.patch.dict(os.environ, {**given, "HOME": str(home), "TMPDIR": str(self.caller)}, clear=True)
        patched.start()
        self.addCleanup(patched.stop)
        self.connection = sd_db.connect(initialise().path)
        self.addCleanup(self.connection.close)
        self.walk = sample_walk.Walk(self.connection, home, sample.seed(self.connection, home))
        self.addCleanup(self.walk.stop)

    def press(self, *steps):
        for step in steps:
            status, answer = self.walk.press(self.connection, step)
            self.assertEqual(status, 200, answer)

    def fails(self, step) -> str:
        status, answer = self.walk.press(self.connection, step)
        self.assertEqual((status, self.walk.state()["step"], self.walk.state()["running"]), (500, step, False), answer)
        return answer["error"]

    def commits(self) -> list[str]:
        return self.walk.git("log", "--format=%s", f"main..{sample_walk.BRANCH}").splitlines()

    def test_a_second_press_runs_nothing_twice(self):
        with self.walk.pressed:
            self.assertEqual(self.walk.press(self.connection, 1)[0], 409)
            self.assertTrue(self.walk.state()["running"])
        self.press(1)
        head = self.walk.git("rev-parse", "HEAD")
        for step in (1, 3, 0, -1):
            self.assertEqual(self.walk.press(self.connection, step)[0], 409)
        self.assertEqual((self.walk.git("rev-parse", "HEAD"), self.walk.state()["step"]), (head, 2))

    def test_a_first_step_that_stopped_halfway_runs_again(self):
        with mock.patch("sd_db.workflow.change_status", side_effect=OSError("disk")), self.assertRaises(OSError):
            self.walk.press(self.connection, 1)
        self.assertEqual((self.walk.state()["step"], self.walk.state()["running"]), (1, False))
        self.press(1)
        self.assertEqual(self.commits(), ["Add up the amounts"])

    def test_a_failed_check_says_why_and_can_run_again(self):
        self.press(1)
        (self.walk.work / "Makefile").write_text("check:\n\t@echo the oven is cold; exit 3\n")
        said = self.fails(2)
        self.assertIn("sd-check ended with exit", said)
        self.assertIn("the oven is cold", said)
        self.assertLess(len(said), sample_walk.TAIL_CHARS + 200)
        self.walk.git("checkout", "Makefile")
        self.press(2)

    def test_a_reviewer_that_does_not_answer_is_no_finding(self):
        self.press(1)
        (self.walk.work.parents[1] / "programs/codex").write_text("#!/bin/sh\nexit 1\n")
        self.walk.step = 3
        self.fails(3)

    def test_a_lost_answer_of_github_makes_no_second_pull_request_or_merge(self):
        self.press(1, 2, 3)
        self.walk.double.lose_create = True
        first, _ = self.walk.press(self.connection, 4)
        self.walk.double.lose_create = False
        if first != 200:
            self.press(4)
        self.assertEqual((len(self.walk.remote.pull_requests), len(self.commits())), (1, 2))
        self.walk.double.lose_merge = True
        first, _ = self.walk.press(self.connection, 5)
        self.walk.double.lose_merge = False
        if first != 200:
            self.press(5)
        self.assertEqual(self.connection.execute("SELECT status FROM item WHERE id = ?", (self.walk.item,)).fetchone()[0], "done")
        self.assertEqual(int(self.walk.git("--git-dir", str(self.walk.remote.path), "rev-list", "--count", "main")), 3)

    def test_the_commands_reach_no_program_of_this_machine(self):
        path = self.walk.environment["PATH"].split(":")
        self.assertEqual(path, [str(self.walk.work.parents[1] / "programs"), "/usr/bin", "/bin"])
        self.assertEqual({name for name in self.walk.environment if name.startswith(sample.ELSEWHERE)},
                         {"SD_GATE_SLOTS", "SD_REVIEW_SLOTS"})

    def test_the_gate_of_the_walk_leaves_the_temp_folders_of_other_runs(self):
        import sd_tmpdisk  # on the path since `Walk` read the registry

        others = [self.caller / f"{name}-999999999-other" for name in ("sd-local-gate", "sd-tests", "sd-ship-verify")]
        for folder in others:  # each names a process that is gone, so a gate start in this temp dir removes it
            folder.mkdir()
        self.press(1, 2, 3, 4, 5)
        self.assertEqual([folder.name for folder in others if not folder.is_dir()], [])
        own = self.walk.environment["TMPDIR"]
        self.assertEqual(sd_tmpdisk.reap_places(own), [own], "a gate start of the walk cleans /tmp too")
        self.assertEqual(Path(own).parent, self.walk.work.parents[1])

    def hang(self) -> tuple[threading.Thread, list, int]:
        """Step 2 with a check that sleeps: its thread, its answer to come, and the pid of the sleep."""
        self.press(1)
        mark = self.walk.work.parent / "pid"
        (self.walk.work / "Makefile").write_text(f"check:\n\t@echo $$$$ > {mark}; exec sleep 300\n")
        answers: list = []
        database = self.connection.execute("PRAGMA database_list").fetchone()[2]

        def press():
            connection = sd_db.connect(database)
            answers.append(self.walk.press(connection, 2))
            connection.close()
        thread = threading.Thread(target=press, daemon=True)
        thread.start()
        deadline = time.monotonic() + patience(30)
        while not (mark.is_file() and mark.read_text().strip()):
            self.assertLess(time.monotonic(), deadline, answers)
            time.sleep(0.05)
        return thread, answers, int(mark.read_text())

    def ended(self, pid: int) -> bool:
        deadline = time.monotonic() + patience(10)
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return True
            time.sleep(0.05)
        return False

    def test_the_end_of_the_sample_ends_the_command_and_its_children(self):
        thread, answers, pid = self.hang()
        started = time.monotonic()
        self.walk.stop()
        self.assertLess(time.monotonic() - started, patience(sample.STOP_SECONDS / 2))
        thread.join(patience(10))
        self.assertEqual([status for status, _ in answers], [500])
        self.assertTrue(self.ended(pid), "the check outlived the sample")
        self.assertIn("The sample is closing.", self.fails(2))

    def test_a_command_that_hangs_is_ended(self):
        with mock.patch.object(sample_walk, "COMMAND_SECONDS", 3):
            thread, answers, pid = self.hang()
            thread.join(patience(30))
        self.assertIn("sd-check ran for more than 3 seconds", answers[0][1]["error"])
        self.assertTrue(self.ended(pid), "the check outlived its step")


class TheAddress(test_workflow_actions.BrowserSession):
    def test_a_normal_server_has_no_walk(self):
        self.assertIsNone(sample_walk.current)
        self.assertEqual(self.request("/api/sample/walk")[0], 404)
        self.assertEqual(self.post("/api/sample/walk", {"step": 1})[0], 404)

    def test_a_press_names_its_step_as_a_number(self):
        for payload in ({}, {"step": "1"}, {"step": True}, {"step": 1.0}, {"step": 1, "more": 2}):
            with self.subTest(payload=payload):
                self.assertEqual(self.post("/api/sample/walk", payload)[0], 400)


class TheStrip(unittest.TestCase):
    STATE = {"about": "The reviewer is a stand-in.", "item": 7, "step": 3, "of": 5, "title": "Review <b>", "command": "sd-review",
             "said": "It passed.", "running": False}

    def draw(self, *states, press="", active="document.body", sampled="true"):
        """The box as `states` leave it, one for each read, after a press that the server answers with `press`."""
        (block,) = re.findall(r"^  // sample-walk:start\n(.*?)^  // sample-walk:end$", SHELL_JS, re.S | re.M)
        script = STAND_IN + MARKUP_JS + f"""
const {{ html, put }} = window.markup, STATES = {json.dumps(states)};
window.SHELL_SAMPLE = {sampled};
var WAITS = [];
Object.assign(OUT, {{ reloads: 0, focused: 0, box: null }});
const body = document.body, button = El('button');
document.activeElement = {active};
button.focus = () => {{ OUT.focused += 1; }};
location.reload = () => {{ OUT.reloads += 1; }};
ELS.sample = {{ after: el => {{ OUT.box = el; el.querySelector = () => /<button/.test(el.html) ? button : null; el.focus = button.focus; }} }};
setTimeout = f => {{ WAITS.push(f); }};
ANSWER = (path, body) => body ? {press or "null"} : [200, STATES.length > 1 ? STATES.shift() : STATES[0]];
{FETCH_JS}{ITEM_JS}{block}
const flush = async () => {{ for (let i = 0; i < 50; i++) await null; }};
(async () => {{ await flush(); {"button.listeners.click[0](); OUT.busy = button.textContent; await flush();" if press else ""}
  while (WAITS.length) {{ WAITS.shift()(); await flush(); }} }})().catch(e => {{ OUT.error = String(e); }});
function run() {{ return JSON.stringify({{ ...OUT, box: OUT.box && OUT.box.html }}); }}
"""
        done = subprocess.run([OSASCRIPT, "-l", "JavaScript", "-e", script], capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(done.returncode, 0, done.stderr)
        out = json.loads(done.stdout)
        self.assertIsNone(out["error"])
        return out

    def test_it_names_the_step_the_command_and_the_stand_in(self):
        out = self.draw(self.STATE)
        for words in ("Step 3 of 5", "Review &lt;b&gt;", "sd-review", "/items/7", "It passed.", "The reviewer is a stand-in.", "Run step 3"):
            with self.subTest(words=words):
                self.assertIn(words, out["box"])
        self.assertEqual((out["posts"], out["reloads"], out["focused"]), ([], 0, 0))

    def test_a_press_draws_the_next_step_and_keeps_the_page_with_its_edits(self):
        out = self.draw(self.STATE, {**self.STATE, "step": 4}, press="[200, {}]")
        self.assertEqual(out["posts"], [["/api/sample/walk", {"step": 3}, 64]])
        self.assertEqual((out["busy"], out["reloads"]), ("Step 3 runs", 0), "a reload discards what was typed during the step")
        self.assertIn("Run step 4", out["box"])
        self.assertIn("Reload this page to see the change in its rows.", out["box"])

    def test_the_next_button_takes_the_focus_only_when_nothing_else_has_it(self):
        self.assertEqual(self.draw(self.STATE, press="[200, {}]")["focused"], 1)
        self.assertEqual(self.draw(self.STATE, press="[200, {}]", active="El('title')")["focused"], 0, "typing goes on")

    def test_a_failed_press_says_why_and_keeps_the_button(self):
        out = self.draw(self.STATE, press="[500, { error: 'sd-check ended <i>badly</i>' }]")
        self.assertIn("sd-check ended &lt;i&gt;badly", out["box"])
        self.assertIn("Run step 3", out["box"])
        self.assertEqual(out["reloads"], 0)

    def test_a_step_that_runs_elsewhere_is_read_until_it_ends(self):
        out = self.draw({**self.STATE, "running": True}, {**self.STATE, "running": True}, {**self.STATE, "step": 4})
        self.assertEqual(len(out["gets"]), 3)
        self.assertIn("Run step 4", out["box"])

    def test_the_end_has_no_button(self):
        out = self.draw({**self.STATE, "step": 6})
        self.assertIn("The walk is done.", out["box"])
        self.assertNotIn("<button", out["box"])

    def test_a_dashboard_with_no_sample_has_no_walk(self):
        out = self.draw(self.STATE, sampled="false")
        self.assertEqual((out["box"], out["gets"]), (None, []))


if __name__ == "__main__":
    unittest.main()
