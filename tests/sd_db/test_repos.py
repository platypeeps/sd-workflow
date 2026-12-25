"""The `repo` table is what the enumeration is bounded by, so it must fill.

Criterion 6 enumerates `docs/work/*/prd.md` across "every repository the
`repo` table holds". Nothing in requirement 2 said how a row gets there, and
an empty table makes that criterion pass over nothing. These are the two ways
it fills and the one path it refuses.
"""

import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest import mock

from sd_db import connect, paths, ship
from sd_db import schema as schema_module
from sd_db.channels import ChannelRefusal
from sd_db.errors import SdDbError
from sd_db.migrate import initialise
from sd_db.remote_url import without_credentials
from sd_db.repos import (
    CI_MODES,
    DECLARATION_BYTES,
    DECLARATION_KINDS,
    ISSUES,
    ConfMissing,
    RepoRefusal,
    add,
    checkouts,
    clone_lines,
    conf_paths,
    declarations,
    intake_issues,
    intake_repos,
    issue_sources,
    issues_policy,
    jira_project,
    mail_aliases,
    mine_issues,
    read_conf,
    registered,
    repo_channels,
    repo_ci,
    same_remote,
    seed,
    seed_clones,
    set_channels,
    set_ci,
    set_clones,
    set_declaration,
    set_dependabot,
    set_github_issues,
    set_jira_project,
    set_lane_host,
    set_managed,
    set_runner_merge,
    worktrees_root,
)
from sd_db.workflow import StaleItem
from sd_db.writes import upsert_repo

from . import support

#: Hold the ship lock as `sd-ship merge` does, say so, and keep it until killed.
HOLDER = """
import sys, time
from pathlib import Path
from typing import Any
from sd_db import ship
with ship.repository_lock(Path(sys.argv[1]), sys.argv[2], holder={"command": "sd-ship merge --item 41", "item": 41}):
    print("held", flush=True)
    time.sleep(60)
"""


class RepoCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.checkouts = self.root / "repos"
        self.checkouts.mkdir()
        database = self.root / "sd.db"
        initialise(database)
        self.connection = connect(database)
        self.addCleanup(self.connection.close)

    def conf(self, text: str) -> Path:
        path = self.root / "repos.personal.conf"
        path.write_text(text, encoding="utf-8")
        return path


class ReadingTheConf(RepoCase):
    def test_comments_and_blanks_are_skipped(self):
        path = self.conf("# a comment\n\nacme  example-org/anvil\nha  a/b\n")
        self.assertEqual(
            read_conf(path), [("acme", "example-org/anvil"), ("ha", "a/b")]
        )

    def test_a_comment_after_a_line_is_dropped_as_repo_sync_drops_it(self):
        """`repo-sync`'s conf reader cuts `#...` off every line (`sed -e 's/#.*//'`)."""
        path = self.conf("acme example-org/anvil  # daily\n  # indented\nha a/b#x\n")
        self.assertEqual(read_conf(path), [("acme", "example-org/anvil"), ("ha", "a/b")])

    def test_a_line_it_cannot_parse_is_a_refusal_and_not_a_skip(self):
        """A line nobody parses is a repository nobody syncs."""
        path = self.conf("acme example-org/anvil\nthis is not a line\n")
        with self.assertRaises(RepoRefusal) as caught:
            read_conf(path)
        self.assertIn("not a line", str(caught.exception))
        self.assertIn(":2:", str(caught.exception))


class Seeding(RepoCase):
    def setUp(self):
        super().setUp()
        (self.checkouts / "acme").mkdir()
        support.repository(self.checkouts / "acme" / "anvil")
        self.path = self.conf("acme  example-org/anvil\nacme  example-org/absent\n")

    def test_only_checkouts_that_exist_are_registered(self):
        result = seed(
            self.connection, self.path, root=self.checkouts, home=self.home
        )
        self.assertEqual(result.counts, {"registered": 1, "absent": 1})
        self.assertEqual(result.absent, ["example-org/absent"])
        rows = registered(self.connection)
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["path"].endswith("/acme/anvil"))

    def test_a_second_seed_registers_the_same_set(self):
        first = seed(self.connection, self.path, root=self.checkouts, home=self.home)
        second = seed(self.connection, self.path, root=self.checkouts, home=self.home)
        self.assertEqual(first.registered, second.registered)
        self.assertEqual(len(registered(self.connection)), 1)

    def test_the_remote_is_recorded(self):
        """With no origin on the checkout, the conf's rendering is the answer."""
        seed(self.connection, self.path, root=self.checkouts, home=self.home)
        self.assertEqual(
            registered(self.connection)[0]["remote"],
            "https://github.com/example-org/anvil",
        )

    def test_a_checkouts_own_origin_outranks_the_confs_rendering(self):
        """The conf names a slug, so `Checkout.remote` can only ever render https.

        A machine that clones over ssh carries an ssh origin. Before sd:1436
        `same_remote` did not treat the two spellings as one repository, so
        letting the conf win left every seeded row unable to resolve its own
        checkout by origin. The row still records what the checkout says.
        """
        checkout = self.checkouts / "acme" / "ssh"
        support.repository(checkout, bare=self.root / "ssh.git")
        support.git(checkout, "remote", "set-url", "origin",
                    "git@github.com:example-org/ssh.git")
        path = self.conf("acme  example-org/anvil\nacme  example-org/ssh\n")
        seed(self.connection, path, root=self.checkouts, home=self.home)
        rows = {row["path"]: row["remote"] for row in registered(self.connection)}
        self.assertEqual(
            rows[str(checkout.resolve())], "git@github.com:example-org/ssh.git"
        )

    def test_a_checkout_whose_origin_names_another_repository_is_not_registered(self):
        """Failure table, row "`repo seed`: the path holds another repository"."""
        support.git(self.checkouts / "acme" / "anvil", "remote", "add", "origin",
                    "https://github.com/new-owner/anvil")
        result = seed(self.connection, self.path, root=self.checkouts, home=self.home)
        self.assertEqual(result.registered, [])
        self.assertEqual(len(result.mismatched), 1)
        self.assertIn("example-org/anvil", result.mismatched[0])
        self.assertIn("https://github.com/new-owner/anvil", result.mismatched[0])
        self.assertEqual(registered(self.connection), [])


class SeedingTheCommonConf(RepoCase):
    """`repo-sync` reads `repos.common.conf` plus the profile conf on personal.

    The seed read `repos.personal.conf` alone, so a checkout listed only in
    common -- `example-org/writing-pack`, `acme/web-supporting-files`
    -- was cloned every night and never registered.
    """

    def setUp(self):
        super().setUp()
        (self.checkouts / "example-org").mkdir()
        (self.checkouts / "acme").mkdir()
        support.repository(self.checkouts / "example-org" / "shared")
        support.repository(self.checkouts / "acme" / "anvil")
        self.personal = self.conf("acme  example-org/anvil\n")
        self.common = self.root / "repos.common.conf"
        self.common.write_text(
            "example-org  example-org/shared\nacme  example-org/anvil\n", encoding="utf-8"
        )

    def seed_default(self):
        with mock.patch("sd_db.repos.conf_path", return_value=self.personal):
            return seed(self.connection, None, root=self.checkouts, home=self.home)

    def test_the_default_seed_registers_a_checkout_only_common_names(self):
        result = self.seed_default()
        paths = sorted(Path(row["path"]).name for row in registered(self.connection))
        self.assertEqual(paths, ["anvil", "shared"])
        self.assertEqual(result.counts, {"registered": 2, "absent": 0})

    def test_an_entry_in_both_files_is_one_checkout(self):
        with mock.patch("sd_db.repos.conf_path", return_value=self.personal):
            slugs = [checkout.slug for checkout in checkouts(root=self.checkouts)]
        self.assertEqual(slugs, ["example-org/shared", "example-org/anvil"])

    def test_a_missing_common_conf_leaves_the_personal_one(self):
        self.common.unlink()
        self.assertEqual(self.seed_default().counts, {"registered": 1, "absent": 0})

    def test_a_named_conf_is_read_alone(self):
        """PIN: `repo seed <conf>` means that file, not that file plus common."""
        result = seed(self.connection, self.personal, root=self.checkouts, home=self.home)
        self.assertEqual(result.counts, {"registered": 1, "absent": 0})

    def test_the_personal_profile_reads_the_common_and_personal_pair(self):
        with mock.patch.dict(os.environ, {"SYSTEM_TOOLS_CONFIG": str(self.root / "cfg")}):
            os.environ.pop("REPO_SYNC_PROFILE", None)
            self.assertEqual(
                [path.name for path in conf_paths()],
                ["repos.common.conf", "repos.personal.conf"],
            )


class TheConfigDirectory(RepoCase):
    """repo-sync's lists live in `<config>/repo-sync/`, not in the checkout."""

    def setUp(self):
        super().setUp()
        self.config = self.root / "cfg"
        self.lists = self.config / "repo-sync"
        self.lists.mkdir(parents=True)
        support.repository(self.checkouts / "acme" / "anvil")
        support.repository(self.checkouts / "example-org" / "shared")
        patcher = mock.patch.dict(os.environ, {"SYSTEM_TOOLS_CONFIG": str(self.config)})
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("REPO_SYNC_PROFILE", None)

    def test_the_default_pair_is_read_from_the_config_directory(self):
        self.assertEqual(conf_paths(), [self.lists / "repos.common.conf",
                                        self.lists / "repos.personal.conf"])
        (self.lists / "repos.common.conf").write_text("example-org  example-org/shared\n")
        (self.lists / "repos.personal.conf").write_text("acme  example-org/anvil\n")
        result = seed(self.connection, None, root=self.checkouts, home=self.home)
        self.assertEqual(result.counts, {"registered": 2, "absent": 0})

    def test_the_profile_names_the_list(self):
        os.environ["REPO_SYNC_PROFILE"] = "work"
        self.assertEqual(conf_paths()[-1], self.lists / "repos.work.conf")
        os.environ["REPO_SYNC_PROFILE"] = "terra"
        self.assertEqual(conf_paths(), [self.lists / "repos.terra.conf"])

    def test_an_absent_profile_list_fails_naming_where_it_goes(self):
        with self.assertRaises(ConfMissing) as caught:
            seed(self.connection, None, root=self.checkouts, home=self.home)
        message = str(caught.exception)
        self.assertIn(str(self.lists / "repos.personal.conf"), message)
        self.assertIn("local-repo-sync/repos.personal.conf.example", message)
        self.assertIsInstance(caught.exception, FileNotFoundError)
        self.assertEqual(registered(self.connection), [])

    def test_the_command_reports_the_absent_list_and_exits_1(self):
        import contextlib
        import io

        from sd_db.jobs import cli
        err = io.StringIO()
        with mock.patch.object(cli, "_open_for_write", lambda: connect(self.root / "sd.db")), \
                mock.patch.object(cli, "_home", lambda: self.home), \
                contextlib.redirect_stderr(err):
            rc = cli.command_repo(["seed"])
        self.assertEqual(rc, 1)
        self.assertIn("repos.personal.conf is not set", err.getvalue())
        self.assertIn(str(self.lists / "repos.personal.conf"), err.getvalue())


class Adding(RepoCase):
    def test_a_checkout_is_registered_with_the_mode_read_from_it(self):
        checkout = support.repository(self.checkouts / "one")
        add(self.connection, checkout, home=self.home)
        row = registered(self.connection)[0]
        self.assertEqual(row["mode"], "work")

    def test_a_directory_that_is_not_a_checkout_is_refused(self):
        plain = self.checkouts / "plain"
        plain.mkdir()
        with self.assertRaises(RepoRefusal) as caught:
            add(self.connection, plain, home=self.home)
        self.assertIn("not a git checkout", str(caught.exception))

    def test_a_clone_under_the_worktrees_directory_is_refused(self):
        """A runner's clone is not a registered repository.

        Criterion 6's own test clones a registered repository under the
        worktrees directory and asserts the enumeration does not widen. It
        does not widen because the table is the bound; this refusal is what
        stops an operator putting one in the table by hand.
        """
        worktrees = worktrees_root(self.home)
        worktrees.mkdir(parents=True)
        clone = support.repository(worktrees / "item-clone")
        with self.assertRaises(RepoRefusal) as caught:
            add(self.connection, clone, home=self.home)
        self.assertIn("worktrees directory", str(caught.exception))
        self.assertEqual(registered(self.connection), [])


