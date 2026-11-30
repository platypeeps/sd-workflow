"""A grep of the governed tree for the retired framework's name returns nothing
outside three named sets (sd:10, criterion 18): the exemptions of decision
note 1942 (`EXEMPT`), the lines another lane's pull request held when the
sweep ran (`HELD`, empty since the 31(b1) reword), and the lines a test must
quote to name the residue commands (`ALLOWED_IF_PRESENT`).

The three literals are the criterion's own: the framework's name with its
capital, its dot-directory, and its task script. The grep is case-sensitive
for the same reason: an identifier that carries the name in lower case is not
a claim that the framework is still here, and the criterion does not count it.

`EXEMPT` holds the lines decision note 1942 on sd:10 named, and nothing
else: the upstream pull-request guard in `AGENTS.md`, exempt while sd:241,
sd:242 and sd:244 are open. The `.trellis` residue row of `sd-status` and its
test were exempt too until sd:11234 cut them. Each entry is `(path, line text)`, the whole line
stripped of its indentation, so an edit above it does not move the exemption
off the line it names and an edit to the line itself -- a second literal
appended to an exempt one, say -- is not covered by it. A row that matches
no line, or more than one, fails `test_every_row_still_names_exactly_one_line`,
so neither set can outlive the lines it names or quietly widen.

`HELD` is a second, separate set: lines the sweep could not reach because
another lane's open pull request held the file. They are not the criterion's
exemptions and the comment on the set says which pull request held them.
The criterion is closed when `HELD` is empty, which it has been since the
sd:10 31(b1) lane reworded both lines; `HELD_BOUND` keeps the two rows as
the frozen ceiling, so `test_the_held_set_is_named_and_shrinking` fails a
row added back.

`ALLOWED_IF_PRESENT` is a third set, for lines another open pull request
adds, matched by file and content only; a row may match zero lines.
Empty since sd:11234 cut the residue commands its two rows quoted.
`test_every_allowed_row_names_at_most_one_line` keeps the set from
widening: a row that matches two lines fails.
"""

# This module reads the whole checkout, so no changed-files fast path may
# narrow it away. `.github/scripts/select-tests.py` greps for the line below.
# select-tests: always-run

from __future__ import annotations

import pathlib
import subprocess
import sys
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

SELF = "tests/test_no_trellis_residue.py"

#: What runs or governs, as `prd.md` criterion 4 of sd:10 defines it, read off
#: the index by `tests/governed.py` rather than declared a second time here.
from tests.governed import GOVERNED  # noqa: E402

#: Criterion 18's three literals, dots escaped, as one alternation.
PATTERN = r"Trellis|\.trellis|task\.py"

#: The exempt lines of decision note 1942, each as its path and its whole
#: text, stripped.
EXEMPT = frozenset({
    # The upstream pull-request guard, `AGENTS.md:7-10,31` at 2eafa78b.
    ("AGENTS.md",
     "- Do not create pull requests in the upstream `Trellis` repository without"),
    ("AGENTS.md",
     "`sd-workflow` work uncovers a `Trellis`-owned change, document the"),
    ("AGENTS.md",
     "finding and provide a paste-ready handoff instead of opening a `Trellis` PR."),
    ("AGENTS.md",
     "This scope exception does not authorize unrelated work or remove specific "
     "approval requirements for destructive actions or upstream Trellis PRs."),
})

#: Empty. It held two lines the sweep of 2026-09-16 could not reach because
#: #995 (fix-10-sweep) held both files when it ran, one word each in a list
#: of dot-directories; #995 merged as 486a223b with both words in place, and
#: the sd:10 31(b1) lane reworded both. Neither was a decision-note
#: exemption. The type is kept so a row can be held again, under the bound.
HELD: frozenset[tuple[str, str]] = frozenset()

#: The ceiling on `HELD`, frozen at the two rows of 2026-09-16. `HELD` may
#: lose rows; a row added to it fails `test_the_held_set_is_named_and_shrinking`
#: unless this set is edited too, which is the point.
HELD_BOUND = frozenset({
    ("bin/sd", "`.makemd`, `.trellis`), so the rule is the generalisation rather than the"),
})

#: Empty since sd:11234 cut the `sd-status` residue rows its two rows quoted.
ALLOWED_IF_PRESENT: frozenset[tuple[str, str]] = frozenset()


def governed_rows() -> list[tuple[str, int, str]]:
    """Every `(path, line, text)` in the governed tree matching `PATTERN`.

    This file is excluded: it quotes every literal it searches for, and a test
    that matches itself measures nothing.
    """
    result = subprocess.run(
        ["git", "grep", "-nIE", PATTERN, "--", *GOVERNED, f":(exclude){SELF}"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    if result.returncode not in (0, 1):
        raise AssertionError(result.stderr.strip())
    rows = []
    for line in result.stdout.splitlines():
        path, number, text = line.split(":", 2)
        rows.append((path, int(number), text.strip()))
    return rows


class NoResidue(unittest.TestCase):
    def test_no_governed_line_names_the_framework_outside_the_exemptions(self):
        allowed = EXEMPT | HELD | ALLOWED_IF_PRESENT
        residue = [f"{path}:{number}:{text}" for path, number, text in governed_rows()
                   if (path, text) not in allowed]
        self.assertEqual([], residue, f"{len(residue)} lines still name the framework")

    def test_every_row_still_names_exactly_one_line(self):
        rows = governed_rows()
        for where, text in sorted(EXEMPT | HELD):
            with self.subTest(path=where, text=text):
                hits = [number for path, number, found in rows
                        if path == where and found == text]
                self.assertEqual(1, len(hits), f"{where}: {text!r} names lines {hits}")

    def test_every_allowed_row_names_at_most_one_line(self):
        rows = governed_rows()
        for where, text in sorted(ALLOWED_IF_PRESENT):
            with self.subTest(path=where, text=text):
                hits = [number for path, number, found in rows
                        if path == where and found == text]
                self.assertLessEqual(len(hits), 1, f"{where}: {text!r} names lines {hits}")

    def test_the_held_set_is_named_and_shrinking(self):
        """No row past the frozen ceiling, and no row in two sets."""

        self.assertLessEqual(HELD, HELD_BOUND)
        self.assertTrue(EXEMPT.isdisjoint(HELD))
        self.assertTrue(ALLOWED_IF_PRESENT.isdisjoint(EXEMPT | HELD))


if __name__ == "__main__":
    unittest.main()
