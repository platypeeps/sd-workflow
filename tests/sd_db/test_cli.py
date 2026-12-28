"""`bin/sd db`: the library's verbs through the entrypoint (system's `sd-db.sh` until sd:3285)."""

import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sd_db import connect, repos
from sd_db.schema import SCHEMA_VERSION
from sd_db.testing.wire import hub_only

from . import support

PACKAGE_ROOT = support.LIB
ENTRYPOINT = support.SD

REGISTRY = """\
bills:
  anthropic: { cost: subscription }
  openai:    { cost: subscription }
providers:
  claude: { start: "claude -p", vendor: anthropic, bill: anthropic, roles: [author, reviewer] }
  codex:  { start: "codex exec", vendor: openai, bill: openai, roles: [author, reviewer] }
roles:
  author:   [claude, codex]
  reviewer: [codex, claude]
"""


class CliCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        (self.home / ".local/share/sd").mkdir(parents=True)

    def sd_db(self, *args, expect=0, unset=(), **extra):
        environment = dict(os.environ)
        environment["HOME"] = str(self.home)
        environment.pop("PYTHONPATH", None)
        # What a case tests the absence of must be absent: CI exports PYTHON
        # in the shell that runs this suite, and an inherited one skips the
        # very fallback a case names (sd:1360).
        for name in unset:
            environment.pop(name, None)
        # The real one may point at the machine's own installed pack, and a
        # verb that reads it would pass or fail on what the operator
        # installed this morning.
        environment.pop("XDG_STATE_HOME", None)
        completed = subprocess.run(
            [sys.executable, str(ENTRYPOINT), "db", *args], capture_output=True, text=True, input="",
            env={**environment, "PYTHONPATH": str(PACKAGE_ROOT), **extra},
        )
        self.assertEqual(completed.returncode, expect, completed.stdout + completed.stderr)
        return completed