class Credentials(RepoCase):
    """sd:15360: an origin's credentials never reach the row or a listing."""

    TOKEN = "example-token-0000"

    def test_a_token_bearing_origin_is_stored_and_listed_without_it(self):
        checkout = support.repository(self.checkouts / "one")
        subprocess.run(["git", "-C", str(checkout), "remote", "add", "origin",
                        f"https://operator:{self.TOKEN}@github.com/example/one.git"], check=True)
        add(self.connection, checkout, home=self.home)
        self.assertEqual(registered(self.connection)[0]["remote"], "https://github.com/example/one.git")
        add(self.connection, checkout, remote=f"https://{self.TOKEN}@git.example.test/one", home=self.home)
        self.assertEqual(registered(self.connection)[0]["remote"], "https://git.example.test/one")

    def test_the_rule_drops_an_http_user_and_any_password_only(self):
        cases = {
            f"https://{self.TOKEN}@github.com/o/r": "https://github.com/o/r",
            f"HTTP://a@b:{self.TOKEN}@git.example.test:8443/r?x=@y": "HTTP://git.example.test:8443/r?x=@y",
            f"ssh://git:{self.TOKEN}@git.example.test/r": "ssh://git@git.example.test/r",
            f"ssh://:{self.TOKEN}@git.example.test/r": "ssh://git.example.test/r",
            "ssh://git@github.com/o/r": "ssh://git@github.com/o/r",
            "git@github.com:o/r.git": "git@github.com:o/r.git",
            "/fixture/remote@one": "/fixture/remote@one",
            "": "",
            None: None,
        }
        for given, kept in cases.items():
            self.assertEqual(without_credentials(given), kept, given)

    def test_an_origin_with_a_token_is_still_the_registered_repository(self):
        self.assertTrue(same_remote(f"https://{self.TOKEN}@git.example.test/r", "https://git.example.test/r"))

    def test_migration_066_cleans_stored_rows_as_the_rule_does(self):
        rows = [f"https://operator:{self.TOKEN}@github.com/example/one.git",
                f"http://a@b:{self.TOKEN}@git.example.test:8443/r#x@y",
                f"ssh://git:{self.TOKEN}@git.example.test/r",
                f"ssh://:{self.TOKEN}@git.example.test/r",
                "ssh://git@github.com/o/r", "git@github.com:o/r.git", "/fixture/remote@one",
                f"https://{self.TOKEN}@git.example.test", None]
        for number, remote in enumerate(rows):
            self.connection.execute(
                "INSERT INTO repo (path, remote, created_at, updated_at) VALUES (?, ?, '', '')",
                (f"/fixture/{number}", remote))
        self.connection.commit()
        script = (schema_module.SCHEMA_DIR / "066_repo_remote_credentials.sql").read_text()
        for _ in range(2):  # a replay changes nothing
            self.connection.executescript(script)
            stored = [row[0] for row in self.connection.execute("SELECT remote FROM repo ORDER BY rowid")]
            self.assertEqual(stored, [without_credentials(remote) for remote in rows])
        self.assertNotIn(self.TOKEN, json.dumps(stored))


class TheManagedWriter(RepoCase):
    """sd:1619. `repo.managed` says the operator manages the repository.

    The writer mirrors `set_runner_merge`: it writes, it reports what it
    replaced, it refuses a value that is not a flag word, and it refuses a
    path no row holds rather than making one.
    """

    def _registered(self) -> str:
        checkout = support.repository(self.checkouts / "one")
        return add(self.connection, checkout, home=self.home)

    def _value(self, path: str) -> int:
        return self.connection.execute(
            "SELECT managed FROM repo WHERE path = ?", (path,)).fetchone()[0]

    def test_it_sets_the_column_and_names_what_it_replaced(self):
        path = self._registered()
        self.assertEqual(self._value(path), 0)
        self.assertEqual(set_managed(self.connection, path, "yes", bypass_standard=True), (path, "no"))
        self.assertEqual(self._value(path), 1)
        self.assertEqual(set_managed(self.connection, path, "no"), (path, "yes"))
        self.assertEqual(self._value(path), 0)

    def test_it_changes_no_other_field_on_the_row(self):
        path = self._registered()
        before = dict(self.connection.execute(
            "SELECT * FROM repo WHERE path = ?", (path,)).fetchone())
        set_managed(self.connection, path, "yes", bypass_standard=True)
        after = dict(self.connection.execute(
            "SELECT * FROM repo WHERE path = ?", (path,)).fetchone())
        moved = {key for key in before if before[key] != after[key]}
        self.assertEqual(moved - {"updated_at"}, {"managed"})

    def test_a_value_that_is_not_a_flag_word_is_refused_in_a_sentence(self):
        path = self._registered()
        for value in ("true", "1", "Yes", ""):
            with self.subTest(value=value), self.assertRaises(RepoRefusal) as caught:
                set_managed(self.connection, path, value)
            self.assertIn("yes or no", str(caught.exception))
        self.assertEqual(self._value(path), 0)

    def test_turning_managed_on_requires_the_standard_or_a_named_bypass(self):
        """sd:7710: managed no -> yes skipped the standard setup (sd:5610), so
        a repository came up managed with GitHub defaults. The flip refuses,
        names `sd fleet standard`, and writes nothing unless the caller is
        the standard or chose managed alone; yes -> yes and off stay free."""
        path = self._registered()
        with self.assertRaises(RepoRefusal) as caught:
            set_managed(self.connection, path, "yes")
        self.assertIn("sd fleet standard", str(caught.exception))
        self.assertEqual(self._value(path), 0)
        self.assertEqual(set_managed(self.connection, path, "yes", bypass_standard=True), (path, "no"))
        self.assertEqual(set_managed(self.connection, path, "yes"), (path, "yes"))
        self.assertEqual(set_managed(self.connection, path, "no"), (path, "yes"))
        self.assertEqual(self._value(path), 0)

    def test_an_unregistered_path_is_refused_rather_than_registered(self):
        checkout = support.repository(self.checkouts / "two")
        with self.assertRaises(RepoRefusal) as caught:
            set_managed(self.connection, checkout, "yes")
        self.assertIn("not a registered repository", str(caught.exception))
        self.assertEqual(registered(self.connection), [])


class TheRunnerMergeWriter(RepoCase):
    """sd:1131. `repo.runner_merge` had four readers and no caller that set it.

    Every registered repository therefore kept the schema default forever, and
    the only way to change one was to import the library and call
    `upsert_repo` by hand. These are the writer's four behaviours: it writes,
    it reports what it replaced, it refuses a value the CHECK would reject,
    and it refuses a path no row holds rather than making one.
    """

    def _registered(self) -> str:
        checkout = support.repository(self.checkouts / "one")
        return add(self.connection, checkout, home=self.home)

    def _value(self, path: str) -> str:
        return self.connection.execute(
            "SELECT runner_merge FROM repo WHERE path = ?", (path,)).fetchone()[0]

    def test_it_sets_the_column_and_names_what_it_replaced(self):
        path = self._registered()
        self.assertEqual(self._value(path), "manual")
        self.assertEqual(set_runner_merge(self.connection, path, "auto"), (path, "manual"))
        self.assertEqual(self._value(path), "auto")
        self.assertEqual(set_runner_merge(self.connection, path, "manual"), (path, "auto"))
        self.assertEqual(self._value(path), "manual")

    def test_it_changes_no_other_field_on_the_row(self):
        path = self._registered()
        before = dict(self.connection.execute(
            "SELECT * FROM repo WHERE path = ?", (path,)).fetchone())
        set_runner_merge(self.connection, path, "auto")
        after = dict(self.connection.execute(
            "SELECT * FROM repo WHERE path = ?", (path,)).fetchone())
        moved = {key for key in before if before[key] != after[key]}
        # pack sd:7366: the policy key moves with the column.
        self.assertEqual(moved - {"updated_at"}, {"runner_merge", "declarations"})

    def test_a_value_the_check_would_reject_is_refused_in_a_sentence(self):
        path = self._registered()
        with self.assertRaises(RepoRefusal) as caught:
            set_runner_merge(self.connection, path, "automatic")
        self.assertIn("manual or auto", str(caught.exception))
        self.assertEqual(self._value(path), "manual")

    def test_an_unregistered_path_is_refused_rather_than_registered(self):
        checkout = support.repository(self.checkouts / "two")
        with self.assertRaises(RepoRefusal) as caught:
            set_runner_merge(self.connection, checkout, "auto")
        self.assertIn("not a registered repository", str(caught.exception))
        self.assertEqual(registered(self.connection), [])


class TheCiWriter(RepoCase):
    """sd:1843. `repo.ci` says whether a repository's checks run in GitHub
    Actions or as a local `sd-check`.

    The writer mirrors `set_runner_merge`; the reader answers `github` for a
    path the table does not hold, so a caller never treats an unregistered
    repository as switched to local checks.
    """

    def _registered(self) -> str:
        checkout = support.repository(self.checkouts / "one")
        return add(self.connection, checkout, home=self.home)

    def test_the_modes_are_the_two_the_check_lists_default_first(self):
        self.assertEqual(CI_MODES, ("github", "local"))

    def test_it_sets_the_column_names_what_it_replaced_and_reads_back(self):
        path = self._registered()
        self.assertEqual(repo_ci(self.connection, path), "github")
        self.assertEqual(set_ci(self.connection, path, "local"), (path, "github"))
        self.assertEqual(repo_ci(self.connection, path), "local")
        self.assertEqual(set_ci(self.connection, path, "github"), (path, "local"))
        self.assertEqual(repo_ci(self.connection, path), "github")

    def test_the_reader_resolves_an_absolute_checkout_path_to_its_row(self):
        checkout = support.repository(self.checkouts / "one")
        path = add(self.connection, checkout, home=self.home)
        set_ci(self.connection, path, "local")
        self.assertEqual(repo_ci(self.connection, checkout), "local")

    def test_it_changes_no_other_field_on_the_row(self):
        path = self._registered()
        before = dict(self.connection.execute(
            "SELECT * FROM repo WHERE path = ?", (path,)).fetchone())
        set_ci(self.connection, path, "local")
        after = dict(self.connection.execute(
            "SELECT * FROM repo WHERE path = ?", (path,)).fetchone())
        moved = {key for key in before if before[key] != after[key]}
        # pack sd:7366: the policy key moves with the column.
        self.assertEqual(moved - {"updated_at"}, {"ci", "declarations"})

    def test_a_value_the_check_would_reject_is_refused_in_a_sentence(self):
        path = self._registered()
        for value in ("actions", "GitHub", ""):
            with self.subTest(value=value), self.assertRaises(RepoRefusal) as caught:
                set_ci(self.connection, path, value)
            self.assertIn("github or local", str(caught.exception))
        self.assertEqual(repo_ci(self.connection, path), "github")

    def test_an_unregistered_path_is_refused_rather_than_registered(self):
        checkout = support.repository(self.checkouts / "two")
        with self.assertRaises(RepoRefusal) as caught:
            set_ci(self.connection, checkout, "local")
        self.assertIn("not a registered repository", str(caught.exception))
        self.assertEqual(registered(self.connection), [])

    def test_the_reader_answers_github_for_an_unregistered_path(self):
        checkout = support.repository(self.checkouts / "two")
        self.assertEqual(repo_ci(self.connection, checkout), "github")
        self.assertEqual(registered(self.connection), [])


class TheLaneHostWriter(RepoCase):
    """sd:3075. `set_lane_host` is the one writer of `repo.lane_host`: a
    host name, or `hub`, stored as NULL. It moves no other field.

    The class the review named: a lane move can overlap a ship holder on the
    old host. The move holds that host's ship flock, so this machine,
    `hub-mac`, moves only a lane it hosts.
    """

    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch("sd_db.ship.this_host", return_value="hub-mac"))

    def _registered(self) -> str:
        checkout = support.repository(self.checkouts / "one")
        return add(self.connection, checkout, home=self.home)

    def _stored(self, path: str):
        return self.connection.execute("SELECT lane_host FROM repo WHERE path = ?", (path,)).fetchone()[0]

    def test_a_host_is_stored_and_hub_stores_null_each_answering_the_value_before(self):
        path = self._registered()
        self.assertIsNone(self._stored(path))
        self.assertEqual(set_lane_host(self.connection, path, "hub-mac"), (path, "hub"))
        self.assertEqual(self._stored(path), "hub-mac")
        self.assertEqual(set_lane_host(self.connection, path, "hub"), (path, "hub-mac"))
        self.assertIsNone(self._stored(path))
        self.assertEqual(set_lane_host(self.connection, path, "build-2"), (path, "hub"))
        self.assertEqual(self._stored(path), "build-2")

    def test_it_changes_no_other_field_on_the_row(self):
        path = self._registered()
        before = dict(self.connection.execute("SELECT * FROM repo WHERE path = ?", (path,)).fetchone())
        set_lane_host(self.connection, path, "build-2")
        after = dict(self.connection.execute("SELECT * FROM repo WHERE path = ?", (path,)).fetchone())
        self.assertEqual({key for key in before if before[key] != after[key]} - {"updated_at"}, {"lane_host"})

    def test_a_bad_name_and_an_unregistered_path_are_refused(self):
        path = self._registered()
        for value in ("Build_2", "build.example.test", "", "build 2"):
            with self.subTest(value=value), self.assertRaises(RepoRefusal) as caught:
                set_lane_host(self.connection, path, value)
            self.assertIn("not a lane host", str(caught.exception))
        self.assertIsNone(self._stored(path))
        with self.assertRaises(RepoRefusal) as caught:
            set_lane_host(self.connection, support.repository(self.checkouts / "two"), "build-2")
        self.assertIn("not a registered repository", str(caught.exception))

    def _clones(self, *remotes: str) -> list[str]:
        made = []
        for index, remote in enumerate(remotes):
            path = add(self.connection, support.repository(self.checkouts / f"clone-{index}"), home=self.home)
            self.connection.execute("UPDATE repo SET remote = ? WHERE path = ?", (remote, path))
            made.append(path)
        return made

    def test_every_clone_of_the_remote_moves_and_no_other_repository(self):
        # Round 1: the lane belongs to the remote. Clones that disagree only between NULL and this machine unify.
        first, second, other = self._clones("git@github.com:example/one.git",
                                            "https://github.com/Example/One", "git@github.com:example/two.git")
        self.connection.execute("UPDATE repo SET lane_host = 'hub-mac' WHERE path = ?", (second,))
        self.assertEqual(set_lane_host(self.connection, first, "build-2"), (first, "hub"))
        self.assertEqual([self._stored(path) for path in (first, second, other)], ["build-2", "build-2", None])

    def test_a_lane_on_another_machine_refuses_the_move_and_takes_no_lock(self):
        # Its ship lock lives on that machine; part 1 cannot take it (sd:3003 part 2).
        first, second = self._clones("git@github.com:example/one.git", "git@github.com:example/one.git")
        self.connection.execute("UPDATE repo SET lane_host = 'build-2' WHERE path = ?", (second,))
        for value in ("hub", "build-3"):
            with self.subTest(value=value), self.assertRaises(RepoRefusal) as caught:
                set_lane_host(self.connection, first, value)
            self.assertIn("run the move on build-2 (sd:3003 part 2)", str(caught.exception))
        self.assertEqual([self._stored(first), self._stored(second)], [None, "build-2"])
        self.assertFalse((self.root / "ship-locks").exists())

    def test_a_ship_holding_the_lock_refuses_the_move_naming_it_whatever_the_case(self):
        # A hand-run sd-ship and a runner merge both hold this flock while they run.
        (path,) = self._clones("https://github.com/Example/One")
        child = subprocess.Popen([sys.executable, "-c", HOLDER, str(self.root / "sd.db"), "example/one"],
                                 stdout=subprocess.PIPE, text=True)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        self.addCleanup(child.stdout.close)
        self.assertEqual(child.stdout.readline().strip(), "held")
        with self.assertRaises(SdDbError) as caught:
            set_lane_host(self.connection, path, "build-2")
        self.assertIn("another ship operation owns this repository", str(caught.exception))
        self.assertIn("sd-ship merge --item 41", str(caught.exception))
        self.assertIsNone(self._stored(path))

    def test_the_lock_is_held_from_before_the_read_until_after_the_commit(self):
        (path,) = self._clones("git@github.com:example/one.git")
        events = []
        real = ship.repository_flock

        @contextmanager
        def watched(*args, **kwargs):
            with real(*args, **kwargs):
                events.append("held")
                yield
            events.append("released")

        self.connection.set_trace_callback(lambda sql: events.append(sql.split()[0]) if sql.split()[0] in (
            "BEGIN", "COMMIT", "UPDATE") else None)
        with mock.patch.object(ship, "repository_flock", watched):
            set_lane_host(self.connection, path, "build-2")
        self.connection.set_trace_callback(None)
        self.assertEqual(events, ["BEGIN", "held", "UPDATE", "COMMIT", "released"])

    def test_a_move_inside_an_open_transaction_refuses(self):
        # Its commit would come after the flock is released.
        path = self._registered()
        self.connection.execute("BEGIN IMMEDIATE")
        self.addCleanup(lambda: self.connection.in_transaction and self.connection.execute("ROLLBACK"))
        with self.assertRaisesRegex(RepoRefusal, "outside a transaction"):
            set_lane_host(self.connection, path, "build-2")

    def test_a_stale_before_refuses_and_writes_nothing(self):
        path = self._registered()
        with self.assertRaises(StaleItem):
            set_lane_host(self.connection, path, "build-2", before="build-3")
        self.assertIsNone(self._stored(path))


