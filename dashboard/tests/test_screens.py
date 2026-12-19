"""The Backlog read's urgency, and the shell's one bar.

The server-drawn Item page these tests also drew went in sd:13654; the v2 item
page, /items/<id>, is test_v2_tasks's.
"""

from __future__ import annotations

import unittest
from pathlib import Path

from sd_db import reads, transition
from support import ScreenCase

DASHBOARD = Path(__file__).resolve().parents[1] / "sd_dashboard"


class Backlog(ScreenCase):
    def setUp(self):
        super().setUp()
        self.repo()
        self.ids = []
        for index in range(6):
            item = self.item(f"backlog {index}", repo="/repos/system", priority=index % 4)
            self.ids.append(item)
        transition(self.connection, self.ids[1], "ready_to_send", who="a test")
        transition(self.connection, self.ids[2], "blocked", who="a test")
        transition(self.connection, self.ids[3], "in_progress", who="a test")

    def test_urgency_is_derived_exactly_as_the_prd_says(self):
        rows = {row["id"]: row for row in reads.backlog_items(self.connection, now=self.now)}
        soon = self.item("due in three days", due="2026-09-08")
        rows = {row["id"]: row for row in reads.backlog_items(self.connection, now=self.now)}
        self.assertTrue(reads.is_urgent(rows[soon], now=self.now))
        self.assertFalse(reads.is_urgent(rows[self.ids[0]], now=self.now))


class TheShellsBar(unittest.TestCase):
    """sd:5539 (operator, note 25755): a page with lists has the shell's one bar, not a Filter form per list; Enter in
    the bar's filter mode loads the page with the text in each list's key."""

    def test_the_shell_sets_every_lists_key_and_drops_its_page(self):
        js = (DASHBOARD / "v2/static/shell.js").read_text(encoding="utf-8")
        self.assertIn("const LISTS = [...main.querySelectorAll('[data-listing-q]')].map(el => el.dataset.listingQ);", js)
        self.assertIn("LISTS.forEach(k => { v ? p.set(k, v) : p.delete(k); p.delete(k.replace(/q$/, 'page')); });", js)
        self.assertIn("if (e.key === 'Enter' && shiftMode === 'filter' && LISTS.length && v !== listQ.trim()) { e.preventDefault(); listGo(v); }", js)
        self.assertNotIn(".listing-form", js)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
