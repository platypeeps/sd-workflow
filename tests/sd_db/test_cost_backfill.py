"""Migration 063 (sd:12595): the run cost rows that name no provider and no bill go on the anthropic bill.

Ruling #132825: every such row is subscription list price. `old_shapes.counts`
is the dry run: it counts the rows before and reads 0 after. No row is added
or removed, and a second run changes nothing.
"""

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sd_db import old_shapes
from sd_db import schema as schema_module
from sd_db.migrate import migrate

VERSION = 63
STAMP = "2026-11-01T00:00:00+00:00"
SHAPE = "cost run row with no provider or bill (sd:12595, 063)"


class Backfill(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "sd.db"
        through = [m for m in schema_module.migrations() if m[0] <= VERSION - 1]
        with mock.patch("sd_db.migrate.migrations", return_value=through):
            migrate(self.path)
        self.db = sqlite3.connect(self.path)
        self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)
        self.db.executemany("INSERT INTO bill (name, cost_basis) VALUES (?, ?)",
                            [("anthropic", "subscription"), ("metered", "metered")])
        self.db.execute("INSERT INTO provider (name) VALUES ('claude')")
        cost = "INSERT INTO cost (timestamp, provider, bill, role, usd, source) VALUES (?, ?, ?, ?, ?, ?)"
        for usd in (1.0, 0.0, 1e308, None):
            self.db.execute(cost, (STAMP, None, None, "author", usd, "run"))
        self.kept = [self.db.execute(cost, row).lastrowid for row in (
            (STAMP, "claude", "metered", "author", 2.0, "run"),   # names both
            (STAMP, "claude", None, "author", 3.0, "run"),        # names a provider: not the old shape
            (STAMP, None, None, None, None, "meter"))]            # a meter sample, not a run
        self.db.commit()

    def left(self):
        return {name: count for name, _, count in old_shapes.counts(self.db)}[SHAPE]

    def test_the_dry_run_counts_and_the_migration_tags_each_row_once(self):
        self.assertEqual(self.left(), 4)
        before = [tuple(row) for row in self.db.execute("SELECT * FROM cost WHERE id IN (?, ?, ?) ORDER BY id",
                                                        self.kept)]
        rows = self.db.execute("SELECT COUNT(*), SUM(usd) FROM cost").fetchone()[:]
        self.db.close()
        with mock.patch("sd_db.migrate.migrations",
                        return_value=[m for m in schema_module.migrations() if m[0] <= VERSION]):
            self.assertEqual(migrate(self.path).applied, [VERSION])
        self.db = sqlite3.connect(self.path)
        self.db.row_factory = sqlite3.Row
        self.assertEqual(self.left(), 0)
        self.assertEqual(self.db.execute("SELECT COUNT(*), SUM(usd) FROM cost").fetchone()[:], rows)
        self.assertEqual([row[0] for row in self.db.execute(
            "SELECT bill FROM cost WHERE provider IS NULL AND source = 'run' ORDER BY id")], ["anthropic"] * 4)
        self.assertEqual([tuple(row) for row in self.db.execute(
            "SELECT * FROM cost WHERE id IN (?, ?, ?) ORDER BY id", self.kept)], before)
        once = list(self.db.iterdump())
        self.db.executescript((schema_module.SCHEMA_DIR / "063_cost_backfill_anthropic.sql").read_text())
        self.assertEqual(list(self.db.iterdump()), once)


if __name__ == "__main__":
    unittest.main()
