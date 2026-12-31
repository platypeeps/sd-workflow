"""Each page of the docs site shows its title once: the page's own `# Title`, and no second one from its layout.
Each built-in plugin has its file in `docs/_parts/`, which the site's lists and Help are drawn from.

The site's builder is GitHub's, not this repository's, so the test reads the layout each page is given: the theme's
`default` prints no title, and its `page` and `home`, which a page with no layout gets, print one.
"""

# This module reads a few files, so no changed-files fast path may narrow it away.
# select-tests: always-run

from __future__ import annotations

import json
import re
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

    def test_every_built_in_plugin_has_its_part_and_every_part_is_drawn(self) -> None:
        manifests = {path.parent.name: json.loads(path.read_text(encoding="utf-8"))["name"]
                     for path in DOCS.parent.glob("plugins/*/sd-plugin.json")}
        config = yaml.safe_load((DOCS / "_config.yml").read_text(encoding="utf-8"))
        self.assertEqual(config["collections"], {"parts": {"output": False}})
        pages = "".join(page.read_text(encoding="utf-8") for page in DOCS.glob("*.md"))
        groups = re.findall(r'{% include tour\.md group="(\w+)"', pages)
        self.assertEqual(len(groups), len(set(groups)))
        titles = {}
        for path in sorted((DOCS / "_parts").glob("*.md")):
            with self.subTest(part=path.name):
                text = path.read_text(encoding="utf-8")
                _, matter, body = text.split("---\n", 2)
                part = yaml.safe_load(matter)
                order = part.pop("order", None)
                self.assertLessEqual(set(part), {"title", "builtin", "page", "group", "tour", "about", "when_off", "fix", "check"})
                self.assertTrue(all(isinstance(value, str) and value for value in part.values()), part)
                self.assertEqual({"page", "group", "tour"} & set(part), {"page", "group", "tour"} if "page" in part else set())
                if "page" in part:
                    self.assertIn(part["group"], groups)
                if "builtin" in part:
                    self.assertEqual(part["builtin"], path.stem)
                    self.assertIsInstance(order, int)
                    # Help reads these three lines itself, in this order (`help_screen.PART`).
                    self.assertRegex(text, r"\A---\ntitle: .+\nbuiltin: .+\norder: \d+\n")
                    self.assertEqual("page" not in part, bool(body.strip()) and "about" in part, "no page: say so in `about` and the body")
                    titles[path.stem] = part["title"]
        self.assertEqual(titles, manifests)
        fields = set(re.findall(r'{% include built-in\.md field="(\w+)"', pages))
        self.assertEqual(fields, {"builtin", "page", "about", "when_off", "fix", "check"})


if __name__ == "__main__":
    unittest.main()
