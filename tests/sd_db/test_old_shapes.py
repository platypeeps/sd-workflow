"""Migration 59 and `old_shapes.counts`: each old stored shape migrates to 0 rows left (pack sd:12175)."""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from sd_db import old_shapes
from sd_db import schema as schema_module
from sd_db.backup import _checkpoint_time
from sd_db.database import connect
from sd_db.migrate import migrate

from . import support

VERSION = 59
NOW = "2026-10-01T00:00:00+00:00"
RUN = "0123456789abcdef0123456789abcdef"
BARE = "2026-10-01T02:50:05.456066+00:00"


class OldShapes(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        (self.home / ".local/share/sd").mkdir(parents=True)
        self.path = self.home / ".local/share/sd/sd.db"

    def migrate_through(self, version):
        through = [m for m in schema_module.migrations() if m[0] <= version]
        with mock.patch("sd_db.migrate.migrations", return_value=through):
            return migrate(self.path)

    def _receipt(self, raw, key, body, stamp=NOW):
        raw.execute("INSERT INTO state (kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                    (key, stamp, json.dumps(body, sort_keys=True)))

    def _at_fifty_five(self):
        """A store at 58 with each shape 59 rewrites, and a current row of each kind beside it."""
        self.migrate_through(VERSION - 1)
        raw = sqlite3.connect(self.path)
        state = "INSERT INTO state (kind, key, timestamp, body) VALUES (?, ?, ?, ?)"
        raw.execute(state, ("checkpoint", RUN, NOW, BARE))                          # pre-sd:3578
        raw.execute(state, ("checkpoint", "odd-key", NOW, "not json"))              # any other bare text
        raw.execute(state, ("checkpoint", "f" * 32, NOW, json.dumps({"at": BARE})))  # current
        raw.execute(state, ("checkpoint", "build-round-head:7", NOW, json.dumps("ff" * 20)))  # current text
        old = {"protocol": 1, "item": 7, "title": "fix: x (sd:7, sd:8)", "phase": "reviewed"}
        self._receipt(raw, "ship:old", dict(old, phase="new"))                       # older row: not read
        self._receipt(raw, "ship:old", old)                                          # pre-sd:3704, newest
        self._receipt(raw, "ship:new", dict(old, closing={"head": "a" * 40, "items": [8]}))
        self._receipt(raw, "ship:pending", dict(old, pending={"closing": {"head": "b" * 40, "items": []}}))
        self._receipt(raw, "ship:no-item", {"protocol": 1, "item": None, "title": "chore: y", "phase": "new"})
        cost = "INSERT INTO cost (call_id, timestamp, source, owner_pid) VALUES (?, ?, ?, ?)"
        raw.execute(cost, (None, NOW, "reserved", 1))                               # no call id
        raw.execute(cost, (None, NOW, "sending", 2))                                # no call id
        raw.execute(cost, (None, NOW, "meter", None))                               # current: a meter row
        raw.execute(cost, ("c" * 32, NOW, "reserved", 3))                           # current
        raw.commit()
        raw.close()

    def _left(self, *, action="rewritten"):
        connection = connect(self.path, write=False)
        try:
            return {name: count for name, done, count in old_shapes.counts(connection) if done == action}
        finally:
            connection.close()

    def _table_rows(self):
        raw = sqlite3.connect(self.path)
        try:
            return {table: raw.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in ("state", "cost")}
        finally:
            raw.close()

    def test_each_rewritten_shape_reads_zero_after_56_and_no_row_moves_in_or_out(self):
        self._at_fifty_five()
        before = self._left()
        self.assertEqual(sorted(count for count in before.values() if count), [1, 2, 2], before)  # 062's read 0
        rows = self._table_rows()
        applied = self.migrate_through(VERSION).applied
        self.assertEqual(self._left(), dict.fromkeys(before, 0))
        self.assertEqual(applied, [VERSION])
        self.assertEqual(self._table_rows(), rows)

    def test_56_keeps_each_value_it_moves_and_leaves_current_rows_alone(self):
        self._at_fifty_five()
        raw = sqlite3.connect(self.path)
        current = dict(raw.execute("SELECT key, body FROM state WHERE key IN (?, ?, 'ship:new', 'ship:pending', "
                                   "'ship:no-item', 'build-round-head:7')", ("f" * 32, "x")).fetchall())
        raw.close()
        self.migrate_through(VERSION)
        raw = sqlite3.connect(self.path)
        self.addCleanup(raw.close)
        body = dict(raw.execute("SELECT key, body FROM state WHERE kind = 'checkpoint' AND key IN (?, 'odd-key')",
                                (RUN,)).fetchall())
        self.assertEqual(_checkpoint_time(body[RUN]), (datetime.fromisoformat(BARE), True))
        self.assertEqual(json.loads(body["odd-key"]), "not json")
        old = [json.loads(text) for (text,) in raw.execute(
            "SELECT body FROM state WHERE key = 'ship:old' ORDER BY id")]
        self.assertNotIn("closing", old[0])  # an older row is never read and stays as written
        self.assertEqual(old[1]["closing"], {"head": None, "items": []})
        self.assertEqual(old[1]["title"], "fix: x (sd:7, sd:8)")
        after = dict(raw.execute("SELECT key, body FROM state WHERE key IN (?, ?, 'ship:new', 'ship:pending', "
                                 "'ship:no-item', 'build-round-head:7')", ("f" * 32, "x")).fetchall())
        self.assertEqual(after, current)
        calls = raw.execute("SELECT id, call_id, source FROM cost ORDER BY id").fetchall()
        self.assertEqual([(source, call) for _, call, source in calls],
                         [("reserved", f"row-{calls[0][0]}"), ("sending", f"row-{calls[1][0]}"),
                          ("meter", None), ("reserved", "c" * 32)])

    def test_a_second_run_of_56_changes_nothing(self):
        self._at_fifty_five()
        self.migrate_through(VERSION)
        raw = sqlite3.connect(self.path)
        once = [tuple(row) for row in raw.execute("SELECT * FROM state ORDER BY id")]
        script = (Path(schema_module.__file__).parent / "schema" / "059_old_shapes.sql").read_text(encoding="utf-8")
        raw.executescript(script)
        self.assertEqual([tuple(row) for row in raw.execute("SELECT * FROM state ORDER BY id")], once)
        raw.close()

    def test_a_failure_inside_56_leaves_the_store_at_55_with_every_shape_in_place(self):
        """Step table row 4: 59 runs in one transaction with its version bump."""
        self._at_fifty_five()
        before = self._left()
        script = (Path(schema_module.__file__).parent / "schema" / "059_old_shapes.sql").read_text(encoding="utf-8")
        broken = self.tmp.name + "/059_old_shapes.sql"
        Path(broken).write_text(script + "\nUPDATE no_such_table SET x = 1;\n", encoding="utf-8")
        through = [m for m in schema_module.migrations() if m[0] < VERSION] + [(VERSION, Path(broken))]
        with mock.patch("sd_db.migrate.migrations", return_value=through), self.assertRaises(sqlite3.Error):
            migrate(self.path)
        raw = sqlite3.connect(self.path)
        self.assertEqual(raw.execute("PRAGMA user_version").fetchone()[0], VERSION - 1)
        raw.close()
        self.assertEqual(self._left(), before)
        self.assertEqual(self.migrate_through(VERSION).applied, [VERSION])
        self.assertEqual(set(self._left().values()), {0})

    def test_extreme_row_ids_and_texts_keep_their_value(self):
        """Property pass over the edges 59 reads: cost row ids and checkpoint text."""
        texts = ["", " ", "0", "-1", "1e309", "NaN", "inf", "é☃\U0001F600", "'\"", "\\", "x" * 100_000,
                 "{", "[1,", "2026-10-01T02:50:05+00:00\n", "\x01"]
        ids = [1, 2, 2**31 - 1, 2**31, 2**53 + 1, 2**63 - 2]
        self.migrate_through(VERSION - 1)
        raw = sqlite3.connect(self.path)
        for index, text in enumerate(texts):
            raw.execute("INSERT INTO state (kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                        (f"{index:032x}", NOW, text))
        for ident in ids:
            raw.execute("INSERT INTO cost (id, call_id, timestamp, source) VALUES (?, NULL, ?, 'reserved')",
                        (ident, NOW))
        raw.commit()
        raw.close()
        self.migrate_through(VERSION)
        raw = sqlite3.connect(self.path)
        self.addCleanup(raw.close)
        stored = {key: body for key, body in raw.execute("SELECT key, body FROM state WHERE kind = 'checkpoint'")}
        for index, text in enumerate(texts):
            body = stored[f"{index:032x}"]
            if _invalid_json(text):
                self.assertEqual(json.loads(body), {"at": text})
            else:
                self.assertEqual(body, text)  # valid JSON already: not an old shape
        self.assertEqual(dict(raw.execute("SELECT id, call_id FROM cost")), {ident: f"row-{ident}" for ident in ids})
        self.assertEqual(self._left(), dict.fromkeys(self._left(), 0))


def _invalid_json(text):
    connection = sqlite3.connect(":memory:")
    try:
        return not connection.execute("SELECT json_valid(?)", (text,)).fetchone()[0]
    finally:
        connection.close()


class Counts(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.path = self.home / ".local/share/sd/sd.db"
        self.path.parent.mkdir(parents=True)
        migrate(self.path)

    def test_counted_shapes_are_counted_and_left_alone(self):
        raw = sqlite3.connect(self.path)
        pass_ = {"report": {"remote_reviews": {"copilot": {"automatic": True}}},
                 "review_request": {"resume": "d" * 64}}
        raw.execute("INSERT INTO state (kind, key, timestamp, body) VALUES ('checkpoint', 'ship:a', ?, ?)",
                    (NOW, json.dumps({"protocol": 1, "phase": "reviewed", "binding": "x", "passes": [pass_],
                                      "closing": {"head": None, "items": []}})))
        raw.commit()
        raw.close()
        connection = connect(self.path, write=False)
        self.addCleanup(connection.close)
        counted = {name: count for name, action, count in old_shapes.counts(connection) if action == "counted"}
        self.assertEqual(sorted(counted.values()), [0, 1, 1, 1], counted)

    def test_journal_records_count_a_file_before_018_or_014_and_one_that_does_not_read(self):
        journal = self.path.parent / "runner-journal"
        journal.mkdir()
        from sd_db.runner_journal import LATER_COLUMNS
        current = dict.fromkeys(LATER_COLUMNS)
        (journal / ("a" * 32 + ".json")).write_text(json.dumps({"record": {**current, "repo": "~/r"}}))
        (journal / ("b" * 32 + ".json")).write_text(json.dumps({"record": {"repo": "~/r"}}))
        (journal / ("c" * 32 + ".json")).write_text(json.dumps({"record": {**current, "repo": str(self.home / "r")}}))
        (journal / ("d" * 32 + ".json")).write_text("{")
        (journal / ("e" * 32 + ".json")).write_text(json.dumps({"record": {**current, "repo": "/opt/r"}}))
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            self.assertEqual(old_shapes.journal_records(self.path), 3)

    def test_status_prints_each_shape_for_a_store_named_by_path_and_writes_nothing(self):
        before = self.path.read_bytes()
        result = subprocess.run([sys.executable, str(support.PACK / "bin" / "sd"), "db", "status", str(self.path)],
                                capture_output=True, text=True, timeout=120,
                                env={**os.environ, "HOME": str(self.home / "elsewhere")})
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = [line for line in result.stdout.splitlines() if line.startswith("sd-db: old shape, ")]
        self.assertEqual(len(lines), len(old_shapes.SHAPES) + 2, result.stdout)
        self.assertIn("sd-db: old shape, rewritten: 0 cost reservation with no call id", lines)
        self.assertEqual(self.path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
