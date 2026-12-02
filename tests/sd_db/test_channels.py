"""`sd_db.channels`: the one check on a repository's publish channels (sd:3462, design sd:3471).

The setting is a JSON object on the `repo` row. `validate` is the closed
vocabulary every write passes through; `repos.repo_channels` reads it back,
and a value it cannot read raises rather than reading as "no setting".
"""

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sd_db import connect
from sd_db import schema as schema_module
from sd_db.channels import ChannelRefusal, dumps, kept, outbound, validate
from sd_db.errors import SchemaTooOld
from sd_db.migrate import initialise, migrate
from sd_db.repos import RepoRefusal, repo_channels


class TheValidator(unittest.TestCase):
    def test_the_designs_example_passes_and_comes_back_the_same(self):
        value = {"notion": {"folder": "Example"}, "drive": {"folder": "Briefs/example-research"}}
        self.assertEqual(validate(value), value)

    def test_one_channel_with_its_default_folder_is_a_setting(self):
        self.assertEqual(validate({"drive": {}}), {"drive": {}})

    def test_a_refusal_is_a_repo_refusal(self):
        self.assertTrue(issubclass(ChannelRefusal, RepoRefusal))

    def test_a_value_that_is_not_an_object_refuses(self):
        for value in ([], "obsidian", None, 3, ["obsidian"]):
            with self.subTest(value=value), self.assertRaisesRegex(ChannelRefusal, "an object"):
                validate(value)

    def test_each_key_outside_the_vocabulary_refuses_by_name(self):
        for key in ("slack", "mail", "reddit", "Jira", "Obsidian", ""):
            with self.subTest(key=key), self.assertRaises(ChannelRefusal) as caught:
                validate({"drive": {}, key: {}})
            self.assertIn(repr(key), str(caught.exception))
            self.assertIn("notion or drive", str(caught.exception))

    def test_a_channel_that_is_not_an_object_refuses_naming_it(self):
        for value in ("Briefs/x", True, None, ["Briefs/x"]):
            with self.subTest(value=value), self.assertRaises(ChannelRefusal) as caught:
                validate({"drive": value})
            self.assertIn("drive", str(caught.exception))

    def test_a_key_inside_a_channel_other_than_folder_refuses_naming_both(self):
        # Ids stay per machine or per document: `space=`, `page=`, `file=`.
        for key in ("space", "page", "file", "id", "team"):
            with self.subTest(key=key), self.assertRaises(ChannelRefusal) as caught:
                validate({"notion": {"folder": "Example", key: "x"}})
            self.assertIn("notion", str(caught.exception))
            self.assertIn(repr(key), str(caught.exception))

    def test_a_folder_that_is_not_a_non_empty_string_refuses(self):
        for folder in ("", 3, None, ["a"], {"a": 1}):
            with self.subTest(folder=folder), self.assertRaises(ChannelRefusal) as caught:
                validate({"drive": {"folder": folder}})
            self.assertIn("drive", str(caught.exception))

    def test_a_relative_path_is_a_folder_for_drive(self):
        for channel in ("drive",):
            for folder in ("Briefs/x", "Research/Example", "Notes: 2026", "a b/c.d"):
                with self.subTest(channel=channel, folder=folder):
                    self.assertEqual(validate({channel: {"folder": folder}}), {channel: {"folder": folder}})

    def test_names_never_paths_out_ids_or_urls(self):
        refused = {
            "/Briefs/x": "leading /",
            "Briefs/../x": "..",
            "..": "..",
            "Briefs/./x": ".",
            "Briefs//x": "empty",
            "Briefs/x/": "empty",
            "Briefs/ /x": "empty",
            "Briefs\nx": "control",
            "Briefs\x7fx": "control",
            "Briefs‮x": "control",
            "https://example.test/x": "URL",
            "obsidian://open?vault=v": "URL",
        }
        for channel in ("drive", "notion"):
            for folder, reason in refused.items():
                with self.subTest(channel=channel, folder=folder), self.assertRaises(ChannelRefusal) as caught:
                    validate({channel: {"folder": folder}})
                self.assertIn(channel, str(caught.exception))
                self.assertIn(reason, str(caught.exception))

    def test_a_notion_folder_is_one_page_name_with_no_slash(self):
        self.assertEqual(validate({"notion": {"folder": "Example"}}), {"notion": {"folder": "Example"}})
        with self.assertRaises(ChannelRefusal) as caught:
            validate({"notion": {"folder": "A/B"}})
        self.assertIn("notion", str(caught.exception))
        self.assertIn("one page name", str(caught.exception))

    def test_a_notion_page_id_is_refused_as_a_folder_in_either_spelling(self):
        """Ids stay per machine or per document; a folder is a name (codex review, C1)."""
        for folder in ("12345678-1234-1234-1234-123456789abc", "12345678123412341234123456789ABC"):
            for channel in ("notion", "drive"):
                with self.subTest(channel=channel, folder=folder), self.assertRaises(ChannelRefusal) as caught:
                    validate({channel: {"folder": folder}})
                self.assertIn("an id", str(caught.exception))
        # A name that only holds hex digits among other words stays a name.
        self.assertEqual(validate({"notion": {"folder": "Q3 deadbeef"}}), {"notion": {"folder": "Q3 deadbeef"}})

    def test_the_canonical_text_is_sorted_and_compact(self):
        value = {"obsidian": {"folder": "Briefs/x"}, "drive": {}}
        self.assertEqual(dumps(value), '{"drive":{},"obsidian":{"folder":"Briefs/x"}}')
        self.assertEqual(dumps(None), "none")


