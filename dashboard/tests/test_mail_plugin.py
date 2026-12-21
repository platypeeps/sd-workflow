"""Mail left the core for the mail plugin (sd:13652): the core calls it by name and runs without it.

The plugin here is a stand-in with the modules the core calls, registered in a disposable machine config. No test
calls claude, Gmail or the real plugin.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from io import StringIO
from pathlib import Path
from unittest import mock

import sd_dashboard
from sd_dashboard import command_journal, now_screen, realm_sweep, sweep
from support import NOW
from test_workflow_actions import BrowserSession

PACKAGE = Path(sd_dashboard.__file__).resolve().parent
ABSENT = "ships with the mail plugin, which is not registered here"
STAND_IN = {
    "sd_mail_sweep": """
CALLS = []
def status(realm):
    return {"running": False, "last": {"state": "never"}, "error": "", "command": f"sweep {realm}", "start_log": ""}
def request(values):
    if set(values) != {"realm"}:
        raise ValueError("one field, realm")
    CALLS.append(values["realm"])
    return lambda connection: (202, {"started": "2026-09-06T12:01:00+00:00", "repo": "/x", "command": "c"})
""",
    "sd_mail_email_draft": """
def request(number, values, revision):
    return lambda connection: (200, {"number": number, "values": values})
""",
    "sd_mail_today_mail": """
def document(connection, *, now):
    return {"mail": [], "mail_more": 3, "mail_unread": [], "mail_error": ""}