class TheChannelsWriter(RepoCase):
    """sd:3462, design sd:3471. `set_channels` is the one writer of
    `repo.channels`, shaped like `set_runner_merge`: it writes the canonical
    text, answers what it replaced, refuses a value the validator refuses and
    a path no row holds, and moves no other field. `None` clears to NULL.
    `before` is compared inside the write transaction, NULL included.
    """

    VALUE = {"notion": {"folder": "Example"}, "drive": {"folder": "Briefs/x"}}
    TEXT = '{"drive":{"folder":"Briefs/x"},"notion":{"folder":"Example"}}'

    def _registered(self) -> str:
        checkout = support.repository(self.checkouts / "one")
        return add(self.connection, checkout, home=self.home)

    def _stored(self, path: str):
        return self.connection.execute("SELECT channels FROM repo WHERE path = ?", (path,)).fetchone()[0]

    def test_it_sets_reads_back_and_clears_each_answering_the_value_before(self):
        path = self._registered()
        self.assertIsNone(repo_channels(self.connection, path))
        self.assertEqual(set_channels(self.connection, path, self.VALUE), (path, "none"))
        self.assertEqual(self._stored(path), self.TEXT)
        self.assertEqual(repo_channels(self.connection, path), self.VALUE)
        self.assertEqual(set_channels(self.connection, path, {"drive": {}}), (path, self.TEXT))
        self.assertEqual(set_channels(self.connection, path, None), (path, '{"drive":{}}'))
        self.assertIsNone(self._stored(path))
        self.assertIsNone(repo_channels(self.connection, path))

    def test_it_changes_no_other_field_on_the_row(self):
        path = self._registered()
        before = dict(self.connection.execute("SELECT * FROM repo WHERE path = ?", (path,)).fetchone())
        set_channels(self.connection, path, self.VALUE)
        after = dict(self.connection.execute("SELECT * FROM repo WHERE path = ?", (path,)).fetchone())
        self.assertEqual({key for key in before if before[key] != after[key]} - {"updated_at"}, {"channels"})

    def test_each_refusal_leaves_the_row_unchanged(self):
        path = self._registered()
        set_channels(self.connection, path, {"drive": {}})
        for value, named in (({"slack": {}}, "slack"), ({"notion": {"folder": "A/B"}}, "notion"), ({"off": {}, "drive": {}}, "off"),
                             ({"drive": {"folder": "/abs"}}, "drive")):
            with self.subTest(value=value), self.assertRaises(ChannelRefusal) as caught:
                set_channels(self.connection, path, value)
            self.assertIn(named, str(caught.exception))
            self.assertEqual(self._stored(path), '{"drive":{}}')

    def test_an_unregistered_path_is_refused_rather_than_registered(self):
        checkout = support.repository(self.checkouts / "two")
        with self.assertRaises(RepoRefusal) as caught:
            set_channels(self.connection, checkout, {"drive": {}})
        self.assertIn("not a registered repository", str(caught.exception))
        self.assertEqual(registered(self.connection), [])

    def test_a_set_keeps_the_half_it_does_not_name(self):
        """sd:3980 self-review: the dashboard form posts the outbound channels
        alone, and `feed=URL` names the feed alone. Each keeps the stored
        other half, so neither deletes what it never showed; `None` clears
        both."""
        path = self._registered()
        feed = {"url": "https://example.test/feed.xml"}
        set_channels(self.connection, path, {"feed": feed, "drive": {}})
        stored = self._stored(path)
        set_channels(self.connection, path, {"drive": {"folder": "Briefs/changed"}}, before=stored)
        self.assertEqual(self._stored(path), '{"drive":{"folder":"Briefs/changed"},'
                                             '"feed":{"url":"https://example.test/feed.xml"}}')
        set_channels(self.connection, path, {"feed": {"url": "https://example.test/other.xml"}})
        self.assertEqual(self._stored(path), '{"drive":{"folder":"Briefs/changed"},'
                                             '"feed":{"url":"https://example.test/other.xml"}}')
        set_channels(self.connection, path, None)
        self.assertIsNone(self._stored(path))

    def test_issue_sources_map_each_tracker_to_its_shadow_repo_and_keep_the_other_inbound_keys(self):
        """sd:3461: `jira` and `github` are inbound like `feed`, so a set of
        the outbound channels keeps them, and `issue_sources` answers the
        shadow `repo` value each tracker's rows carry."""
        path = self._registered()
        self.assertEqual(issue_sources(self.connection, path), {})
        set_channels(self.connection, path, {"jira": {"project": "EXAMPLE"}, "github": {"repo": "example/project"},
                                             "feed": {"url": "https://example.test/feed.xml"}})
        set_channels(self.connection, path, {"drive": {}})
        self.assertEqual(issue_sources(self.connection, path), {"jira": "EXAMPLE", "github": "example/project"})
        self.assertEqual(self._stored(path), '{"drive":{},"feed":{"url":"https://example.test/feed.xml"},'
                                             '"github":{"repo":"example/project"},"jira":{"project":"EXAMPLE"}}')

    def test_mine_issues_reads_the_open_assigned_filed_and_watched_issues_of_each_repo_s_sources(self):
        """sd:4636: Today and Tasks show a repository's issues that are the
        operator's; sd:11381 adds the watched ones. A row of unknown reason
        (synced before migration 34), a closed one, a pull request, and a row
        from another repository or tracker stay out; GitHub's `owner/name`
        matches in any case."""
        path = self._registered()
        self.assertEqual(mine_issues(self.connection), {})
        set_channels(self.connection, path, {"jira": {"project": "EXAMPLE"}, "github": {"repo": "example/project"}})
        rows = [("github", "Example/Project", "https://github.com/example/project/issues/1", "issue", "open", "assigned"),
                ("github", "example/project", "https://github.com/example/project/issues/2", "issue", "open", "filed"),
                ("github", "example/project", "https://github.com/example/project/issues/3", "issue", "open", "watched"),
                ("github", "example/project", "https://github.com/example/project/issues/4", "issue", "open", None),
                ("github", "example/project", "https://github.com/example/project/issues/5", "issue", "closed",
                 "assigned"),
                ("github", "example/project", "https://github.com/example/project/pull/6", "pull", "open", "filed"),
                ("github", "example/other", "https://github.com/example/other/issues/7", "issue", "open", "assigned"),
                ("jira", "EXAMPLE", "https://example.test/browse/EXAMPLE-8", "issue", "open", "filed"),
                ("jira", "example/project", "https://example.test/browse/EXAMPLE-9", "issue", "open", "assigned"),
                ("github", "EXAMPLE", "https://github.com/example/project/issues/10", "issue", "open", "assigned"),
                ("jira", "EXAMPLE", "https://example.test/browse/EXAMPLE-11", "issue", "open", "watched")]
        for number, (tracker, repo, url, kind, state, reason) in enumerate(rows, start=1):
            self.connection.execute(
                "INSERT INTO shadow (tracker, repo, url, number, kind, title, state, reason, first_seen, last_seen) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 't1', ?)",
                (tracker, repo, url, number, kind, f"issue {number}", state, reason, f"t{number:02d}"))
        found = mine_issues(self.connection)
        self.assertEqual(list(found), [path])
        self.assertEqual([(row["tracker"], row["number"], row["reason"]) for row in found[path]],
                         [("jira", 11, "watched"), ("jira", 8, "filed"), ("github", 3, "watched"),
                          ("github", 2, "filed"), ("github", 1, "assigned")])
        self.assertEqual(set(found[path][0]), {"tracker", "repo", "url", "number", "title", "state", "reason", "last_seen"})

    def test_mail_aliases_read_the_labels_and_ride_along_with_every_other_set(self):
        """sd:4191: `email` is inbound like `feed`, so a set of the outbound
        channels or of another source keeps it, and `mail_aliases` answers
        the labels, `[]` for none."""
        path = self._registered()
        self.assertEqual(mail_aliases(self.connection, path), [])
        set_channels(self.connection, path, {"email": {"aliases": ["committee", "board"]}})
        self.assertEqual(mail_aliases(self.connection, path), ["board", "committee"])
        set_channels(self.connection, path, {"drive": {}})
        set_channels(self.connection, path, {"jira": {"project": "EXAMPLE"}})
        self.assertEqual(self._stored(path), '{"drive":{},"email":{"aliases":["board","committee"]},'
                                             '"jira":{"project":"EXAMPLE"}}')
        self.assertEqual(mail_aliases(self.connection, path), ["board", "committee"])

    def test_mail_aliases_raise_on_what_the_setting_reader_cannot_read(self):
        """Unknown is not none: a stored value the validator refuses and an
        open restore raise, as `issue_sources` does; never `[]`."""
        path = self._registered()
        self.connection.execute(
            "UPDATE repo SET channels = '{\"email\": {\"aliases\": [\"a@example.test\"]}}' WHERE path = ?",
            (path,))
        with self.assertRaises(ChannelRefusal):
            mail_aliases(self.connection, path)
        set_channels(self.connection, path, None)
        set_channels(self.connection, path, {"email": {"aliases": ["board"]}})
        self.connection.execute(
            "INSERT INTO state (kind, key, timestamp, body) VALUES ('restore', '2026-10-14', 't', '{}')")
        with self.assertRaises(ChannelRefusal):
            mail_aliases(self.connection, path)

    INBOUND = {"feed": {"url": "https://example.test/feed.xml"}, "jira": {"project": "EXAMPLE"},
               "github": {"repo": "example/project"}, "email": {"aliases": ["board"]}}
    CHANGED = {"feed": {"url": "https://example.test/other.xml"}, "jira": {"project": "OTHER"},
               "github": {"repo": "example/other"}, "email": {"aliases": ["committee"]}}

    def test_a_set_of_one_inbound_key_keeps_the_other_inbound_keys_and_the_channels(self):
        """sd:3461 lane review: each inbound source is set on its own, so
        `feed=URL` never deletes Jira or GitHub, and `jira=KEY` never deletes
        the feed or GitHub. Each omitted inbound key keeps its stored value."""
        path = self._registered()
        for key in self.INBOUND:
            with self.subTest(key=key):
                set_channels(self.connection, path, {**self.INBOUND, "drive": {}})
                set_channels(self.connection, path, {key: self.CHANGED[key]})
                self.assertEqual(json.loads(self._stored(path)),
                                 {**self.INBOUND, key: self.CHANGED[key], "drive": {}})
                set_channels(self.connection, path, None)
                self.assertIsNone(self._stored(path))

    def test_a_set_of_the_channels_still_replaces_the_channels_and_keeps_every_inbound_key(self):
        """Outbound keys stay one replacement: a channel left out is off."""
        path = self._registered()
        set_channels(self.connection, path, {**self.INBOUND, "drive": {}})
        set_channels(self.connection, path, {"notion": {"folder": "Example"}})
        self.assertEqual(json.loads(self._stored(path)), {**self.INBOUND, "notion": {"folder": "Example"}})

    def test_a_managed_repo_takes_no_github_source_and_reads_none_after_a_later_flip(self):
        """Managed repositories use no GitHub issues (sd:3461). A set naming
        `github` on one refuses and writes nothing; a source set before
        `repo managed PATH yes` reads as none, and still rides along when the
        dashboard sets the outbound channels, so that form keeps working."""
        path = self._registered()
        set_managed(self.connection, path, "yes", bypass_standard=True)
        with self.assertRaises(RepoRefusal) as caught:
            set_channels(self.connection, path, {"github": {"repo": "example/project"}, "drive": {}})
        self.assertIn("managed", str(caught.exception))
        self.assertIsNone(self._stored(path))
        set_managed(self.connection, path, "no")
        set_channels(self.connection, path, {"github": {"repo": "example/project"}, "jira": {"project": "EXAMPLE"}})
        set_managed(self.connection, path, "yes", bypass_standard=True)
        self.assertEqual(issue_sources(self.connection, path), {"jira": "EXAMPLE"})
        set_channels(self.connection, path, {"drive": {}})
        self.assertIn('"github":{"repo":"example/project"}', self._stored(path))

    def test_a_stale_before_refuses_and_writes_nothing_null_included(self):
        """Two forms both opened on a NULL row cannot both write."""
        path = self._registered()
        self.assertEqual(set_channels(self.connection, path, {"drive": {}}, before="none"), (path, "none"))
        with self.assertRaises(StaleItem) as caught:
            set_channels(self.connection, path, {"notion": {}}, before="none")
        self.assertIn('{"drive":{}}', str(caught.exception))
        self.assertEqual(self._stored(path), '{"drive":{}}')
        set_channels(self.connection, path, None)
        with self.assertRaises(StaleItem):
            set_channels(self.connection, path, {"notion": {}}, before='{"drive":{}}')
        self.assertIsNone(self._stored(path))

    def test_a_before_in_another_spelling_of_the_same_value_matches(self):
        path = self._registered()
        set_channels(self.connection, path, self.VALUE)
        spelled = '{"notion": {"folder": "Example"}, "drive": {"folder": "Briefs/x"}}'
        self.assertEqual(set_channels(self.connection, path, None, before=spelled), (path, self.TEXT))

    def test_a_stored_value_the_validator_refuses_can_be_replaced(self):
        path = self._registered()
        self.connection.execute("UPDATE repo SET channels = '{\"slack\": {}}' WHERE path = ?", (path,))
        self.assertEqual(set_channels(self.connection, path, {"drive": {}}, before='{"slack":{}}'),
                         (path, '{"slack":{}}'))
        self.assertEqual(self._stored(path), '{"drive":{}}')

    def test_a_set_with_no_before_refuses_over_a_stored_value_it_cannot_read(self):
        """sd:4191 self-review: a stored value this build refuses may hold a
        key a newer build wrote. A set that never read it would replace it
        whole and lose the keys it does not name, so it refuses and writes
        nothing; `none` clears, and a set naming the value as `before` replaces."""
        path = self._registered()
        newer = '{"jira":{"project":"EXAMPLE"},"obsidian":{"folder":"Notes"},"slack":{}}'
        self.connection.execute("UPDATE repo SET channels = ? WHERE path = ?", (newer, path))
        with self.assertRaises(ChannelRefusal) as caught:
            set_channels(self.connection, path, {"drive": {}})
        self.assertIn("slack", str(caught.exception))
        self.assertIn("none", str(caught.exception))
        self.assertEqual(self._stored(path), newer)
        self.assertEqual(set_channels(self.connection, path, {"drive": {}}, before=newer), (path, newer))
        self.assertEqual(self._stored(path), '{"drive":{}}')

    def test_it_writes_while_a_restore_is_open(self):
        """Failure table, row "restore": the operator sets each repository's
        setting again before resolving the restore, so the writer does not refuse."""
        path = self._registered()
        self.connection.execute(
            "INSERT INTO state (kind, key, timestamp, body) VALUES ('restore', '2026-10-13', 't', '{}')")
        set_channels(self.connection, path, {"drive": {}})
        self.assertEqual(self._stored(path), '{"drive":{}}')