class TheVerbs(CliCase):
    def test_init_creates_the_database_and_writes_no_provider_row(self):
        # The database is the one source for providers and bills: init seeds nothing from the file (sd:3016).
        (self.home / ".local/share/sd/providers.yaml").write_text(REGISTRY, encoding="utf-8")
        completed = self.sd_db("init")
        self.assertIn(f"schema version {SCHEMA_VERSION}", completed.stdout)
        self.assertNotIn("providers.yaml", completed.stdout)
        connection = sqlite3.connect(self.home / ".local/share/sd/sd.db")
        try:
            self.assertEqual([connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                              for table in ("provider", "bill")], [0, 0])
        finally:
            connection.close()

    def test_init_writes_no_privacy_pattern_file(self):
        """Review of sd:11407, class pass: setup wrote the pattern file, so a machine screened public bodies
        with patterns its operator never chose. The file is the operator's alone; one there stays as is."""
        unset = ("SYSTEM_TOOLS_CONFIG", "XDG_CONFIG_HOME")
        patterns = self.home / ".config/system/privacy-patterns"
        completed = self.sd_db("init", unset=unset)
        self.assertNotIn("privacy-patterns", completed.stdout)
        self.assertFalse(patterns.exists(), "setup grants no consent to publish")
        patterns.parent.mkdir(parents=True, exist_ok=True)
        patterns.write_text("secret-host\\.example\\.test\n", encoding="utf-8")
        self.sd_db("init", unset=unset)
        self.assertEqual(patterns.read_text(encoding="utf-8"), "secret-host\\.example\\.test\n")

    def test_init_before_the_file_then_a_writable_read_seeds(self):
        """The shape the finding came from: `init` first, the file after."""
        self.sd_db("init")
        (self.home / ".local/share/sd/providers.yaml").write_text(REGISTRY, encoding="utf-8")
        completed = subprocess.run(
            [sys.executable, "-c",
             "import os, sd_db\n"
             "c = sd_db.connect(home=os.environ['HOME'])\n"
             "sd_db.read_registry(home=os.environ['HOME'], connection=c)\n"
             "print(c.execute('SELECT count(*) FROM provider').fetchone()[0])"],
            capture_output=True, text=True,
            env={**os.environ, "HOME": str(self.home), "PYTHONPATH": str(PACKAGE_ROOT)},
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(completed.stdout.strip(), "2")

    def test_migrate_twice_reports_the_second_run_as_nothing(self):
        self.sd_db("init")
        again = self.sd_db("migrate")
        self.assertIn("nothing applied", again.stdout)

    def test_status_before_init_says_what_to_run(self):
        completed = self.sd_db("status", expect=1)
        self.assertIn("bin/sd db init", completed.stdout)

    def test_status_names_both_versions(self):
        self.sd_db("init")
        completed = self.sd_db("status")
        self.assertIn(
            f"schema version {SCHEMA_VERSION}, this library is built for "
            f"{SCHEMA_VERSION}",
            completed.stdout,
        )
        from sd_db.schema import TABLES
        self.assertIn(f"{len(TABLES)} table(s)", completed.stdout)

    def test_status_reads_a_database_awaiting_a_migration(self):
        """The read path must work while the write path refuses."""
        self.sd_db("init")
        raw = sqlite3.connect(self.home / ".local/share/sd/sd.db", isolation_level=None)
        raw.execute("PRAGMA user_version = 0")
        raw.close()
        completed = self.sd_db("status")
        self.assertIn(
            f"schema version 0, this library is built for {SCHEMA_VERSION}",
            completed.stdout,
        )

    def test_restore_reports_the_unreconciled_record(self):
        self.sd_db("init")
        self.sd_db("backup")
        dated = sorted((self.home / "Documents/sd-backups").iterdir())[-1]
        completed = self.sd_db("restore", str(dated))
        self.assertIn("unreconciled", completed.stdout)
        status = self.sd_db("status")
        self.assertRegex(status.stdout, re.compile(r"unresolved restore", re.MULTILINE))

    def test_status_lists_open_records_and_counts_the_logs(self):
        """A NULL resolved_at is open only for restore, verified and check;
        the hub's 28,038 log rows printed one line each (sd:2849)."""
        from sd_db.database import connect
        from sd_db.writes import record_state

        self.sd_db("init")
        connection = connect(self.home / ".local/share/sd/sd.db")
        for minute in (1, 2, 3):
            record_state(connection, "checkpoint", key="ship:1", body={}, timestamp=f"2026-10-06T00:0{minute}:00Z")
        record_state(connection, "heartbeat", key="runner", body={}, timestamp="2026-10-06T00:04:00Z")
        record_state(connection, "verified", key="receipt", body={}, timestamp="2026-10-06T00:05:00Z")
        record_state(connection, "restore", key="snapshot", body={}, timestamp="2026-10-06T00:06:00Z")
        connection.close()
        lines = [line for line in self.sd_db("status").stdout.splitlines()
                 if "unresolved" in line or "resolved_at" in line]
        self.assertEqual(lines, [
            "sd-db: 3 checkpoint row(s) without resolved_at (a log; not open work)",
            "sd-db: 1 heartbeat row(s) without resolved_at (a log; not open work)",
            "sd-db: unresolved verified receipt at 2026-10-06T00:05:00Z",
            "sd-db: unresolved restore snapshot at 2026-10-06T00:06:00Z",
        ])

    def test_status_names_the_file_size_free_pages_and_a_stray_copy_beside_the_store(self):
        """Nothing named the growth: 1.7 GB with 874 MB free and two stale copies beside it (sd:3472)."""
        from sd_db.database import _first_lister

        self.sd_db("init")
        store = self.home / ".local/share/sd/sd.db"
        (store.parent / "sd.db.pre-1429").write_bytes(b"x" * 4096)
        (store.parent / "sd.db.serve.lock").write_bytes(b"")
        self.assertTrue(_first_lister(str(store)))  # the store's own lock-holders stamp (sd:16216)
        self.assertTrue((store.parent / "sd.db-holders").is_file())
        raw = sqlite3.connect(store, isolation_level=None)
        raw.execute("CREATE TABLE filler (body TEXT)")
        raw.execute("INSERT INTO filler SELECT zeroblob(65536) FROM (SELECT 1 UNION SELECT 2 UNION SELECT 3)")
        raw.execute("DROP TABLE filler")
        raw.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        pages, size = raw.execute("PRAGMA freelist_count").fetchone()[0], raw.execute("PRAGMA page_size").fetchone()[0]
        raw.close()
        self.assertGreater(pages, 0)
        out = self.sd_db("status").stdout
        self.assertIn(f"sd-db: {store.stat().st_size:,} bytes on disk; {pages} free page(s), "
                      f"{pages * size:,} bytes, that only VACUUM returns", out)
        self.assertIn("sd-db: sd.db.pre-1429 beside the store is not the store's (4,096 bytes)", out)
        self.assertNotIn("sd.db.serve.lock", out)
        self.assertNotIn("sd.db-holders", out)



class MigrationVerbCase(CliCase):
    """A database, and a checkout with one item in it, through the entrypoint.

    The shell script is what a person and a cron job actually run, and a verb
    wired into the Python side but not into the `case` is a verb that only
    the tests can reach.
    """

    def item(self):
        return self.checkout / "docs/work/2026-07-01-an-item/prd.md"

    def setUp(self):
        super().setUp()
        self.sd_db("init")
        self.checkout = self.home / "checkout"
        self.checkout.mkdir()
        for argv in (
            ["init", "-q", "-b", "main", "."],
            ["config", "user.email", "fixture@example.invalid"],
            ["config", "user.name", "Fixture"],
        ):
            subprocess.run(["git", "-C", str(self.checkout), *argv], check=True,
                           capture_output=True)
        item = self.checkout / "docs/work/2026-07-01-an-item/prd.md"
        item.parent.mkdir(parents=True)
        item.write_text(
            "---\ntitle: an item\nstatus: planning\ncreated: 2026-07-01\n---\n\nbody\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "-C", str(self.checkout), "add", "-A"], check=True,
                       capture_output=True)
        subprocess.run(["git", "-C", str(self.checkout), "commit", "-qm", "an item"],
                       check=True, capture_output=True)


class TheMigrationVerbs(MigrationVerbCase):
    def test_repo_list_on_an_empty_table_says_what_to_run(self):
        completed = self.sd_db("repo", "list", expect=1)
        self.assertIn("repo seed", completed.stdout)

    def test_repo_add_then_list_shows_the_checkout(self):
        self.sd_db("repo", "add", str(self.checkout))
        completed = self.sd_db("repo", "list")
        self.assertIn("checkout", completed.stdout)

    def test_repo_runner_merge_sets_the_column_and_list_shows_it(self):
        """sd:1131: the operator interface the column never had.

        `list` is where the answer is read back, so it carries the setting
        too; before this the only way to see it was to open the database.
        """
        self.sd_db("repo", "add", str(self.checkout))
        self.assertIn("manual", self.sd_db("repo", "list").stdout)
        completed = self.sd_db("repo", "runner-merge", str(self.checkout), "auto")
        self.assertIn("runner_merge manual -> auto", completed.stdout)
        self.assertIn("auto", self.sd_db("repo", "list").stdout)

    def test_repo_runner_merge_refuses_an_unknown_value_and_an_unknown_path(self):
        self.sd_db("repo", "add", str(self.checkout))
        completed = self.sd_db("repo", "runner-merge", str(self.checkout), "automatic", expect=1)
        self.assertIn("manual or auto", completed.stdout + completed.stderr)
        completed = self.sd_db("repo", "runner-merge", str(self.home / "absent"), "auto", expect=1)
        self.assertIn("not a registered repository", completed.stdout + completed.stderr)
        self.assertIn("manual", self.sd_db("repo", "list").stdout)

    def _manage(self, path: Path) -> None:
        """Mark `path` managed as `sd fleet standard` and Manage only do: the CLI refuses (sd:7710, sd:7732)."""
        connection = connect(self.home / ".local/share/sd/sd.db")
        try:
            with connection, mock.patch.dict(os.environ, {"HOME": str(self.home)}):
                repos.set_managed(connection, path, "yes", bypass_standard=True)
        finally:
            connection.close()

    def _list_row(self, *extra: str) -> list[str]:
        lines = [line for line in self.sd_db("repo", "list", *extra).stdout.splitlines()
                 if "checkout" in line]
        self.assertEqual(len(lines), 1, lines)
        return lines[0].split()

    def test_repo_managed_sets_the_flag_and_list_shows_it_before_runner_merge(self):
        """sd:1619. `managed` sits before `runner_merge`, which stays the last
        field: the operator's instructions read the merge setting as the last
        field of each row, and a new last field would change that answer.
        `ci` (sd:1843), `github_issues` (sd:4827) and `lane_host` (sd:3075)
        sit between them."""
        self.sd_db("repo", "add", str(self.checkout))
        self.assertEqual(self._list_row()[-5:], ["no", "github", "off", "hub", "manual"])
        self._manage(self.checkout)
        self.assertEqual(self._list_row()[-5:], ["yes", "github", "off", "hub", "manual"])
        completed = self.sd_db("repo", "managed", str(self.checkout), "no")
        self.assertIn("managed yes -> no", completed.stdout)
        self._manage(self.checkout)
        self.sd_db("repo", "runner-merge", str(self.checkout), "auto")
        self.assertEqual(self._list_row()[-5:], ["yes", "github", "off", "hub", "auto"])

    def test_repo_ci_sets_the_mode_and_list_shows_it_before_runner_merge(self):
        """sd:1843. `ci` sits before `lane_host` and `runner_merge`,
        and the verb round-trips through `list`."""
        self.sd_db("repo", "add", str(self.checkout))
        self.assertEqual(self._list_row()[-5:], ["no", "github", "off", "hub", "manual"])
        completed = self.sd_db("repo", "ci", str(self.checkout), "local")
        self.assertIn("ci github -> local", completed.stdout)
        self.assertEqual(self._list_row()[-5:], ["no", "local", "off", "hub", "manual"])
        completed = self.sd_db("repo", "ci", str(self.checkout), "github")
        self.assertIn("ci local -> github", completed.stdout)
        self.assertEqual(self._list_row()[-4], "github")

    def test_repo_satellite_gate_is_an_unknown_verb_and_list_prints_no_grant(self):
        """sd:3217. The pack retired the satellite gate offload, and 25 drops
        `repo.satellite_gate`: the verb refuses as any unknown verb, and a
        `list` row carries no grant."""
        self.sd_db("repo", "add", str(self.checkout))
        completed = self.sd_db("repo", "satellite-gate", str(self.checkout), "accept", expect=1)
        self.assertIn("sd-db repo: expected add", completed.stderr)
        self.assertNotIn("satellite", completed.stderr)
        self.assertNotIn("satellite", self.sd_db("repo", "list").stdout)

    def test_repo_list_prints_no_status_source_and_retire_is_an_unknown_verb(self):
        """sd:3231. The pack reads every item's status from its row (sd:3015),
        and 26 drops `repo.status_source`: a `list` row is path, remote,
        managed, ci, github issues (sd:4827), lane host, runner merge. `retire`
        refuses as any unknown verb, and `import` no longer names `docs-work`
        as a source."""
        self.sd_db("repo", "add", str(self.checkout))
        row = self._list_row()
        self.assertEqual(len(row), 8, row)
        self.assertEqual(row[-5:], ["no", "github", "off", "hub", "manual"])
        self.assertNotIn("file", row)
        completed = self.sd_db("retire", "docs-work", expect=1)
        self.assertIn("Usage: sd db <verb>", completed.stderr)
        self.assertNotIn("retire S", completed.stderr)
        completed = self.sd_db("import", "docs-work", expect=1)
        self.assertIn("the sources are index, issues, register", completed.stderr)
        self.assertNotIn("vault", completed.stderr)

    def test_repo_lane_host_sets_the_host_prints_before_and_after_and_hub_writes_null(self):
        """sd:3075, acceptance 1. An unset row reads `hub`; the verb names a
        host, prints the value before and after, and `hub` stores NULL.
        `list` shows the column just before `runner_merge`. A lane on
        another machine does not move back from here (sd:3003 part 2)."""
        from sd_db.ship import this_host

        here = this_host()
        self.sd_db("repo", "add", str(self.checkout))
        self.assertEqual(self._list_row()[-2:], ["hub", "manual"])
        completed = self.sd_db("repo", "lane-host", str(self.checkout), here)
        self.assertIn(f"lane_host before: hub, after: {here}", completed.stdout)
        self.assertEqual(self._list_row()[-2:], [here, "manual"])
        completed = self.sd_db("repo", "lane-host", str(self.checkout), "hub")
        self.assertIn(f"lane_host before: {here}, after: hub", completed.stdout)
        self.assertEqual(self._list_row()[-2:], ["hub", "manual"])
        raw = sqlite3.connect(self.home / ".local/share/sd/sd.db")
        try:
            self.assertEqual(raw.execute("SELECT lane_host FROM repo").fetchall(), [(None,)])
        finally:
            raw.close()
        self.sd_db("repo", "lane-host", str(self.checkout), "build-2")
        completed = self.sd_db("repo", "lane-host", str(self.checkout), "hub", expect=1)
        self.assertIn("run the move on build-2 (sd:3003 part 2)", completed.stderr)
        self.assertEqual(self._list_row()[-2:], ["build-2", "manual"])

    def test_repo_lane_host_refuses_a_bad_name_an_unknown_path_and_any_flag(self):
        """sd:3075, acceptances 1 and 2: `Build_2` and an unregistered path
        refuse, and the verb takes no flag; nothing is written."""
        self.sd_db("repo", "add", str(self.checkout))
        completed = self.sd_db("repo", "lane-host", str(self.checkout), "Build_2", expect=1)
        self.assertIn("not a lane host", completed.stdout + completed.stderr)
        completed = self.sd_db("repo", "lane-host", str(self.home / "absent"), "build-2", expect=1)
        self.assertIn("not a registered repository", completed.stdout + completed.stderr)
        for extra in (["build-2", "--force"], ["--force"], []):
            completed = self.sd_db("repo", "lane-host", str(self.checkout), *extra, expect=1)
            self.assertIn("takes no flag", completed.stderr)
        self.assertEqual(self._list_row()[-2], "hub")

    def test_repo_list_keeps_runner_merge_as_the_last_field(self):
        """The operator's instructions read the runner merge grant as the
        last field of each `repo list` row. Every other setting moves, and
        the last field still follows `runner-merge` alone."""
        self.sd_db("repo", "add", str(self.checkout))
        self.sd_db("repo", "ci", str(self.checkout), "local")
        self._manage(self.checkout)
        self.sd_db("repo", "github-issues", str(self.checkout), "ask")
        self.assertEqual(self._list_row()[-1], "manual")
        self.sd_db("repo", "runner-merge", str(self.checkout), "auto")
        self.assertEqual(self._list_row()[-1], "auto")
        self.sd_db("repo", "ci", str(self.checkout), "github")
        self.assertEqual(self._list_row()[-1], "auto")

    def test_repo_ci_refuses_a_bad_value_an_unknown_path_and_a_missing_argument(self):
        self.sd_db("repo", "add", str(self.checkout))
        completed = self.sd_db("repo", "ci", str(self.checkout), "actions", expect=1)
        self.assertIn("github or local", completed.stdout + completed.stderr)
        completed = self.sd_db("repo", "ci", str(self.home / "absent"), "local", expect=1)
        self.assertIn("not a registered repository", completed.stdout + completed.stderr)
        completed = self.sd_db("repo", "ci", str(self.checkout), expect=1)
        self.assertIn("needs a path and github or local", completed.stderr)
        self.assertEqual(self._list_row()[-4], "github")

    def test_repo_managed_yes_requires_the_standard_setup(self):
        """sd:7710: the CLI flip on skipped `sd fleet standard` (sd:5610). It
        refuses and names the standard. sd:7732: no flag writes the column
        alone; the dashboard's Manage only is that path."""
        self.sd_db("repo", "add", str(self.checkout))
        completed = self.sd_db("repo", "managed", str(self.checkout), "yes", expect=1)
        self.assertIn("sd fleet standard", completed.stdout + completed.stderr)
        self.assertEqual(self._list_row()[-5], "no")
        self.assertNotIn("--without-standard", completed.stdout + completed.stderr)
        completed = self.sd_db("repo", "managed", str(self.checkout), "yes", "--without-standard", expect=1)
        self.assertIn("needs a path and yes or no", completed.stderr)
        self.assertEqual(self._list_row()[-5], "no")

    def test_repo_managed_refuses_a_bad_value_an_unknown_path_and_a_missing_argument(self):
        self.sd_db("repo", "add", str(self.checkout))
        completed = self.sd_db("repo", "managed", str(self.checkout), "true", expect=1)
        self.assertIn("yes or no", completed.stdout + completed.stderr)
        completed = self.sd_db("repo", "managed", str(self.home / "absent"), "yes", expect=1)
        self.assertIn("not a registered repository", completed.stdout + completed.stderr)
        completed = self.sd_db("repo", "managed", str(self.checkout), expect=1)
        self.assertIn("needs a path and yes or no", completed.stderr)
        self.assertEqual(self._list_row()[-5], "no")

    def test_repo_github_issues_sets_the_policy_key_and_list_shows_it_before_lane_host(self):
        """sd:4827, pack sd:6849. `policy.issues` sits between `ci` and `lane_host`, so the
        first four fields and the last two stay where their readers find them."""
        self.sd_db("repo", "add", str(self.checkout))
        self.assertEqual(self._list_row()[-3:], ["off", "hub", "manual"])
        completed = self.sd_db("repo", "github-issues", str(self.checkout), "ask")
        self.assertIn("policy.issues off -> ask", completed.stdout)
        self.assertEqual(self._list_row()[-3:], ["ask", "hub", "manual"])
        self.sd_db("repo", "runner-merge", str(self.checkout), "auto")
        self.assertEqual(self._list_row()[-3:], ["ask", "hub", "auto"])
        completed = self.sd_db("repo", "github-issues", str(self.checkout), "read")
        self.assertIn("policy.issues ask -> read", completed.stdout)
        self.assertEqual(self._list_row()[-3:], ["read", "hub", "auto"])

    def test_repo_github_issues_refuses_a_bad_word_an_unknown_path_and_a_wrong_count(self):
        self.sd_db("repo", "add", str(self.checkout))
        for word in ("on", "Ask", "auto", "1", "", " ask"):
            completed = self.sd_db("repo", "github-issues", str(self.checkout), word, expect=1)
            self.assertIn("off, read, ask", completed.stdout + completed.stderr)
        completed = self.sd_db("repo", "github-issues", str(self.home / "absent"), "ask", expect=1)
        self.assertIn("not a registered repository", completed.stdout + completed.stderr)
        for extra in ([], ["ask", "off"]):
            completed = self.sd_db("repo", "github-issues", str(self.checkout), *extra, expect=1)
            self.assertIn("needs a path and off, read, ask or file", completed.stderr)
        self.assertEqual(self._list_row()[-3], "off")

    def test_repo_issues_scope_sets_the_policy_key_and_leaves_list_alone(self):
        """pack sd:7672. `repo issues-scope PATH all|mine` prints `before -> after`;
        `repo list` keeps its fields, and a bad word, path or count is refused."""
        self.sd_db("repo", "add", str(self.checkout))
        before = self._list_row()
        completed = self.sd_db("repo", "issues-scope", str(self.checkout), "mine")
        self.assertIn("policy.issues_scope all -> mine", completed.stdout)
        self.assertEqual(self._list_row(), before)
        completed = self.sd_db("repo", "issues-scope", str(self.checkout), "all")
        self.assertIn("policy.issues_scope mine -> all", completed.stdout)
        for word in ("Mine", "some", "off", ""):
            completed = self.sd_db("repo", "issues-scope", str(self.checkout), word, expect=1)
            self.assertIn("all, mine", completed.stdout + completed.stderr)
        completed = self.sd_db("repo", "issues-scope", str(self.home / "absent"), "mine", expect=1)
        self.assertIn("not a registered repository", completed.stdout + completed.stderr)
        for extra in ([], ["mine", "all"]):
            completed = self.sd_db("repo", "issues-scope", str(self.checkout), *extra, expect=1)
            self.assertIn("needs a path and all or mine", completed.stderr)

    def test_repo_jira_project_sets_and_clears_the_key_and_leaves_list_alone(self):
        """sd:5103. `repo jira-project PATH KEY|off` prints `before -> after`;
        `repo list` keeps its fields, so no reader counting from either end moves."""
        self.sd_db("repo", "add", str(self.checkout))
        listed = self._list_row()
        completed = self.sd_db("repo", "jira-project", str(self.checkout), "EXAMPLE")
        self.assertIn("jira_project off -> EXAMPLE", completed.stdout)
        self.assertEqual(self._list_row(), listed)
        completed = self.sd_db("repo", "jira-project", str(self.checkout), "off")
        self.assertIn("jira_project EXAMPLE -> off", completed.stdout)

    def test_repo_jira_project_refuses_a_bad_key_an_unknown_path_and_a_wrong_count(self):
        self.sd_db("repo", "add", str(self.checkout))
        self.sd_db("repo", "jira-project", str(self.checkout), "EXAMPLE")
        for word in ("example", "Off", "1AB", "", " AB", "AB-1"):
            completed = self.sd_db("repo", "jira-project", str(self.checkout), word, expect=1)
            self.assertIn("a Jira project key", completed.stdout + completed.stderr)
        completed = self.sd_db("repo", "jira-project", str(self.home / "absent"), "EXAMPLE", expect=1)
        self.assertIn("not a registered repository", completed.stdout + completed.stderr)
        for extra in ([], ["EXAMPLE", "off"]):
            completed = self.sd_db("repo", "jira-project", str(self.checkout), *extra, expect=1)
            self.assertIn("needs a path and a Jira project key or off", completed.stderr)
        completed = self.sd_db("repo", "jira-project", str(self.checkout), "off")
        self.assertIn("jira_project EXAMPLE -> off", completed.stdout)

    def test_repo_freeze_sets_prints_and_lifts_a_window(self):
        """sd:6879. `repo freeze PATH UNTIL REASON` writes a `freeze` row keyed by owner/name; `off` lifts it."""
        subprocess.run(["git", "-C", str(self.checkout), "remote", "add", "origin",
                        "https://github.com/Example/Pack.git"], check=True, capture_output=True)
        self.sd_db("repo", "add", str(self.checkout))
        self.assertIn("example/pack not frozen", self.sd_db("repo", "freeze", str(self.checkout)).stdout)
        until = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(timespec="seconds")
        completed = self.sd_db("repo", "freeze", str(self.checkout), until, "release 4.2")
        self.assertIn(f"example/pack frozen until {until}: release 4.2", completed.stdout)
        self.assertIn("frozen until", self.sd_db("repo", "freeze", str(self.checkout)).stdout)
        self.assertIn("not frozen", self.sd_db("repo", "freeze", str(self.checkout), "off").stdout)
        completed = self.sd_db("repo", "freeze", str(self.checkout), until, "paid round", "--except", "sd:42")
        self.assertIn(f"example/pack frozen until {until} except sd:42: paid round", completed.stdout)
        # An id past SQLite's largest integer saved a window its readers could not read (advisory of sd:12628).
        for words in (("--except", "x42"), ("--except",), ("--except", "0"), ("--except", str(2**63)),
                      ("--except", "sd:" + "9" * 5000)):
            completed = self.sd_db("repo", "freeze", str(self.checkout), until, "paid round", *words, expect=1)
            self.assertIn("--except takes one item id", completed.stderr)
        completed = self.sd_db("repo", "freeze", str(self.checkout), "--except", "42", expect=1)
        self.assertIn("--except goes with an end time", completed.stderr)
        self.sd_db("repo", "freeze", str(self.checkout), "off")
        completed = self.sd_db("repo", "freeze", str(self.checkout), until, expect=1)
        self.assertIn("needs a path", completed.stderr)
        completed = self.sd_db("repo", "freeze", str(self.home / "absent"), "off", expect=1)
        self.assertIn("not a registered repository", completed.stdout + completed.stderr)

    def test_repo_declare_sets_prints_and_removes_one_kind(self):
        """sd:5109. `repo declare PATH KIND JSON|off` writes the row; `PATH [KIND]` prints it; `$schema` is dropped."""
        self.sd_db("repo", "add", str(self.checkout))
        listed = self._list_row()
        self.assertEqual(self.sd_db("repo", "declare", str(self.checkout)).stdout.strip(), "none")
        policy = '{"$schema": "./sd-review.schema.json", "severity_floor": "high"}'
        completed = self.sd_db("repo", "declare", str(self.checkout), "review", policy)
        self.assertIn("review none -> declared", completed.stdout)
        self.assertEqual(json.loads(self.sd_db("repo", "declare", str(self.checkout), "review").stdout),
                         {"severity_floor": "high"})
        self.assertEqual(json.loads(self.sd_db("repo", "declare", str(self.checkout)).stdout),
                         {"review": {"severity_floor": "high"}})
        self.assertEqual(self._list_row(), listed)
        completed = self.sd_db("repo", "declare", str(self.checkout), "review", "off")
        self.assertIn("review declared -> none", completed.stdout)
        self.assertEqual(self.sd_db("repo", "declare", str(self.checkout), "review").stdout.strip(), "none")

    def test_a_refused_declaration_writes_nothing(self):
        """sd:15925. A `preview` declaration that does not read is refused, and the row keeps what it held."""
        self.sd_db("repo", "add", str(self.checkout))
        for word in ('{"kind":"bogus"}', '{"kind":"served"}', '{"kind":"static"}'):
            with self.subTest(word=word):
                refused = self.sd_db("repo", "declare", str(self.checkout), "preview", word, expect=1)
                self.assertIn("the preview declaration", refused.stderr)
        self.assertEqual(self.sd_db("repo", "declare", str(self.checkout)).stdout.strip(), "none")
        held = {"kind": "none", "trains": {"15925": 16001}}
        self.sd_db("repo", "declare", str(self.checkout), "preview", json.dumps(held))
        served = {"kind": "served", "start": ["serve"], "address": "http://example.test:8001"}
        for refused_value in ({"kind": "bogus"}, {**served, "address": "http://:8001"},
                              {**served, "address": "http://example.test:65536"},
                              {**served, "start": ["serve", "\ud800"]}, {**served, "\ud800": 1}):
            with self.subTest(value=ascii(refused_value)):
                refused = self.sd_db("repo", "declare", str(self.checkout), "preview", json.dumps(refused_value), expect=1)
                self.assertIn("the preview declaration", refused.stderr)
                self.assertNotIn("Traceback", refused.stderr)
                self.assertEqual(json.loads(self.sd_db("repo", "declare", str(self.checkout)).stdout), {"preview": held})

    def test_repo_declare_writes_an_owner_preset_the_policy_reader_accepts(self):
        """sd:11412, ruling note #98662: `repo declare owner:LOGIN policy JSON|off` writes the owner's preset row
        `policy.owner.<login>`, checked as `sd_lib.owner_policy` reads it; a refusal writes nothing."""
        self.sd_db("init")
        owner = "owner:Example-Org"
        self.assertEqual(self.sd_db("repo", "declare", owner, "policy").stdout.strip(), "none")
        preset = '{"commit_convention": {"types": ["feat", "fix", "doc"], "body": "required"}}'
        completed = self.sd_db("repo", "declare", owner, "policy", preset)
        self.assertIn("policy.owner.example_org none -> declared", completed.stdout)
        self.assertEqual(json.loads(self.sd_db("repo", "declare", owner, "policy").stdout),
                         {"commit_convention": {"body": "required", "types": ["feat", "fix", "doc"]}})
        for word in ('{"merge": "auto"}', '{"commit_convention": {"body": "sometimes"}}', "{}", "[]", "not json",
                     '{"commit_convention": ' * 500 + "1" + "}" * 500):
            with self.subTest(word=word[:40]):
                self.sd_db("repo", "declare", owner, "policy", word, expect=1)
        for target, kind in (("owner:1password", "policy"), ("owner:", "policy"), ("owner:x y", "policy"),
                             (owner, "review")):
            with self.subTest(target=target, kind=kind):
                self.sd_db("repo", "declare", target, kind, preset, expect=1)
        self.assertEqual(json.loads(self.sd_db("repo", "declare", owner, "policy").stdout)["commit_convention"]["body"],
                         "required", "a refused write leaves the row")
        completed = self.sd_db("repo", "declare", owner, "policy", "off")
        self.assertIn("policy.owner.example_org declared -> none", completed.stdout)
        self.assertEqual(self.sd_db("repo", "declare", owner, "policy").stdout.strip(), "none")

    def test_repo_declare_refuses_what_the_reader_refuses_and_writes_nothing(self):
        """Property over extreme inputs through the verb: empty, not JSON, every non-object type, deep
        nesting, a huge value, an unknown kind, and each reader's own refusal."""
        self.sd_db("repo", "add", str(self.checkout))
        self.sd_db("repo", "declare", str(self.checkout), "review", '{"severity_floor": "high"}')
        words = [("review", ""), ("review", "not json"), ("review", "[]"), ("review", '"x"'), ("review", "1"),
                 ("review", "null"), ("review", "true"), ("review", "[" * 100000 + "]" * 100000),
                 ("review", '{"a": ' * 2000 + "1" + "}" * 2000),
                 ("status", '{"accepted_gaps": ["' + "y" * 20000 + '"]}'), ("reviews", "{}"), ("", "{}"),
                 ("review", '{"unknown_key": 1}'), ("review", '{"severity_floor": 3}'),
                 ("gate_reuse", '{"schema_version": 1, "key": "head", "reason": "r"}'),
                 ("gate_reuse", '{"schema_version": true, "key": "tree", "reason": "r"}'),
                 ("check_scope", '{"schema_version": 1}'), ("status", '{"accepted_gaps": [{"id": "nope"}]}'),
                 ("status", '{"accepted_gaps": {}}')]
        for kind, word in words:
            with self.subTest(kind=kind, word=word[:40]):
                self.sd_db("repo", "declare", str(self.checkout), kind, word, expect=1)
        self.assertEqual(json.loads(self.sd_db("repo", "declare", str(self.checkout)).stdout),
                         {"review": {"severity_floor": "high"}})
        completed = self.sd_db("repo", "declare", str(self.home / "absent"), "review", "{}", expect=1)
        self.assertIn("not a registered repository", completed.stdout + completed.stderr)
        for extra in ([], ["review", "{}", "more"]):
            completed = self.sd_db("repo", "declare", *([str(self.checkout)] if extra else []), *extra, expect=1)
            self.assertIn("needs a path", completed.stderr)

    def test_repo_declare_sets_an_experiment_and_refuses_one_it_cannot_read(self):
        """sd:5302. The `experiment` kind links a research repository to its Notion experiment page."""
        self.sd_db("repo", "add", str(self.checkout))
        value = {"page": "0123456789abcdef0123456789abcdef", "data_source": "collection://0123456789abcdef0123456789abcdef"}
        completed = self.sd_db("repo", "declare", str(self.checkout), "experiment", json.dumps(value))
        self.assertIn("experiment none -> declared", completed.stdout)
        self.assertEqual(json.loads(self.sd_db("repo", "declare", str(self.checkout), "experiment").stdout), value)
        for word in ('{"page": "0123"}', '{"page": "0123456789abcdef0123456789abcdef", "data_source": "x"}',
                     json.dumps({**value, "decks": []})):
            with self.subTest(word=word):
                completed = self.sd_db("repo", "declare", str(self.checkout), "experiment", word, expect=1)
                self.assertIn("the experiment declaration", completed.stderr)
        self.assertEqual(json.loads(self.sd_db("repo", "declare", str(self.checkout), "experiment").stdout), value)
        completed = self.sd_db("repo", "declare", str(self.checkout), "experiment", "off")
        self.assertIn("experiment declared -> none", completed.stdout)

    def test_repo_declare_sets_a_policy_and_refuses_auto_in_an_org_repository(self):
        """sd:6715. The `policy` kind holds a repository's rules; an org repository never takes `auto`."""
        self.sd_db("repo", "add", str(self.checkout))
        value = {"mode": "org", "commit": "ask", "issues": "read", "merge_method": "squash",
                 "review": {"human": 1, "bots": "triage"},
                 "commit_convention": {"types": ["feat", "fix", "doc"], "aliases": {"docs": "doc"}, "body": "required"}}
        completed = self.sd_db("repo", "declare", str(self.checkout), "policy", json.dumps(value))
        self.assertIn("policy none -> declared", completed.stdout)
        self.assertEqual(json.loads(self.sd_db("repo", "declare", str(self.checkout), "policy").stdout), value)
        for word, rule in (('{"mode": "org", "commit": "auto"}', "commit is ask in a org repository"),
                           ('{"issues": "auto"}', "issues takes off, read, ask or file"),
                           ('{"mode": "team"}', "mode is one of managed, org, external"),
                           ('{"review": {"human": -1}}', "human is the number of approvals"),
                           ('{"commit_convention": {"types": ["doc"], "aliases": {"docs": "docz"}}}', "names no declared type"),
                           ('{"freeze": {}}', "unknown key(s) freeze")):
            with self.subTest(word=word):
                completed = self.sd_db("repo", "declare", str(self.checkout), "policy", word, expect=1)
                self.assertIn(rule, completed.stderr)
        self.assertEqual(json.loads(self.sd_db("repo", "declare", str(self.checkout), "policy").stdout), value)

    def test_repo_declare_policy_without_merge_or_ci_keeps_the_rows_values(self):
        """pack sd:7366, failure table row "S1 `repo declare policy`" (ruling Q2): a preset that
        leaves out `merge` and `ci` must not stop the lane merging or move its checks."""
        self.sd_db("repo", "add", str(self.checkout))
        self.sd_db("repo", "runner-merge", str(self.checkout), "auto")
        self.sd_db("repo", "ci", str(self.checkout), "local")
        self.sd_db("repo", "declare", str(self.checkout), "policy", '{"issues": "read"}')
        self.assertEqual(json.loads(self.sd_db("repo", "declare", str(self.checkout), "policy").stdout),
                         {"issues": "read", "merge": "auto", "ci": {"provider": "local"}})
        line = self.sd_db("repo", "list").stdout.strip()
        self.assertTrue(line.endswith("  yes  local  read  hub  auto") or line.endswith("  no  local  read  hub  auto"), line)
        completed = self.sd_db("repo", "declare", str(self.checkout), "policy", "off")
        self.assertIn("policy declared -> declared", completed.stdout)
        self.assertTrue(self.sd_db("repo", "list").stdout.strip().endswith("  local  off  hub  auto"))

    def test_repo_list_prints_the_policy_provider_and_merge(self):
        """pack sd:7366: `list` keeps its fields; `ci` prints the policy's provider, jenkins too."""
        self.sd_db("repo", "add", str(self.checkout))
        jenkins = {"ci": {"provider": "jenkins", "url": "https://ci.example.test", "job": "j/PR-{pr}"}}
        self.sd_db("repo", "declare", str(self.checkout), "policy", json.dumps(jenkins))
        line = self.sd_db("repo", "list").stdout.strip()
        self.assertEqual(line.split("  ")[-4:], ["jenkins", "off", "hub", "manual"], line)
        completed = self.sd_db("repo", "ci", str(self.checkout), "local", expect=1)
        self.assertIn("jenkins", completed.stdout + completed.stderr)
        for word in ('{"merge": "AUTO"}', '{"mode": "org", "merge": "auto"}', '{"ci": {"provider": "travis"}}',
                     '{"ci": {"provider": "jenkins"}}'):
            with self.subTest(word=word):
                self.sd_db("repo", "declare", str(self.checkout), "policy", word, expect=1)
        self.sd_db("repo", "declare", str(self.checkout), "policy", '{"merge": "auto", "ci": {"provider": "local"}}')
        self.assertEqual(self.sd_db("repo", "list").stdout.strip().split("  ")[-4:], ["local", "off", "hub", "auto"])

    def test_repo_list_managed_prints_only_the_managed_rows(self):
        other = self.home / "other"
        subprocess.run(["git", "init", "-q", str(other)], check=True, capture_output=True)
        self.sd_db("repo", "add", str(self.checkout))
        self.sd_db("repo", "add", str(other))
        self._manage(self.checkout)
        listed = self.sd_db("repo", "list", "--managed").stdout
        self.assertIn("checkout", listed)
        self.assertNotIn("other", listed)
        self.assertIn("other", self.sd_db("repo", "list").stdout)

    def test_repo_list_managed_with_none_marked_says_so_and_succeeds(self):
        self.sd_db("repo", "add", str(self.checkout))
        completed = self.sd_db("repo", "list", "--managed")
        self.assertNotIn("checkout", completed.stdout)
        self.assertIn("sd fleet standard", completed.stderr)

    def test_repo_list_refuses_an_unknown_option(self):
        self.sd_db("repo", "add", str(self.checkout))
        completed = self.sd_db("repo", "list", "--manged", expect=1)
        self.assertIn("--manged", completed.stderr)

    def test_work_register_is_gone(self):
        """No verb files a `work` row (pack sd:7064); `sd task add` files a task."""
        completed = self.sd_db("work", "register", "docs/work/x/prd.md", expect=1)
        self.assertIn("Usage: sd db", completed.stdout + completed.stderr)

    def test_an_unknown_source_names_the_sources(self):
        completed = self.sd_db("import", "nowhere", expect=1)
        self.assertIn("register", completed.stderr)
        self.assertNotIn("vault", completed.stderr)

    def test_the_vault_import_is_removed_and_says_so(self):
        for verb in ("import", "verify"):
            with self.subTest(verb=verb):
                completed = self.sd_db(verb, "vault", expect=1)
                self.assertIn("the vault import was removed (sd:4627)", completed.stderr)


# The remove-verb cases' own imports.
import json  # noqa: E402
import shlex  # noqa: E402
import signal  # noqa: E402
import textwrap  # noqa: E402
import uuid  # noqa: E402
from unittest import mock  # noqa: E402

STAMP = "2026-09-09T12:00:00+00:00"

#: `sd_db.jobs.cli.main` in a child of its own, so a real signal reaches
#: real handlers (`implement.md` step 6). The patches are applied inside the
#: child: `backup.run` raises the signal before the real backup, the
#: `transaction` wrapper raises it as the commit returns, and `ingest` can
#: raise `sqlite3.OperationalError`. It prints `main`'s return, then the
#: handler of each of the three signals after `main` returned.
SIGNALLED = textwrap.dedent("""
    import json, signal, sqlite3, sys
    from contextlib import contextmanager
    from unittest import mock
    from sd_db import removal, reporting
    from sd_db.jobs import cli

    number, point, times, argv = int(sys.argv[1]), sys.argv[2], int(sys.argv[3]), json.loads(sys.argv[4])
    names = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
    old = {name: signal.getsignal(name) for name in names}
    real_run, real_transaction = removal.backups.run, removal.transaction

    def run(**kwargs):
        for _ in range(times):
            signal.raise_signal(number)
        return real_run(**kwargs)

    @contextmanager
    def transaction(connection):
        with real_transaction(connection):
            yield connection
        for _ in range(times):
            signal.raise_signal(number)

    patches = []
    if point == "backup":
        patches.append(mock.patch.object(removal.backups, "run", side_effect=run))
    elif point == "commit":
        patches.append(mock.patch.object(removal, "transaction", transaction))
    elif point == "ingest":
        patches.append(mock.patch.object(reporting, "ingest", side_effect=sqlite3.OperationalError("database is locked")))
    for patch in patches:
        patch.start()
    try:
        code = cli.main(argv)
    except Exception as error:
        code = f"raised {type(error).__name__}: {error}"
    finally:
        for patch in patches:
            patch.stop()
    print("returned", code, flush=True)
    print("restored", all(signal.getsignal(name) is old[name] for name in names), flush=True)
    """)

#: A child that holds `runner_journal.lock` on a path until it is killed.
HOLDER = textwrap.dedent("""
    import sys, time
    from pathlib import Path
    from sd_db import runner_journal
    with runner_journal.lock(Path(sys.argv[1])):
        print("held", flush=True)
        time.sleep(60)
    """)


class RemoveCase(CliCase):
    """The probe fixture of `design.md` section 7 in the entrypoint's own home.

    Fifteen rows: a repo, an item with seven notes, two done builds,
    their two released runs and leases, plus an older item with a newer
    build so A1 clears. The runs' journal pairs are written as the
    runner writes them, so the apply's backup accepts the store. The retained
    root exists and holds no clone unless a test makes one.
    """

    def setUp(self):
        super().setUp()
        # The store names its paths resolved (`/private/var`, not `/var`), and
        # so must the ones the assertions build.
        self.home = self.home.resolve()
        self.sd_db("init")
        import sd_db
        from sd_db import runner_journal
        from sd_db.writes import add_note, create_build, create_item, upsert_repo

        self.database = self.home / ".local/share/sd/sd.db"
        self.retained = self.home / "retained"; self.retained.mkdir()
        self.db = sd_db.connect(self.database); self.addCleanup(self.db.close)
        self.older = create_item(self.db, kind="task", title="task38-queue-only", status="done")
        create_build(self.db, role="author", status="done", item=self.older)
        self.source = str(self.home / "checkouts" / "provisioning-probe")
        # Stored as its key under the entrypoint's home, as every writer there stores it: no reader takes
        # the absolute form under the home (sd:12178).
        key = "~/" + Path(self.source).relative_to(self.home).as_posix()
        upsert_repo(self.db, key)
        self.probe = create_item(self.db, kind="task", title="runner provisioning probe", status="done", repo=key)
        for kind in ("decision", "exec", "decision", "exec", "decision"):
            if kind == "exec":
                add_note(self.db, self.probe, kind, "{}", session="runner", started=STAMP, ended=STAMP, exit_code=0)
            else:
                add_note(self.db, self.probe, kind, "went fine", session="alex")
        self.db.execute("INSERT INTO note (item, timestamp, kind, body) VALUES (?, ?, 'status_change',"
                        " 'in_progress -> done by alex')", (self.probe, STAMP))
        self.works = [create_build(self.db, role="author", status="done", item=self.probe) for _ in range(2)]
        self.runs = []
        for work in self.works:
            ident = uuid.uuid4().hex
            self.db.execute(
                "INSERT INTO runner_run (id, build, run, repo, branch, owner, work_path, retained_path,"
                " created_at, updated_at, released_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (ident, work, 1, key, "sd/probe", "runner",
                 str(self.home / "work" / str(self.probe) / f"{work}-1-{ident}"),
                 str(self.retained / str(work) / "1" / "clone"), STAMP, STAMP, STAMP))
            self.db.execute("INSERT INTO runner_lease (run, repo, branch, exclusive, acquired_at, released_at)"
                            " VALUES (?,?,?,?,?,?)", (ident, key, "sd/probe", 1, STAMP, STAMP))
            self.runs.append(ident)
        create_build(self.db, role="author", status="done", item=self.older)
        self.journal = runner_journal.directory(self.database)
        for run in self.runs:
            runner_journal.persist(self.database, dict(self.db.execute("SELECT * FROM runner_run WHERE id=?",
                                                                       (run,)).fetchone()))
        self.pairs = [[self.journal / f"{run}.json", self.journal / f"{run}.lock"] for run in self.runs]
        # One leftover beside the first run's (absent) clone, so the preview has a `left:` section.
        self.leftover = self.retained / str(self.works[0]) / "1" / "retention.json"
        self.leftover.parent.mkdir(parents=True)
        self.leftover.write_text("{}")

    def sd_db(self, *args, expect=0, **extra):
        # `SD_SESSION` is recorded in the record and refused over 200
        # characters, and `SD_REPO_ROOT` points P5 at a conf; neither may
        # leak in from the operator's shell.
        for name in ("SD_SESSION", "SD_REPO_ROOT"):
            extra.setdefault(name, None)
        cleared = {name for name, value in extra.items() if value is None}
        extra = {name: value for name, value in extra.items() if value is not None}
        environment = dict(os.environ)
        environment["HOME"] = str(self.home)
        for name in ("PYTHONPATH", "XDG_STATE_HOME", *cleared):
            environment.pop(name, None)
        completed = subprocess.run(
            [sys.executable, str(ENTRYPOINT), "db", *args], capture_output=True, text=True, input="",
            env={**environment, "PYTHONPATH": str(PACKAGE_ROOT), **extra},
        )
        self.assertEqual(completed.returncode, expect, completed.stdout + completed.stderr)
        return completed

    def counts(self):
        return {name: self.db.execute(f"SELECT count(*) FROM {name}").fetchone()[0]
                for (name,) in self.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}

    def records(self):
        return [dict(row) for row in self.db.execute("SELECT id, fields, body FROM item WHERE source='cron-report'")]

    def snapshots(self):
        root = self.home / "Documents" / "sd-backups"
        return sorted(root.iterdir()) if root.is_dir() else []

    @staticmethod
    def fingerprint_of(output):
        found = re.findall(r"^sd-db: fingerprint: ([0-9a-f]{64})$", output, re.MULTILINE)
        return found[0] if found else None

    def hold(self, path):
        child = subprocess.Popen([sys.executable, "-c", HOLDER, str(path)], stdout=subprocess.PIPE, text=True,
                                 env={**os.environ, "PYTHONPATH": str(PACKAGE_ROOT)})
        self.addCleanup(self.kill, child)
        self.assertEqual(child.stdout.readline().strip(), "held")
        return child

    @staticmethod
    def kill(child):
        if child.poll() is None:
            os.kill(child.pid, signal.SIGKILL)
            child.wait()


