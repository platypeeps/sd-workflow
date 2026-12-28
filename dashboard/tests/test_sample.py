"""sd:15849: `dashboard.sh serve --sample`, the dashboard on a throwaway home.

`TheProcess` starts the real command and reads its pages; `TheDoor` posts to a server built with `sample=True`; `ThePages`
draws Today and Tasks from the documents a seeded sample answers, under JavaScriptCore as their own suites do.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

import test_v2_tasks  # type: ignore[import-not-found]
import test_v2_today_reader  # type: ignore[import-not-found]
import test_workflow_actions  # type: ignore[import-not-found]
from sd_dashboard import now_screen, sample, tasks_screen, v2
from sd_dashboard.routes import ROUTES
from sd_db.testing import patience
from sd_db.writes import now
from support import ScreenCase  # type: ignore[import-not-found]
from test_now_screen import JobsBackend, fleet_document  # type: ignore[import-not-found]
from test_v2_tasks import SHELL_JS, STAND_IN
from test_v2_today import OSASCRIPT  # type: ignore[import-not-found]

DASHBOARD = Path(sample.__file__).resolve().parents[1]


def files(folder: Path) -> list[str]:
    return sorted(str(path.relative_to(folder)) for path in folder.rglob("*"))


class TheProcess(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.home, self.temporary = Path(scratch.name) / "home", Path(scratch.name) / "tmp"
        self.home.mkdir()
        self.temporary.mkdir()
        self.environment = {"HOME": str(self.home), "PATH": os.environ["PATH"], "TMPDIR": str(self.temporary),
                            "SD_DASHBOARD_PYTHON": sys.executable,
                            # A caller's own names: the sample must read none of them.
                            "XDG_DATA_HOME": str(self.home / "real-data"), "XDG_CONFIG_HOME": str(self.home / "real-config")}

    def start(self) -> tuple[subprocess.Popen, str]:
        process = subprocess.Popen(["sh", str(DASHBOARD / "dashboard.sh"), "serve", "--sample"], env=self.environment,
                                   stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True)
        assert process.stdout is not None  # PIPE above
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        line = process.stdout.readline()
        found = re.findall(r"http://127\.0\.0\.1:\d+", line)
        self.assertEqual(len(found), 1, line)
        self.assertIn("Ctrl-C stops it and removes everything", process.stdout.readline())
        return process, found[0]

    def gone(self, address: str) -> bool:
        """Whether nothing answers at `address`, within a while: the child ends once its stdin does."""
        deadline = time.monotonic() + patience(20)
        while time.monotonic() < deadline:
            try:
                urllib.request.urlopen(address + "/health", timeout=5).close()  # nosec B310
            except OSError:
                return True
            time.sleep(0.1)
        return False

    def test_an_interrupt_removes_the_folder(self):
        process, address = self.start()
        self.assertNotIn(":8767", address, "a dashboard on the default port keeps it")
        for page in ("/today", "/tasks"):
            with urllib.request.urlopen(address + page, timeout=patience(30)) as answer:  # nosec B310
                self.assertEqual(answer.status, 200, page)
        self.assertEqual(len(list(self.temporary.glob("sd-sample-*"))), 1)
        process.send_signal(signal.SIGINT)
        self.assertEqual(process.wait(patience(30)), 0)
        self.assertEqual((files(self.temporary), files(self.home)), ([], []))
        self.assertTrue(self.gone(address))

    def test_a_leftover_folder_does_not_stop_the_next_start(self):
        """A parent killed outright removes nothing, but its child reads the end of its stdin and stops too."""
        process, address = self.start()
        process.kill()
        process.wait()
        self.assertTrue(self.gone(address), "the child outlived its parent")
        left = list(self.temporary.glob("sd-sample-*"))
        self.assertEqual(len(left), 1)
        again, _ = self.start()
        again.send_signal(signal.SIGTERM)
        self.assertEqual(again.wait(patience(30)), 0)
        self.assertEqual(list(self.temporary.glob("sd-sample-*")), left)

    def test_a_failed_seed_leaves_no_folder(self):
        done = subprocess.run([sys.executable, "-I", str(DASHBOARD / "sd_dashboard" / "bootstrap.py"), "sample"],
                              env={**self.environment, "PATH": str(self.home)}, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=patience(60), check=False)
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("the sample did not start: FileNotFoundError", done.stderr)
        self.assertEqual((files(self.temporary), files(self.home)), ([], []))

    def test_the_child_gets_no_variable_of_the_caller(self):
        ended = mock.Mock(wait=mock.Mock(return_value=0))
        caller = {**self.environment, "LANG": "en_US.UTF-8", "SD_DB": "/real/sd.db", "REPO_ROOT": "/real", "GH_TOKEN": "x"}
        with mock.patch.dict(os.environ, caller, clear=True), mock.patch.object(sample.signal, "signal"), \
                mock.patch.object(sample.subprocess, "Popen", return_value=ended) as started:
            self.assertEqual(sample.main([]), 0)
        given = started.call_args.kwargs["env"]
        self.assertEqual(set(given), {"HOME", "PATH", "LANG", "TMPDIR", "SYSTEM_TOOLS_LABEL_PREFIX"})
        self.assertNotEqual(given["HOME"], str(self.home))

    def test_the_seeding_entry_refuses_every_home_but_the_one_it_was_given(self):
        """The review's case: `serve --sample child` ran the child in the caller's home, so it wrote the sample rows there."""
        named = self.home / "sd-sample-mine"
        named.mkdir()
        full = self.home / "sd-sample-full"
        (full / "kept").mkdir(parents=True)
        bootstrap = [sys.executable, "-I", str(DASHBOARD / "sd_dashboard" / "bootstrap.py"), "sample", "child"]
        clean = {name: value for name, value in self.environment.items() if name in sample.PASSED}
        before = files(self.home)
        for name, command, environment in (
                ("the public command", ["sh", str(DASHBOARD / "dashboard.sh"), "serve", "--sample", "child"], self.environment),
                ("the entry in the caller's home", bootstrap, {**clean, "HOME": str(self.home)}),
                ("a home that holds something", bootstrap, {**clean, "HOME": str(full)}),
                ("a variable that names another database", bootstrap, {**self.environment, "HOME": str(named)})):
            with self.subTest(name):
                done = subprocess.run(command, env=environment, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                      timeout=patience(60), check=False)
                self.assertEqual((done.returncode, done.stdout), (2, ""), done.stderr)
                self.assertIn("--sample", done.stderr)
                self.assertEqual(files(self.home), before)

    def test_the_flag_takes_no_other_argument(self):
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(sample.main(["--port", "9001"]), 2)


class TheDoor(test_workflow_actions.BrowserSession):
    def setUp(self):
        super().setUp()
        self.listening.RequestHandlerClass.sample = True

    def test_every_post_route_off_the_list_is_refused(self):
        paths = {route.example for routes in ROUTES.values() for route in routes if route.method == "POST"}
        paths |= {route.example or route.path for page in v2.registry.PAGES for route in page.api if route.write}
        paths |= {entry.path for page in v2.registry.PAGES for entry in page.uploads}
        item = self.item("Mine")
        # `_post_item`'s one pattern holds many addresses; the table names one of them.
        paths |= {f"/api/items/{item}/{verb}" for verb in ("cancel", "cancel-task", "stage", "park", "revive", "fix",
                                                          "draft-email", "file-issue", "experiment")}
        paths |= {f"/api/notes/{item}/answer", f"/api/items/{item}/", "/api/no-such-action"}
        off = sorted(path for path in paths if path not in ("/api/items", "/api/snooze", "/api/notes/1/resolve"))
        self.assertGreater(len(off), 30)
        before = self.snapshot()
        for path in off:
            with self.subTest(path=path):
                status, _, body = self.post(path, {})
                self.assertEqual((status, body), (403, {"error": sample.OFF}))
        self.assertEqual(self.snapshot(), before)

    def test_a_move_to_ready_is_refused(self):
        item = self.item("Mine", status="planning")
        self.connection.commit()
        status, _, body = self.post(f"/api/items/{item}/status", {"status": "ready", "revision": "a" * 64})
        self.assertEqual((status, body), (403, {"error": sample.OFF}))
        self.assertEqual(self.connection.execute("SELECT status FROM item WHERE id = ?", (item,)).fetchone()[0], "planning")

    def test_a_capture_that_starts_a_build_is_refused(self):
        for payload in ({"title": "x", "build": True, "ref": "broken:x"}, {"fix": ["flaky:o/r:1234567"]},
                        {"title": "x", "ref": "github:o/r#1"}):
            with self.subTest(payload=payload):
                self.assertEqual(self.post("/api/items", payload)[0], 403)

    def test_the_work_controls_write(self):
        status, _, filed = self.post("/api/items", {"title": "Try it"})
        self.assertEqual(status, 201, filed)
        item, path = filed["item"]["id"], f"/api/items/{filed['item']['id']}"
        for address, payload in ((path, {"title": "Tried"}), (path + "/notes", {"body": "It works"}),
                                 (path + "/status", {"status": "done"})):
            with self.subTest(address=address):
                status, _, filed = self.post(address, {**payload, "revision": filed["revision"]})
                self.assertEqual(status, 200, filed)
        self.assertEqual(tuple(self.connection.execute("SELECT title, status FROM item WHERE id = ?", (item,)).fetchone()),
                         ("Tried", "done"))

    def test_a_normal_server_refuses_none_of_them(self):
        self.listening.RequestHandlerClass.sample = False
        self.assertNotIn(sample.OFF, json.dumps(self.post("/api/chat", {})[2]))


class ThePages(ScreenCase):
    today, tasks = test_v2_today_reader.ReaderCase.run_page, test_v2_tasks.TheScript.run_page

    def setUp(self):
        super().setUp()
        home = Path(self.tmp.name).resolve()
        with mock.patch.dict(os.environ, {"HOME": str(home)}):
            sample.seed(self.connection, home)
        self.titles = [row[0] for row in sample.ROWS]
        self.assertFalse(v2.first_run(self.connection), "two repositories are registered, so Get started stays hidden")

    def test_today_lists_what_needs_you(self):
        self.doc = now_screen.document(self.connection, now=now(), jobs=JobsBackend(self.tmp.name, jobs=[]),
                                       fleet=lambda area: fleet_document(area, repos=[]))
        drawn = self.today("R.rows = ELS.rows.html; R.first = ELS['first-run'] ? ELS['first-run'].html : null;")["R"]
        self.assertGreaterEqual(len(re.findall(r"<tr data-id=", drawn["rows"])), 4)
        self.assertIn(self.titles[0], drawn["rows"])
        self.assertIsNone(drawn["first"])

    def test_tasks_lists_every_row_with_done_shown(self):
        self.doc = tasks_screen.document(self.connection, now=now(), done=True)
        self.details = {}
        board = self.tasks("R.board = ELS['view-board'].html;", search="?done=1")["R"]["board"]
        self.assertEqual([title for title in self.titles if title not in board], [])
        self.assertEqual(len(self.doc["rows"]), 9)

    def test_the_shell_says_sample_data_on_a_sample_and_nowhere_else(self):
        (block,) = re.findall(r"^  // sample:start\n(.*?)^  // sample:end$", SHELL_JS, re.S | re.M)
        for value, shown in (("true", ["Sample data. Nothing here is saved."]), ("false", []), ("undefined", [])):
            with self.subTest(value=value):
                script = (STAND_IN + f"window.SHELL_SAMPLE = {value};\nconst DRAWN = [], main = {{ prepend: el => DRAWN.push(el.textContent) }};\n"
                          + block + "\nfunction run() { return JSON.stringify(DRAWN); }\n")
                done = subprocess.run([OSASCRIPT, "-l", "JavaScript", "-e", script], capture_output=True, text=True, timeout=60, check=False)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertEqual(json.loads(done.stdout), shown)
        self.assertIn(b"window.SHELL_SAMPLE = true;", v2.sections(sample=True))


if __name__ == "__main__":
    unittest.main()