class TheChannelsVerb(RepoCase):
    """`sd db repo channels PATH [notion=.. drive=.. | none]`.

    No setting word prints the value, `none` clears it, and `channel=folder`
    words set it, `channel=` meaning the default folder. A read that fails
    exits 1 with the cause and never prints `none`.
    """

    def _registered(self) -> str:
        checkout = support.repository(self.checkouts / "one")
        return add(self.connection, checkout, home=self.home)

    def _run(self, *argv: str, database: Path | None = None) -> tuple[int, str, str]:
        import contextlib
        import io

        from sd_db.jobs import cli
        out, err = io.StringIO(), io.StringIO()
        target = database or self.root / "sd.db"
        with mock.patch.object(cli, "_open_for_write", lambda: connect(target)), \
                mock.patch.object(cli, "_home", lambda: self.home), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(["repo", "channels", *argv])
        return rc, out.getvalue(), err.getvalue()

    def _stored(self, path: str):
        return self.connection.execute("SELECT channels FROM repo WHERE path = ?", (path,)).fetchone()[0]

    def test_print_set_print_and_clear(self):
        path = self._registered()
        self.assertEqual(self._run(path), (0, "none\n", ""))
        rc, out, _ = self._run(path, "notion=Example", "drive=Research/Example")
        self.assertEqual(rc, 0)
        text = '{"drive":{"folder":"Research/Example"},"notion":{"folder":"Example"}}'
        self.assertIn(f"{path} channels none -> {text}", out)
        self.assertEqual(self._run(path), (0, f"{text}\n", ""))
        rc, out, _ = self._run(path, "notion=", "drive=")
        self.assertIn(f"channels {text} -> " + '{"drive":{},"notion":{}}', out)
        rc, out, _ = self._run(path, "none")
        self.assertEqual(rc, 0)
        self.assertIn('channels {"drive":{},"notion":{}} -> none', out)
        self.assertIsNone(self._stored(path))

    def test_a_feed_word_sets_the_repos_subscription(self):
        """sd:3980: `feed=URL` is the inbound subscription; a URL keeps its
        own `=` signs, and `feed=` with no URL refuses."""
        path = self._registered()
        rc, out, err = self._run(path, "feed=https://example.test/feed?a=b", "notion=")
        self.assertEqual(rc, 0, err)
        text = '{"feed":{"url":"https://example.test/feed?a=b"},"notion":{}}'
        self.assertEqual(self._stored(path), text)
        self.assertEqual(self._run(path), (0, f"{text}\n", ""))
        rc, out, err = self._run(path, "drive=")
        kept = '{"drive":{},"feed":{"url":"https://example.test/feed?a=b"}}'
        self.assertIn(f"channels {text} -> {kept}", out)
        text = kept
        rc, out, err = self._run(path, "feed=")
        self.assertEqual((rc, out), (1, ""))
        self.assertIn("feed", err)
        self.assertEqual(self._stored(path), text)

    def test_jira_and_github_words_set_the_issue_sources(self):
        """sd:3461: `jira=KEY github=owner/name`; an empty one refuses."""
        path = self._registered()
        rc, out, err = self._run(path, "jira=EXAMPLE", "github=example/project")
        self.assertEqual(rc, 0, err)
        text = '{"github":{"repo":"example/project"},"jira":{"project":"EXAMPLE"}}'
        self.assertIn(f"channels none -> {text}", out)
        for word in ("jira=", "github="):
            rc, out, err = self._run(path, word)
            self.assertEqual((rc, out), (1, ""))
            self.assertIn(word[:-1], err)
        self.assertEqual(self._stored(path), text)

    def test_an_email_word_sets_the_mail_alias_labels(self):
        """sd:4191: `email=board,committee` names the labels; `email=` and an
        address refuse naming `email` and change nothing."""
        path = self._registered()
        rc, out, err = self._run(path, "email=committee,board")
        self.assertEqual(rc, 0, err)
        text = '{"email":{"aliases":["board","committee"]}}'
        self.assertIn(f"channels none -> {text}", out)
        for word in ("email=", "email=a@example.test", "email=board,,committee", "email=board,board"):
            with self.subTest(word=word):
                rc, out, err = self._run(path, word)
                self.assertEqual((rc, out), (1, ""))
                self.assertIn("email", err)
                self.assertEqual(self._stored(path), text)

    def test_one_inbound_word_keeps_the_other_sources_and_prints_what_is_stored(self):
        """sd:3461 lane review: `feed=URL`, `jira=KEY` and `github=owner/name`
        each change one source; the others and the channels stay, and the
        verb prints them in `after`. `none` still clears all of it."""
        path = self._registered()
        rc, out, err = self._run(path, "feed=https://example.test/feed.xml", "jira=EXAMPLE",
                                 "github=example/project", "notion=")
        self.assertEqual(rc, 0, err)
        for word, key, value in (("feed=https://example.test/other.xml", "feed", {"url": "https://example.test/other.xml"}),
                                 ("jira=OTHER", "jira", {"project": "OTHER"}),
                                 ("github=example/other", "github", {"repo": "example/other"})):
            with self.subTest(word=word):
                before = json.loads(self._stored(path))
                rc, out, err = self._run(path, word)
                self.assertEqual(rc, 0, err)
                after = {**before, key: value}
                self.assertEqual(json.loads(self._stored(path)), after)
                self.assertIn(" -> " + json.dumps(after, sort_keys=True, separators=(",", ":")), out)
        rc, out, _ = self._run(path, "none")
        self.assertEqual(rc, 0)
        self.assertIsNone(self._stored(path))

    def test_a_change_names_the_render_that_publishes_it(self):
        """Failure table, row "set: the change takes effect"."""
        path = self._registered()
        for words in (["drive="], ["none"]):
            with self.subTest(words=words):
                rc, out, _ = self._run(path, *words)
                self.assertEqual(rc, 0)
                self.assertIn("sd-research-kit render", out)
                self.assertIn("next commit", out)

    def test_the_off_word_turns_both_channels_off_and_keeps_the_feed(self):
        """Lead review of sd:11255: `off` stores no outward channel, which is
        not `none`, the defaults; inbound keys stay, and off beside a channel refuses."""
        path = self._registered()
        rc, out, err = self._run(path, "feed=https://example.test/feed.xml", "drive=")
        self.assertEqual(rc, 0, err)
        rc, out, err = self._run(path, "off")
        self.assertEqual(rc, 0, err)
        stored = '{"feed":{"url":"https://example.test/feed.xml"},"off":{}}'
        self.assertEqual(self._stored(path), stored)
        self.assertIn(f"-> {stored}", out)
        for words in (["off", "drive="], ["off", "off"]):
            with self.subTest(words=words):
                rc, out, err = self._run(path, *words)
                self.assertEqual(rc, 1, out + err)
                self.assertIn("off", err)
                self.assertEqual(self._stored(path), stored)

    def test_an_obsidian_word_refuses_as_retired_and_changes_nothing(self):
        """Lead review of sd:11255: the vault copy is gone, so `obsidian=`
        refuses by name with the reason; a stored obsidian still prints."""
        path = self._registered()
        self._run(path, "drive=")
        for words in (["obsidian=Briefs/x"], ["obsidian="], ["obsidian=", "drive="]):
            with self.subTest(words=words):
                rc, out, err = self._run(path, *words)
                self.assertEqual(rc, 1, out + err)
                self.assertIn("obsidian", err)
                self.assertIn("retired", err)
                self.assertIn("Documents", err)
                self.assertEqual(self._stored(path), '{"drive":{}}')
        stored = '{"obsidian":{"folder":"Briefs/x"}}'
        self.connection.execute("UPDATE repo SET channels = ? WHERE path = ?", (stored, path))
        self.connection.commit()
        self.assertEqual(self._run(path), (0, f"{stored}\n", ""))

    def test_a_refused_value_names_the_channel_and_changes_nothing(self):
        path = self._registered()
        self._run(path, "drive=")
        for words, named in ((["notion=A/B"], "notion"), (["slack=x"], "slack"), (["obsidian=/abs"], "obsidian"),
                             (["drive"], "drive"), (["drive=", "drive=x"], "drive"), (["none", "drive="], "none"),
                             (["--force"], "--force")):
            with self.subTest(words=words):
                rc, out, err = self._run(path, *words)
                self.assertEqual(rc, 1, out + err)
                self.assertIn(named, err)
                self.assertEqual(out, "")
                self.assertEqual(self._stored(path), '{"drive":{}}')

    def test_a_read_during_an_open_restore_exits_1_and_a_write_still_works(self):
        """Review of b96428745: a drain reads the setting through this verb, so
        an open restore, whose row may be older than the operator's last edit,
        holds the read as it holds the render, and never prints a value.
        Setting it again is the restore's recovery, so a write still works."""
        path = self._registered()
        self._run(path, "drive=")
        self.connection.execute(
            "INSERT INTO state (kind, key, timestamp, body) VALUES ('restore', '2026-10-13', 't', '{}')")
        rc, out, err = self._run(path)
        self.assertEqual((rc, out), (1, ""))
        self.assertIn("a restore is unresolved", err)
        self.assertEqual(self._run(path, "notion=")[0], 0)
        self.assertEqual(self._stored(path), '{"notion":{}}')

    def test_an_unregistered_path_or_a_bare_name_exits_1_and_prints_no_none(self):
        """sd:11879: a read of a path no row holds exits 1 and prints no
        `none`. A drain reads `none` as "no restriction", so a name such as
        a registered checkout's basename, which resolves against the working
        directory, must not answer `none` past the row's setting."""
        checkout = support.repository(self.checkouts / "two")
        rc, out, err = self._run(str(checkout), "drive=")
        self.assertEqual((rc, out), (1, ""))
        self.assertIn("not a registered repository", err)
        self.assertEqual(registered(self.connection), [])
        rc, out, err = self._run(str(checkout))
        self.assertEqual((rc, out), (1, ""))
        self.assertIn("not a registered repository", err)
        path = self._registered()
        self._run(path, "off")
        rc, out, err = self._run(Path(path).name)
        self.assertEqual((rc, out), (1, ""))
        self.assertIn("not a registered repository", err)

    def test_a_stored_value_the_validator_refuses_exits_1_and_prints_no_none(self):
        """Failure table, row "drain: read the setting"."""
        path = self._registered()
        self.connection.execute("UPDATE repo SET channels = '{\"slack\": {}}' WHERE path = ?", (path,))
        rc, out, err = self._run(path)
        self.assertEqual((rc, out), (1, ""))
        self.assertIn("slack", err)
        self.assertNotIn("none", out + err)