class TheRemoveVerbs(RemoveCase):
    """`item remove` and `repo remove` through the entrypoint (`implement.md` step 6)."""

    def test_the_verbs_refuse_without_who_reason_or_the_fingerprint_before_the_store_opens(self):
        before = self.database.stat().st_mtime_ns
        for argv, flag in ((("item", "remove", str(self.probe), "--reason", "r"), "--who"),
                           (("item", "remove", str(self.probe), "--who", "w"), "--reason"),
                           (("repo", "remove", self.source, "--reason", "r"), "--who"),
                           (("item", "remove", str(self.probe), "--who", "w", "--reason", "r", "--apply"),
                            "--if-fingerprint")):
            with self.subTest(flag=flag):
                completed = self.sd_db(*argv, expect=1)
                self.assertIn(flag, completed.stderr)
                self.assertNotIn("Traceback", completed.stderr)
        self.assertEqual(self.database.stat().st_mtime_ns, before)
        self.assertEqual(self.snapshots(), [])

    def test_a_line_break_in_who_reason_or_the_target_is_refused_before_the_store_opens(self):
        """Copilot on #414: `shlex.quote` keeps a line break, and the last line would no longer apply."""
        before = self.database.stat().st_mtime_ns
        for argv, name in ((("item", "remove", str(self.probe), "--who", "a\nb", "--reason", "r"), "--who"),
                           (("item", "remove", str(self.probe), "--who", "w", "--reason", "r\rs"), "--reason"),
                           (("repo", "remove", self.source + "\nx", "--who", "w", "--reason", "r"), "the target")):
            with self.subTest(name=name):
                completed = self.sd_db(*argv, expect=1)
                self.assertIn(f"{name} must be one line", completed.stderr)
                self.assertNotIn("Traceback", completed.stderr)
        self.assertEqual(self.database.stat().st_mtime_ns, before)

    @hub_only
    def test_the_preview_opens_the_store_read_only_and_the_apply_for_write(self):
        """Copilot on #414: a writable open sets the journal mode; a preview changes nothing."""
        from sd_db.jobs import cli

        opened = []
        real = cli.connect

        def connect(path, **kwargs):
            opened.append(kwargs.get("write", True))
            return real(path, **kwargs)

        import io
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}), mock.patch.object(cli, "connect", connect), \
                mock.patch.object(sys, "stdout", out):
            self.assertEqual(cli.main(["item", "remove", str(self.probe), "--who", "alex", "--reason", "r"]), 0)
            fingerprint = self.fingerprint_of(out.getvalue())
            self.assertEqual(cli.main(["item", "remove", str(self.probe), "--who", "alex", "--reason", "r",
                                       "--apply", "--if-fingerprint", fingerprint]), 0)
        self.assertEqual(opened, [False, True])

    def test_repo_and_item_with_no_verb_name_their_verbs(self):
        completed = self.sd_db("repo", expect=1)
        for verb in ("add", "seed", "list", "runner-merge", "managed", "ci", "lane-host", "channels", "clones",
                     "dependabot", "github-issues", "issues-scope", "remove"):
            self.assertIn(verb, completed.stderr)
        self.assertNotIn("satellite-gate", completed.stderr)
        completed = self.sd_db("item", expect=1)
        self.assertIn("remove", completed.stderr)

    def test_a_clean_preview_exits_0_and_its_last_line_applies_as_given(self):
        completed = self.sd_db("repo", "remove", self.source, "--with-items", "--who", "alex",
                               "--reason", "the probe is finished")
        lines = completed.stdout.rstrip("\n").split("\n")
        rows = [line for line in lines if re.match(r"^sd-db:   (repo|item|note|build|runner_run|runner_lease) ", line)]
        self.assertEqual(len(rows), 15, completed.stdout)
        fingerprint = self.fingerprint_of(completed.stdout)
        self.assertIsNotNone(fingerprint, completed.stdout)
        self.assertIn("sd-db: rows: 15 in 1 note(s)", lines)
        # C-53: the journal files under `move`, before `left`.
        move, left = lines.index("sd-db: move after commit:"), lines.index("sd-db: left:")
        self.assertLess(move, left)
        self.assertEqual(lines[move + 1:move + 6], [f"sd-db:   file {path}" for pair in self.pairs for path in pair]
                         + [f"sd-db:   to {self.database.parent / 'runner-recovery-evidence' / f'removed-{fingerprint}'}"])
        self.assertEqual(lines[left + 1], f"sd-db:   file {self.leftover}")
        self.assertEqual(self.counts()["runner_run"], 2)
        parts = shlex.split(lines[-1])
        self.assertEqual(parts[1:5], ["db", "repo", "remove", self.source])
        self.assertEqual(parts[-2:], ["--if-fingerprint", fingerprint])
        applied = self.sd_db(*parts[2:])
        self.assertIn("record item", applied.stdout)
        self.assertEqual(self.counts()["runner_run"], 0)
        self.assertIsNone(self.db.execute("SELECT 1 FROM item WHERE id=?", (self.probe,)).fetchone())
        (record,) = self.records()
        self.assertEqual(json.loads(record["fields"])["record"], "repo-remove")
        actor = json.loads(record["fields"])["report"]["actor"]
        self.assertEqual((actor["who"], actor["reason"], actor["program"]),
                         ("alex", "the probe is finished", "bin/sd db repo remove"))
        self.assertEqual(actor["principal"], os.environ.get("USER") or actor["principal"])
        self.assertIn(f"backup: {self.snapshots()[0]}", json.loads(record["body"])["text"].split("\n"))
        for path in self.pairs[0] + self.pairs[1]:
            self.assertIn(f"sd-db: moved {path}", applied.stdout)
            self.assertFalse(path.exists())

    def test_the_apply_line_runs_from_any_directory_installed_or_not(self):
        """sd:15509: `bin/sd` answers only in the pack checkout, and `sd` only where `--user` linked this pack's."""
        folder = self.home / "a bin"
        folder.mkdir()
        (folder / "python3").symlink_to(sys.executable)
        path = f"{folder}:/usr/bin:/bin"

        def line() -> str:
            return self.sd_db("repo", "remove", self.source, "--with-items", "--who", "alex", "--reason", "r",
                              PATH=path).stdout.splitlines()[-1]

        entry = str(ENTRYPOINT.resolve())
        self.assertEqual(shlex.split(line())[0], entry)
        (folder / "sd").write_text("#!/bin/sh\n")  # another program of that name
        (folder / "sd").chmod(0o755)
        self.assertEqual(shlex.split(line())[0], entry)
        applied = subprocess.run(["/bin/sh", "-c", line()], cwd=self.home, capture_output=True, text=True, timeout=60,
                                 env={**os.environ, "HOME": str(self.home), "PATH": path}, check=False)
        self.assertEqual(applied.returncode, 0, applied.stderr)
        self.assertIn("record item", applied.stdout)
        (folder / "sd").unlink()
        (folder / "sd").symlink_to(ENTRYPOINT)
        installed = self.sd_db("item", "remove", str(self.probe), "--who", "alex", "--reason", "r", PATH=path, expect=3)
        self.assertEqual(shlex.split(installed.stdout.splitlines()[-1])[:3], ["sd", "db", "item"])

    def test_a_preview_with_a_refusal_exits_3_and_removes_nothing(self):
        from sd_db.writes import add_note

        note = add_note(self.db, self.probe, "action", "still open", session="alex")
        before = self.counts()
        completed = self.sd_db("item", "remove", str(self.probe), "--who", "alex", "--reason", "r", expect=3)
        self.assertIn(f"I7 note {note}: note {note} is an unresolved action", completed.stdout)
        self.assertIsNotNone(self.fingerprint_of(completed.stdout))
        self.assertEqual(self.counts(), before)
        self.assertEqual(self.snapshots(), [])
        # The apply with that fingerprint is refused as an error, before any backup.
        fingerprint = self.fingerprint_of(completed.stdout)
        refused = self.sd_db("item", "remove", str(self.probe), "--who", "alex", "--reason", "r",
                             "--apply", "--if-fingerprint", fingerprint, expect=1)
        self.assertIn("I7", refused.stderr)
        self.assertEqual(self.counts(), before)
        self.assertEqual(self.snapshots(), [])

    def test_a_retained_clone_is_refused_and_no_command_is_printed(self):
        """sd:3041: the runner's retained-remove is gone, so the refusal names the clone and prints no verb."""
        clone = self.retained / str(self.works[0]) / "1" / "clone"
        clone.mkdir(parents=True)
        completed = self.sd_db("repo", "remove", self.source, "--with-items", "--who", "alex", "--reason", "r",
                               expect=3)
        self.assertNotIn("runner.sh", completed.stdout)
        self.assertIn("remove it yourself", completed.stdout)
        self.assertNotIn("chflags", completed.stdout)
        self.assertNotIn("rm -rf", completed.stdout)
        self.assertIn(str(clone), completed.stdout)
        self.assertTrue(clone.is_dir())
        self.assertIn("P4", completed.stdout)

    def test_an_over_long_sd_session_is_g4_on_both_paths_and_prints_no_plan(self):
        fingerprint = self.fingerprint_of(self.sd_db("item", "remove", str(self.probe), "--who", "alex",
                                                     "--reason", "r").stdout)
        long = "s" * 201
        preview = self.sd_db("item", "remove", str(self.probe), "--who", "alex", "--reason", "r", expect=1,
                             SD_SESSION=long)
        self.assertIn("G4", preview.stderr)
        self.assertIn("session", preview.stderr)
        self.assertIsNone(self.fingerprint_of(preview.stdout))
        self.assertNotIn("removed:", preview.stdout)
        applied = self.sd_db("item", "remove", str(self.probe), "--who", "alex", "--reason", "r",
                             "--apply", "--if-fingerprint", fingerprint, expect=1, SD_SESSION=long)
        self.assertIn("G4", applied.stderr)
        self.assertEqual(self.snapshots(), [])
        self.assertEqual(self.counts()["runner_run"], 2)
        # A session that fits is recorded.
        applied = self.sd_db("item", "remove", str(self.probe), "--who", "alex", "--reason", "r",
                             "--apply", "--if-fingerprint", fingerprint, SD_SESSION="session-7")
        (record,) = self.records()
        self.assertEqual(json.loads(record["fields"])["report"]["actor"]["session"], "session-7")

    def test_item_remove_through_the_entrypoint_and_the_importer_warning(self):
        """C-46: `item` in the entrypoint's `case`, or the verb only the tests can reach."""
        from sd_db.writes import create_item

        other = create_item(self.db, kind="task", title="registered", status="done", source="register",
                            external_id="O27")
        completed = self.sd_db("item", "remove", str(other), "--who", "alex", "--reason", "r")
        self.assertIsNotNone(self.fingerprint_of(completed.stdout))
        self.assertIn(f"item {other} was imported from register as O27; the next import can bring it back",
                      completed.stdout)
        self.assertNotIn("Usage: sd db", completed.stderr)

    def test_the_backup_verb_passes_on_a_store_that_holds_a_record(self):
        """Step 7: `backup` exits 0 after an apply and reports no `BROKEN:` clause."""
        fingerprint = self.fingerprint_of(self.sd_db("repo", "remove", self.source, "--with-items", "--who", "alex",
                                                     "--reason", "r").stdout)
        self.sd_db("repo", "remove", self.source, "--with-items", "--who", "alex", "--reason", "r",
                   "--apply", "--if-fingerprint", fingerprint)
        self.assertEqual(len(self.records()), 1)
        completed = self.sd_db("backup")
        self.assertNotIn("BROKEN", completed.stdout + completed.stderr)
        self.assertIn("row(s) across", completed.stdout)
        self.assertEqual(len(self.snapshots()), 2)

    def test_a_held_journal_lock_exits_4_with_the_reason_and_the_lines(self):
        fingerprint = self.fingerprint_of(self.sd_db("repo", "remove", self.source, "--with-items", "--who", "alex",
                                                     "--reason", "r").stdout)
        self.hold(self.pairs[0][1])
        completed = self.sd_db("repo", "remove", self.source, "--with-items", "--who", "alex", "--reason", "r",
                               "--apply", "--if-fingerprint", fingerprint, expect=4)
        self.assertIn(f"run journal lock is held: {self.pairs[0][1]}", completed.stderr)
        lines = completed.stdout.split("\n")
        quarantine = self.database.parent / "runner-recovery-evidence" / f"removed-{fingerprint}"
        self.assertIn(f"mkdir -m 700 {shlex.quote(str(quarantine))}", lines)
        for path in self.pairs[0] + self.pairs[1]:
            self.assertIn(f"mv -n {shlex.quote(str(path))} {shlex.quote(str(quarantine / path.name))}"
                          f" && test ! -e {shlex.quote(str(path))} && test ! -L {shlex.quote(str(path))}", lines)
            self.assertTrue(path.exists())
        self.assertEqual(self.counts()["runner_run"], 0)
        self.assertEqual(len(self.records()), 1)