class TheRetiredObsidianChannel(unittest.TestCase):
    """Lead review of sd:11255: the vault copy is gone, so `obsidian` is no
    channel to set. A set refuses it by name; a value stored before reads,
    and publishes nothing, as a setting that turns every channel off."""

    def test_a_set_naming_obsidian_refuses_by_name_with_the_reason(self):
        values: tuple[dict, ...] = ({"obsidian": {}}, {"obsidian": {"folder": "Briefs/x"}, "drive": {}})
        for value in values:
            with self.subTest(value=value), self.assertRaises(ChannelRefusal) as caught:
                validate(value)
            self.assertIn("obsidian", str(caught.exception))
            self.assertIn("retired", str(caught.exception))
            self.assertIn("Documents", str(caught.exception))

    def test_a_stored_obsidian_entry_reads_and_publishes_nothing(self):
        stored = {"obsidian": {"folder": "Briefs/x"}}
        self.assertEqual(validate(stored, stored=True), stored)
        self.assertEqual(outbound(stored), {}, "obsidian alone turned notion and drive off; it still does")
        self.assertEqual(outbound({**stored, "drive": {}}), {"drive": {}})

    def test_a_set_of_an_inbound_key_keeps_a_stored_obsidian_and_a_channel_set_drops_it(self):
        stored = '{"obsidian":{"folder":"Briefs/x"}}'
        feed = {"feed": {"url": "https://example.test/feed.xml"}}
        self.assertEqual(kept(feed, stored), {**feed, "obsidian": {"folder": "Briefs/x"}},
                         "a feed set must not turn notion and drive back on")
        self.assertEqual(kept({"drive": {}}, stored), {"drive": {}})


class TheOffSetting(unittest.TestCase):
    """Lead review of sd:11255: with obsidian retired, `off` is how a repo
    turns both outward channels off, distinct from NULL, the defaults. It
    sits beside the inbound keys, which a bare `{}` could not."""

    FEED = {"feed": {"url": "https://example.test/feed.xml"}}

    def test_off_and_an_empty_object_publish_nothing(self):
        self.assertEqual(validate({"off": {}}), {"off": {}})
        self.assertEqual(validate({}), {"off": {}}, "{} reads as off")
        self.assertEqual(validate({}, stored=True), {"off": {}})
        self.assertEqual(outbound(validate({})), {})
        self.assertEqual(outbound({"off": {}, **self.FEED}), {})
        self.assertIsNone(outbound(self.FEED), "inbound alone is still no setting")

    def test_off_beside_a_channel_or_holding_a_folder_refuses(self):
        values: tuple[dict, ...] = ({"off": {}, "drive": {}}, {"off": {"folder": "x"}})
        for value in values:
            with self.subTest(value=value), self.assertRaises(ChannelRefusal) as caught:
                validate(value)
            self.assertIn("off", str(caught.exception))

    def test_off_replaces_the_channels_and_keeps_the_inbound_keys(self):
        stored = dumps({"drive": {}, "notion": {}, **self.FEED})
        self.assertEqual(kept({"off": {}}, stored), {"off": {}, **self.FEED})
        self.assertEqual(kept(self.FEED, dumps({"off": {}})), {"off": {}, **self.FEED})
        self.assertEqual(kept({"drive": {}}, dumps({"off": {}})), {"drive": {}})