class TheClonesWriter(RepoCase):
    """sd:4043. `repo.clone_profiles`: the machine kinds `repo-sync` clones a
    repository on, one spelling per set (design sd:3983)."""

    def _registered(self) -> str:
        checkout = support.repository(self.checkouts / "one")
        return add(self.connection, checkout, home=self.home)

    def _value(self, path: str):
        return self.connection.execute("SELECT clone_profiles FROM repo WHERE path = ?", (path,)).fetchone()[0]

    def test_a_set_none_plus_and_minus_each_write_the_one_spelling(self):
        path = self._registered()
        for words, before, after in (("work,personal", "none", "personal,work"), ("+terra", "personal,work",
                                     "personal,work,terra"), ("-work", "personal,work,terra", "personal,terra"),
                                     ("+terra", "personal,terra", "personal,terra"), ("none", "personal,terra",
                                     "none"), ("-work", "none", "none"), ("work", "none", "work")):
            with self.subTest(words=words):
                self.assertEqual(set_clones(self.connection, path, words), (path, before, after))
        self.assertEqual(self._value(path), "work")

    def test_a_word_outside_the_profiles_is_refused_in_a_sentence_and_writes_nothing(self):
        path = self._registered()
        set_clones(self.connection, path, "personal")
        for words in ("laptop", "personal,personal", "", "+laptop", "+", "personal,", "none,work"):
            with self.subTest(words=words), self.assertRaises(RepoRefusal) as caught:
                set_clones(self.connection, path, words)
            self.assertIn("personal, work, terra", str(caught.exception))
        self.assertEqual(self._value(path), "personal")

    def test_it_changes_no_other_field_and_refuses_an_unregistered_path(self):
        path = self._registered()
        before = dict(self.connection.execute("SELECT * FROM repo WHERE path = ?", (path,)).fetchone())
        set_clones(self.connection, path, "+work")
        after = dict(self.connection.execute("SELECT * FROM repo WHERE path = ?", (path,)).fetchone())
        self.assertEqual({key for key in before if before[key] != after[key]} - {"updated_at"}, {"clone_profiles"})
        checkout = support.repository(self.checkouts / "two")
        with self.assertRaises(RepoRefusal) as caught:
            set_clones(self.connection, checkout, "work")
        self.assertIn("not a registered repository", str(caught.exception))
        self.assertEqual(len(registered(self.connection)), 1)

    def test_two_writers_on_one_row_both_land(self):
        """Failure table, row "`repo clones PATH -P` beside a dashboard write".

        Each writer reads, waits, then writes. Without one transaction around
        the read and the write, the second write is computed from the first
        read and drops the first writer's profile.
        """
        import threading

        from sd_db import repos

        path = self._registered()
        set_clones(self.connection, path, "personal")
        real = repos.clone_profiles

        def slow(words, held):
            value = real(words, held)
            time.sleep(0.3)
            return value

        errors = []

        def write(words):
            connection = connect(self.root / "sd.db")
            try:
                set_clones(connection, path, words)
            except Exception as error:  # noqa: BLE001 - reported below
                errors.append(error)
            finally:
                connection.close()

        with mock.patch("sd_db.repos.clone_profiles", slow):
            threads = [threading.Thread(target=write, args=(words,)) for words in ("+work", "+terra")]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(30)
        self.assertEqual(errors, [])
        self.assertEqual(self._value(path), "personal,work,terra")


class TheDependabotWriter(RepoCase):
    """sd:4043. `repo.dependabot`: the sweep's list outside its owner rule (design sd:3984)."""

    def test_it_sets_the_flag_names_what_it_replaced_and_refuses_in_a_sentence(self):
        checkout = support.repository(self.checkouts / "one")
        path = add(self.connection, checkout, home=self.home)
        self.assertEqual(set_dependabot(self.connection, path, "yes"), (path, "no"))
        self.assertEqual(set_dependabot(self.connection, path, "yes"), (path, "yes"))
        for value in ("true", "1", ""):
            with self.subTest(value=value), self.assertRaises(RepoRefusal) as caught:
                set_dependabot(self.connection, path, value)
            self.assertIn("yes or no", str(caught.exception))
        self.assertEqual(self.connection.execute("SELECT dependabot FROM repo").fetchone()[0], 1)
        self.assertEqual(set_dependabot(self.connection, path, "no"), (path, "yes"))
        with self.assertRaises(RepoRefusal):
            set_dependabot(self.connection, support.repository(self.checkouts / "two"), "yes")


class TheGithubIssuesSetting(RepoCase):
    """sd:4827, pack sd:6849. `policy.issues`: third-party GitHub issues, off, read or ask per repo.

    The writer mirrors `set_runner_merge` and keeps the policy's other keys;
    the reader answers off for no row and no key.
    """

    def _registered(self) -> str:
        return add(self.connection, support.repository(self.checkouts / "one"), home=self.home)

    def _value(self, path: str):
        return (declarations(self.connection, path) or {}).get("policy")

    def test_it_sets_the_key_names_what_it_replaced_and_the_reader_follows(self):
        path = self._registered()
        self.assertIsNone(self._value(path))
        self.assertEqual(issues_policy(self.connection, path), "off")
        self.assertEqual(set_github_issues(self.connection, path, "ask"), (path, "off"))
        self.assertEqual(self._value(path), {"issues": "ask"})
        self.assertEqual(issues_policy(self.connection, path), "ask")
        self.assertEqual(issues_policy(self.connection, paths.expand(path)), "ask")
        self.assertEqual(set_github_issues(self.connection, path, "read"), (path, "ask"))
        self.assertEqual(set_github_issues(self.connection, path, "off"), (path, "read"))
        self.assertEqual(issues_policy(self.connection, path), "off")
        self.assertEqual(declarations(self.connection, path), {})

    def test_file_is_a_word_and_the_collector_sweeps_its_repository(self):
        """Pack sd:15778: `file` turns the forge issue loop on; the collector sweeps the repository as it does a
        `read` or `ask` one, since the loop files what the sweep stored."""
        from sd_db.repos import intake_repos

        path = self._registered()
        self.connection.execute("UPDATE repo SET remote = 'https://github.com/example-org/one' WHERE path = ?", (path,))
        self.assertEqual(set_github_issues(self.connection, path, "file"), (path, "off"))
        self.assertEqual(issues_policy(self.connection, path), "file")
        self.assertEqual(intake_repos(self.connection), {path: "example-org/one"})
        self.assertEqual(set_github_issues(self.connection, path, "read"), (path, "file"))

    def test_one_predicate_says_which_words_grant_what_ask_grants(self):
        """Pack sd:15778 review: the issue guard and File issue read `issues_ask`, never a word of their own."""
        from sd_db.repos import issues_ask

        path = self._registered()
        self.assertFalse(issues_ask(self.connection, path))
        for word, grants in (("read", False), ("ask", True), ("file", True), ("off", False)):
            with self.subTest(word=word):
                set_github_issues(self.connection, path, word)
                self.assertEqual(issues_ask(self.connection, path), grants)
        root = Path(__file__).resolve().parents[2]
        for reader in ("bin/sd-issue-guard", "dashboard/sd_dashboard/issue_filing.py"):
            with self.subTest(reader=reader):
                text = (root / reader).read_text(encoding="utf-8")
                self.assertIn("issues_ask(", text)
                self.assertNotRegex(text, r"issues_policy\([^)]*\)\s*(==|!=|in|not in)\s")

    def test_it_keeps_the_other_policy_keys_and_declarations(self):
        path = self._registered()
        set_declaration(self.connection, path, "policy", {"mode": "org"})
        set_declaration(self.connection, path, "review", {"default_tier": "cheap"})
        set_github_issues(self.connection, path, "read")
        self.assertEqual(declarations(self.connection, path),
                         {"policy": {"mode": "org", "issues": "read"}, "review": {"default_tier": "cheap"}})
        set_github_issues(self.connection, path, "off")
        self.assertEqual(declarations(self.connection, path),
                         {"policy": {"mode": "org"}, "review": {"default_tier": "cheap"}})

    def test_every_word_but_off_read_and_ask_is_refused_and_writes_nothing(self):
        """Property over edge inputs: case, padding, the retired words, auto,
        empty, control and non-ASCII text, and a seeded spread of random strings."""
        import random

        path = self._registered()
        set_github_issues(self.connection, path, "ask")
        words = ["on", "On", "ASK", "Read", " ask", "ask ", "ask\n", "\task", "yes", "no", "true", "false",
                 "1", "0", "", " ", "a", "askk", "rea", "off,ask", "auto", "manual", "\x00", "ásk", "ａｓｋ"]
        draw = random.Random(4827)
        alphabet = "askreadofASK \t\n\x00-_,1é"
        words += ["".join(draw.choice(alphabet) for _ in range(draw.randrange(0, 6))) for _ in range(300)]
        for word in (word for word in words if word not in ISSUES):
            with self.subTest(word=word), self.assertRaises(RepoRefusal) as caught:
                set_github_issues(self.connection, path, word)
            self.assertIn("off, read, ask", str(caught.exception))
        self.assertEqual(self._value(path), {"issues": "ask"})

    def test_an_unregistered_path_is_refused_on_write_and_reads_off(self):
        self._registered()
        stranger = support.repository(self.checkouts / "two")
        for where in (stranger, self.checkouts / "absent", self.root):
            with self.subTest(where=where):
                with self.assertRaises(RepoRefusal) as caught:
                    set_github_issues(self.connection, where, "ask")
                self.assertIn("not a registered repository", str(caught.exception))
                self.assertEqual(issues_policy(self.connection, where), "off")
        self.assertEqual(len(registered(self.connection)), 1)


class TheJiraProjectSetting(RepoCase):
    """sd:5103. `repo.jira_project`: the Jira project a repository files issues in, or NULL for off.

    The writer mirrors `set_github_issues`: a key or `off`, and a path no row
    holds is refused. The reader answers None for no row and for off, and
    raises on a store without the column rather than reading it as off.
    """

    def _registered(self) -> str:
        return add(self.connection, support.repository(self.checkouts / "one"), home=self.home)

    def _value(self, path: str):
        return self.connection.execute("SELECT jira_project FROM repo WHERE path = ?", (path,)).fetchone()[0]

    def test_it_sets_the_key_names_what_it_replaced_and_off_clears_it(self):
        path = self._registered()
        self.assertIsNone(self._value(path))
        self.assertIsNone(jira_project(self.connection, path))
        self.assertEqual(set_jira_project(self.connection, path, "EXAMPLE"), (path, "off"))
        self.assertEqual(self._value(path), "EXAMPLE")
        self.assertEqual(jira_project(self.connection, path), "EXAMPLE")
        self.assertEqual(jira_project(self.connection, paths.expand(path)), "EXAMPLE")
        self.assertEqual(set_jira_project(self.connection, path, "OPS_2"), (path, "EXAMPLE"))
        self.assertEqual(set_jira_project(self.connection, path, "off"), (path, "OPS_2"))
        self.assertIsNone(self._value(path))
        self.assertIsNone(jira_project(self.connection, path))

    def test_it_changes_no_other_field_on_the_row(self):
        path = self._registered()
        before = dict(self.connection.execute("SELECT * FROM repo WHERE path = ?", (path,)).fetchone())
        set_jira_project(self.connection, path, "EXAMPLE")
        after = dict(self.connection.execute("SELECT * FROM repo WHERE path = ?", (path,)).fetchone())
        self.assertEqual({key for key in before if before[key] != after[key]} - {"updated_at"}, {"jira_project"})

    def test_every_value_but_a_key_or_off_is_refused_and_writes_nothing(self):
        """Property over edge inputs: case, padding, a leading digit, punctuation,
        control and non-ASCII text, an over-long key, and a seeded random spread."""
        import random

        path = self._registered()
        set_jira_project(self.connection, path, "EXAMPLE")
        values = ["example", "Example", " EXAMPLE", "EXAMPLE ", "EXAMPLE\n", "E", "1ABC", "_ABC", "AB-1", "AB C",
                  "OFF", "Off", "none", "", " ", "\x00", "ÉTÉ", "ＡＢＣ", "A" * 256, "AB/CD", "AB.CD"]
        draw = random.Random(5103)
        alphabet = "ABz9_ -\t\n\x00é"
        values += ["".join(draw.choice(alphabet) for _ in range(draw.randrange(0, 6))) for _ in range(300)]
        accepted = re.compile(r"[A-Z][A-Z0-9_]{1,254}")
        for value in (value for value in values if value != "off" and not accepted.fullmatch(value)):
            with self.subTest(value=value), self.assertRaises(RepoRefusal) as caught:
                set_jira_project(self.connection, path, value)
            self.assertIn("a Jira project key", str(caught.exception))
        self.assertEqual(self._value(path), "EXAMPLE")

    def test_an_unregistered_path_is_refused_on_write_and_reads_off(self):
        self._registered()
        stranger = support.repository(self.checkouts / "two")
        for where in (stranger, self.checkouts / "absent", self.root):
            with self.subTest(where=where):
                with self.assertRaises(RepoRefusal) as caught:
                    set_jira_project(self.connection, where, "EXAMPLE")
                self.assertIn("not a registered repository", str(caught.exception))
                self.assertIsNone(jira_project(self.connection, where))
        self.assertEqual(len(registered(self.connection)), 1)


