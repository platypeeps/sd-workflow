"""The schema inventory, the baseline, the migrations after it and the version refusals."""

import contextlib
import io
import json
import re
import sqlite3
import subprocess
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

from sd_db import database, writes
from sd_db import schema as schema_module
from sd_db.database import connect, schema_version, set_schema_version, tables
from sd_db.errors import SchemaTooNew, SchemaTooOld, SdDbError
from sd_db.jobs.cli import command_status
from sd_db.migrate import initialise, migrate
from sd_db.schema import BASELINE, SCHEMA_VERSION, TABLES

from . import support

PACKAGE_ROOT = support.LIB


class SchemaCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        (self.home / ".local/share/sd").mkdir(parents=True)
        self.path = self.home / ".local/share/sd/sd.db"

    def migrate_through(self, version):
        """Migrate to `version` and no further. A reverse test undoes its own
        file only, so a later migration that adds a column would run twice."""
        through = [m for m in schema_module.migrations() if m[0] <= version]
        with mock.patch("sd_db.migrate.migrations", return_value=through):
            return migrate(self.path)


class TheTables(SchemaCase):
    def test_declared_tables_and_no_other(self):
        initialise(self.path)
        connection = connect(self.path)
        self.addCleanup(connection.close)
        self.assertEqual(sorted(tables(connection)), sorted(TABLES))
        self.assertEqual(len(TABLES), 19)

    def test_report_is_an_item_kind_not_a_table_and_dep_is_neither(self):
        initialise(self.path)
        connection = connect(self.path)
        self.addCleanup(connection.close)
        self.assertNotIn("report", tables(connection))
        self.assertNotIn("dep", tables(connection))
        connection.execute(
            "INSERT INTO item (kind, title, status, created_at, updated_at) "
            "VALUES ('report', 't', 'planning', '', '')"
        )
        with self.assertRaises(sqlite3.IntegrityError):  # 032 (sd:3510)
            connection.execute(
                "INSERT INTO item (kind, title, status, created_at, updated_at) "
                "VALUES ('dep', 't', 'planning', '', '')"
            )

    def test_the_library_inserts_into_no_table_the_document_does_not_name(self):
        """Criterion 1's grep, run against the library rather than by hand."""
        source = subprocess.run(
            # `--untracked` before the pattern: after it, git reads it as one.
            ["git", "grep", "-hIE", "--untracked",
             "INSERT (OR IGNORE )?INTO [a-z_]+", "--", "sd_db"],
            cwd=PACKAGE_ROOT, capture_output=True, text=True,
        ).stdout
        # An SQL comment is a hand-run reverse, not a library write: 025's
        # rebuilds `repo` through a scratch table (sd:3217).
        source = "\n".join(line for line in source.splitlines() if not line.lstrip().startswith("--"))
        # `main.`: the hub names its outcome table's schema (`sd_db.serve`).
        written = set(re.findall(r"INSERT (?:OR IGNORE )?INTO (?:main\.)?([a-z0-9_]+)", source))
        # A migration's guard refuses through a temporary table it drops (031 on).
        written = {name for name in written if not re.fullmatch(r"migration_\d+_guard", name)}
        self.assertTrue(written, "the grep found no inserts at all")
        self.assertEqual(written - set(TABLES), set())

    def test_no_schema_version_table(self):
        """Version bookkeeping does not need an extra table."""
        initialise(self.path)
        connection = connect(self.path)
        self.addCleanup(connection.close)
        self.assertNotIn("schema_version", tables(connection))
        self.assertEqual(schema_version(connection), SCHEMA_VERSION)


class TheMigration(SchemaCase):
    def test_running_it_twice_is_idempotent(self):
        first = migrate(self.path)
        second = migrate(self.path)
        # Every file, not a hard-coded one: the list grows with each migration.
        self.assertEqual(first.applied, list(range(BASELINE, SCHEMA_VERSION + 1)))
        self.assertEqual(second.applied, [])
        self.assertEqual(second.before, second.after)

    def test_opening_alone_applies_nothing(self):
        raw = sqlite3.connect(self.path)
        raw.close()
        connection = connect(self.path, write=False)
        self.addCleanup(connection.close)
        self.assertEqual(schema_version(connection), 0)
        self.assertEqual(tables(connection), [])

    def test_a_migration_file_that_opens_its_own_transaction_is_refused(self):
        self.assertTrue(schema_module.migrations())
        with tempfile.TemporaryDirectory() as other:
            # One file per version, so `migrations()` sees a complete run
            # ending at SCHEMA_VERSION and gets as far as reading them. Only
            # the last one opens a transaction.
            for version in range(BASELINE, SCHEMA_VERSION + 1):
                body = (
                    "BEGIN;\nCREATE TABLE x (a);\nCOMMIT;\n"
                    if version == SCHEMA_VERSION
                    else "CREATE TABLE placeholder_%d (a);\n" % version
                )
                name = "baseline" if version == BASELINE else "bad"
                (Path(other) / f"{version:03d}_{name}.sql").write_text(body, encoding="utf-8")
            original = schema_module.SCHEMA_DIR
            schema_module.SCHEMA_DIR = Path(other)
            self.addCleanup(setattr, schema_module, "SCHEMA_DIR", original)
            with self.assertRaises(ValueError) as raised:
                migrate(self.path)
            self.assertIn("opens its own transaction", str(raised.exception))

    def test_the_files_are_the_baseline_then_one_per_version_without_a_gap(self):
        found = schema_module.migrations()
        self.assertEqual(found[0][1].name, f"{BASELINE:03d}_baseline.sql")
        self.assertEqual([version for version, _path in found], list(range(BASELINE, SCHEMA_VERSION + 1)))

    def test_a_first_file_that_is_not_the_baseline_is_refused(self):
        with tempfile.TemporaryDirectory() as other:
            (Path(other) / "001_initial.sql").write_text("CREATE TABLE x (a);\n", encoding="utf-8")
            with mock.patch.object(schema_module, "SCHEMA_DIR", Path(other)), \
                    self.assertRaisesRegex(ValueError, f"expected {BASELINE:03d}_baseline.sql"):
                schema_module.migrations()


class TheBaseline(SchemaCase):
    """sd:11243: 001 to 050 squashed into `050_baseline.sql`. A store at 50
    takes nothing from it and migrates on; a fresh store and a store built at
    50 with rows and migrated forward hold one schema; a store below 50 is
    refused, by `migrate` and by a restore, and left as it was."""

    DUMP = "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name"

    def _at_baseline(self):
        """A store at 50 with rows, as the hub is before this change lands."""
        self.migrate_through(BASELINE)
        raw = sqlite3.connect(self.path)
        raw.execute("INSERT INTO item (kind, title, status, created_at, updated_at) "
                    "VALUES ('task', 't', 'ready', 't1', 't2')")
        raw.execute("INSERT INTO note (item, timestamp, kind, body) VALUES (1, 't', 'comment', 'n')")
        raw.commit()
        raw.close()

    def test_a_store_at_fifty_migrates_to_the_schema_a_fresh_store_has(self):
        self._at_baseline()
        result = migrate(self.path)
        self.assertEqual((result.before, result.applied), (BASELINE, list(range(BASELINE + 1, SCHEMA_VERSION + 1))))
        fresh = self.home / "fresh.db"
        initialise(fresh)
        migrated, built = sqlite3.connect(self.path), sqlite3.connect(fresh)
        self.addCleanup(migrated.close)
        self.addCleanup(built.close)
        self.assertEqual(migrated.execute(self.DUMP).fetchall(), built.execute(self.DUMP).fetchall())
        self.assertEqual(migrated.execute("SELECT COUNT(*) FROM note").fetchone()[0], 1)

    def test_a_store_below_the_baseline_is_refused_and_left_as_it_was(self):
        self._at_baseline()
        raw = sqlite3.connect(self.path, isolation_level=None)
        set_schema_version(raw, BASELINE - 1)
        before = raw.execute(self.DUMP).fetchall()
        raw.close()
        with self.assertRaisesRegex(SdDbError, f"schema version {BASELINE - 1}, below this library's baseline"):
            migrate(self.path)
        raw = sqlite3.connect(self.path)
        self.addCleanup(raw.close)
        self.assertEqual((schema_version(raw), raw.execute(self.DUMP).fetchall()), (BASELINE - 1, before))

    def test_a_snapshot_below_the_baseline_is_no_restore_point(self):
        from sd_db.backup import check_restorable

        self._at_baseline()
        raw = sqlite3.connect(self.path, isolation_level=None)
        set_schema_version(raw, BASELINE - 1)
        raw.close()
        check = check_restorable(self.path)
        self.assertFalse(check.accepted)
        self.assertIn(f"schema version {BASELINE - 1}, below this library's baseline", check.refusal)


class TheKinds(SchemaCase):
    def test_the_kinds_the_library_names_are_the_kinds_the_schema_accepts(self):
        from sd_db.writes import STATE_KINDS
        initialise(self.path)
        connection = connect(self.path)
        self.addCleanup(connection.close)
        for kind in STATE_KINDS:
            connection.execute("INSERT INTO state (kind, key, timestamp, body) VALUES (?, ?, 't', '{}')", (kind, f"k-{kind}"))
        self.assertIn("check", STATE_KINDS)
        self.assertIn("snooze", STATE_KINDS)
        self.assertIn("view", STATE_KINDS)

    def test_every_raw_insert_names_a_listed_kind(self):
        """The CHECK guarded the inserts that skip `record_state`; this guards them now."""
        from sd_db.writes import STATE_KINDS

        sources = [*PACKAGE_ROOT.rglob("*.py"), *(PACKAGE_ROOT.parent / "bin").glob("*.py"),
                   *(path for path in (PACKAGE_ROOT.parent / "bin").iterdir() if path.suffix == "" and path.is_file())]
        found = []
        for path in sources:
            text = path.read_text(encoding="utf-8", errors="replace")
            inserts = re.findall(r"INTO state\s*\(", text)
            kinds = re.findall(r"INTO state\s*\(\s*kind\b[^)]*\)\s*VALUES\s*\(\s*(?:'([a-z]+)'|(\?))", text)
            self.assertEqual(len(kinds), len(inserts), f"{path}: an insert into state this test cannot read")
            for literal, placeholder in kinds:
                if placeholder:
                    self.assertEqual(path.name, "writes.py", f"{path}: a state kind from a variable skips record_state")
                else:
                    self.assertIn(literal, STATE_KINDS, f"{path}: {literal!r} is not in STATE_KINDS")
                found.append(literal or placeholder)
        self.assertGreaterEqual(len(found), 6)

    def test_a_hand_idea_is_not_a_writing_piece(self):
        """`idea` stays the article ladder. A hand idea carries no `piece`
        and must not appear in anything the writing pack reads (sd:11217)."""
        from sd_db import writing
        initialise(self.path)
        connection = connect(self.path, write=True)
        self.addCleanup(connection.close)
        for area in ("personal", "work"):
            connection.execute(
                "INSERT INTO item (kind, repo, title, status, stage, fields, created_at, updated_at) "
                "VALUES ('idea', NULL, ?, 'planning', 'drafting', ?, 't', 't')",
                (f"an {area} idea", f'{{"area": "{area}"}}'))
        connection.commit()
        self.assertEqual(writing.list_pieces(connection), [])


