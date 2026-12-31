"""Each page of the docs site shows its title once: the page's own `# Title`, and no second one from its layout.

The site's builder is GitHub's, not this repository's, so the test reads the layout each page is given: the theme's
`default` prints no title, and its `page` and `home`, which a page with no layout gets, print one.
"""

# This module reads a few files, so no changed-files fast path may narrow it away.
# select-tests: always-run

from __future__ import annotations

import unittest
from pathlib import Path

import yaml

DOCS = Path(__file__).resolve().parents[1] / "docs"


class DocsSite(unittest.TestCase):
    def test_the_layout_of_every_page_prints_no_title(self) -> None:
        config = yaml.safe_load((DOCS / "_config.yml").read_text(encoding="utf-8"))
        self.assertEqual(config.get("defaults"), [{"scope": {"path": ""}, "values": {"layout": "default"}}])
        pages = [page for page in sorted(DOCS.glob("*.md")) if page.name not in config["exclude"]]
        self.assertTrue(pages)
        for page in pages:
            with self.subTest(page=page.name):
                text, front = page.read_text(encoding="utf-8"), {}
                if text.startswith("---\n"):
                    _, matter, text = text.split("---\n", 2)
                    front = yaml.safe_load(matter)
                self.assertNotIn("layout", front)
                self.assertTrue(text.lstrip().startswith("# "), "the page writes no title of its own")


if __name__ == "__main__":
    unittest.main()