class TheDeclarationsSetting(RepoCase):
    """sd:5109. `repo.declarations`: the objects `.github/sd-<kind>.json` held, keyed by kind.

    The writer checks the kind and the shape, keeps the other kinds, and
    refuses a path no row holds. The reader answers `{}` for none, None for no
    row, and raises on a store before 37 or a column that does not read.
    """

    def _registered(self) -> str:
        return add(self.connection, support.repository(self.checkouts / "one"), home=self.home)

    def _value(self, path: str):
        return self.connection.execute("SELECT declarations FROM repo WHERE path = ?", (path,)).fetchone()[0]

    def test_it_sets_one_kind_keeps_the_others_and_none_removes_it(self):
        path = self._registered()
        self.assertEqual(declarations(self.connection, path), {})
        review = {"severity_floor": "high"}
        status: dict[str, list[str]] = {"accepted_gaps": []}
        self.assertEqual(set_declaration(self.connection, path, "review", review), (path, None))
        self.assertEqual(set_declaration(self.connection, path, "status", status), (path, None))
        self.assertEqual(declarations(self.connection, paths.expand(path)), {"review": review, "status": status})
        self.assertEqual(set_declaration(self.connection, path, "review", {"large_change_lines": 5}), (path, review))
        self.assertEqual(set_declaration(self.connection, path, "review", None), (path, {"large_change_lines": 5}))
        self.assertEqual(declarations(self.connection, path), {"status": status})
        set_declaration(self.connection, path, "status", None)
        self.assertIsNone(self._value(path))

    def test_an_experiment_is_a_kind(self):
        """sd:5302. A research repository's Notion experiment; `bin/sd db` checks the object's fields."""
        path = self._registered()
        value = {"page": "0123456789abcdef0123456789abcdef", "data_source": "0123456789abcdef0123456789abcdef"}
        self.assertEqual(set_declaration(self.connection, path, "experiment", value), (path, None))
        self.assertEqual(declarations(self.connection, path), {"experiment": value})

    def test_the_writer_refuses_an_experiment_its_reader_cannot_read(self):
        """sd:5302. The dashboard writes through `set_declaration`, not `bin/sd db`, so the library checks the shape."""
        from sd_db import repos

        path = self._registered()
        good = {"page": "0123456789abcdef0123456789abcdef", "data_source": "0123456789abcdef0123456789abcdef",
                "url": "https://www.notion.so/Experiment-0123456789abcdef0123456789abcdef", "title": "An experiment"}
        self.assertEqual(repos.experiment_problems(good), [])
        set_declaration(self.connection, path, "experiment", good)
        held = self._value(path)
        for value in ({"page": "x", "data_source": good["data_source"]}, {"page": good["page"]},
                      {**good, "decks": []}, {**good, "url": "http://example.test/x"}, {**good, "url": ""},
                      {**good, "title": float("nan")}):
            with self.subTest(value=value), self.assertRaises(RepoRefusal) as caught:
                set_declaration(self.connection, path, "experiment", value)
            self.assertIn("the experiment declaration", str(caught.exception))
        self.assertEqual(self._value(path), held)

    def test_writing_the_same_value_again_changes_nothing_but_the_time(self):
        """The lead's move is re-runnable: a second identical write is a no-op."""
        path = self._registered()
        set_declaration(self.connection, path, "gate_reuse", {"key": "tree"})
        first = self._value(path)
        set_declaration(self.connection, path, "gate_reuse", {"key": "tree"})
        self.assertEqual(self._value(path), first)

    def test_it_changes_no_other_field_on_the_row(self):
        path = self._registered()
        before = dict(self.connection.execute("SELECT * FROM repo WHERE path = ?", (path,)).fetchone())
        set_declaration(self.connection, path, "review", {})
        after = dict(self.connection.execute("SELECT * FROM repo WHERE path = ?", (path,)).fetchone())
        self.assertEqual({key for key in before if before[key] != after[key]} - {"updated_at"}, {"declarations"})

    def test_every_kind_or_value_outside_the_shape_is_refused_and_writes_nothing(self):
        """Property over extreme inputs: unknown and empty kinds, every non-object type,
        deep nesting, NaN, an oversized object and a seeded random spread of values."""
        import random

        path = self._registered()
        set_declaration(self.connection, path, "review", {"kept": True})
        held = self._value(path)
        nested: object = {}
        for _ in range(100000):
            nested = {"a": nested}
        cases: list[tuple[str, Any]] = [("", {}), ("Review", {}), ("reviews", {}), ("review ", {}), ("\x00", {}), ("é", {})]
        wrong: tuple[object, ...] = ([], "", "{}", 0, 1.5, True, False, [{}], ("t",))
        cases += [("review", value) for value in wrong]
        cases += [("check_scope", {"x": float("nan")}), ("status", nested),
                  ("status", {"x": "y" * (DECLARATION_BYTES + 1)}), ("status", {"x": object()})]
        draw = random.Random(5109)
        for _ in range(200):
            kind = "".join(draw.choice("reviwgat_suc") for _ in range(draw.randrange(0, 12)))
            if kind not in DECLARATION_KINDS:
                cases.append((kind, {"k": draw.random()}))
        for kind, value in cases:
            with self.subTest(kind=kind, value=type(value).__name__), self.assertRaises(RepoRefusal):
                set_declaration(self.connection, path, kind, value)
        self.assertEqual(self._value(path), held)

    def test_an_unregistered_path_is_refused_on_write_and_reads_none(self):
        self._registered()
        stranger = support.repository(self.checkouts / "two")
        for where in (stranger, self.checkouts / "absent", self.root):
            with self.subTest(where=where):
                with self.assertRaises(RepoRefusal) as caught:
                    set_declaration(self.connection, where, "review", {})
                self.assertIn("not a registered repository", str(caught.exception))
                self.assertIsNone(declarations(self.connection, where))

    def test_a_column_that_does_not_read_raises_and_never_reads_as_none(self):
        path = self._registered()
        self.connection.execute("UPDATE repo SET declarations = '{\"a\": 1}' WHERE path = ?", (path,))
        with self.assertRaises(sqlite3.IntegrityError):
            self.connection.execute("UPDATE repo SET declarations = '[1]' WHERE path = ?", (path,))
        self.connection.execute("PRAGMA ignore_check_constraints = 1")
        self.connection.execute("UPDATE repo SET declarations = '[1]' WHERE path = ?", (path,))
        with self.assertRaises(SdDbError):
            declarations(self.connection, path)


class TheIntake(RepoCase):
    """sd:4880. A repository with `policy.issues` read or ask lists its open third-party
    issues that no sd item carries yet, for Today's intake (sd:4840)."""

    def _on(self, name: str, remote: str | None, *, on: bool = True) -> str:
        path = add(self.connection, support.repository(self.checkouts / name), home=self.home)
        upsert_repo(self.connection, path, remote=remote)
        set_github_issues(self.connection, path, "ask" if on else "off")
        return path

    def _shadow(self, rows):
        for number, (tracker, repo, url, kind, state, reason) in enumerate(rows, start=1):
            self.connection.execute(
                "INSERT INTO shadow (tracker, repo, url, number, kind, title, state, author, reason, first_seen, "
                "last_seen) VALUES (?, ?, ?, ?, ?, ?, ?, 'octocat', ?, 't1', ?)",
                (tracker, repo, url, number, kind, f"issue {number}", state, reason, f"t{number:02d}"))

    def _ref(self, ref: str) -> None:
        from sd_db.workflow import capture_task
        from sd_db.writes import set_item_fields

        item = capture_task(self.connection, title=f"mapped {ref}", who="test")["item"]["id"]
        set_item_fields(self.connection, item, source="task-ref", external_id=ref)

    def test_only_on_repositories_with_a_github_remote_are_intake_repositories(self):
        on = self._on("one", "git@github.com:Example/Project.git")
        self._on("two", "https://github.com/example/off", on=False)
        self._on("three", "https://example.test/example/elsewhere.git")
        self._on("four", None)
        read = self._on("five", "https://github.com/example/read")
        set_github_issues(self.connection, read, "read")
        self.assertEqual(intake_repos(self.connection), {read: "example/read", on: "Example/Project"})

    def test_it_lists_open_third_party_issues_no_item_carries(self):
        """Filed (the operator's own), closed, pull, other repository, other
        tracker and mapped rows stay out; a watched, an assigned and an unknown
        row are third-party or may be. A ref for the same number in another
        repository maps nothing here; a ref matches in any letter case."""
        path = self._on("one", "https://github.com/example/project")
        self._on("two", "https://github.com/example/off", on=False)
        self.assertEqual(intake_issues(self.connection), {})
        base = "https://github.com/example/project"
        self._shadow([("github", "Example/Project", f"{base}/issues/1", "issue", "open", "watched"),
                      ("github", "example/project", f"{base}/issues/2", "issue", "open", "filed"),
                      ("github", "example/project", f"{base}/issues/3", "issue", "open", "assigned"),
                      ("github", "example/project", f"{base}/issues/4", "issue", "open", None),
                      ("github", "example/project", f"{base}/issues/5", "issue", "closed", "watched"),
                      ("github", "example/project", f"{base}/pull/6", "pull", "open", "watched"),
                      ("github", "example/off", "https://github.com/example/off/issues/7", "issue", "open", "watched"),
                      ("jira", "example/project", "https://example.test/browse/EXAMPLE-8", "issue", "open", None),
                      ("github", "example/project", f"{base}/issues/9", "issue", "open", "watched"),
                      ("github", "example/project", f"{base}/issues/10", "issue", "open", "watched")])
        self.connection.execute("UPDATE shadow SET author = 'operator' WHERE reason = 'filed'")
        self._ref("github:EXAMPLE/project#9")
        self._ref("github:example/other#10")
        found = intake_issues(self.connection)
        self.assertEqual(list(found), [path])
        self.assertEqual([row["number"] for row in found[path]], [10, 4, 3, 1])
        self.assertEqual(set(found[path][0]),
                         {"tracker", "repo", "url", "number", "title", "state", "reason", "author", "last_seen"})

    def test_an_issue_the_operator_opened_is_not_intake_whatever_its_reason(self):
        """`assigned` outranks `filed`, and a row only the sweep saw has no
        reason, so the reason cannot say who opened an issue. The author can:
        the operator's login is the author of every `filed` row."""
        path = self._on("one", "https://github.com/example/project")
        base = "https://github.com/example/project"
        self._shadow([("github", "example/project", f"{base}/issues/1", "issue", "open", "assigned"),
                      ("github", "example/project", f"{base}/issues/2", "issue", "open", None),
                      ("github", "example/project", f"{base}/issues/3", "issue", "open", None),
                      ("github", "example/elsewhere", "https://github.com/example/elsewhere/issues/4", "issue",
                       "closed", "filed")])
        self.connection.execute("UPDATE shadow SET author = 'Operator' WHERE number IN (1, 2)")
        self.connection.execute("UPDATE shadow SET author = 'operator' WHERE number = 4")
        self.assertEqual([row["number"] for row in intake_issues(self.connection)[path]], [3])
        self.connection.execute("UPDATE shadow SET author = NULL WHERE number = 3")
        self.assertEqual([row["number"] for row in intake_issues(self.connection)[path]], [3])

    def test_a_repository_switched_off_drops_out(self):
        path = self._on("one", "https://github.com/example/project")
        self._shadow([("github", "example/project", "https://github.com/example/project/issues/1", "issue",
                       "open", "watched")])
        self.assertEqual(list(intake_issues(self.connection)), [path])
        set_github_issues(self.connection, path, "off")
        self.assertEqual(intake_issues(self.connection), {})

    def test_a_mine_scope_lists_only_the_issues_that_reach_the_operator(self):
        """pack sd:7672: `mine` keeps an assigned or watched row (a mention or a
        review request) and drops one only the open sweep saw, such as an issue
        someone else opened with no assignee or mention. `all`, the default,
        keeps them all, and another repository keeps its own scope. An issue
        the operator opened stays out under both (the test above)."""
        from sd_db import repos

        path = self._on("one", "https://github.com/example/project")
        other = self._on("two", "https://github.com/example/other")
        base = "https://github.com/example/project"
        self._shadow([("github", "example/project", f"{base}/issues/1", "issue", "open", "assigned"),
                      ("github", "example/project", f"{base}/issues/2", "issue", "open", "watched"),
                      ("github", "example/project", f"{base}/issues/3", "issue", "open", None),
                      ("github", "example/other", "https://github.com/example/other/issues/4", "issue", "open",
                       None)])
        everything = {path: [3, 2, 1], other: [4]}
        numbers = lambda: {key: [row["number"] for row in rows]  # noqa: E731
                           for key, rows in intake_issues(self.connection).items()}
        self.assertEqual(numbers(), everything)
        self.assertEqual(repos.set_issues_scope(self.connection, path, "mine"), (path, "all"))
        self.assertEqual(numbers(), {path: [2, 1], other: [4]})
        repos.set_issues_scope(self.connection, other, "mine")
        self.assertEqual(numbers(), {path: [2, 1]})
        self.assertEqual(repos.set_issues_scope(self.connection, path, "all"), (path, "mine"))
        self.assertEqual(numbers(), {path: [3, 2, 1]})


