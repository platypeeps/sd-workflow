"""Nothing in the public pack assumes one operator (sd:11266).

Each rule is a pattern for a value only one operator's setup holds: their
volumes, time zone, GitHub org, employer and plugin prefixes. The test scans
every tracked text file and fails naming each path and line that matches.
The pack's own repository slug is its public address, not an assumption,
so it is struck out before the org rule reads a line.

`ALLOWED` maps `(rule, path)` to the reason a reader can check; `*` is every
rule, and a path ending in `/` covers a folder. An entry that no longer
matches a hit fails too, so the list only shrinks.

Stdlib and git only; it runs in `make test` with every other `tests/test_*.py`.
"""

from __future__ import annotations

import re
import subprocess
import unittest
from pathlib import Path

from tests.clean_env import clean_environment

ROOT = Path(__file__).resolve().parent.parent
CORE = ("bin/", "lib/", "dashboard/", "hooks/")
SELF = "tests/test_operator_neutral.py"

#: Rule name: (pattern, the path prefixes it reads, or None for every tracked file).
#: A value the push guard already refuses stays out of this list: naming it here would leak it.
RULES = {
    "volume": (re.compile(r"/Volumes/(?:local|sd-)"), None),
    "zone": (re.compile(r"\bAmerica/[A-Z]"), None),
    "zone-label": (re.compile(r"\b(?:MDT|MST)\b"), None),
    "org": (re.compile(r"platypeeps", re.IGNORECASE), None),
    "employer": (re.compile(r"\bmezmo\b", re.IGNORECASE), None),
    "plugin": (re.compile(r"\b(?:hoa|sdw|songs)\.(?!(?:js|css|html|py|md)\b)[a-z]"), CORE),
}

#: The pack's own slug: its badge, clone URL and action address name it.
OWN = re.compile(r"platypeeps/(?:sd-workflow|sd-ai-command-pack)\b", re.IGNORECASE)

#: Plugin kinds that still sit in core until their page moves to its plugin.
_SDW = "leaves core when the sdw plugin serves its pages (sd:11262)"
_HOA = "leaves core when the hoa plugin serves its pages (sd:11260)"

ALLOWED = {
    ("*", SELF): "spells the patterns it searches for",
    ("*", "docs/work/"): "dated design records: history a later reader needs, not a default the pack runs",
    ("org", "AGENTS.md"): "the maintainer's own agent instructions name the companion checkouts they work in",
    ("org", "LICENSE"): "the copyright holder is the pack's publisher, a fact, not a default",
    ("plugin", "lib/sd_pack/sd_main_base.py"): _HOA + "; CORE_SETTINGS names the settings rows plugin remove keeps",
    ("plugin", "dashboard/sd_dashboard/hoa_attach.py"): _HOA,
    ("plugin", "dashboard/tests/test_hoa_attach.py"): _HOA,
    ("plugin", "dashboard/REFERENCE.md"): _SDW,
    ("plugin", "dashboard/RUNTIME-REFERENCE.md"): _SDW,
    ("plugin", "dashboard/docs/pages/briefs.md"): _SDW,
    ("plugin", "dashboard/docs/pages/notes.md"): _SDW,
    ("plugin", "dashboard/docs/pages/watches.md"): _SDW,
    ("plugin", "dashboard/docs/pages/writing.md"): _SDW,
    ("plugin", "dashboard/sd_dashboard/briefs_screen.py"): _SDW,
    ("plugin", "dashboard/sd_dashboard/learning_screen.py"): _SDW,
    ("plugin", "dashboard/sd_dashboard/notes_screen.py"): _SDW,
    ("plugin", "dashboard/sd_dashboard/run_actions.py"): _SDW,
    ("plugin", "dashboard/sd_dashboard/v2/notes.html"): _SDW,
    ("plugin", "dashboard/sd_dashboard/v2/pages/notes.py"): _SDW,
    ("plugin", "dashboard/sd_dashboard/v2/static/briefs.js"): _SDW,
    ("plugin", "dashboard/sd_dashboard/v2/static/learning.js"): _SDW,
    ("plugin", "dashboard/sd_dashboard/v2/static/notes.js"): _SDW,
    ("plugin", "dashboard/sd_dashboard/v2/static/watches.js"): _SDW,
    ("plugin", "dashboard/sd_dashboard/v2/static/writing.js"): _SDW,
    ("plugin", "dashboard/sd_dashboard/v2/watches.html"): _SDW,
    ("plugin", "dashboard/sd_dashboard/v2/writing.html"): _SDW,
    ("plugin", "dashboard/sd_dashboard/watches_screen.py"): _SDW,
    ("plugin", "dashboard/sd_dashboard/writing_screen.py"): _SDW,
    ("plugin", "dashboard/tests/test_run_actions.py"): _SDW,
    ("plugin", "dashboard/tests/test_v2_briefs.py"): _SDW,
    ("plugin", "dashboard/tests/test_v2_documents.py"): _SDW,
    ("plugin", "dashboard/tests/test_v2_notes.py"): _SDW,
    ("plugin", "dashboard/tests/test_v2_watches.py"): _SDW,
    ("plugin", "dashboard/tests/test_v2_writing.py"): _SDW,
}


