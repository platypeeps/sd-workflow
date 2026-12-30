"""Jira is a built-in plugin, and off no library read or job reaches it (sd:16365).

The pack's machine config names what is off, `plugins_off`. A file that does not read is no answer: it raises, so
nothing takes Jira for on or for off. Every stored row stays, and is listed again once Jira is on.
"""

import json
import os
import subprocess
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

import sd_db
from sd_db import issue_attention, pack, pr_attention, reads, repos, shadow_sync
from sd_db.errors import SdDbError
from sd_db.writes import (
    create_item,
    record_state,
    set_setting,
    upsert_repo,
    upsert_shadow,
)

from .test_cli import CliCase
from .test_issue_attention import gh

REPO, BROWSE = "/fixture/widget", "https://example.test/browse/"


def configure(case, text):
    """A machine config of the case's own that holds `text`; None leaves it missing."""
    folder = tempfile.TemporaryDirectory()
    case.addCleanup(folder.cleanup)
    case.enterContext(mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": folder.name}))
    if text is not None:
        path = Path(folder.name) / "sd-ai-command-pack" / "config.json"
        path.parent.mkdir()
        path.write_text(text, encoding="utf-8")


def off(case, *names):
    configure(case, json.dumps({"plugins_off": list(names)}))


class TheOffList(unittest.TestCase):
    def test_no_file_and_no_list_turn_nothing_off(self):
        for text in (None, "{}", '{"plugins_off": []}'):
            with self.subTest(text=text):
                configure(self, text)
                self.assertEqual((pack.plugins_off(), sd_db.trackers()), ([], ("github", "jira")))

    def test_jira_off_leaves_github_and_a_plugin_named_github_does_not_drop_it(self):
        off(self, "jira", "github", "jirax")
        self.assertEqual(sd_db.trackers(), ("github",))
        off(self, "jirax")
        self.assertEqual(sd_db.trackers(), ("github", "jira"))

    def test_a_config_that_does_not_read_is_neither_on_nor_off(self):
        for text in ("{", "", "[]", '{"plugins_off": "jira"}', '{"plugins_off": {"jira": 1}}', '{"plugins_off": ["jira", 1]}'):
            with self.subTest(text=text):
                configure(self, text)
                with self.assertRaisesRegex(SdDbError, "plugins_off"):
                    sd_db.trackers()


class TheRows(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db_path = Path(folder.name) / "sd.db"
        sd_db.initialise(self.db_path)
        self.db = sd_db.connect(self.db_path)
        self.addCleanup(self.db.close)
        upsert_repo(self.db, REPO, remote="git@github.com:example/widget.git")
        repos.set_channels(self.db, REPO, {"jira": {"project": "OPS"}, "github": {"repo": "example/widget"}})
        upsert_shadow(self.db, tracker="jira", url=BROWSE + "OPS-3", repo="OPS", kind="issue", title="A ticket",
                      state="open", reason="assigned", assignee="Robin Fixture")
        upsert_shadow(self.db, tracker="github", url="https://github.com/example/widget/issues/1", repo="example/widget",
                      number=1, kind="issue", title="An issue", state="open", reason="assigned")

    def stored(self):
        return [tuple(row) for row in self.db.execute("SELECT * FROM shadow ORDER BY id")]

    def listed(self):
        return [row["tracker"] for rows in repos.mine_issues(self.db).values() for row in rows]

    def test_rows_of_a_tracker_that_is_off_stay_and_are_not_listed(self):
        before = self.stored()
        off(self, "jira")
        self.assertEqual(self.listed(), ["github"])
        self.assertEqual(shadow_sync.jira_links(self.db, "OPS-3: a pull request"), [])
        self.assertEqual(self.stored(), before)
        off(self)
        self.assertEqual(sorted(self.listed()), ["github", "jira"])
        self.assertEqual([row["key"] for row in shadow_sync.jira_links(self.db, "OPS-3")], ["OPS-3"])

    def test_off_a_repository_with_jira_alone_lists_nothing(self):
        upsert_repo(self.db, "/fixture/jira-alone", remote="git@example.test:jira-alone.git")
        repos.set_channels(self.db, "/fixture/jira-alone", {"jira": {"project": "OPS"}})
        self.assertIn("/fixture/jira-alone", repos.mine_issues(self.db))
        off(self, "jira")
        self.assertEqual(list(repos.mine_issues(self.db)), [REPO])

    def github_run(self, minute):
        """One GitHub run's issue alerts, as `(filed, cleared)`."""
        found, unread, _ = issue_attention.read_github(self.db, gh())
        done = issue_attention.alert(self.db, found, unread, now=datetime(2026, 11, 8, 15, minute, tzinfo=UTC))
        self.assertEqual(done["problems"], [])
        return done["filed"], done["cleared"]

    def assign(self, key):
        upsert_shadow(self.db, tracker="jira", url=BROWSE + key, repo="OPS", kind="issue", title="A ticket",
                      state="open", reason="assigned", assignee="Robin Fixture")
        return f"assigned {BROWSE}{key}"

    def test_off_a_github_run_leaves_open_jira_alerts_and_forgets_no_seen_assignment(self):
        self.github_run(0)
        assigned, mentioned = self.assign("OPS-5"), f"jira_mentioned {BROWSE}OPS-6"
        found, unread, _ = issue_attention.read_github(self.db, gh())
        issue_attention._add(found, "jira_mentioned", {"url": BROWSE + "OPS-6", "repo": "OPS"})
        done = issue_attention.alert(self.db, found, unread - {"jira_mentioned"}, now=datetime(2026, 11, 8, 15, 1, tzinfo=UTC))
        self.assertEqual(done["filed"], [assigned, mentioned])
        seen = pr_attention.last_read(self.db, issue_attention.SEEN_KEY)["seen"]
        off(self, "jira")
        self.assertEqual(self.github_run(2), ([], []))
        self.assertEqual(pr_attention.last_read(self.db, issue_attention.SEEN_KEY)["seen"], seen)
        self.assertEqual(sorted(pr_attention._open_alerts(self.db, issue_attention.JOB)), [assigned, mentioned])
        off(self)
        self.assertEqual(self.github_run(3), ([], []), "on again, an old assignment is not new")

    def test_off_a_jira_assignment_no_run_saw_files_nothing_until_jira_is_on(self):
        self.github_run(0)
        new = self.assign("OPS-5")
        off(self, "jira")
        self.assertEqual(self.github_run(1), ([], []))
        off(self)
        self.assertEqual(self.github_run(2), ([new], []))

    def test_a_first_read_while_jira_is_off_records_its_assignments_as_old(self):
        off(self, "jira")
        self.assertEqual(self.github_run(0), ([], []))
        off(self)
        self.assertEqual(self.github_run(1), ([], []))

    def test_off_the_ticket_guard_holds_no_jira_ticket(self):
        set_setting(self.db, "sd.ticket_guard", "on")
        record_state(self.db, "heartbeat", key="tracker-sync:jira", body={"ok": True, "windowed": False})
        held, unread = (create_item(self.db, kind="task", title="Take me", repo=REPO, status="ready", source="task-ref",
                                    external_id=ref) for ref in ("jira:OPS-3", "jira:OPS-4"))
        now = datetime.now(UTC)
        self.db.execute("UPDATE shadow SET reason = 'watched' WHERE tracker = 'jira'")
        self.db.commit()
        self.assertIn("is assigned to Robin Fixture", str(reads.ticket_hold(self.db, held, now=now)))
        self.assertIn("is not read yet", str(reads.ticket_hold(self.db, unread, now=now)))
        off(self, "jira")
        self.assertEqual([reads.ticket_hold(self.db, item, now=now) for item in (held, unread)], [None, None])

    def test_a_config_that_does_not_read_lists_nothing_and_says_so(self):
        configure(self, "{")
        for read in (self.listed, lambda: shadow_sync.jira_links(self.db, "OPS-3"),
                     lambda: issue_attention.read_github(self.db, gh())):
            with self.assertRaisesRegex(SdDbError, "plugins_off"):
                read()


class TheVerb(CliCase):
    def test_off_the_project_verb_refuses_with_one_line_and_writes_nothing(self):
        checkout = self.home / "widget"
        subprocess.run(["git", "init", "-q", "-b", "main", str(checkout)], check=True, timeout=30)
        self.sd_db("init")
        self.sd_db("repo", "add", str(checkout))
        self.sd_db("repo", "jira-project", str(checkout), "OPS")
        path = self.home / "off" / "sd-ai-command-pack" / "config.json"
        path.parent.mkdir(parents=True)
        for text, code, says in (('{"plugins_off": ["jira"]}', 2, "Jira is off on this machine, so nothing was written"),
                                 ("{", 1, "plugins_off")):
            path.write_text(text, encoding="utf-8")
            refused = self.sd_db("repo", "jira-project", str(checkout), "off", expect=code,
                                 XDG_CONFIG_HOME=str(self.home / "off"))
            self.assertIn(says, refused.stderr)
            self.assertEqual((refused.stdout, len(refused.stderr.splitlines())), ("", 1))
        self.assertIn("jira_project OPS -> off", self.sd_db("repo", "jira-project", str(checkout), "off").stdout)
