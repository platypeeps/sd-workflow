"""The Makefile keeps setup and hooks logic in Python helpers, with no retired lanes (sd:13616)."""

import pathlib
import re
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]


def recipe(target: str) -> list[str]:
    """The recipe lines of `target`, as make reads them: tab-led lines up to the next blank one."""
    text = (ROOT / "Makefile").read_text(encoding="utf-8")
    found = re.search(rf"^{re.escape(target)}:[^\n]*\n((?:\t[^\n]*\n|ifneq[^\n]*\n|endif\n)*)", text, re.M)
    assert found is not None, target
    return [line for line in found.group(1).splitlines() if line.startswith("\t")]


class TheMakefile(unittest.TestCase):
    def test_setup_and_hooks_call_python_helpers_with_no_inline_shell_blocks(self):
        for target, helper in (("setup", "prepare-venv.py"), ("hooks", "install-hooks.py")):
            with self.subTest(target=target):
                lines = recipe(target)
                self.assertIn(f"@python3 .github/scripts/{helper}", lines[0])
                self.assertTrue((ROOT / ".github/scripts" / helper).is_file())
                self.assertFalse([line for line in lines if line.rstrip().endswith("\\")], lines)

    def test_no_zizmor_lane_remains(self):
        for name in ("Makefile", "requirements-security.txt"):
            with self.subTest(name=name):
                self.assertNotIn("zizmor", (ROOT / name).read_text(encoding="utf-8"))

    def test_gitignore_has_no_retired_opencode_rules(self):
        rules = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
        self.assertEqual([rule for rule in rules if rule.startswith(".opencode")], [])


if __name__ == "__main__":
    unittest.main()