class TheSignalHandlers(RemoveCase):
    """C-48, C-57, C-66, C-69: real signals against `main` in a child process."""

    def child(self, number, point, times=1, argv=None, fingerprint=None):
        argv = argv or ["repo", "remove", self.source, "--with-items", "--who", "alex", "--reason", "r",
                        "--apply", "--if-fingerprint", fingerprint]
        environment = {**os.environ, "HOME": str(self.home), "PYTHONPATH": str(PACKAGE_ROOT)}
        environment.pop("SD_SESSION", None)
        process = subprocess.Popen([sys.executable, "-c", SIGNALLED, str(int(number)), point, str(times),
                                    json.dumps(argv)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                   env=environment)
        try:
            output, errors = process.communicate(timeout=20)
        except subprocess.TimeoutExpired:
            os.kill(process.pid, signal.SIGKILL)
            process.wait()
            self.fail(f"the child hung on {point} with signal {number}")
        self.assertEqual(process.returncode, 0, output + errors)
        found = dict(line.split(" ", 1) for line in output.split("\n") if line.startswith(("returned ", "restored ")))
        self.assertEqual(found.get("restored"), "True", output + errors)
        returned = found["returned"]
        return (int(returned) if returned.isdigit() else returned), output + errors

    def fingerprint(self):
        return self.fingerprint_of(self.sd_db("repo", "remove", self.source, "--with-items", "--who", "alex",
                                              "--reason", "r").stdout)

    def test_a_signal_before_the_commit_exits_1_and_removes_nothing(self):
        fingerprint = self.fingerprint()
        before = self.counts()
        for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            for times in (1, 2):
                with self.subTest(signal=number.name, times=times):
                    code, output = self.child(number, "backup", times, fingerprint=fingerprint)
                    self.assertEqual(code, 1, output)
                    self.assertIn("interrupted before the commit; nothing was removed", output)
                    after = self.counts()
                    self.assertEqual({k: v for k, v in after.items() if k != "state"},
                                     {k: v for k, v in before.items() if k != "state"})
                    self.assertGreater(after["state"], before["state"])
                    before = after
        self.assertEqual(self.records(), [])

    def test_a_signal_as_the_commit_returns_exits_0_with_the_move_finished(self):
        fingerprint = self.fingerprint()
        code, output = self.child(signal.SIGTERM, "commit", 2, fingerprint=fingerprint)
        self.assertEqual(code, 0, output)
        self.assertEqual(self.counts()["runner_run"], 0)
        self.assertEqual(len(self.records()), 1)
        self.assertEqual(sorted(path.name for path in self.journal.iterdir()), [])
        for path in self.pairs[0] + self.pairs[1]:
            self.assertIn(f"sd-db: moved {path}", output)

    def test_the_old_handlers_come_back_after_an_error_inside_the_transaction(self):
        fingerprint = self.fingerprint()
        code, output = self.child(signal.SIGINT, "ingest", 0, fingerprint=fingerprint)
        self.assertEqual(code, "raised OperationalError: database is locked", output)
        self.assertEqual(self.counts()["runner_run"], 2)


@hub_only
class InterruptAsCommitReturns(RemoveCase):
    """C-57: `main` in this process, with the step 5 wrapper raising `KeyboardInterrupt` after the commit."""

    def test_main_returns_4_and_prints_the_lines(self):
        from contextlib import contextmanager

        from sd_db import removal
        from sd_db.jobs import cli

        fingerprint = self.fingerprint_of(self.sd_db("repo", "remove", self.source, "--with-items", "--who", "alex",
                                                     "--reason", "r").stdout)
        real = removal.transaction

        @contextmanager
        def wrapped(connection):
            with real(connection):
                yield connection
            raise KeyboardInterrupt

        import io
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}), mock.patch.object(removal, "transaction", wrapped), \
                mock.patch.object(sys, "stdout", out), mock.patch.object(sys, "stderr", err):
            code = cli.main(["repo", "remove", self.source, "--with-items", "--who", "alex", "--reason", "r",
                             "--apply", "--if-fingerprint", fingerprint])
        self.assertEqual(code, 4, out.getvalue() + err.getvalue())
        self.assertIn("interrupted", err.getvalue())
        quarantine = self.database.parent / "runner-recovery-evidence" / f"removed-{fingerprint}"
        lines = out.getvalue().split("\n")
        self.assertIn(f"mkdir -m 700 {shlex.quote(str(quarantine))}", lines)
        self.assertEqual([shlex.split(line)[2] for line in lines if line.startswith("mv ")],
                         [str(path) for pair in self.pairs for path in pair])
        self.assertEqual(self.counts()["runner_run"], 0)
        self.assertTrue(all(path.exists() for pair in self.pairs for path in pair))


if __name__ == "__main__":
    unittest.main()
