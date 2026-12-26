"""Claims in the README pages that the code can contradict (sd:11288).

A newcomer audit found each of these false: a pipeline summary that
`skills/paths.json` no longer states, a tab count the tile no longer has,
files and rules that live only in the system checkout, and item placeholders
that never got their number.
"""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import unittest
from pathlib import Path

from tests.clean_env import clean_environment

ROOT = Path(__file__).resolve().parents[1]
DASHBOARD = ROOT / "dashboard"
NUMBER_WORDS = r"(?:two|three|four|five|six|seven|eight|nine|ten|\d+)"


def section(text: str, title: str) -> str:
    return text.split(f"\n## {title}\n", 1)[1].split("\n## ", 1)[0]


def tile_tabs() -> list[str]:
    spec = importlib.util.spec_from_file_location("sd_tile_claims", DASHBOARD / "sd_tile.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return list(module.TABS)


class DocClaims(unittest.TestCase):
    def test_the_readme_states_each_path_as_paths_json_does(self) -> None:
        readme = " ".join((ROOT / "README.md").read_text(encoding="utf-8").split())
        paths = json.loads((ROOT / "skills" / "paths.json").read_text(encoding="utf-8"))["paths"]
        for name, path in paths.items():
            with self.subTest(path=name):
                self.assertIn(f"**{name}**, {path['summary']}", readme)

    def test_the_tabs_table_is_the_tiles_tabs(self) -> None:
        text = (DASHBOARD / "REFERENCE.md").read_text(encoding="utf-8")
        rows = re.findall(r"^\| \*\*(\w+)\*\* \|", section(text, "Tabs"), re.M)
        self.assertEqual([row.lower() for row in rows], tile_tabs())

    def test_no_page_counts_the_tabs_or_collector_commands(self) -> None:
        text = " ".join("\n".join(page.read_text(encoding="utf-8")
                                  for page in (DASHBOARD / "README.md", DASHBOARD / "REFERENCE.md")).split())
        found = re.findall(rf"\b{NUMBER_WORDS} (?:legacy collector commands|tab names)", text, re.I)
        self.assertEqual(found, [])

    def test_every_file_the_files_table_names_is_here(self) -> None:
        text = (DASHBOARD / "REFERENCE.md").read_text(encoding="utf-8")
        for name in re.findall(r"^\| `([^`]+)`", section(text, "Files"), re.M):
            with self.subTest(file=name):
                self.assertTrue((DASHBOARD / name).exists(), f"{name} is not in dashboard/")

    def test_a_cited_rule_file_is_here_or_named_as_the_system_checkouts(self) -> None:
        for page in (DASHBOARD / "README.md", DASHBOARD / "REFERENCE.md", DASHBOARD / "RUNTIME.md",
                     DASHBOARD / "RUNTIME-REFERENCE.md", ROOT / "README.md", ROOT / "dashboard" / "sd_dashboard" / "v2" / "help.md",
                     *(ROOT / "docs" / f"{name}.md" for name in
                       ("configuration", "current-architecture", "installation", "providers", "tasks"))):
            for line in page.read_text(encoding="utf-8").splitlines():
                for rule in re.findall(r"`(\.claude/rules/[^`]+\.md)`", line):
                    with self.subTest(page=page.name, rule=rule):
                        self.assertTrue((ROOT / rule).exists() or "system checkout's" in line, line)

    def test_no_tracked_file_carries_a_placeholder_item(self) -> None:
        found = subprocess.run(["git", "-C", str(ROOT), "grep", "-n", "sd:" + "TBD"],
                               capture_output=True, text=True, check=False, env=clean_environment())
        self.assertEqual(found.stdout, "")


if __name__ == "__main__":
    unittest.main()