""",
}


class MailCase(BrowserSession):
    def setUp(self):
        super().setUp()
        root = Path(self.tmp.name)
        self.plugin, self.config = root / "mail-plugin", root / "machine"
        for patch in (mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.config)}),
                      mock.patch.object(sys, "path", list(sys.path))):
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(lambda: [sys.modules.pop(name, None) for name in STAND_IN])

    def register(self, **sources):
        (self.plugin / "lib").mkdir(parents=True)
        (self.plugin / "sd-plugin.json").write_text(json.dumps({"prefix": "mail", "interface": 1}))
        for name, source in {**STAND_IN, **sources}.items():
            (self.plugin / "lib" / f"{name}.py").write_text(source)
        config = self.config / "sd-ai-command-pack" / "config.json"
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({"plugins": [str(self.plugin)]}))

    def read(self, path):
        status, _, body = self.request(path, headers={"Cookie": self.cookie})
        self.assertEqual(status, 200, body)
        return json.loads(body)

    def draft(self, item):
        from sd_db import workflow

        revision = workflow.item_state(self.connection, item)["revision"]
        return self.post(f"/api/items/{item}/draft-email", {"revision": revision})


class TheCoreHoldsNoMail(unittest.TestCase):
    def test_the_mail_modules_are_gone_and_the_shared_ones_hold_no_mail(self):
        gone = [name for name in ("email_draft.py", "today_mail.py") if (PACKAGE / name).exists()]
        self.assertEqual(gone, [])
        # The hoa, research and mail plugins import these two for a headless run's shared parts.
        kept = [name for name in ("PROMPT", "MCP_READS", "DRAFT", "ask_waits", "run", "main") if hasattr(realm_sweep, name)]
        kept += [name for name in ("REALM_RUNNER", "request_realm", "request", "start", "status") if hasattr(sweep, name)]
        self.assertEqual(kept, [])


class WithoutThePlugin(MailCase):
    def test_tasks_reads_and_names_the_missing_plugin_for_each_sweep(self):
        for path, part in (("/api/tasks", "sweeps"), ("/api/tasks/sweep/status", None)):
            with self.subTest(path=path):
                doc = self.read(path)
                doc = doc[part] if part else doc
                self.assertEqual(sorted(doc), ["personal", "work"])
                for row in doc.values():
                    self.assertIn(ABSENT, row["error"])
                    self.assertFalse(row["running"])

    def test_run_sweep_and_draft_email_are_refused_by_name(self):
        for status, _, answer in (self.post("/api/tasks/sweep", {"realm": "work"}), self.draft(self.item("Plan the review"))):
            self.assertEqual(status, 400, answer)
            self.assertIn(ABSENT, answer["error"])

    def test_today_says_nothing_until_a_repo_has_a_mail_alias(self):
        self.assertEqual(now_screen._mail(self.connection, NOW)["mail_error"], "")
        self.repo("/checkouts/board")
        with mock.patch("sd_db.repos.mail_aliases", return_value=["board"]):
            self.assertIn(ABSENT, now_screen._mail(self.connection, NOW)["mail_error"])


class WithThePlugin(MailCase):
    def test_the_core_calls_the_registered_plugin(self):
        self.register()
        self.assertEqual(self.read("/api/tasks")["sweeps"]["work"]["command"], "sweep work")
        self.assertEqual(self.post("/api/tasks/sweep", {"realm": "work"})[0], 202)
        self.assertEqual(sys.modules["sd_mail_sweep"].CALLS, ["work"])
        self.assertEqual(self.post("/api/tasks/sweep", {"realm": "work", "repo": "/x"})[0], 400)
        item = self.item("Plan the review")
        status, _, answer = self.draft(item)
        self.assertEqual((status, answer), (200, {"number": item, "values": {}}))
        self.assertEqual(now_screen._mail(self.connection, NOW)["mail_more"], 3)

    def test_a_plugin_module_that_does_not_load_is_named_and_tasks_still_reads(self):
        self.register(sd_mail_sweep="def status(:\n")
        self.assertIn("sd_mail_sweep did not load from the mail plugin", self.read("/api/tasks")["sweeps"]["work"]["error"])

    def test_the_journal_reads_a_realm_sweeps_end_from_the_plugin(self):
        handle = {"started": "2026-09-06T12:01:00+00:00", "realm": "work"}
        with self.assertRaisesRegex(ImportError, ABSENT):
            command_journal._sweep(handle)
        self.register(sd_mail_sweep="def status(realm):\n    return {'running': False, 'error': '', 'start_log': '/none', 'last': "
                                    "{'state': 'done', 'started': '2026-09-06T12:01:01+00:00', 'exit': 0}}\n")
        self.assertEqual(command_journal._sweep(handle)[0], 0)


class TheAccount(MailCase):
    """`research_slides` and the research plugin read the work account with these."""

    def test_the_row_comes_before_config_json_and_a_cleared_row_is_unset(self):
        from sd_db import writes

        config = self.config / "sd-ai-command-pack" / "config.json"
        config.parent.mkdir(parents=True)
        self.assertIn("is missing", realm_sweep.account("work", {})[1])
        config.write_text(json.dumps({"google": {"accounts": {"work": {"email": "config@example.test"}}}}))
        self.assertEqual(realm_sweep.account("work", {}), ("config@example.test", ""))
        key = realm_sweep.ACCOUNT.format(realm="work")
        for value, expected in (("row@example.test", ("row@example.test", "")),
                                (None, ("", f"the workflow database's {key} setting is unset"))):
            writes.set_setting(self.connection, key, value)
            self.assertEqual(realm_sweep.account("work", writes.read_settings(self.connection, [key])), expected)

    def test_a_database_that_does_not_answer_is_named_not_unset(self):
        with mock.patch("sd_db.connect", side_effect=OSError("disk gone")):
            rows, why = realm_sweep.held("work")
        self.assertEqual(rows, {})
        self.assertIn("did not read from the workflow database: OSError: disk gone", why)


class TheSharedRun(unittest.TestCase):
    def test_the_old_command_fails_and_names_the_plugin(self):
        """`python3 -m sd_dashboard.realm_sweep run work` ran the sweep: it must not now exit 0 and do nothing."""
        for args in (("run", "work"), ("status", "personal", "--json")):
            with self.subTest(args=args):
                done = subprocess.run([sys.executable, "-m", "sd_dashboard.realm_sweep", *args], cwd=PACKAGE.parent,
                                      capture_output=True, text=True, timeout=60)
                self.assertEqual(done.returncode, 1)
                self.assertIn("sd_mail_realm_sweep.py", done.stderr)

    def test_a_malformed_final_failure_after_an_ok_fails_the_run(self):
        """`research_experiments` judges its runs by `ask`: the reply's last line alone decides."""
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"HOME": home}):
            def ask(*lines):
                return realm_sweep.ask(["printf", r"%s\n", *lines], Path(home), 20, StringIO())[:2]

            self.assertEqual(ask("did it", "RESULT: ok"), (realm_sweep.EXIT_OK, "RESULT: ok"))
            for last in ("RESULT:failed, Mail: no answer", "result: failed", "I could not finish."):
                with self.subTest(last=last):
                    code, reason = ask("RESULT: ok", last)
                    self.assertEqual(code, realm_sweep.EXIT_ERROR)
                    self.assertIn(last, reason)
            self.assertEqual(ask("RESULT: failed, Mail: x"), (realm_sweep.EXIT_ERROR, "RESULT: failed, Mail: x"))


if __name__ == "__main__":
    unittest.main()
