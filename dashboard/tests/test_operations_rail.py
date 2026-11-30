"""Operations left the rail once its last area, Trackers, moved (pack sd:7525); `/operations` is a 404 (sd:11236)."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

from sd_dashboard import v2

STATIC = Path(v2.__file__).resolve().parent / "static"
SHELL_JS = (STATIC / "shell.js").read_text(encoding="utf-8")
GROUPS = re.search(r"^  const GROUPS = \[\n(.*?)^  \];$", SHELL_JS, re.S | re.M).group(1)


class TheRail(unittest.TestCase):
    def test_the_rail_and_the_palette_no_longer_open_operations(self):
        """pack sd:7517: every area moved, so the page left the rail's Fleet group."""
        fleet = re.search(r"\['Fleet', +\[(.*)\]\],", GROUPS).group(1)
        self.assertNotIn("'Operations'", fleet)
        self.assertNotIn("Operations", v2.SECTIONS)


if __name__ == "__main__":
    unittest.main()