class TheIssuesScopeSetting(RepoCase):
    """pack sd:7672. `policy.issues_scope`: which intake issues a repository lists, all or mine.

    The writer mirrors `set_github_issues`: `all` is no key, the policy's
    other keys stay, a word outside the two and an unregistered path are
    refused. It governs what intake shows, never what agents may write.
    """

    def test_it_sets_the_key_keeps_the_others_and_the_reader_follows(self):
        from sd_db import repos

        path = add(self.connection, support.repository(self.checkouts / "one"), home=self.home)
        self.assertEqual(repos.issues_scope(self.connection, path), "all")
        set_github_issues(self.connection, path, "ask")
        self.assertEqual(repos.set_issues_scope(self.connection, path, "mine"), (path, "all"))
        self.assertEqual(declarations(self.connection, path), {"policy": {"issues": "ask", "issues_scope": "mine"}})
        self.assertEqual(repos.issues_scope(self.connection, paths.expand(path)), "mine")
        self.assertEqual(issues_policy(self.connection, path), "ask")
        set_github_issues(self.connection, path, "off")
        self.assertEqual(repos.issues_scope(self.connection, path), "mine")
        self.assertEqual(repos.set_issues_scope(self.connection, path, "all"), (path, "mine"))
        self.assertEqual(declarations(self.connection, path), {})

    def test_every_word_but_all_and_mine_is_refused_and_writes_nothing(self):
        from sd_db import repos

        path = add(self.connection, support.repository(self.checkouts / "one"), home=self.home)
        repos.set_issues_scope(self.connection, path, "mine")
        for word in ("", "Mine", "MINE", " mine", "mine\n", "ALL", "none", "off", "ask", "read", "\x00", "míne"):
            with self.subTest(word=word), self.assertRaises(RepoRefusal) as caught:
                repos.set_issues_scope(self.connection, path, word)
            self.assertIn("all, mine", str(caught.exception))
        self.assertEqual(repos.issues_scope(self.connection, path), "mine")
        stranger = support.repository(self.checkouts / "two")
        with self.assertRaises(RepoRefusal) as caught:
            repos.set_issues_scope(self.connection, stranger, "mine")
        self.assertIn("not a registered repository", str(caught.exception))
        self.assertEqual(repos.issues_scope(self.connection, stranger), "all")


class TheCloneLines(RepoCase):
    """sd:4043. `list --clones P` gives back `repo-sync`'s conf lines, whole or not at all."""

    def row(self, relative: str, remote: str | None, profiles: str | None) -> str:
        path = str(self.checkouts / relative)
        upsert_repo(self.connection, path, remote=remote)
        self.connection.execute("UPDATE repo SET clone_profiles = ? WHERE path = ?", (profiles, path))
        return path

    def test_each_row_on_the_profile_is_one_line_in_path_order(self):
        self.row("system", "git@github.com:example-org/system.git", "personal,work")
        self.row("ai/llama.cpp", "https://github.com/example-org/llama.cpp", "personal")
        self.row("example-org/pack", "ssh://git@github.com/example-org/pack", "work")
        self.row("other", "https://github.com/example-org/other", None)
        self.assertEqual(clone_lines(self.connection, "personal", root=self.checkouts),
                         ["ai example-org/llama.cpp", ". example-org/system"])
        self.assertEqual(clone_lines(self.connection, "work", root=self.checkouts),
                         ["example-org example-org/pack", ". example-org/system"])
        self.assertEqual(clone_lines(self.connection, "terra", root=self.checkouts), [])

    def test_a_row_that_is_not_a_conf_line_refuses_the_whole_list_naming_every_one(self):
        """Failure table, row "`list --clones P`: a row that is not a conf line"."""
        self.row("system", "git@github.com:example-org/system.git", "personal")
        bad = [self.row("a/b/deep", "https://github.com/example-org/deep", "personal"),
               self.row("local", "/srv/git/local.git", "personal"),
               self.row("none", None, "personal"),
               self.row("tools/renamed", "https://github.com/example-org/original", "personal")]
        outside = str(self.root / "elsewhere" / "x")
        upsert_repo(self.connection, outside, remote="https://github.com/example-org/x")
        self.connection.execute("UPDATE repo SET clone_profiles = 'personal' WHERE path = ?", (outside,))
        with self.assertRaises(RepoRefusal) as caught:
            clone_lines(self.connection, "personal", root=self.checkouts)
        for path in [*bad, outside]:
            self.assertIn(path, str(caught.exception))
        self.assertIn("5 row(s)", str(caught.exception))
        self.assertNotIn("/system ", str(caught.exception))

    def test_an_unknown_profile_is_refused(self):
        with self.assertRaises(RepoRefusal):
            clone_lines(self.connection, "laptop", root=self.checkouts)


class TheCloneSeed(RepoCase):
    """sd:4043. `seed --clones P` reads repo-sync's lists for P and only adds P to rows."""

    def setUp(self):
        super().setUp()
        self.config = self.root / "cfg"
        (self.config / "repo-sync").mkdir(parents=True)
        self.environ = {"SYSTEM_TOOLS_CONFIG": str(self.config), "REPO_SYNC_PROFILE": "personal"}
        for folder, origin in (("example-org/present", "https://github.com/example-org/present"),
                               ("example-org/listed", "git@github.com:example-org/listed.git"),
                               ("shared", "https://github.com/example-org/shared")):
            support.git(support.repository(self.checkouts / folder), "remote", "add", "origin", origin)
        # A row for a checkout this machine does not hold: another machine registered it.
        upsert_repo(self.connection, str((self.checkouts / "example-org" / "elsewhere").resolve()),
                    remote="https://github.com/example-org/elsewhere")
        self.listed = add(self.connection, self.checkouts / "example-org" / "listed",
                          remote="git@github.com:example-org/listed.git", home=self.home)
        self.connection.execute("UPDATE repo SET clone_profiles = 'terra' WHERE path = ?", (self.listed,))
        self.lists("repos.common.conf", ". example-org/shared\n")
        self.lists("repos.work.conf", "# work\nexample-org example-org/present\nexample-org example-org/listed\n"
                   "example-org example-org/elsewhere\nexample-org example-org/missing\n")
        self.lists("repos.personal.conf", "example-org example-org/listed\n")
        self.lists("repos.terra.conf", ". example-org/shared\n")

    def lists(self, name: str, text: str) -> None:
        (self.config / "repo-sync" / name).write_text(text, encoding="utf-8")

    def seed(self, profile: str = "work", connection=None):
        return seed_clones(connection or self.connection, profile, root=self.checkouts, environ=self.environ,
                           home=self.home)

    def state(self, connection=None):
        return sorted((Path(row["path"]).name, row["clone_profiles"]) for row in registered(connection or
                                                                                            self.connection))

    def test_it_registers_present_lines_adds_the_profile_and_names_the_line_it_cannot_place(self):
        result = self.seed()
        self.assertEqual(sorted(Path(path).name for path in result.registered), ["present", "shared"])
        self.assertEqual(sorted(Path(path).name for path in result.added), ["elsewhere", "listed", "present",
                                                                            "shared"])
        self.assertEqual(result.unplaced, ["example-org/missing"])
        # It only adds: the terra a row held stays beside work.
        self.assertEqual(self.state(), [("elsewhere", "work"), ("listed", "work,terra"), ("present", "work"),
                                        ("shared", "work")])

    def test_a_second_run_changes_nothing(self):
        self.seed()
        before = self.state()
        result = self.seed()
        self.assertEqual((result.registered, result.added, result.unplaced), ([], [], ["example-org/missing"]))
        self.assertEqual(len(result.held), 4)
        self.assertEqual(self.state(), before)

    def test_the_profile_is_the_argument_and_terra_reads_its_own_list_alone(self):
        """`REPO_SYNC_PROFILE` says personal here; the argument decides."""
        self.seed("terra")
        self.assertEqual(self.state(), [("elsewhere", None), ("listed", "terra"), ("shared", "terra")])

    def origin(self, folder: str, url: str | None) -> None:
        checkout = self.checkouts / "example-org" / folder
        support.git(checkout, "remote", "remove", "origin")
        if url is not None:
            support.git(checkout, "remote", "add", "origin", url)

    def test_a_line_whose_path_holds_another_repository_writes_nothing_and_names_both(self):
        """Failure table, rows "`seed --clones P`: the path holds another repository".

        The line names a repository; its path only says where `repo-sync` put
        it. A row's remote and a checkout's origin each name the repository
        at that path, and each must be the line's, or that line writes nothing.
        """
        self.connection.execute("UPDATE repo SET remote = 'https://github.com/new-owner/elsewhere' "
                                "WHERE path LIKE '%/elsewhere'")
        self.origin("present", "git@github.com:new-owner/present.git")
        self.origin("listed", "https://github.com/new-owner/listed")
        result = self.seed()
        self.assertEqual(len(result.mismatched), 3, result.mismatched)
        for slug, held in (("example-org/elsewhere", "https://github.com/new-owner/elsewhere"),
                           ("example-org/present", "git@github.com:new-owner/present.git"),
                           ("example-org/listed", "https://github.com/new-owner/listed")):
            named = next(line for line in result.mismatched if line.startswith(slug))
            self.assertIn(held, named)
        # The row the conf names by path keeps what it held; the new checkout gets no row; the line that agrees lands.
        self.assertEqual(self.state(), [("elsewhere", None), ("listed", "terra"), ("shared", "work")])
        self.assertEqual(result.unplaced, ["example-org/missing"])

    def test_a_checkout_with_no_origin_is_unknown_and_writes_nothing(self):
        """A probe that finds no origin cannot say which repository the path holds."""
        self.origin("present", None)
        result = self.seed()
        self.assertEqual([line.split(" ", 1)[0] for line in result.mismatched], ["example-org/present"])
        self.assertIn("no origin", result.mismatched[0])
        self.assertNotIn("present", [name for name, _ in self.state()])

    def test_an_agreeing_row_does_not_vouch_for_a_checkout_that_disagrees(self):
        """A plain `repo seed` can leave the conf's slug on a row; the checkout still decides."""
        self.origin("listed", "https://github.com/new-owner/listed")
        result = self.seed()
        self.assertEqual([line.split(" ", 1)[0] for line in result.mismatched], ["example-org/listed"])
        self.assertIn(("listed", "terra"), self.state())

    def test_a_run_stopped_at_any_line_is_finished_by_a_rerun(self):
        """Failure table, row "`seed --clones P`: stop after line k"."""
        from sd_db import repos

        def fresh(name):
            source, target = sqlite3.connect(self.root / "sd.db"), sqlite3.connect(self.root / name)
            source.backup(target)
            source.close()
            target.close()
            connection = connect(self.root / name)
            self.addCleanup(connection.close)
            return connection

        reference = fresh("clean.db")
        self.seed(connection=reference)
        real = repos.clone_profiles
        for stop in range(1, 5):
            with self.subTest(stop=stop):
                stopped = fresh(f"stopped-{stop}.db")
                calls: list[str] = []

                def failing(words, held, calls=calls, stop=stop):
                    calls.append(words)
                    if len(calls) == stop:
                        raise OSError("stopped")
                    return real(words, held)

                with mock.patch("sd_db.repos.clone_profiles", failing), self.assertRaises(OSError):
                    self.seed(connection=stopped)
                # Lines before `stop` stay committed; line `stop` left nothing, its new row included.
                # The placed lines in order: shared and present (no row yet), listed and elsewhere.
                held = [name for name, profiles in self.state(stopped) if profiles and "work" in profiles]
                self.assertEqual(len(held), stop - 1)
                self.assertEqual(len(self.state(stopped)), 2 + min(stop - 1, 2))
                self.seed(connection=stopped)
                self.assertEqual(self.state(stopped), self.state(reference))


class TheCloneVerbs(TheCloneSeed):
    """`sd db repo clones`, `dependabot`, `list --clones` and `seed --clones`, as the operator types them."""

    def run_verb(self, *argv: str) -> tuple[int, str, str]:
        import contextlib
        import io

        from sd_db.jobs import cli
        out, err = io.StringIO(), io.StringIO()
        environ = {**self.environ, "SD_REPO_ROOT": str(self.checkouts)}
        with mock.patch.object(cli, "_open_for_write", lambda: connect(self.root / "sd.db")), \
                mock.patch.object(cli, "_home", lambda: self.home), mock.patch.dict(os.environ, environ), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(["repo", *argv])
        return rc, out.getvalue(), err.getvalue()

    def test_seed_then_list_gives_the_lines_back_and_names_the_line_it_could_not_place(self):
        rc, out, err = self.run_verb("seed", "--clones", "work")
        self.assertEqual(rc, 1)
        self.assertIn("sd-db: work: registered 2, added to 4, already held by 0", out)
        self.assertIn("example-org/missing is not cloned here and has no row", err)
        rc, out, err = self.run_verb("list", "--clones", "work")
        self.assertEqual((rc, err), (0, ""))
        self.assertEqual(out.splitlines(), ["example-org example-org/elsewhere", "example-org example-org/listed",
                                            "example-org example-org/present", ". example-org/shared"])
        self.lists("repos.work.conf", "example-org example-org/present\n")
        self.assertEqual(self.run_verb("seed", "--clones", "work")[0], 0)

    def test_both_seeds_exit_1_and_name_a_line_whose_path_holds_another_repository(self):
        support.git(self.checkouts / "example-org" / "listed", "remote", "set-url", "origin",
                    "https://github.com/new-owner/listed")
        for argv in (("seed", "--clones", "work"), ("seed",)):
            with self.subTest(argv=argv):
                rc, _, err = self.run_verb(*argv)
                self.assertEqual(rc, 1)
                self.assertIn("example-org/listed", err)
                self.assertIn("https://github.com/new-owner/listed", err)

    def test_a_row_that_is_not_a_line_exits_1_and_prints_nothing(self):
        self.run_verb("seed", "--clones", "work")
        self.connection.execute("UPDATE repo SET remote = '/srv/git/x.git' WHERE path = ?", (self.listed,))
        rc, out, err = self.run_verb("list", "--clones", "work")
        self.assertEqual((rc, out), (1, ""))
        self.assertIn(self.listed, err)

    def test_clones_and_dependabot_print_before_and_after(self):
        rc, out, _ = self.run_verb("clones", self.listed, "+personal")
        self.assertEqual((rc, out), (0, f"sd-db: {self.listed} clone_profiles terra -> personal,terra\n"))
        rc, out, _ = self.run_verb("dependabot", self.listed, "yes")
        self.assertEqual((rc, out), (0, f"sd-db: {self.listed} dependabot no -> yes\n"))
        for argv in (("clones", self.listed), ("clones", self.listed, "laptop"), ("dependabot", self.listed),
                     ("dependabot", self.listed, "maybe"), ("list", "--clones"), ("list", "--clones", "laptop"),
                     ("seed", "--clones"), ("seed", "--clones", "work", "extra.conf")):
            with self.subTest(argv=argv):
                rc, out, err = self.run_verb(*argv)
                self.assertEqual((rc, out), (1, ""), err)
                self.assertTrue(err)

    def test_list_keeps_runner_merge_as_the_last_field(self):
        rc, out, _ = self.run_verb("list")
        self.assertEqual(rc, 0)
        for line in out.splitlines():
            self.assertTrue(line.endswith("  manual"), line)