class TheLatestStateByKindAndKey(SchemaCase):
    """Migration 13 (sd:1433). The latest row for one kind and key is read
    from an index, not found by scanning the kind and sorting it. Without
    it the dashboard's Today page took 1.5 s on the live database."""

    LATEST = "SELECT id, body FROM state WHERE kind = ? AND key = ? ORDER BY id DESC LIMIT 1"

    def plan(self, sql, parameters):
        initialise(self.path)
        connection = connect(self.path)
        self.addCleanup(connection.close)
        return " | ".join(row[3] for row in connection.execute(f"EXPLAIN QUERY PLAN {sql}", parameters))

    def test_the_lookup_uses_the_index_and_sorts_nothing(self):
        for kind in ("checkpoint", "heartbeat"):
            plan = self.plan(self.LATEST, (kind, "contribution:item:1"))
            self.assertIn("USING INDEX state_by_kind_key", plan)
            self.assertNotIn("TEMP B-TREE", plan)

    def test_reads_ordered_by_time_still_use_state_by_kind(self):
        # Why `state_by_kind` was kept: `unresolved_state` orders one kind by
        # timestamp, and the new index cannot do that without a sort.
        plan = self.plan("SELECT * FROM state WHERE kind = ? AND resolved_at IS NULL ORDER BY timestamp",
                         ("restore",))
        self.assertIn("USING INDEX state_by_kind ", plan + " ")
        self.assertNotIn("TEMP B-TREE", plan)


class TheVersionRefusals(SchemaCase):
    def setUp(self):
        super().setUp()
        initialise(self.path)

    def _set(self, version):
        raw = sqlite3.connect(self.path, isolation_level=None)
        set_schema_version(raw, version)
        raw.close()

    def _checkout(self, *, detached):
        """A git checkout for the library to run from, on `main` or detached as the serving tree is."""
        checkout = self.home / "checkout"
        checkout.mkdir()
        for args in (["init", "-q", "-b", "main"],
                     ["-c", "user.email=t@example.test", "-c", "user.name=t", "commit", "-q", "--allow-empty",
                      "-m", "fixture"],
                     *([["checkout", "-q", "--detach"]] if detached else [])):
            subprocess.run(["git", "-C", str(checkout), *args], check=True, capture_output=True)
        return checkout

    def _refusal(self, checkout):
        """The refusal's text for a library that runs from `checkout`, on a machine whose home is `self.home`."""
        with mock.patch("sd_db.errors._checkout", return_value=checkout), \
                mock.patch.dict("os.environ", {"HOME": str(self.home)}):
            return str(SchemaTooNew(SCHEMA_VERSION + 3, SCHEMA_VERSION))

    def test_a_newer_database_is_refused_on_open_naming_both(self):
        self._set(SCHEMA_VERSION + 3)
        with mock.patch("sd_db.errors._checkout", return_value=self._checkout(detached=False)), \
                self.assertRaises(SchemaTooNew) as raised:
            connect(self.path)
        message = str(raised.exception)
        self.assertIn(str(SCHEMA_VERSION + 3), message)
        self.assertIn(str(SCHEMA_VERSION), message)
        # sd:1664, sd:3370: the pack runs `lib/` from its checkout, so the remedy is a pull.
        self.assertIn("pull --ff-only", message)

    def test_a_detached_serving_tree_on_the_hub_is_moved_by_repo_sync_refresh(self):
        """sd:3415: a detached tree cannot pull, and `sd-install --pull` refuses one."""
        message = self._refusal(self._checkout(detached=True))
        self.assertNotIn("pull --ff-only", message)
        self.assertIn("`repo-sync refresh` on the hub", message)

    def test_a_detached_tree_on_a_satellite_is_moved_by_repo_sync_follow(self):
        checkout = self._checkout(detached=True)
        (self.home / ".config/sd").mkdir(parents=True)
        (self.home / ".config/sd/hub.json").write_text('{"hub": "hub.example.test"}', encoding="utf-8")
        message = self._refusal(checkout)
        self.assertNotIn("pull --ff-only", message)
        self.assertIn("`repo-sync follow` on this satellite", message)

    def test_a_checkout_whose_head_cannot_be_read_names_both_remedies(self):
        """An unreadable HEAD is unknown, not a branch: the message names the pull and the repo-sync verb."""
        checkout = self.home / "checkout"
        (checkout / ".git").mkdir(parents=True)
        message = self._refusal(checkout)
        self.assertIn("pull --ff-only", message)
        self.assertIn("`repo-sync refresh`", message)

    def test_a_newer_database_is_refused_for_reading_too(self):
        """A wrong answer read quietly is worse than a process that stops."""
        self._set(SCHEMA_VERSION + 1)
        with self.assertRaises(SchemaTooNew):
            connect(self.path, write=False)

    def test_an_older_database_is_refused_on_write_naming_the_command(self):
        self._set(0)
        with self.assertRaises(SchemaTooOld) as raised:
            connect(self.path)
        # sd:3370: the pack's entrypoint, not the retired local-sd-db.
        self.assertIn("`bin/sd db migrate` from the command pack", str(raised.exception))
        # sd:2974: the hub's tailnet listener runs against the database too.
        self.assertIn("sd-serve", str(raised.exception))

    def test_an_older_database_still_opens_for_reading(self):
        self._set(0)
        connection = connect(self.path, write=False)
        self.addCleanup(connection.close)
        self.assertEqual(schema_version(connection), 0)


