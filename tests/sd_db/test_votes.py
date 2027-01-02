"""pack sd:8050: a vote has no other copy, so `sd_db.removal` refuses what a `vote` row names.

The table is the core's (migration 048); its writer and reader ship with the hoa plugin (sd:16812), so these rows are
plain SQL. The repository and the key are synthetic.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from sd_db import create_item, initialise, removal, upsert_repo
from sd_db.database import connect

REPO = "/repos/board"


class TheRemoval(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = self.home / "sd.db"
        initialise(path)
        self.db = connect(path, write=True)
        self.addCleanup(self.db.close)
        upsert_repo(self.db, REPO)

    def vote(self, item=None):
        self.db.execute("INSERT INTO vote (repo, key, state, item, created_at, updated_at) VALUES (?, 'CI-1', 'closed', ?, ?, ?)",
                        (REPO, item, "2026-10-02T00:00:00Z", "2026-10-02T00:00:00Z"))
        self.db.commit()

    def test_a_repo_with_votes_is_refused(self):
        self.vote()
        plan = removal.plan_repo(self.db, REPO, with_items=True, home=self.home)
        self.assertEqual([r["key"] for r in plan["refusals"] if r["code"] == "P7"], ["CI-1"])
        self.assertNotIn("G7", {r["code"] for r in plan["refusals"]})

    def test_an_item_a_vote_links_is_refused(self):
        item = create_item(self.db, kind="task", title="linked", repo=REPO, status="done")
        self.vote(item)
        plan = removal.plan_item(self.db, item, home=self.home)
        self.assertEqual([r["key"] for r in plan["refusals"] if r["code"] == "I11"], ["CI-1"])


if __name__ == "__main__":
    unittest.main()