class TheFeed(unittest.TestCase):
    """sd:3980: a repo's one RSS/Atom subscription, the inbound `feed` key.

    `sd-watchlist` reads it; it is not an outbound channel, so it neither
    turns publishing on nor leaves the outbound channels off."""

    FEED = "https://example.test/feed.xml"

    def test_a_feed_url_is_a_setting_beside_the_outbound_channels(self):
        value = {"feed": {"url": self.FEED}, "notion": {}}
        self.assertEqual(validate(value), value)
        self.assertEqual(validate({"feed": {"url": "http://example.test/r/x/.rss?sort=new"}}),
                         {"feed": {"url": "http://example.test/r/x/.rss?sort=new"}})

    def test_a_feed_needs_one_http_url_and_nothing_else(self):
        for entry in ({}, {"url": ""}, {"url": 3}, {"url": "example.test/feed"}, {"url": "ftp://example.test/f"},
                      {"url": "file:///etc/passwd"}, {"url": "https://"}, {"url": "https://user:pw@example.test/f"},
                      {"url": "https://example.test/f\n"}, {"url": "https://example.test/ f"},
                      {"url": self.FEED, "folder": "x"}, {"folder": "x"}):
            with self.subTest(entry=entry), self.assertRaises(ChannelRefusal) as caught:
                validate({"feed": entry})
            self.assertIn("feed", str(caught.exception))

    def test_publishing_reads_only_the_outbound_channels(self):
        """A setting that names only a feed says nothing about publishing:
        it publishes as no setting. Beside an outbound channel, the feed is
        dropped and the outbound rule stands: a channel left out is off."""
        self.assertIsNone(outbound({"feed": {"url": self.FEED}}))
        self.assertEqual(outbound({"feed": {"url": self.FEED}, "drive": {}}), {"drive": {}})
        self.assertIsNone(outbound(None))
        self.assertEqual(outbound({"drive": {"folder": "Notes"}}), {"drive": {"folder": "Notes"}})


class TheIssueSources(unittest.TestCase):
    """sd:3461: a repo's Jira project and GitHub repository, inbound keys.

    Each names the `repo` value its tracker's shadow rows carry: a Jira
    project key, a GitHub `owner/name`."""

    def test_a_project_and_a_repository_are_a_setting_beside_the_channels(self):
        value = {"jira": {"project": "EXAMPLE_2"}, "github": {"repo": "example-org/my.project_x"}, "drive": {}}
        self.assertEqual(validate(value), value)
        self.assertEqual(outbound(value), {"drive": {}})
        self.assertIsNone(outbound({"jira": {"project": "EXAMPLE"}}))

    def test_each_needs_its_one_key_in_its_trackers_spelling(self):
        refused = [("jira", entry) for entry in (
            {}, {"project": ""}, {"project": 3}, {"project": "example"}, {"project": "2X"}, {"project": "EX AMPLE"},
            {"project": "EX-1"}, {"project": "EXAMPLE\n"}, {"project": "EXAMPLE", "repo": "a/b"}, {"repo": "a/b"})]
        refused += [("github", entry) for entry in (
            {}, {"repo": ""}, {"repo": "example"}, {"repo": "a/b/c"}, {"repo": "/b"}, {"repo": "a/"},
            {"repo": "a/.."}, {"repo": "a/."}, {"repo": "https://example.test/a/b"}, {"repo": "a b/c"},
            {"repo": "-a/b"}, {"repo": "a/b\n"}, {"repo": "a/b", "project": "X"}, {"project": "X"})]
        for name, entry in refused:
            with self.subTest(name=name, entry=entry), self.assertRaises(ChannelRefusal) as caught:
                validate({name: entry})
            self.assertIn(name, str(caught.exception))