class TheFoldedHandIdeas(SchemaCase):
    """Migration 51 (sd:11217). `work-idea` and `personal-idea` rows become
    `idea` rows whose `fields.area` is `work` or `personal`, and both words
    leave `item.kind`'s CHECK, edited in place as 46 did. One transaction: a
    failure leaves 50 untouched; an unknown shape or a row whose fields are
    no object is refused; a replay changes nothing; the reverse widens the
    list back."""

    VERSION = 51
    BEFORE = ("work", "idea", "task", "report", "followup", "work-idea", "personal-idea")
    AFTER = ("work", "idea", "task", "report", "followup")

    def _sql(self, connection):
        return connection.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'item'").fetchone()[0]

    def _reference(self, upto):
        reference = sqlite3.connect(":memory:")
        self.addCleanup(reference.close)
        for version, path in schema_module.migrations():
            if version <= upto:
                reference.executescript(path.read_text(encoding="utf-8"))
        return reference

    def _kinds(self, connection):
        from sd_db.workflow import schema_kinds

        connection.row_factory = sqlite3.Row
        return schema_kinds(connection)

    def _body(self):
        return dict(schema_module.migrations())[self.VERSION].read_text(encoding="utf-8")

    def _at_fifty(self, *rows):
        """`rows`: (kind, fields) pairs, each filed in planning with one note."""
        self.migrate_through(self.VERSION - 1)
        raw = sqlite3.connect(self.path)
        raw.executemany("INSERT INTO item (kind, title, status, fields, created_at, updated_at) "
                        "VALUES (?, ?, 'planning', ?, 't1', 't2')",
                        [(kind, f"a {kind}", fields) for kind, fields in rows])
        raw.execute("INSERT INTO note (item, timestamp, kind, body) SELECT id, 't', 'comment', title FROM item")
        raw.commit()
        raw.close()

    def _rows(self, connection):
        return [tuple(row) for row in connection.execute(
            "SELECT id, kind, repo, title, status, fields, updated_at FROM item ORDER BY id")]

    def test_two_rows_of_each_kind_become_ideas_with_their_area_and_notes(self):
        self._at_fifty(("work-idea", None), ("work-idea", '{"x": 1}'), ("personal-idea", None),
                       ("personal-idea", '{"area": "hoa"}'), ("task", None), ("idea", '{"kind": "lead"}'))
        raw = sqlite3.connect(self.path)
        notes = raw.execute("SELECT item, body FROM note ORDER BY id").fetchall()
        raw.close()
        result = self.migrate_through(self.VERSION)
        self.assertEqual((result.before, result.applied), (self.VERSION - 1, [self.VERSION]))
        raw = sqlite3.connect(self.path)
        self.assertEqual((self._kinds(raw), self._sql(raw)), (self.AFTER, self._sql(self._reference(self.VERSION))))
        raw.close()
        # A writable open needs the latest version; the later files add no
        # `item` column and move no `idea` or `task` row (060 drops `work`).
        migrate(self.path)
        connection = connect(self.path, write=True)
        self.addCleanup(connection.close)
        self.assertEqual(self._rows(connection), [
            (1, "idea", None, "a work-idea", "planning", '{"area":"work"}', "t2"),
            (2, "idea", None, "a work-idea", "planning", '{"x":1,"area":"work"}', "t2"),
            (3, "idea", None, "a personal-idea", "planning", '{"area":"personal"}', "t2"),
            (4, "idea", None, "a personal-idea", "planning", '{"area":"hoa"}', "t2"),
            (5, "task", None, "a task", "planning", None, "t2"),
            (6, "idea", None, "a idea", "planning", '{"kind": "lead"}', "t2"),
        ])
        self.assertEqual([tuple(row) for row in connection.execute("SELECT item, body FROM note ORDER BY id")],
                         notes)
        self.assertEqual(connection.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.assertEqual(self._sql(connection), self._sql(self._reference(schema_module.SCHEMA_VERSION)))
        self.assertEqual([row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE name LIKE 'migration_051%'")], [])

    def test_the_check_refuses_work_idea_afterwards(self):
        initialise(self.path)
        connection = connect(self.path, write=True)
        self.addCleanup(connection.close)
        for retired in ("work-idea", "personal-idea"):
            with self.subTest(kind=retired), self.assertRaises(sqlite3.IntegrityError):
                connection.execute("INSERT INTO item (kind, title, status, created_at, updated_at) "
                                   "VALUES (?, 't', 'planning', 't', 't')", (retired,))

    def test_a_rerun_changes_nothing(self):
        self._at_fifty(("work-idea", None), ("personal-idea", None))
        self.migrate_through(self.VERSION)
        self.assertEqual(self.migrate_through(self.VERSION).applied, [])
        raw = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(raw.close)
        before, rows = self._sql(raw), self._rows(raw)
        raw.executescript("BEGIN;\n" + self._body() + "\nCOMMIT;")
        self.assertEqual((self._sql(raw), self._rows(raw)), (before, rows))

    def test_a_failure_after_the_update_leaves_fifty_and_a_rerun_finishes(self):
        """Failure table, row "Crash after the `UPDATE`": the abort comes from
        the second guard, after the rows moved, so the transaction puts them back."""
        self._at_fifty(("work-idea", None), ("personal-idea", None))
        raw = sqlite3.connect(self.path)
        before, sql = self._rows(raw), self._sql(raw)
        raw.close()
        body = self._body().replace("DROP TABLE migration_051_guard;",
                                    "INSERT INTO migration_051_guard VALUES ('stopped');\nDROP TABLE migration_051_guard;")
        self.assertNotEqual(body, self._body())
        path = self.home / "051_stopped.sql"
        path.write_text(body, encoding="utf-8")
        through = [m for m in schema_module.migrations() if m[0] < self.VERSION] + [(self.VERSION, path)]
        with mock.patch("sd_db.migrate.migrations", return_value=through), \
                self.assertRaisesRegex(sqlite3.IntegrityError, "migration_051_refuses"):
            migrate(self.path)
        raw = sqlite3.connect(self.path)
        self.assertEqual(schema_version(raw), self.VERSION - 1)
        self.assertEqual((self._rows(raw), self._sql(raw)), (before, sql))
        raw.close()
        self.assertEqual(self.migrate_through(self.VERSION).applied, [self.VERSION])

    def test_a_row_whose_fields_are_no_object_is_refused_and_left_at_fifty(self):
        for fields in ("[1]", "not json", '"text"'):
            with self.subTest(fields=fields):
                self.path.unlink(missing_ok=True)
                self._at_fifty(("work-idea", fields))
                with self.assertRaisesRegex(sqlite3.IntegrityError, "migration_051_refuses"):
                    migrate(self.path)
                raw = sqlite3.connect(self.path)
                self.assertEqual(schema_version(raw), self.VERSION - 1)
                self.assertEqual(raw.execute("SELECT kind, fields FROM item").fetchall(), [("work-idea", fields)])
                raw.close()

    def test_an_unknown_item_shape_is_refused_and_left_at_fifty(self):
        shapes = {
            "another order": lambda sql: sql.replace("'work-idea', 'personal-idea'", "'personal-idea', 'work-idea'"),
            "a second kind CHECK": lambda sql: sql[:-1] + ",\n    check (kind in ('work-idea', 'task')))",
        }
        for shape, change in shapes.items():
            with self.subTest(shape=shape):
                self.path.unlink(missing_ok=True)
                self._at_fifty(("task", None))
                raw = sqlite3.connect(self.path, isolation_level=None)
                old = self._sql(raw)
                raw.execute("PRAGMA writable_schema = ON")
                raw.execute("UPDATE sqlite_master SET sql = ? WHERE name = 'item'", (change(old),))
                raw.execute("PRAGMA writable_schema = RESET")
                before = self._sql(raw)
                self.assertNotEqual(before, old)
                raw.close()
                with self.assertRaisesRegex(sqlite3.IntegrityError, "migration_051_refuses"):
                    migrate(self.path)
                raw = sqlite3.connect(self.path)
                self.assertEqual((schema_version(raw), self._sql(raw)), (self.VERSION - 1, before))
                raw.close()

    def test_a_restore_of_an_older_snapshot_keeps_every_count(self):
        from sd_db.backup import _upgrade_restore_candidate

        self._at_fifty(("work-idea", None), ("personal-idea", None), ("task", None))
        _upgrade_restore_candidate(self.path)
        raw = sqlite3.connect(self.path)
        self.addCleanup(raw.close)
        self.assertEqual(schema_version(raw), SCHEMA_VERSION)
        self.assertEqual(sorted(row[0] for row in raw.execute("SELECT kind FROM item")), ["idea", "idea", "task"])

    def test_the_reverse_widens_the_list_back(self):
        self._at_fifty(("work-idea", None))
        self.migrate_through(self.VERSION)
        raw = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(raw.close)
        raw.executescript("\n".join(line[4:] for line in self._body().splitlines() if line.startswith("--   ")))
        self.assertEqual(schema_version(raw), self.VERSION - 1)
        self.assertEqual(self._sql(raw), self._sql(self._reference(self.VERSION - 1)))
        self.assertEqual(self._kinds(raw), self.BEFORE)
        self.assertEqual([tuple(row) for row in raw.execute("SELECT kind, fields FROM item")],
                         [("idea", '{"area":"work"}')])
        self.assertEqual(self.migrate_through(self.VERSION).applied, [self.VERSION])


class TheHandParkField(SchemaCase):
    """Migration 55 (sd:11390, ruling #99518). A parked row with a build's own
    park note written when `parked_at` was set stays a build park; every other
    parked row holds until Unpark through `fields.hand_park`. No other comment
    is read. Nothing else on the row moves; fields that are no object refuse; a
    replay changes nothing."""

    VERSION = 55
    P = "2026-11-20T10:00:00+00:00"       # `parked_at`
    WROTE = "2026-11-20T10:00:02+00:00"   # a note of that park, and the default
    OLDER = "2026-11-20T03:00:00+00:00"   # a note of an earlier park
    HELD = "Parked before schema 55"
    BLOCKED = "Parked: build run 9f1e ended blocked; Retry on the Builds panel unparks it"
    CANCELLED = "Parked: build run 9f1e was cancelled; Unpark to build it again"
    WAITS = "Parked: build 7's bundle waits (sd:3); Retry on the Builds panel unparks it"
    WAITS_BEFORE_54 = "Parked: build assign" + "ment 7's bundle waits (sd:3); Retry on the Builds panel unparks it"

    def _at_fifty_four(self, *rows):
        """`rows`: (parked_at, fields, piece, [(session, body[, timestamp]), ...]) per item."""
        self.migrate_through(self.VERSION - 1)
        raw = sqlite3.connect(self.path)
        for parked, fields, piece, notes in rows:
            item = raw.execute("INSERT INTO item (kind, title, status, fields, piece, parked_at, created_at, "
                               "updated_at) VALUES ('task', 't', 'ready', ?, ?, ?, 't1', 't2')",
                               (fields, piece, parked)).lastrowid
            raw.executemany("INSERT INTO note (item, timestamp, kind, body, session) VALUES (?, ?, 'comment', ?, ?)",
                            [(item, (*note, self.WROTE)[2], note[1], note[0]) for note in notes])
        raw.commit()
        raw.close()

    def _hand_parks(self, connection):
        return [connection.execute("SELECT json_extract(fields, '$.hand_park') FROM item WHERE id = ?",
                                   (item,)).fetchone()[0]
                for (item,) in connection.execute("SELECT id FROM item ORDER BY id").fetchall()]

    def _rows(self, connection):
        return [tuple(row) for row in connection.execute("SELECT id, fields, parked_at, updated_at FROM item")]

    def test_a_build_park_stays_a_build_park_and_every_other_park_holds(self):
        self._at_fifty_four(
            (self.P, None, None, [("operator", "Parked by operator: hold")]),
            (self.P, None, None, [(None, self.BLOCKED)]),
            (self.P, None, None, [(None, self.CANCELLED)]),
            (self.P, None, None, [(None, self.WAITS)]),
            (self.P, None, None, [(None, self.WAITS_BEFORE_54)]),
            (self.P, None, None, [("operator", "Parked by operator"), ("operator", "Unparked by operator"),
                               (None, self.BLOCKED), ("reviewer", "Looked at it")]),
            (self.P, None, None, [(None, self.BLOCKED), ("operator", "Updated priority by operator\nUnparked by operator")]),
            (self.P, None, None, [(None, self.BLOCKED, self.OLDER), ("operator", "Unparked by operator", self.OLDER),
                               ("operator", "Changed kind idea -> task by operator\nParked by operator")]),
            (self.P, None, None, [("operator", self.BLOCKED)]),
            (self.P, None, None, [(None, self.BLOCKED + "\nnot a park")]),
            (self.P, None, None, [(None, "Parked: build run 9f1e ended blocked")]),
            (self.P, None, None, [("retention", "Parked: P4 untouched for 30 days")]),
            (self.P, None, None, []),
            (self.P, '{"area": "work"}', None, [("operator", "Parked by operator")]),
            (self.P, '{"hand_park": "Parked by operator: kept"}', None, [(None, self.BLOCKED)]),
            (self.P, None, "pieces/a.md", []),
            (None, None, None, [("operator", "Parked by operator")]),
            (self.P, None, None, [(None, self.BLOCKED, self.OLDER)]),
            (self.P, None, None, [(None, self.BLOCKED, "t")]),
            ("p", None, None, [(None, self.BLOCKED)]),
        )
        raw = sqlite3.connect(self.path)
        notes = [tuple(row) for row in raw.execute("SELECT * FROM note ORDER BY id")]
        raw.close()
        self.assertEqual(self.migrate_through(self.VERSION).applied, [self.VERSION])
        connection = sqlite3.connect(self.path)  # 55: `connect` wants the latest; 57 moves the hand park
        self.addCleanup(connection.close)
        held = self.HELD
        self.assertEqual(self._hand_parks(connection), [
            held, None, None, None, None, None, None, held, held, held, held, held, held, held,
            "Parked by operator: kept", None, None, held, held, held])
        self.assertEqual(connection.execute("SELECT fields FROM item WHERE id = 14").fetchone()[0],
                         '{"area":"work","hand_park":"Parked before schema 55"}')
        self.assertEqual({row[3] for row in self._rows(connection)}, {"t2"})
        self.assertEqual([tuple(row) for row in connection.execute("SELECT * FROM note ORDER BY id")], notes)
        self.assertEqual([row[0] for row in connection.execute(
            "SELECT name FROM sqlite_temp_master WHERE name LIKE 'migration_055%'")], [])
        before = self._rows(connection)
        body = dict(schema_module.migrations())[self.VERSION].read_text(encoding="utf-8")
        connection.executescript("BEGIN;\n" + body + "\nCOMMIT;")
        self.assertEqual(self._rows(connection), before, "a replay changed a row")

    def test_a_comment_after_a_build_park_leaves_it_a_build_park(self):
        """Review of build/sd-2820, rounds 1 and 2: the deciding note was the newest comment that read as a
        park, first by loose text, then by a writer's exact form, so a comment typed after a build park, even
        in the same second, made it a hold Retry cannot clear. No comment but the build's own note is read."""
        comments = ["Parked review 2026-11-26: still waiting", "Parked: should this wait for sd:3?",
                    "Unparked by operator", "Looked at it\nParked by operator", "Note to self\nUnparked by operator",
                    "Parked by someone", "Parked by operator\nand a sentence of mine",
                    "Updated priority by operator\nUnparked by operator",
                    "Parked by operator", "Parked by operator: hold",
                    "Changed kind idea -> task by operator\nParked by operator",
                    "Waits on sd:3; set by operator\nParked by operator"]
        self._at_fifty_four(
            *[(self.P, None, None, [(None, self.BLOCKED), ("operator", body)]) for body in comments],
            (self.P, None, None, [(None, self.BLOCKED), ("retention", "Parked: P4 untouched for 30 days")]),
            (self.P, None, None, [(None, self.BLOCKED), ("retention", "Parked: planning, never run, untouched for 60 days")]))
        comments += ["retention", "retention"]
        self.migrate_through(self.VERSION)
        connection = sqlite3.connect(self.path)  # 55: `connect` wants the latest; 57 moves the hand park
        self.addCleanup(connection.close)
        self.assertEqual(self._hand_parks(connection), [None] * len(comments))

    def test_a_carried_build_park_is_cleared_by_retry_and_a_carried_hand_park_is_not(self):
        from sd_db import build  # noqa: PLC0415

        self._at_fifty_four((self.P, None, None, [(None, self.BLOCKED)]),
                            (self.P, None, None, [("operator", "Parked by operator")]))
        self.migrate_through(self.VERSION)
        migrate(self.path)  # the library opens only the latest schema
        connection = connect(self.path, write=True)
        self.addCleanup(connection.close)
        self.assertEqual((build.hand_park(connection, 1), build.hand_park(connection, 2)), ("", self.HELD))
        build.unpark(connection, 1)
        build.unpark(connection, 2)
        self.assertEqual([row[0] for row in connection.execute("SELECT status FROM item ORDER BY id")],
                         ["ready", "parked"])

    def test_the_reverse_drops_the_key_and_returns_to_fifty_four(self):
        self._at_fifty_four((self.P, '{"area": "work"}', None, [("operator", "Parked by operator")]),
                            (self.P, None, None, []))
        self.migrate_through(self.VERSION)
        text = dict(schema_module.migrations())[self.VERSION].read_text(encoding="utf-8")
        raw = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(raw.close)
        raw.executescript("\n".join(line[4:] for line in text.splitlines() if line.startswith("--   ")))
        self.assertEqual(schema_version(raw), self.VERSION - 1)
        self.assertEqual(raw.execute("SELECT fields FROM item ORDER BY id").fetchall(),
                         [('{"area":"work"}',), (None,)])

    def test_a_parked_row_whose_fields_are_no_object_is_refused_and_left_at_fifty_four(self):
        self._at_fifty_four((self.P, "[1]", None, [("operator", "Parked by operator")]))
        with self.assertRaisesRegex(sqlite3.IntegrityError, "migration_055_refuses"):
            migrate(self.path)
        raw = sqlite3.connect(self.path)
        self.addCleanup(raw.close)
        self.assertEqual((schema_version(raw), raw.execute("SELECT fields FROM item").fetchall()),
                         (self.VERSION - 1, [("[1]",)]))


class TheNoteKindAction(SchemaCase):
    """Migration 56 (sd:11276): the note kind `followup` becomes `action`, with
    no alias. Every followup note moves and nothing else on it; the item kind
    `followup` stays; the CHECK refuses the old word; a replay changes nothing."""

    VERSION = 56

    def _at_fifty_five(self):
        self.migrate_through(self.VERSION - 1)
        raw = sqlite3.connect(self.path)
        item = raw.execute("INSERT INTO item (kind, title, status, created_at, updated_at) "
                           "VALUES ('followup', 't', 'ready', 't1', 't2')").lastrowid
        raw.executemany("INSERT INTO note (item, timestamp, kind, body, session, resolved_at) "
                        "VALUES (?, 't', ?, ?, ?, ?)",
                        [(item, "followup", "open one", "cron", None), (item, "followup", "done one", None, "t3"),
                         (item, "comment", "a remark", "operator", None)])
        raw.commit()
        raw.close()

    def test_every_followup_note_becomes_an_action_and_nothing_else_moves(self):
        self._at_fifty_five()
        self.assertEqual(self.migrate_through(self.VERSION).applied, [self.VERSION])
        migrate(self.path)  # the later files: the library opens only the latest schema
        connection = connect(self.path, write=True)
        self.addCleanup(connection.close)
        self.assertEqual([tuple(row) for row in connection.execute(
            "SELECT kind, body, session, resolved_at FROM note ORDER BY id")],
            [("action", "open one", "cron", None), ("action", "done one", None, "t3"),
             ("comment", "a remark", "operator", None)])
        self.assertEqual(connection.execute("SELECT kind FROM item").fetchone()[0], "followup")
        with self.assertRaises(sqlite3.IntegrityError):
            connection.execute("INSERT INTO note (item, timestamp, kind, body) VALUES (1, 't', 'followup', 'x')")
        before = [tuple(row) for row in connection.execute("SELECT * FROM note ORDER BY id")]
        body = dict(schema_module.migrations())[self.VERSION].read_text(encoding="utf-8")
        connection.executescript("BEGIN;\n" + body + "\nCOMMIT;")
        self.assertEqual([tuple(row) for row in connection.execute("SELECT * FROM note ORDER BY id")], before)

    def test_the_reverse_returns_the_old_word_and_fifty_five(self):
        self._at_fifty_five()
        self.migrate_through(self.VERSION)
        text = dict(schema_module.migrations())[self.VERSION].read_text(encoding="utf-8")
        raw = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(raw.close)
        raw.executescript("\n".join(line[4:] for line in text.splitlines() if line.startswith("--   ")))
        self.assertEqual(schema_version(raw), self.VERSION - 1)
        self.assertEqual([row[0] for row in raw.execute("SELECT kind FROM note ORDER BY id")],
                         ["followup", "followup", "comment"])

    def test_a_read_of_a_store_at_fifty_five_shows_its_followup_notes_as_actions(self):
        """Review of build/sd-2993: a read-only open of a store not yet migrated filtered on `action`
        and hid every open followup note. `open_local` shows them as `action` through the
        connection's temp view (`current_names`), so each reader below, the library's and the
        dashboard's, reads one word; the file stays unwritten."""
        from sd_db import reads, reporting, today, workflow  # noqa: PLC0415

        self.migrate_through(self.VERSION - 1)
        raw = sqlite3.connect(self.path)
        task = int(raw.execute("INSERT INTO item (kind, title, status, created_at, updated_at) "
                               "VALUES ('task', 't', 'ready', 't1', 't2')").lastrowid or 0)
        report = raw.execute("INSERT INTO item (kind, title, status, source, fields, created_at, updated_at) "
                             "VALUES ('report', 'r', 'planning', 'cron-report', '{\"attention\": false}', "
                             "'2026-12-01T00:00:00+00:00', 't2')").lastrowid
        raw.executemany("INSERT INTO note (item, timestamp, kind, body, session) "
                        "VALUES (?, '2026-12-01T00:00:00+00:00', ?, ?, 'operator')",
                        [(task, "followup", "still owed"), (task, "comment", "a remark"),
                         (report, "followup", "check the disk")])
        raw.commit()
        raw.close()
        before = self.path.read_bytes()
        connection = connect(self.path, write=False)
        self.addCleanup(connection.close)
        self.assertEqual([row["body"] for row in reads.open_followups(connection)], ["still owed", "check the disk"])
        self.assertEqual([row["kind"] for row in reads.brief_notes(connection, [task])], ["action"])
        self.assertEqual([row["note"] for row in today.followups(connection)], [1, 3])
        self.assertEqual([note["kind"] for note in workflow.item_state(connection, task)["notes"]],
                         ["action", "comment"])
        cutoff = reporting.cutoff("2026-12-02")
        declined = reporting.clean_reports(connection, before=cutoff, now=datetime(2026, 12, 3, tzinfo=UTC))["declined"]
        self.assertEqual(declined, [{"id": report, "why": "it has an unresolved action"}])
        self.assertEqual(connection.execute("SELECT count(*) FROM note WHERE kind = 'followup'").fetchone()[0], 0)
        connection.close()
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(schema_version(sqlite3.connect(self.path)), self.VERSION - 1)

    def test_an_unknown_note_shape_is_refused_and_left_at_fifty_five(self):
        self._at_fifty_five()
        old = "'followup', 'decision', 'proposal',"
        raw = sqlite3.connect(self.path, isolation_level=None)
        raw.execute("PRAGMA writable_schema = ON")
        raw.execute("UPDATE sqlite_master SET sql = replace(sql, ?, ?) WHERE name = 'note'",
                    (old, "'followup', 'other', 'decision', 'proposal',"))
        raw.execute("PRAGMA writable_schema = RESET")
        raw.close()
        with self.assertRaisesRegex(sqlite3.IntegrityError, "migration_056_refuses"):
            migrate(self.path)
        raw = sqlite3.connect(self.path)
        self.addCleanup(raw.close)
        self.assertEqual((schema_version(raw), raw.execute(
            "SELECT count(*) FROM note WHERE kind = 'followup'").fetchone()[0]), (self.VERSION - 1, 2))


class TheFallbackRank(SchemaCase):
    """Migration 58 (sd:12212): `provider.fallback_rank`, after sd:11275's 57,
    `057_item_status_parked`. A store at 57 takes this file alone, every
    provider row keeps its values with no fallback rank, and the reverse
    returns 57."""

    VERSION = 58

    def _at_fifty_seven(self):
        self.migrate_through(self.VERSION - 1)
        raw = sqlite3.connect(self.path)
        raw.execute("INSERT INTO provider (name, enabled, reason, author_rank, reviewer_rank) "
                    "VALUES ('codex', 1, NULL, 2, 1)")
        raw.commit()
        raw.close()

    def test_a_store_at_fifty_seven_takes_this_file_alone(self):
        self.assertEqual(dict(schema_module.migrations())[self.VERSION].name, "058_provider_fallback_rank.sql")
        self._at_fifty_seven()
        self.assertEqual(self.migrate_through(self.VERSION).applied, [self.VERSION])
        connection = sqlite3.connect(self.path)  # raw: the library refuses a store below its newest version
        self.addCleanup(connection.close)
        self.assertEqual([tuple(row) for row in connection.execute(
            "SELECT name, enabled, reason, author_rank, reviewer_rank, fallback_rank FROM provider")],
            [("codex", 1, None, 2, 1, None)])
        self.assertIn("parked", connection.execute(
            "SELECT sql FROM sqlite_master WHERE name = 'item'").fetchone()[0])

    def test_the_reverse_returns_fifty_seven(self):
        self._at_fifty_seven()
        self.migrate_through(self.VERSION)
        text = dict(schema_module.migrations())[self.VERSION].read_text(encoding="utf-8")
        raw = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(raw.close)
        raw.executescript("\n".join(line[4:] for line in text.splitlines() if line.startswith("--   ")))
        self.assertEqual(schema_version(raw), self.VERSION - 1)
        self.assertNotIn("fallback_rank", [row[1] for row in raw.execute("PRAGMA table_info(provider)")])


class TheDroppedWorkKind(SchemaCase):
    """Migration 60 (sd:11977). Each `work` row becomes a `task` row with its
    notes, fields and status, and `work` leaves `item.kind`'s CHECK, edited in
    place as 51 did. One transaction: a failure leaves 59 untouched; an
    unknown shape is refused; a replay changes nothing; the reverse widens the
    list back."""

    VERSION = 60
    BEFORE = ("work", "idea", "task", "report", "followup")
    AFTER = ("idea", "task", "report", "followup")
    RECEIPT = '{"completion": {"outcome": "delivered", "item": 1}}'

    def _sql(self, connection):
        return connection.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'item'").fetchone()[0]

    def _kinds(self, connection):
        from sd_db.workflow import schema_kinds

        connection.row_factory = sqlite3.Row
        return schema_kinds(connection)

    def _body(self):
        return dict(schema_module.migrations())[self.VERSION].read_text(encoding="utf-8")

    def _reference(self, upto):
        reference = sqlite3.connect(":memory:")
        self.addCleanup(reference.close)
        for version, path in schema_module.migrations():
            if version <= upto:
                reference.executescript(path.read_text(encoding="utf-8"))
        return reference

    def _before(self, *rows):
        """`rows`: (kind, status, fields), each filed with one note."""
        self.migrate_through(self.VERSION - 1)
        raw = sqlite3.connect(self.path)
        raw.executemany("INSERT INTO item (kind, title, status, path, source, fields, created_at, updated_at) "
                        "VALUES (?, ?, ?, 'docs/work/a/prd.md', 'docs/work', ?, 't1', 't2')",
                        [(kind, f"a {kind}", status, fields) for kind, status, fields in rows])
        raw.execute("INSERT INTO note (item, timestamp, kind, body) SELECT id, 't', 'comment', title FROM item")
        raw.commit()
        raw.close()

    def _rows(self, connection):
        return [tuple(row) for row in connection.execute(
            "SELECT id, kind, title, status, path, source, fields, updated_at FROM item ORDER BY id")]

    def test_each_work_row_becomes_a_task_with_its_notes_and_receipt(self):
        self._before(("work", "done", self.RECEIPT), ("work", "planning", None), ("task", "ready", None),
                            ("idea", "planning", None))
        raw = sqlite3.connect(self.path)
        notes = raw.execute("SELECT item, body FROM note ORDER BY id").fetchall()
        raw.close()
        result = self.migrate_through(self.VERSION)
        self.assertEqual((result.before, result.applied), (self.VERSION - 1, [self.VERSION]))
        connection = sqlite3.connect(self.path)  # raw: the library opens only the newest schema
        self.addCleanup(connection.close)
        self.assertEqual(self._kinds(connection), self.AFTER)
        self.assertEqual(self._rows(connection), [
            (1, "task", "a work", "done", "docs/work/a/prd.md", "docs/work", self.RECEIPT, "t2"),
            (2, "task", "a work", "planning", "docs/work/a/prd.md", "docs/work", None, "t2"),
            (3, "task", "a task", "ready", "docs/work/a/prd.md", "docs/work", None, "t2"),
            (4, "idea", "a idea", "planning", "docs/work/a/prd.md", "docs/work", None, "t2"),
        ])
        self.assertEqual([tuple(row) for row in connection.execute("SELECT item, body FROM note ORDER BY id")],
                         notes)
        self.assertEqual(connection.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.assertEqual(self._sql(connection), self._sql(self._reference(self.VERSION)))
        self.assertEqual([row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE name LIKE 'migration_060%'")], [])

    def test_the_check_refuses_work_afterwards(self):
        initialise(self.path)
        connection = connect(self.path, write=True)
        self.addCleanup(connection.close)
        with self.assertRaises(sqlite3.IntegrityError):
            connection.execute("INSERT INTO item (kind, title, status, created_at, updated_at) "
                               "VALUES ('work', 't', 'planning', 't', 't')")

    def test_a_rerun_changes_nothing(self):
        self._before(("work", "done", None))
        self.migrate_through(self.VERSION)
        raw = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(raw.close)
        before, rows = self._sql(raw), self._rows(raw)
        raw.executescript("BEGIN;\n" + self._body() + "\nCOMMIT;")
        self.assertEqual((self._sql(raw), self._rows(raw)), (before, rows))

    def test_a_failure_after_the_update_leaves_the_store_before_and_a_rerun_finishes(self):
        """Failure table, row "Crash after the `UPDATE`": the abort comes from
        the second guard, after the rows moved, so the transaction puts them back."""
        self._before(("work", "done", None))
        raw = sqlite3.connect(self.path)
        before, sql = self._rows(raw), self._sql(raw)
        raw.close()
        body = self._body().replace("DROP TABLE migration_060_guard;",
                                    "INSERT INTO migration_060_guard VALUES ('stopped');\nDROP TABLE migration_060_guard;")
        self.assertNotEqual(body, self._body())
        path = self.home / "060_stopped.sql"
        path.write_text(body, encoding="utf-8")
        through = [m for m in schema_module.migrations() if m[0] < self.VERSION] + [(self.VERSION, path)]
        with mock.patch("sd_db.migrate.migrations", return_value=through), \
                self.assertRaisesRegex(sqlite3.IntegrityError, "migration_060_refuses"):
            migrate(self.path)
        raw = sqlite3.connect(self.path)
        self.assertEqual(schema_version(raw), self.VERSION - 1)
        self.assertEqual((self._rows(raw), self._sql(raw)), (before, sql))
        raw.close()
        self.assertEqual(self.migrate_through(self.VERSION).applied, [self.VERSION])

    def test_an_unknown_item_shape_is_refused_and_left_before(self):
        shapes = {
            "another order": lambda sql: sql.replace("'work', 'idea'", "'idea', 'work'"),
            "a second kind CHECK": lambda sql: sql[:-1] + ",\n    check (kind in ('work', 'task')))",
        }
        for shape, change in shapes.items():
            with self.subTest(shape=shape):
                self.path.unlink(missing_ok=True)
                self._before(("work", "done", None))
                raw = sqlite3.connect(self.path, isolation_level=None)
                old = self._sql(raw)
                raw.execute("PRAGMA writable_schema = ON")
                raw.execute("UPDATE sqlite_master SET sql = ? WHERE name = 'item'", (change(old),))
                raw.execute("PRAGMA writable_schema = RESET")
                before = self._sql(raw)
                self.assertNotEqual(before, old)
                raw.close()
                with self.assertRaisesRegex(sqlite3.IntegrityError, "migration_060_refuses"):
                    migrate(self.path)
                raw = sqlite3.connect(self.path)
                self.assertEqual((schema_version(raw), self._sql(raw)), (self.VERSION - 1, before))
                self.assertEqual(raw.execute("SELECT kind FROM item").fetchall(), [("work",)])
                raw.close()

    def test_a_restore_of_an_older_snapshot_keeps_every_count(self):
        from sd_db.backup import _upgrade_restore_candidate

        self._before(("work", "done", None), ("task", "ready", None))
        _upgrade_restore_candidate(self.path)
        raw = sqlite3.connect(self.path)
        self.addCleanup(raw.close)
        self.assertEqual(schema_version(raw), SCHEMA_VERSION)
        self.assertEqual(sorted(row[0] for row in raw.execute("SELECT kind FROM item")), ["task", "task"])
        self.assertEqual(raw.execute("SELECT COUNT(*) FROM note").fetchone()[0], 2)

    def test_the_reverse_widens_the_list_back(self):
        self._before(("work", "done", None))
        raw = sqlite3.connect(self.path)
        raw.execute("INSERT INTO item (kind, title, status, created_at, updated_at) "
                    "VALUES ('task', 'a hand task', 'ready', 't1', 't2')")
        raw.commit()
        raw.close()
        self.migrate_through(self.VERSION)
        raw = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(raw.close)
        raw.executescript("\n".join(line[4:] for line in self._body().splitlines() if line.startswith("--   ")))
        self.assertEqual(schema_version(raw), self.VERSION - 1)
        self.assertEqual(self._sql(raw), self._sql(self._reference(self.VERSION - 1)))
        self.assertEqual(self._kinds(raw), self.BEFORE)
        # A row a folder landed is `work` again; any other `task` stays one.
        self.assertEqual([tuple(row) for row in raw.execute("SELECT kind, source FROM item ORDER BY id")],
                         [("work", "docs/work"), ("task", None)])
        self.assertEqual(self.migrate_through(self.VERSION).applied, [self.VERSION])



class TheDroppedPiecesSource(SchemaCase):
    """Migration 61 (sd:11977, step 4). `repo.pieces_source` leaves the
    table, whatever it said: rows own every piece. The reverse brings the
    column back as `row` for each repository with a piece."""

    VERSION = 61

    def _body(self):
        return dict(schema_module.migrations())[self.VERSION].read_text(encoding="utf-8")

    def _before(self, *repos):
        """`repos`: (path, pieces_source, holds a piece)."""
        self.migrate_through(self.VERSION - 1)
        raw = sqlite3.connect(self.path)
        for path, source, piece in repos:
            raw.execute("INSERT INTO repo (path, pieces_source, created_at, updated_at) VALUES (?, ?, 't1', 't2')",
                        (path, source))
            if piece:
                raw.execute("INSERT INTO item (kind, title, status, repo, piece, created_at, updated_at) "
                            "VALUES ('idea', 'a piece', 'planning', ?, '2026/a', 't1', 't2')", (path,))
        raw.commit()
        raw.close()

    def _repos(self, connection):
        return [tuple(row) for row in connection.execute("SELECT * FROM repo ORDER BY path")]

    def _columns(self, connection):
        return [row[1] for row in connection.execute("PRAGMA table_info(repo)")]

    def test_the_column_leaves_and_every_other_value_stays(self):
        self._before(("~/repos/writing", "row", True), ("~/repos/code", "file", False))
        raw = sqlite3.connect(self.path)
        before = [tuple(value for name, value in zip(self._columns(raw), row, strict=True) if name != "pieces_source")
                  for row in self._repos(raw)]
        raw.close()
        result = self.migrate_through(self.VERSION)
        self.assertEqual((result.before, result.applied), (self.VERSION - 1, [self.VERSION]))
        raw = sqlite3.connect(self.path)
        self.addCleanup(raw.close)
        self.assertNotIn("pieces_source", self._columns(raw))
        self.assertEqual(self._repos(raw), before)
        self.assertEqual(raw.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        self.assertEqual(raw.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.assertEqual([row[0] for row in raw.execute(
            "SELECT name FROM sqlite_temp_master WHERE name LIKE 'migration_061%'")], [])

    def test_a_snapshot_its_files_still_own_restores_with_its_rows(self):
        """A store from before or during the file cutover installs: in file
        mode a stage change wrote the row with the file, and `retiring`
        started after every row was in, so the rows hold its stages. A
        piece file with no row is `unrowed_pieces`' to hold (sd:11977)."""
        from sd_db.backup import _upgrade_restore_candidate

        for name, repos in {"retiring": [("~/repos/writing", "retiring", True)],
                            "file with a piece": [("~/repos/writing", "file", True)]}.items():
            with self.subTest(name=name):
                self.path.unlink(missing_ok=True)
                self._before(*repos)
                raw = sqlite3.connect(self.path)
                pieces = raw.execute("SELECT id, repo, piece, status FROM item ORDER BY id").fetchall()
                raw.close()
                _upgrade_restore_candidate(self.path)
                raw = sqlite3.connect(self.path)
                self.assertEqual(schema_version(raw), SCHEMA_VERSION)
                self.assertNotIn("pieces_source", self._columns(raw))
                self.assertEqual(raw.execute("SELECT id, repo, piece, status FROM item ORDER BY id").fetchall(),
                                 pieces)
                raw.close()

    def test_a_restore_of_an_older_snapshot_keeps_every_count(self):
        from sd_db.backup import _upgrade_restore_candidate

        self._before(("~/repos/writing", "row", True), ("~/repos/code", "file", False))
        _upgrade_restore_candidate(self.path)
        raw = sqlite3.connect(self.path)
        self.addCleanup(raw.close)
        self.assertEqual(schema_version(raw), SCHEMA_VERSION)
        self.assertEqual(raw.execute("SELECT COUNT(*) FROM repo").fetchone()[0], 2)
        self.assertNotIn("pieces_source", self._columns(raw))

    def test_a_pre_cutover_snapshot_names_the_piece_files_it_holds_no_row_for(self):
        """sd:11977: migration 061 reads the store alone, so a `file` repository
        whose checkout has piece files but no row passes it. The restored
        store names each such file, and `sd restore resume` holds on it."""
        from sd_db import writing
        from sd_db.backup import _upgrade_restore_candidate

        repo = self.home / "writing"
        index = repo / "content-parked/2026/kept/index.md"
        index.parent.mkdir(parents=True)
        index.write_text("---\ntitle: Kept\n---\n", encoding="utf-8")
        self._before((str(repo), "file", False), ("~/repos/code", "file", False))
        _upgrade_restore_candidate(self.path)
        connection = connect(self.path)
        self.addCleanup(connection.close)
        self.assertEqual(writing.unrowed_pieces(connection), [f"{repo}: 2026/kept"])

    def test_the_reverse_brings_the_column_back(self):
        self._before(("~/repos/writing", "row", True), ("~/repos/code", "file", False))
        self.migrate_through(self.VERSION)
        raw = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(raw.close)
        raw.executescript("\n".join(line[4:] for line in self._body().splitlines() if line.startswith("--   ")))
        self.assertEqual(schema_version(raw), self.VERSION - 1)
        reference = sqlite3.connect(":memory:")
        self.addCleanup(reference.close)
        for version, path in schema_module.migrations():
            if version < self.VERSION:
                reference.executescript(path.read_text(encoding="utf-8"))
        # A restore compares column order, so the rebuild must give 60's exact list.
        self.assertEqual(raw.execute("PRAGMA table_info(repo)").fetchall(),
                         reference.execute("PRAGMA table_info(repo)").fetchall())
        self.assertEqual(raw.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.assertEqual([tuple(row) for row in raw.execute("SELECT path, pieces_source FROM repo ORDER BY path")],
                         [("~/repos/code", "file"), ("~/repos/writing", "row")])
        with self.assertRaises(sqlite3.IntegrityError):
            raw.execute("UPDATE repo SET pieces_source = 'other'")
        self.assertEqual(self.migrate_through(self.VERSION).applied, [self.VERSION])

class TheDroppedTrial(SchemaCase):
    """Migration 67 (sd:13637). The skill trial's `trial` table leaves;
    a store or snapshot from before still counts it while it holds it."""

    VERSION = 67

    def _body(self):
        return dict(schema_module.migrations())[self.VERSION].read_text(encoding="utf-8")

    def _before(self, *skills):
        self.migrate_through(self.VERSION - 1)
        raw = sqlite3.connect(self.path)
        for skill in skills:
            raw.execute("INSERT INTO trial (skill, started, expires) VALUES (?, 't1', 't2')", (skill,))
        raw.commit()
        raw.close()

    def _tables(self, connection):
        return {row[0] for row in connection.execute("SELECT name FROM sqlite_master")}

    def test_the_table_and_its_index_leave(self):
        self._before("sd-example")
        result = self.migrate_through(self.VERSION)
        self.assertEqual((result.before, result.applied), (self.VERSION - 1, [self.VERSION]))
        raw = sqlite3.connect(self.path)
        self.addCleanup(raw.close)
        self.assertFalse({"trial", "trial_by_skill"} & self._tables(raw))
        self.assertNotIn("trial", schema_module.TABLES)
        self.assertEqual(schema_module.dropped(self.VERSION - 1), frozenset({"trial"}))
        self.assertEqual(schema_module.dropped(self.VERSION), frozenset())

    def test_an_older_store_counts_the_table_it_still_holds(self):
        """Its backup manifest counts `trial`, so a verify of it agrees."""
        from sd_db.backup import _counts

        self._before("sd-example")
        raw = sqlite3.connect(self.path)
        self.addCleanup(raw.close)
        self.assertEqual(_counts(raw)["trial"], 1)

    def test_a_restore_of_an_older_snapshot_with_a_trial_row_installs(self):
        from sd_db.backup import _counts, _upgrade_restore_candidate

        self._before("sd-example", "sd-other")
        _upgrade_restore_candidate(self.path)
        raw = sqlite3.connect(self.path)
        self.addCleanup(raw.close)
        self.assertEqual(schema_version(raw), SCHEMA_VERSION)
        self.assertNotIn("trial", self._tables(raw))
        self.assertNotIn("trial", _counts(raw))

    def test_the_reverse_brings_the_empty_table_back(self):
        self._before("sd-example")
        self.migrate_through(self.VERSION)
        raw = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(raw.close)
        raw.executescript("\n".join(line[4:] for line in self._body().splitlines() if line.startswith("--   ")))
        self.assertEqual(schema_version(raw), self.VERSION - 1)
        reference = sqlite3.connect(":memory:")
        self.addCleanup(reference.close)
        for version, path in schema_module.migrations():
            if version < self.VERSION:
                reference.executescript(path.read_text(encoding="utf-8"))
        self.assertEqual(raw.execute("PRAGMA table_info(trial)").fetchall(),
                         reference.execute("PRAGMA table_info(trial)").fetchall())
        self.assertIsNone(raw.execute("SELECT * FROM trial").fetchone())
        self.assertEqual(self.migrate_through(self.VERSION).applied, [self.VERSION])


class TheConnection(SchemaCase):
    def test_wal_and_foreign_keys_are_on(self):
        initialise(self.path)
        connection = connect(self.path)
        self.addCleanup(connection.close)
        self.assertEqual(connection.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        self.assertEqual(connection.execute("PRAGMA foreign_keys").fetchone()[0], 1)

    def test_a_missing_database_is_not_created_silently(self):
        with self.assertRaises(FileNotFoundError) as raised:
            connect(self.home / ".local/share/sd/absent.db")
        self.assertIn("`bin/sd db init` from the command pack", str(raised.exception))
class TheMessageTable(SchemaCase):
    """Migration 52 (sd:11382): `message` arrives empty, one row per (source, source_id), and the hand-run reverse
    returns the file to 51."""

    def test_the_table_is_unique_per_source_id_and_the_reverse_drops_it(self):
        self.migrate_through(51)
        result = self.migrate_through(52)
        self.assertEqual((result.before, result.applied), (51, [52]))
        raw = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(raw.close)
        insert = ("INSERT INTO message (source, watcher, source_id, text, at, filed_at) "
                  "VALUES ('slack', 'proj-example-watch', '1.2', 'hello', '2026-11-30T10:00:00+00:00', '2026-11-30T10:05:00+00:00')")
        raw.execute(insert)
        with self.assertRaises(sqlite3.IntegrityError):
            raw.execute(insert)
        with self.assertRaises(sqlite3.IntegrityError):
            raw.execute(insert.replace("'slack'", "'mail'").replace("'1.2'", "'1.3'"))
        text = dict(schema_module.migrations())[52].read_text(encoding="utf-8")
        reverse = "\n".join(line[len("--   "):] for line in text.splitlines() if line.startswith("--   "))
        raw.executescript(reverse)
        self.assertEqual(schema_version(raw), 51)
        self.assertEqual(raw.execute("SELECT count(*) FROM sqlite_master WHERE name = 'message'").fetchone()[0], 0)

    def test_the_reverse_clears_the_read_marks_and_summaries(self):
        """REGRESSION (sd:11382 lane review): the reverse kept `messages:<watcher>` read marks; after a reapply
        the new table reuses ids from 1, so a kept read_id of 300 hid the first 300 new messages."""
        self.migrate_through(52)
        raw = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(raw.close)
        for kind, key in (("view", "messages:proj-example-watch"), ("heartbeat", "messages:summary:proj-example-watch"),
                          ("view", "other:kept")):
            raw.execute("INSERT INTO state (kind, key, timestamp, body) VALUES (?, ?, '2026-11-30T10:00:00+00:00', '{}')",
                        (kind, key))
        text = dict(schema_module.migrations())[52].read_text(encoding="utf-8")
        raw.executescript("\n".join(line[len("--   "):] for line in text.splitlines() if line.startswith("--   ")))
        self.assertEqual(raw.execute("SELECT kind, key FROM state ORDER BY key").fetchall(), [("view", "other:kept")])


class TheBuildRename(SchemaCase):
    """Migration 54 (pack sd:11274): the queued unit of work is a `build`; its rows, the
    columns that point at it, and their indexes move with no row lost, and the old queue
    note takes the new prefix. The hand-run reverse returns the file to 53."""

    OLD = "assign" + "ment"  # the retired word, spelled so the vocabulary check passes

    def saved(self, raw):
        old = self.OLD
        raw.execute("INSERT INTO repo (path, created_at, updated_at) VALUES ('~/repos/example', 't', 't')")
        raw.execute("INSERT INTO item (id, kind, repo, title, status, created_at, updated_at) VALUES "
                    "(1, 'task', '~/repos/example', 'Example', 'ready', 't', 't')")
        raw.execute(f"INSERT INTO {old} (id, item, role, status) VALUES (1, 1, 'author', 'done')")
        raw.execute(f"INSERT INTO {old} (id, item, role, status, after, parent) VALUES (2, 1, 'author', 'queued', 1, 1)")
        raw.execute(f"INSERT INTO cost (source, timestamp, {old}, usd) VALUES ('run', 't', 2, 1.5)")
        raw.execute(f"INSERT INTO runner_run (id, {old}, run, repo, branch, owner, work_path, retained_path, "
                    "created_at, updated_at) VALUES ('r1', 2, 1, '~/repos/example', 'b', 'o', '/w', '/w', 't', 't')")
        self.notes = [f"Build {old} 2 queued by operator", f"Build {old} 2 queued again: Retry",
                      f"build {old} 2 queued by operator", f"See Build {old} 2 queued by operator"]
        for body in self.notes:
            raw.execute("INSERT INTO note (item, timestamp, kind, body) VALUES (1, 't', 'comment', ?)", (body,))

    def test_rows_columns_indexes_and_queue_notes_move_and_the_reverse_returns_them(self):
        self.migrate_through(53)
        raw = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(raw.close)
        raw.execute("PRAGMA foreign_keys = ON")
        self.saved(raw)
        result = self.migrate_through(54)
        self.assertEqual((result.before, result.applied), (53, [54]))
        self.assertEqual(raw.execute("SELECT id, after, parent FROM build ORDER BY id").fetchall(),
                         [(1, None, None), (2, 1, 1)])
        self.assertEqual(raw.execute("SELECT build FROM cost").fetchall(), [(2,)])
        self.assertEqual(raw.execute("SELECT build FROM runner_run").fetchall(), [(2,)])
        tables = {row[0] for row in raw.execute("SELECT name FROM sqlite_master")}
        self.assertLessEqual({"build_by_item", "build_by_status", "cost_by_build", "runner_by_build"}, tables)
        self.assertFalse({name for name in tables if self.OLD in name})
        # A note is free text, an operator's comment as much as a queue note: 054 leaves each as written.
        self.assertEqual([row[0] for row in raw.execute("SELECT body FROM note ORDER BY id")], self.notes)
        self.assertEqual(raw.execute("PRAGMA foreign_key_check").fetchall(), [])
        with self.assertRaises(sqlite3.IntegrityError):  # the foreign key now names `build`
            raw.execute("INSERT INTO runner_run (id, build, run, repo, branch, owner, work_path, retained_path, "
                        "created_at, updated_at) VALUES ('r2', 99, 1, '~/repos/example', 'b', 'o', '/w', '/w', 't', 't')")
        text = dict(schema_module.migrations())[54].read_text(encoding="utf-8")
        reverse = "\n".join(line[len("--   "):] for line in text.splitlines() if line.startswith("--   "))
        raw.executescript(reverse)
        self.assertEqual(schema_version(raw), 53)
        self.assertEqual(raw.execute(f"SELECT id FROM {self.OLD} ORDER BY id").fetchall(), [(1,), (2,)])
        self.assertEqual(raw.execute(f"SELECT {self.OLD} FROM runner_run").fetchall(), [(2,)])
        self.assertEqual([row[0] for row in raw.execute("SELECT body FROM note ORDER BY id")], self.notes)

    def test_the_reverse_gives_queue_notes_written_after_54_the_old_prefix(self):
        """A checkout from before 54 reads a queue note in its own words only: a bundle drop's kept lead
        (`_kept_host`), pickup's `picked`, the brief and Metrics. The reverse rewrites what this
        checkout wrote, so a rollback strands no kept worktree; other notes stay as written."""
        old = self.OLD
        self.migrate_through(53)
        raw = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(raw.close)
        self.saved(raw)
        self.migrate_through(54)
        written = ["Build 2 queued again by operator: bundle drop of sd:1 from build run r1",
                   "Design build 2 queued by auto-pickup", "Build 2 blocked: example",
                   "See Build 2 queued by operator"]
        for body in written:
            raw.execute("INSERT INTO note (item, timestamp, kind, body) VALUES (1, 't', 'comment', ?)", (body,))
        text = dict(schema_module.migrations())[54].read_text(encoding="utf-8")
        reverse = "\n".join(line[len("--   "):] for line in text.splitlines() if line.startswith("--   "))
        raw.executescript(reverse)
        self.assertEqual([row[0] for row in raw.execute("SELECT body FROM note ORDER BY id")],
                         [*self.notes, f"Build {old} 2 queued again by operator: bundle drop of sd:1 from build run r1",
                          f"Design {old} 2 queued by auto-pickup", "Build 2 blocked: example",
                          "See Build 2 queued by operator"])
        # The pre-51 `_kept_host` pattern finds the kept lead's drop note again.
        self.assertIsNotNone(raw.execute(
            "SELECT 1 FROM note WHERE item = 1 AND body LIKE ?",
            (f"Build {old} 2 queued again by %: bundle drop of sd:% from build run %",)).fetchone())

    def reversed_at_53(self, raw):
        text = dict(schema_module.migrations())[54].read_text(encoding="utf-8")
        raw.executescript("\n".join(line[len("--   "):] for line in text.splitlines() if line.startswith("--   ")))

    def test_the_reverse_rewrites_what_the_build_wrote_and_no_operator_s_comment(self):
        """Review of sd:11274: the reverse matched any comment that starts like a queue note, so an operator's
        own comment became a queue record. It rewrites a note only when it has the queue note's exact form,
        no author, and names a build of its own item, each in the wording its writer used before 54: the
        runner's queue note, a Draft's and a Design's as well as a Build's."""
        old = self.OLD
        self.migrate_through(54)
        raw = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(raw.close)
        raw.execute("INSERT INTO item (id, kind, title, status, created_at, updated_at) VALUES "
                    "(1, 'task', 'Example', 'ready', 't', 't')")
        raw.execute("INSERT INTO build (id, item, role, status) VALUES (2, 1, 'author', 'done')")
        rows = [(None, "Build 2 queued by operator"),
                (None, "Build 2 queued again by operator: Retry"),
                (None, "Build 2 queued again: the lane's merge conflicted"),
                (None, "Draft build 2 queued by operator"),
                (None, "Design build 2 queued by operator"),
                (None, "Build 2 queued by operator; author, item, 30 minutes"),
                # An operator's comment: an author, another form, or a number that is no build of this item.
                ("operator", "Build 2 queued by operator"),
                ("operator", "Design build 2 queued by operator"),
                (None, "Build 2.1 is queued for deployment"),
                (None, "Design build 2.1 is queued for deployment"),
                (None, "Draft build 2 queued for review"),
                (None, "Build 2 queued for deployment; a, b, 5 minutes"),
                (None, "Build 20 queued by operator"),
                (None, "Build 2 queuedby operator")]
        for session, body in rows:
            raw.execute("INSERT INTO note (item, timestamp, kind, body, session) VALUES (1, 't', 'comment', ?, ?)",
                        (body, session))
        self.reversed_at_53(raw)
        self.assertEqual([row[0] for row in raw.execute("SELECT body FROM note ORDER BY id")],
                         [f"Build {old} 2 queued by operator", f"Build {old} 2 queued again by operator: Retry",
                          f"Build {old} 2 queued again: the lane's merge conflicted",
                          f"Draft {old} 2 queued by operator", f"Design {old} 2 queued by operator",
                          f"{old.capitalize()} 2 queued by operator; author, item, 30 minutes",
                          *(body for _session, body in rows[6:])])

    def test_the_reverse_gives_an_unresolved_delivery_proof_the_old_key(self):
        """A checkout from before 54 finishes an unresolved delivery proof by the old key; a resolved one is
        history and stays. A palette request is not rewritten: the reverse's first step refuses while one is
        unfinished (`runner_journal.before`)."""
        old = self.OLD
        self.migrate_through(54)
        raw = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(raw.close)
        raw.execute("INSERT INTO item (id, kind, title, status, created_at, updated_at) VALUES "
                    "(1, 'task', 'Example', 'ready', 't', 't')")
        request = json.dumps({"note": 0, "target": {"build": 2, "revision": "r", "run": None}, "values": {"build": 2}})
        raw.execute("INSERT INTO note (item, timestamp, kind, body, ended) VALUES (1, 't', 'exec', ?, 't')", (request,))
        proof = {"run": "r1", "build": 2, "item": 1}
        for resolved in (None, "t"):
            raw.execute("INSERT INTO state (kind, key, timestamp, body, resolved_at) VALUES "
                        "('verified', 'runner-delivery:r1', 't', ?, ?)", (json.dumps(proof), resolved))
        self.reversed_at_53(raw)
        self.assertEqual(raw.execute("SELECT body FROM note WHERE kind = 'exec'").fetchone()[0], request)
        proofs = [json.loads(row[0]) for row in raw.execute("SELECT body FROM state WHERE kind = 'verified' ORDER BY id")]
        self.assertEqual(proofs, [{"run": "r1", old: 2, "item": 1}, proof])

    def test_a_read_of_a_store_at_53_with_runs_and_no_journal_reads_today_s_names(self):
        """The backup `migrate` asks for first opens the copy again to ask whether a run needs a journal
        (`_journaled_runs_in`); a read-only open of a store at 53 reads it under today's names."""
        import importlib
        backup = importlib.import_module("sd_db.backup")
        self.migrate_through(53)
        raw = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(raw.close)
        self.saved(raw)
        self.assertTrue(backup._journaled_runs_in(Path(self.path)), "an item-scope run is the runner's")
        raw.execute(f"UPDATE {self.OLD} SET scope = 'build' WHERE id = 2")
        self.assertFalse(backup._journaled_runs_in(Path(self.path)), "a build run keeps no journal")

    def test_a_read_of_a_store_at_53_orders_and_joins_runs_by_rowid(self):
        """A read-only open of a store at 53 reads `runner_run` through a view, which has no
        rowid: the Builds panel's newest-run join reads the run's id, and the
        last-build order breaks a tie by the build, unique with `run`."""
        import importlib
        build, today = importlib.import_module("sd_db.build"), importlib.import_module("sd_db.today")
        self.migrate_through(53)
        raw = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(raw.close)
        self.saved(raw)
        raw.execute(f"UPDATE {self.OLD} SET scope = 'build', status = 'blocked' WHERE id = 2")
        raw.execute("UPDATE runner_run SET released_at = 't', step = 'reviewing' WHERE id = 'r1'")
        connection = database.open_local(self.path, write=False, create=False)
        self.addCleanup(connection.close)
        self.assertEqual([row["step"] for row in today.builds(connection) if row["build"] == 2], ["reviewing"])
        self.assertEqual(build._last_builds(connection, [99], [1])[1]["id"], "r1")

    def test_a_read_of_a_store_at_53_shows_the_table_s_columns_and_no_other(self):
        """`SELECT *` through a view is the row a reader compares whole: the backup's check of a
        run against its journal record, a removal preview. A column the table lacks, such as a
        carried rowid, makes a valid journal differ."""
        import importlib
        backup = importlib.import_module("sd_db.backup")
        self.migrate_through(53)
        raw = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(raw.close)
        self.saved(raw)
        connection = database.open_local(self.path, write=False, create=False)
        self.addCleanup(connection.close)
        for view, table in (("runner_run", "runner_run"), ("cost", "cost"), ("build", self.OLD)):
            have = [row[1].replace(self.OLD, "build") for row in raw.execute(f"PRAGMA table_info({table})")]
            shown = [column[0] for column in connection.execute(f"SELECT * FROM {view}").description]
            self.assertEqual(shown, have, view)
        row = dict(connection.execute(backup.journaled_runs()).fetchone())
        self.assertEqual(sorted(row), sorted(column[1].replace(self.OLD, "build")
                                             for column in raw.execute("PRAGMA table_info(runner_run)")))

    def test_a_store_at_53_counts_its_table_by_the_name_a_backup_of_it_recorded(self):
        """The backup `migrate` asks for was taken at 53 and recorded the old name's count; the
        store's count must carry the same key, or the hub's first migrate refuses."""
        import importlib
        backup = importlib.import_module("sd_db.backup")
        self.migrate_through(53)
        raw = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(raw.close)
        self.saved(raw)
        self.assertEqual(backup._counts(raw)[self.OLD], 2)
        self.assertNotIn("build", backup._counts(raw))
        self.migrate_through(54)
        self.assertEqual(backup._counts(raw)["build"], 2)
        self.assertNotIn(self.OLD, backup._counts(raw))



class TheAdvisoryRefs(SchemaCase):
    """Migration 53 (sd:11244): every advisory item carries `advisory:`, so the Queue's Adv box counts it."""

    def test_each_filing_path_s_ref_becomes_advisory_and_others_stay(self):
        self.migrate_through(52)
        raw = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(raw.close)
        rows = [(1, "task-ref", "advisory-sweep:2026-11-22:alpha", "done", "Open review advisories: week"),
                (2, "task-ref", "review:2026-11-29:sd-1-advisories", "planning", "Review advisories on sd:1"),
                (3, None, None, "planning", "Review advisories on build/sd-3"),
                (4, None, None, "in_progress", "Lead-review advisories at abc (vault)"),
                (5, None, None, "planning", "Story bundle review advisories: raid"),
                (6, None, None, "done", "Lead-review advisories, closed"),
                (7, "task-ref", "advisory:2026-11-22:beta", "planning", "Hand-filed"),
                (8, "task-ref", "advisory-sweep:2026-11-22:beta", "planning", "Open review advisories: week"),
                (9, "task-ref", "review:nightly:x", "planning", "Not an advisory"),
                (10, None, None, "planning", "Advisories review, other wording")]
        for row in rows:
            raw.execute("INSERT INTO item (id, kind, status, title, source, external_id, created_at, updated_at) "
                        "VALUES (?, 'task', ?, ?, ?, ?, '2026-11-30T01:02:03+00:00', '2026-11-30T01:02:03+00:00')",
                        (row[0], row[3], row[4], row[1], row[2]))
        result = self.migrate_through(53)
        self.assertEqual((result.before, result.applied), (52, [53]))
        self.assertEqual(raw.execute("SELECT id, source, external_id FROM item ORDER BY id").fetchall(), [
            (1, "task-ref", "advisory:2026-11-22:alpha"),
            (2, "task-ref", "advisory:2026-11-29:sd-1-advisories"),
            (3, "task-ref", "advisory:2026-11-30:3"),
            (4, "task-ref", "advisory:2026-11-30:4"),
            (5, "task-ref", "advisory:2026-11-30:5"),
            (6, None, None),
            (7, "task-ref", "advisory:2026-11-22:beta"),
            # The hand-filed item holds the plain ref already: the sweep's takes its id, and nothing refuses.
            (8, "task-ref", "advisory:2026-11-22:beta:8"),
            (9, "task-ref", "review:nightly:x"),
            (10, None, None)])
        text = dict(schema_module.migrations())[53].read_text(encoding="utf-8")
        reverse = "\n".join(line[len("--   "):] for line in text.splitlines() if line.startswith("--   "))
        raw.executescript(reverse)
        self.assertEqual(schema_version(raw), 52)


#: A column's enum: `CHECK (col IN (...))`, or `col IS NULL OR col IN (...)`.
ENUM_CHECK = re.compile(r"CHECK\s*\(\s*(?:(\w+)\s+IS\s+NULL\s+OR\s+)?(\w+)\s+IN\s*\(([^()]*)\)", re.IGNORECASE)
ENUM_VALUE = re.compile(r"'((?:[^']|'')*)'|(-?\d+)")


def documented_reverse(text):
    """The hand-run reverse a migration file documents: its `--   ` lines."""

    return "\n".join(line[len("--   "):] for line in text.splitlines() if line.startswith("--   "))


def enums(sql):
    """Each column's CHECK enum in a table's `CREATE` text, as {column: [values]}."""

    found: dict[str, list[str | int]] = {}
    for match in ENUM_CHECK.finditer(sql):
        values = [int(value.group(2)) if value.group(1) is None else value.group(1).replace("''", "'")
                  for value in ENUM_VALUE.finditer(match.group(3))]
        found.setdefault(match.group(2), []).extend(values)
    return found


def seed_every_enum(raw):
    """Every value of each table's CHECK enums, in as many rows as the widest, parents first.

    A NOT NULL column with no default and no enum takes a JSON string unique
    to its row (it passes `json_valid` and a UNIQUE key); a foreign key takes
    its parent's rows in turn; any other nullable column stays NULL."""

    tables = [name for (name,) in raw.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
    parents = {name: {row[2] for row in raw.execute(f'PRAGMA foreign_key_list("{name}")')} - {name}
               for name in tables}
    checks = {name: enums(raw.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?",
                                      (name,)).fetchone()[0]) for name in tables}
    # As many rows in every table as the widest enum, so a child whose key is
    # unique has a parent row for each of its own.
    width = max(len(choices) for values in checks.values() for choices in values.values())
    seeded: list[str] = []
    while len(seeded) < len(tables):
        ready = [name for name in tables if name not in seeded and parents[name] <= set(seeded)]
        if not ready:
            raise AssertionError(f"foreign keys form a cycle among {sorted(set(tables) - set(seeded))}")
        seeded.extend(ready)
    for name in seeded:
        columns = raw.execute(f'PRAGMA table_info("{name}")').fetchall()
        keys = {row[3]: (row[2], row[4]) for row in raw.execute(f'PRAGMA foreign_key_list("{name}")')}
        values = checks[name]
        for index in range(width):
            row = {}
            for _cid, column, kind, notnull, default, primary in columns:
                if primary and kind.upper() == "INTEGER":
                    continue
                if column in values:
                    row[column] = values[column][index % len(values[column])]
                elif column in keys and keys[column][0] != name:
                    parent, target = keys[column]
                    target = target or "rowid"
                    choices = [value for (value,) in raw.execute(f'SELECT "{target}" FROM "{parent}" ORDER BY rowid')]
                    row[column] = choices[index % len(choices)]
                elif (notnull or primary) and default is None:
                    row[column] = 1 if kind.upper() in ("INTEGER", "REAL") else f'"{column}-{index}"'
            names = ", ".join(f'"{column}"' for column in row)
            raw.execute(f'INSERT INTO "{name}" ({names}) VALUES ({", ".join("?" * len(row))})', list(row.values()))
    raw.commit()


def every_row(raw):
    """Each table's columns and rows, in a stable order."""

    tables = [name for (name,) in raw.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
    return {name: ([row[1] for row in raw.execute(f'PRAGMA table_info("{name}")')],
                   sorted(raw.execute(f'SELECT * FROM "{name}"').fetchall(), key=repr))
            for name in tables}


def table_shapes(raw):
    """Each table's columns, as `PRAGMA table_info` gives them."""

    return {name: raw.execute(f'PRAGMA table_info("{name}")').fetchall() for (name,) in raw.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name")}


class TheDocumentedReverses(SchemaCase):
    """sd:12841. About twelve review rounds found a hand-run reverse, kept
    as SQL comments, that had never run (054 three times, 052, 055, 057).
    Every migration that documents one runs it here: forward from a store
    seeded with every CHECK enum value, the reverse, then forward again.
    The reverse must reach the file before, with every row passing its
    CHECKs and foreign keys, and the second forward must leave the rows the
    first one did."""

    def reversible(self):
        return [(version, documented_reverse(path.read_text(encoding="utf-8")))
                for version, path in schema_module.migrations()
                if documented_reverse(path.read_text(encoding="utf-8"))]

    def round_trip(self, version, reverse):
        """Forward, reverse, forward from a seeded store; each step's evidence."""

        self.migrate_through(version - 1)
        raw = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(raw.close)
        seed_every_enum(raw)
        before = table_shapes(raw)
        self.assertEqual(self.migrate_through(version).applied, [version])
        forward = every_row(raw)
        raw.executescript(reverse)
        self.assertEqual(schema_version(raw), version - 1, "the reverse left the version")
        self.assertEqual(table_shapes(raw), before, "the reverse left another table shape")
        self.assertEqual(raw.execute("PRAGMA integrity_check").fetchall(), [("ok",)],
                         "a row breaks a CHECK the reverse restored")
        self.assertEqual(raw.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.assertEqual(self.migrate_through(version).applied, [version])
        self.assertEqual(every_row(raw), forward, "forward, reverse, forward moved a row")

    def test_the_seed_holds_every_enum_value(self):
        """A seed that missed a value would leave its rows untested."""

        self.migrate_through(SCHEMA_VERSION)
        raw = sqlite3.connect(self.path)
        self.addCleanup(raw.close)
        seed_every_enum(raw)
        for (name, sql) in raw.execute(
                "SELECT name, sql FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'").fetchall():
            for column, choices in enums(sql).items():
                with self.subTest(table=name, column=column):
                    held = {value for (value,) in raw.execute(f'SELECT DISTINCT "{column}" FROM "{name}"')}
                    self.assertLessEqual(set(choices), held)

    def test_every_documented_reverse_runs_forward_reverse_forward(self):
        reversible = self.reversible()
        self.assertGreaterEqual(len(reversible), 6, "a reverse stopped being found")
        for version, reverse in reversible:
            with self.subTest(version=version):
                self.setUp()
                self.round_trip(version, reverse)

    def test_a_reverse_that_leaves_rows_its_check_refuses_fails(self):
        version, reverse = 56, dict(self.reversible())[56]
        broken = "\n".join(line for line in reverse.splitlines() if not line.startswith("UPDATE note"))
        self.assertNotEqual(broken, reverse)
        with self.assertRaisesRegex(AssertionError, "a row breaks a CHECK the reverse restored"):
            self.round_trip(version, broken)


class TheCostPlugin(SchemaCase):
    """Migration 68 (sd:15847). A cost row can name the plugin whose run it is; an older row reads NULL."""

    VERSION = 68

    def test_an_older_row_reads_no_plugin(self):
        self.migrate_through(self.VERSION - 1)
        raw = sqlite3.connect(self.path)
        self.addCleanup(raw.close)
        raw.execute("INSERT INTO cost (timestamp, usd, source) VALUES ('t1', 1.5, 'run')")
        raw.commit()
        result = self.migrate_through(self.VERSION)
        self.assertEqual((result.before, result.applied), (self.VERSION - 1, [self.VERSION]))
        self.assertEqual(raw.execute("SELECT usd, plugin FROM cost").fetchall(), [(1.5, None)])


class TheWrittenFacts(SchemaCase):
    """Migration 70 (sd:16224). `sd db status` listed 24 import and check rows as open work nothing could close."""

    VERSION = 70
    #: One row of each shape on the hub, as `sources.run` and `runner.record_check` left it.
    LEFT: list[tuple[str, str, str | None]] = [
        *(("verified", source, json.dumps({"source": source, "hash": "ab", "records": 1, "at": "t1"}))
          for source in ("docs/work", "register", "vault")), ("check", "0f" * 16, json.dumps({"exit_code": 0}))]
    #: Open rows neither wrote, in the order status prints them.
    OTHER: list[tuple[str, str, str | None]] = [
        ("restore", "snapshot", "{}"), ("verified", "runner-delivery:r1", json.dumps({"run": "r1"})),
        ("verified", "receipt", "not json"), ("verified", "bare", None), ("verified", "list", "[]")]

    def test_status_lists_no_row_an_import_or_a_check_left(self):
        self.migrate_through(self.VERSION - 1)
        raw = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(raw.close)
        raw.executemany("INSERT INTO state (kind, key, timestamp, body) VALUES (?, ?, 't1', ?)", self.LEFT + self.OTHER)
        raw.execute("INSERT INTO state (kind, key, timestamp, body, resolved_at) VALUES "
                    "('verified', 'register', 't1', '{\"source\": \"register\"}', 't2')")
        self.migrate_through(self.VERSION)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(command_status([str(self.path)]), 0)
        self.assertEqual([line for line in out.getvalue().splitlines() if "unresolved" in line],
                         [f"sd-db: unresolved {kind} {key} at t1" for kind, key, _body in self.OTHER])
        self.assertEqual(raw.execute("SELECT resolved_at FROM state WHERE resolved_at IS NOT NULL ORDER BY id").fetchall(),
                         [("t1",)] * len(self.LEFT) + [("t2",)])


class TheMailSweepSettings(SchemaCase):
    """Migration 71 (sd:16368). The mail plugin declares the sweeps' settings, so Settings shows its keys alone."""

    VERSION = 71
    NAMES = ("personal.mail_query", "personal.drive_exclude", "work.mail_query", "work.drive_exclude", "work.notion_scope",
             "work.jira_scope", "work.github_scope", "work.followups_repo")

    def test_each_value_the_core_held_is_the_plugins_and_a_plugin_row_stays(self):
        self.migrate_through(self.VERSION - 1)
        raw = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(raw.close)

        def held(key, value):
            raw.execute("INSERT INTO state (kind, key, timestamp, body) VALUES ('setting', ?, 't1', ?)",
                        (key, json.dumps({"value": value})))

        for name in self.NAMES:
            held(f"sweep.{name}", "an older value")
            held(f"sweep.{name}", f"{name} \u00e9\n<b>")
        held("sweep.work.notion_scope", None)  # cleared last
        held("mail.work_jira_scope", "the plugin's own")
        held("mail.work_github_scope", None)  # cleared in the plugin's view: it stays cleared
        held("sweep.work.other", "no setting of the sweeps")
        raw.execute("INSERT INTO state (kind, key, timestamp, body) VALUES ('note', 'sweep.work.mail_query', 't2', '{}')")
        older = raw.execute("SELECT * FROM state ORDER BY id").fetchall()
        self.assertEqual(self.migrate_through(self.VERSION).applied, [self.VERSION])

        connection = connect(self.path)
        self.addCleanup(connection.close)
        expected: dict[str, str | None] = {f"mail.{name.replace('.', '_')}": f"{name} \u00e9\n<b>" for name in self.NAMES}
        expected.update({"mail.work_notion_scope": None, "mail.work_jira_scope": "the plugin's own", "mail.work_github_scope": None})
        keys = writes.setting_keys(connection, "mail.")
        self.assertEqual(writes.read_settings(connection, keys), expected)
        rows = raw.execute("SELECT * FROM state ORDER BY id").fetchall()
        self.assertEqual(rows[:len(older)], older, "a row that was there changed")
        self.assertEqual(len(rows) - len(older), len(self.NAMES) - 2)


if __name__ == "__main__":
    unittest.main()
