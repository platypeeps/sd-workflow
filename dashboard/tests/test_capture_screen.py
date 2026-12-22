"""The note hints."""

import re
from pathlib import Path

from support import ScreenCase


class NoteCapture(ScreenCase):
    """Note hints. The classic Today capture panel went in sd:3402, the Item page's note form in sd:13654."""

    def test_no_hint_spells_the_note_text_as_body(self):
        # sd:3716: the pack takes the note text as a positional (pack sd:3500); --body stays one release only.
        root = Path(__file__).resolve().parent.parent
        sources = [root / "README.md", *(root / "sd_dashboard").rglob("*.py"), *(root / "sd_dashboard").rglob("*.js")]
        found = [f"{path.relative_to(root)}:{n}" for path in sources
                 for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
                 if re.search(r"sd task note\b[^\n]*--body", line)]
        self.assertEqual(found, [])