class TheMailAliases(unittest.TestCase):
    """sd:4191: the repo's mail alias labels, the inbound `email` key.

    Each names an `alias|<label>|<address>` line in mail-intake's private
    conf; the address stays there, so the row holds names only. It is
    inbound: it neither turns publishing on nor leaves a channel off."""

    def test_labels_are_a_setting_beside_the_channels_stored_sorted(self):
        value = {"email": {"aliases": ["committee", "board-2", "x_1"]}, "drive": {}}
        self.assertEqual(validate(value), {"email": {"aliases": ["board-2", "committee", "x_1"]}, "drive": {}})
        self.assertEqual(outbound(value), {"drive": {}})
        self.assertIsNone(outbound({"email": {"aliases": ["board"]}}))

    def test_each_label_is_a_name_never_an_address(self):
        entries: tuple[dict, ...] = (
            {}, {"aliases": []}, {"aliases": "board"}, {"aliases": [3]}, {"aliases": [""]},
            {"aliases": ["a@example.test"]}, {"aliases": ["board committee"]}, {"aliases": ["Board"]},
            {"aliases": ["-board"]}, {"aliases": ["https://example.test/a"]}, {"aliases": ["board\n"]},
            {"aliases": ["board", "board"]}, {"aliases": [f"a{n}" for n in range(9)]},
            {"aliases": ["x" * 65]}, {"aliases": ["board"], "folder": "x"}, {"folder": "x"})
        for entry in entries:
            with self.subTest(entry=entry), self.assertRaises(ChannelRefusal) as caught:
                validate({"email": entry})
            self.assertIn("email", str(caught.exception))


class TheReader(unittest.TestCase):
    """`repo_channels`: the validated setting, `None` for no setting, and a
    raise for anything it cannot read. Unknown is never "no setting"."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.path = self.root / "sd.db"

    def _current(self):
        initialise(self.path)
        connection = connect(self.path)
        self.addCleanup(connection.close)
        connection.execute(
            "INSERT INTO repo (path, created_at, updated_at) VALUES ('/srv/one', 't', 't'), ('/srv/two', 't', 't')")
        return connection

    def test_a_null_row_and_an_absent_row_read_none(self):
        connection = self._current()
        self.assertIsNone(repo_channels(connection, "/srv/one"))
        self.assertIsNone(repo_channels(connection, "/srv/absent"))

    def test_a_stored_setting_reads_back_validated(self):
        connection = self._current()
        connection.execute("UPDATE repo SET channels = ? WHERE path = '/srv/one'",
                           ('{"notion": {"folder": "Example"}, "drive": {}}',))
        self.assertEqual(repo_channels(connection, "/srv/one"), {"notion": {"folder": "Example"}, "drive": {}})
        self.assertIsNone(repo_channels(connection, "/srv/two"))

    def test_a_stored_obsidian_setting_still_reads(self):
        """Lead review of sd:11255: a value stored before the retirement is no error at read."""
        connection = self._current()
        connection.execute("UPDATE repo SET channels = ? WHERE path = '/srv/one'",
                           ('{"obsidian": {"folder": "Briefs/x"}}',))
        self.assertEqual(repo_channels(connection, "/srv/one"), {"obsidian": {"folder": "Briefs/x"}})

    def test_a_stored_value_the_validator_refuses_raises_naming_the_repository(self):
        connection = self._current()
        for stored in ('{"slack": {}}', '{"off": {"folder": "x"}}', '[]', '{"notion": {"folder": "A/B"}}'):
            connection.execute("UPDATE repo SET channels = ? WHERE path = '/srv/one'", (stored,))
            with self.subTest(stored=stored), self.assertRaises(ChannelRefusal) as caught:
                repo_channels(connection, "/srv/one")
            self.assertIn("/srv/one", str(caught.exception))

    def test_the_column_refuses_text_that_is_not_json(self):
        connection = self._current()
        with self.assertRaises(sqlite3.IntegrityError):
            connection.execute("UPDATE repo SET channels = 'obsidian' WHERE path = '/srv/one'")

    def test_a_database_not_yet_at_twenty_nine_reads_unknown_not_none(self):
        """Failure table, row "library at 29, database at 28": a read of the
        missing column raises `SchemaTooOld`, which names `migrate`."""
        through = [m for m in schema_module.migrations() if m[0] <= 28]
        with mock.patch("sd_db.migrate.migrations", return_value=through):
            migrate(self.path)
        raw = sqlite3.connect(self.path)
        raw.execute("INSERT INTO repo (path, created_at, updated_at) VALUES ('/srv/one', 't', 't')")
        raw.commit()
        raw.close()
        connection = connect(self.path, write=False)
        self.addCleanup(connection.close)
        with self.assertRaises(SchemaTooOld) as caught:
            repo_channels(connection, "/srv/one")
        self.assertIn("bin/sd-db migrate", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