class TheMergeAndCiPolicy(RepoCase):
    """pack sd:7366 slice 1. `runner_merge` and `ci` live in the policy as
    `merge` and `ci.provider`; every writer sets column and key in one
    statement, so the two agree until slice 2 drops the columns, and every
    reader reads the key, failing closed (`manual`, `github`) on anything
    else. Rulings: note #41768 (Q1 `merge: ask|auto`, Q2 declare carries
    both over)."""

    def _registered(self, name: str = "one") -> str:
        return add(self.connection, support.repository(self.checkouts / name), home=self.home)

    def _row(self, path: str) -> tuple:
        row = self.connection.execute(
            "SELECT runner_merge, ci, declarations FROM repo WHERE path = ?", (path,)).fetchone()
        return row[0], row[1], json.loads(row[2]) if row[2] else None

    def test_the_merge_writer_sets_column_and_key_together(self):
        from sd_db.repos import runner_merge
        path = self._registered()
        self.assertEqual(runner_merge(self.connection, path), "manual")
        self.assertEqual(set_runner_merge(self.connection, path, "auto"), (path, "manual"))
        self.assertEqual(self._row(path), ("auto", "github", {"policy": {"merge": "auto"}}))
        self.assertEqual(runner_merge(self.connection, path), "auto")
        self.assertEqual(set_runner_merge(self.connection, path, "manual"), (path, "auto"))
        self.assertEqual(self._row(path), ("manual", "github", None))
        self.assertIsNone(runner_merge(self.connection, str(self.checkouts / "absent")))

    def test_the_ci_writer_sets_column_and_provider_and_keeps_other_keys(self):
        path = self._registered()
        set_github_issues(self.connection, path, "read")
        self.assertEqual(set_ci(self.connection, path, "local"), (path, "github"))
        self.assertEqual(self._row(path), ("manual", "local", {"policy": {"issues": "read", "ci": {"provider": "local"}}}))
        self.assertEqual(repo_ci(self.connection, path), "local")
        self.assertEqual(set_ci(self.connection, path, "github"), (path, "local"))
        # sd:13474: `github` is written as itself, the declared opt-in that skips the local gate at prepare.
        self.assertEqual(self._row(path), ("manual", "github", {"policy": {"issues": "read", "ci": {"provider": "github"}}}))

    def test_the_ci_writer_refuses_a_row_whose_policy_declares_jenkins(self):
        path = self._registered()
        jenkins = {"provider": "jenkins", "url": "https://ci.example.test", "job": "x/PR-{pr}"}
        set_declaration(self.connection, path, "policy", {"ci": jenkins})
        self.assertEqual(repo_ci(self.connection, path), "jenkins")
        with self.assertRaises(RepoRefusal) as caught:
            set_ci(self.connection, path, "local")
        self.assertIn("jenkins", str(caught.exception))
        self.assertEqual(self._row(path), ("manual", "github", {"policy": {"ci": jenkins}}))

    def test_upsert_repo_writes_both_and_a_failed_statement_writes_neither(self):
        path = self._registered()
        upsert_repo(self.connection, path, runner_merge="auto", ci="local")
        self.assertEqual(self._row(path), ("auto", "local", {"policy": {"merge": "auto", "ci": {"provider": "local"}}}))
        self.connection.execute("CREATE TEMP TRIGGER stuck BEFORE UPDATE ON repo "
                                "BEGIN SELECT RAISE(ABORT, 'stuck'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            upsert_repo(self.connection, path, runner_merge="manual", ci="github")
        self.connection.execute("DROP TRIGGER stuck")
        self.assertEqual(self._row(path), ("auto", "local", {"policy": {"merge": "auto", "ci": {"provider": "local"}}}))

    def test_merge_auto_is_refused_on_an_org_or_external_row(self):
        path = self._registered()
        for mode in ("org", "external"):
            set_declaration(self.connection, path, "policy", {"mode": mode})
            with self.subTest(mode=mode), self.assertRaises(RepoRefusal) as caught:
                set_runner_merge(self.connection, path, "auto")
            self.assertIn("managed", str(caught.exception))
            self.assertEqual(self._row(path)[0], "manual")

    def test_a_policy_declare_without_merge_or_ci_keeps_the_rows_values(self):
        """Failure table, row "S1 `repo declare policy`" (ruling Q2)."""
        path = self._registered()
        set_runner_merge(self.connection, path, "auto")
        set_ci(self.connection, path, "local")
        set_declaration(self.connection, path, "policy", {"issues": "read"})
        self.assertEqual(self._row(path), ("auto", "local", {"policy": {
            "issues": "read", "merge": "auto", "ci": {"provider": "local"}}}))
        set_declaration(self.connection, path, "policy", None)
        self.assertEqual(self._row(path), ("auto", "local", {"policy": {"merge": "auto", "ci": {"provider": "local"}}}))
        set_declaration(self.connection, path, "policy", {"merge": "ask", "ci": {"provider": "github"}})
        self.assertEqual(self._row(path), ("manual", "github", {"policy": {"merge": "ask", "ci": {"provider": "github"}}}))

    def test_a_carried_auto_onto_an_org_policy_is_refused_unwritten(self):
        path = self._registered()
        set_runner_merge(self.connection, path, "auto")
        with self.assertRaises(RepoRefusal) as caught:
            set_declaration(self.connection, path, "policy", {"mode": "org"})
        self.assertIn('"merge": "ask"', str(caught.exception))
        self.assertEqual(self._row(path), ("auto", "github", {"policy": {"merge": "auto"}}))
        set_declaration(self.connection, path, "policy", {"mode": "org", "merge": "ask"})
        self.assertEqual(self._row(path), ("manual", "github", {"policy": {"mode": "org", "merge": "ask"}}))

    def test_the_readers_fail_closed_on_every_odd_policy_and_sql_agrees(self):
        """Property: over missing keys, unknown values, an empty policy and
        nested junk, the Python and SQL readers give the same word, and
        `auto` or `local` only for exactly that string where it belongs."""
        from sd_db.writes import CI_SQL, MERGE_SQL, policy_ci, policy_merge
        values: list[Any] = [None, "", "auto", "AUTO", "ask", "local", "jenkins", "github", 0, 1, True, False, [], ["auto"],
                  {}, {"merge": "auto"}, {"provider": "local"}, 1e308, -0.0, "a" * 5000]
        shapes: list[Any] = [None, "{}", "[]", '"auto"', "1", "null"]
        for value in values:
            for where in ("merge", "mode", "ci", "provider", "policy"):
                held: Any
                if where == "policy":
                    held = {"policy": value}
                elif where == "provider":
                    held = {"policy": {"ci": {"provider": value}}}
                elif where == "mode":
                    held = {"policy": {"merge": "auto", "mode": value}}
                else:
                    held = {"policy": {where: value}}
                shapes.append(json.dumps(held))
        shapes.append(json.dumps({"policy": {"ci": {"provider": {"provider": "local"}}, "merge": {"merge": "auto"}}}))
        shapes.append("[" * 50 + "]" * 50)
        for text in shapes:
            with self.subTest(text=str(text)[:80]):
                merge, ci = policy_merge(text), policy_ci(text)
                read: Any = json.loads(text) if text else None
                found: Any = read.get("policy") if isinstance(read, dict) else None
                policy: dict[str, Any] = found if isinstance(found, dict) else {}
                block: dict[str, Any] = policy["ci"] if isinstance(policy.get("ci"), dict) else {}
                self.assertEqual(merge, "auto" if policy.get("merge") == "auto" and policy.get("mode") in (None, "managed")
                                 else "manual")
                self.assertEqual(ci, block.get("provider") if block.get("provider") in ("local", "jenkins") else "github")
                sql = self.connection.execute(f"SELECT {MERGE_SQL.format(t='x')}, {CI_SQL.format(t='x')} "
                                              "FROM (SELECT ? AS declarations) AS x", (text,)).fetchone()
                self.assertEqual(tuple(sql), (merge, "local" if ci == "local" else "github"))


class TheOwnerPreset(RepoCase):
    """sd:12018: the library's own policy readers take the owner preset
    (`policy.owner.<owner>`, sd:11308) under the row's policy, so a preset
    of issues, issues_scope, merge_method or runtime_data reads the same
    in the library as through `sd_lib.repo_declaration`."""

    def setUp(self):
        super().setUp()
        from sd_db.writes import set_setting

        self.set_setting = set_setting
        # sd:12932: resolved, as every library writer stores a path: macOS's
        # `/var/folders` temp dir is a symlink, and the readers resolve.
        self.path = str((self.checkouts / "one").resolve())
        upsert_repo(self.connection, self.path, remote="git@github.com:Example-Org/one.git")

    def preset(self, owner: str, value: Any) -> None:
        self.set_setting(self.connection, f"policy.owner.{owner}",
                         value if isinstance(value, str) else json.dumps(value))

    def test_the_readers_take_the_preset_and_the_row_wins_key_by_key(self):
        from sd_db import repos

        self.preset("example_org", {"issues": "read", "issues_scope": "mine",
                                    "merge_method": "rebase", "runtime_data": ["data/*"]})
        self.assertEqual((repos.issues_policy(self.connection, self.path),
                          repos.issues_scope(self.connection, self.path)), ("read", "mine"))
        self.assertEqual(repos.policy(self.connection, self.path)["runtime_data"], ["data/*"])
        set_github_issues(self.connection, self.path, "ask")
        self.assertEqual(repos.issues_policy(self.connection, self.path), "ask")
        self.assertEqual(declarations(self.connection, self.path), {"policy": {"issues": "ask"}})

    def test_intake_takes_a_repository_whose_preset_reads_its_issues(self):
        """sd:12018 review: intake read `policy.issues` from the row's JSON, so a preset of
        `issues: read` left the repository out of issue sync and intake."""
        from sd_db import repos

        self.assertEqual(repos.intake_repos(self.connection), {})
        self.preset("example_org", {"issues": "read"})
        self.assertEqual(repos.intake_repos(self.connection), {self.path: "Example-Org/one"})

    def test_the_default_word_turns_a_repository_off_under_a_preset(self):
        """sd:12018 review round 3: `github-issues off` removed the row's key, so the preset's
        `read` stayed in force. The default is written as a key under a preset that says
        otherwise, and `before` is the word in force."""
        from sd_db import repos

        self.preset("example_org", {"issues": "read", "issues_scope": "mine"})
        self.assertEqual(set_github_issues(self.connection, self.path, "off"), (self.path, "read"))
        self.assertEqual((repos.issues_policy(self.connection, self.path), repos.intake_repos(self.connection)),
                         ("off", {}))
        self.assertEqual(repos.set_issues_scope(self.connection, self.path, "all"), (self.path, "mine"))
        self.assertEqual(repos.issues_scope(self.connection, self.path), "all")
        self.assertEqual(declarations(self.connection, self.path),
                         {"policy": {"issues": "off", "issues_scope": "all"}})
        self.assertEqual(set_github_issues(self.connection, self.path, "read"), (self.path, "off"))
        self.assertEqual(repos.issues_policy(self.connection, self.path), "read")
        self.set_setting(self.connection, "policy.owner.example_org", None)
        self.assertEqual(set_github_issues(self.connection, self.path, "off"), (self.path, "read"))
        self.assertEqual(declarations(self.connection, self.path), {"policy": {"issues_scope": "all"}})

    def test_another_owner_no_remote_and_an_unreadable_preset(self):
        from sd_db import repos

        self.preset("other_org", {"issues": "read"})
        self.assertEqual(repos.issues_policy(self.connection, self.path), "off")
        bare = str((self.checkouts / "two").resolve())
        upsert_repo(self.connection, bare)
        self.assertEqual(repos.policy(self.connection, bare), {})
        self.assertEqual(repos.policy(self.connection, str(self.checkouts / "none")), {})
        for text in ("{not json", "[1]"):
            with self.subTest(text=text):
                self.preset("example_org", text)
                with self.assertRaises(SdDbError) as refused:
                    repos.issues_policy(self.connection, self.path)
                self.assertIn("policy.owner.example_org", str(refused.exception))
                # sd:12018 review: `repo declare` writes a row's declaration, never this setting row,
                # so the refusal names no command that cannot mend the preset.
                self.assertNotIn("repo declare", str(refused.exception))

    def test_the_key_is_spelled_as_the_policy_module_spells_it(self):
        from sd_db import repos

        sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "bin"))
        sys.path.insert(1, str(Path(__file__).resolve().parents[2] / "lib" / "sd_pack"))
        import sd_repo_policy  # type: ignore[import-not-found]  # bin/ is not a package

        for owner in ("Example-Org", "example", "1password", "", "a_b", "Ex.ample"):
            with self.subTest(owner=owner):
                self.assertEqual(repos.owner_key(owner), sd_repo_policy.owner_key(owner))


if __name__ == "__main__":
    unittest.main()
