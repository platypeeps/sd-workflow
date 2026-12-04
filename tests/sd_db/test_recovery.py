"""A restore freezes the builds an old snapshot would dispatch a second time."""
import tempfile
import unittest
from pathlib import Path

from sd_db import connect, create_build, initialise, upsert_repo
from sd_db.backup import restore, run


class Recovery(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.home = self.root / "home"
        initialise(home=self.home)
        self.db = connect(home=self.home)
        self.addCleanup(self.db.close)
        upsert_repo(self.db, str(self.repo))

    def test_restore_blocks_old_builds_and_holds_no_repository(self):
        """A restored repository row keeps every column it had: no source
        authority is left to hold (sd:11977)."""
        build = create_build(self.db, role="worker", status="queued")
        before = dict(self.db.execute("SELECT * FROM repo").fetchone())
        snapshot = run(home=self.home)
        restore(snapshot.directory, home=self.home)
        self.assertEqual(self.db.execute("SELECT status FROM build WHERE id=?", (build,)).fetchone()[0], "blocked")
        self.assertEqual(dict(self.db.execute("SELECT * FROM repo").fetchone()), before)
        self.assertEqual(self.db.execute("PRAGMA integrity_check").fetchone()[0], "ok")


if __name__ == "__main__":
    unittest.main()