def tracked(root: Path = ROOT) -> list[str]:
    out = subprocess.run(["git", "ls-files", "-z", "--deduplicate"], cwd=root, capture_output=True, text=True,
                         check=True, env=clean_environment())
    return [path for path in out.stdout.split("\0") if path]


def text_of(root: Path, path: str) -> str | None:
    """A tracked regular file inside the checkout as text, or None for a link, a binary or a missing file."""
    full = root / path
    if full.is_symlink() or not full.is_file():
        return None
    try:
        data = full.read_bytes()
    except OSError:
        return None
    if b"\0" in data:
        return None
    return data.decode("utf-8", errors="replace")


def allowed_by(rule: str, path: str, allowed: dict) -> tuple | None:
    for key in allowed:
        name, where = key
        if name in ("*", rule) and (path.startswith(where) if where.endswith("/") else path == where):
            return key
    return None


def scan(root: Path = ROOT, allowed: dict | None = None) -> tuple[list[str], set]:
    """`(hits, used)`: each `path:line: rule: text` no entry allows, and the entries that allowed a hit."""
    allowed = ALLOWED if allowed is None else allowed
    hits, used = [], set()
    for path in tracked(root):
        text = None
        for rule, (pattern, scope) in RULES.items():
            if scope is not None and not path.startswith(scope):
                continue
            if text is None:
                text = text_of(root, path)
                if text is None:
                    break
            for number, line in enumerate(text.splitlines(), 1):
                if not pattern.search(OWN.sub("", line) if rule == "org" else line):
                    continue
                key = allowed_by(rule, path, allowed)
                if key is None:
                    hits.append(f"{path}:{number}: {rule}: {line.strip()[:120]}")
                else:
                    used.add(key)
    return hits, used


class OperatorNeutralTests(unittest.TestCase):
    def test_no_tracked_file_names_an_operator_value(self) -> None:
        hits, _ = scan()
        self.assertEqual(hits, [], "\n" + "\n".join(hits))

    def test_every_allowed_entry_still_matches_a_hit(self) -> None:
        _, used = scan()
        self.assertEqual(sorted(set(ALLOWED) - used), [], "drop the entries no hit needs")

    def test_a_planted_volume_in_a_core_file_fails_with_its_file_and_line(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            subprocess.run(["git", "init", "-q"], cwd=root, check=True, env=clean_environment())
            (root / "lib").mkdir()
            (root / "lib" / "core.py").write_text("ok = 1\nBACKUPS = '/Volumes/local/backups'\n", encoding="utf-8")
            (root / "lib" / "own.md").write_text("see platypeeps/sd-workflow\n", encoding="utf-8")
            (root / "lib" / "kind.py").write_text("KIND = 'sdw.topic'\n", encoding="utf-8")
            (root / "docs").mkdir()
            (root / "docs" / "kind.md").write_text("`sdw.topic` is a plugin kind\n", encoding="utf-8")
            subprocess.run(["git", "add", "-A"], cwd=root, check=True, env=clean_environment())
            hits, _ = scan(root, allowed={})
        self.assertEqual(hits, ["lib/core.py:2: volume: BACKUPS = '/Volumes/local/backups'",
                                "lib/kind.py:1: plugin: KIND = 'sdw.topic'"])

    def test_an_allowed_entry_covers_its_rule_and_path_alone(self) -> None:
        key = ("plugin", "dashboard/x.py")
        self.assertEqual(allowed_by("plugin", "dashboard/x.py", {key: "r"}), key)
        self.assertIsNone(allowed_by("employer", "dashboard/x.py", {key: "r"}))
        self.assertIsNone(allowed_by("plugin", "dashboard/x.pyc", {key: "r"}))
        self.assertEqual(allowed_by("org", "docs/work/a.md", {("*", "docs/work/"): "r"}), ("*", "docs/work/"))


if __name__ == "__main__":
    unittest.main()
