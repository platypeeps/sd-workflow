"""No literal count restating something enumerable, unless it is a measurement.

sd:431's prose rule 2, R13-D2. Since sd:11316 a claim is an `sd-docs-lint`
warning, read off `warnings` below, and no longer a ratchet that fails.
"The pack ships 16 tools" in a skill is a claim that rots: the day a seventeenth lands nothing fails, and the sentence goes on
being read as current. The same number reported against a commit is a
measurement -- `bin/` carries 768 `def` lines on `e6c2cb20` -- and it stays
true forever, because it says when it was true. So the rule is on
present-tense counts, and a line that carries its own commit, pull request
number or date is exempt; the design records that the first page the rule
would otherwise redden is the one that proposed it.

**Why a test module and not a `bin/sd-docs-lint` rule.** The backbone item
assumed the linter "already walks the corpus". Measured on `ef7c0c7b`: its
tree rules read `docs/work` only, and rule 7 opens every tracked markdown file
to resolve `docs/work/` references and reads it for nothing else. None of the
pages this rule is about -- the skills, `README.md`, `AGENTS.md`, the spec
pages, the rules under `.claude/` -- is read for its prose by any rule there,
so a rule added to the linter would have had to bring its own walk anyway,
and a test over the tree is the shape every other registry checker has.

**The predicate is narrow on purpose, and its false negatives are accepted.**
`<number> <noun>` with the noun drawn from `ENUMERABLE` on one line: a count
written as a word, a noun not in the set, or a number and its noun split
across a line break are all invisible here. Widening the noun set is a
change to the rule; the set was read off the corpus on `ef7c0c7b`, where the wider
candidates -- `lines`, `rows`, `scripts` -- named thresholds and measurements
and no enumerable thing.
"""

from __future__ import annotations

import collections
import os
import pathlib
import re
import shutil
import subprocess
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]

# The containment test, borrowed rather than rebuilt: `git ls-files` lists a
# symlink as readily as a regular file and `read_text` follows it, so a
# tracked `skills/x.md -> /etc/passwd` would be read into the census. The
# citation gate guards its corpus with this predicate for the same reason,
# and `read_corpus` in `tests/test_rule_registry.py` does the same test inline.
from tests.test_doc_citations import contained  # noqa: E402

#: The live prose an author writes as current fact, as `git ls-files`
#: pathspecs. The skills as leg b reads them -- every markdown file under
#: `skills/`, templates included, because a template is installed as prose --
#: and the pages above `docs/` that describe the pack as it is. `docs/work` is
#: out: a planning page is a record, and the design says its counts are
#: measurements once they carry a commit, which its convention requires.
CORPUS = ("skills/*.md", "skills/**/*.md", "README.md", "AGENTS.md",
          "docs/spec/**", ".claude/rules/**")

#: The nouns a count restates something enumerable with.
ENUMERABLE = ("tools", "commands", "skills", "tests", "rules", "files", "verbs",
              "checkers", "surfaces", "agents", "platforms")

#: `16 tools`, `2,998 files`: a number, then one of the nouns, on one line.
#: The lookbehind keeps a number out of a path, a time, a version and a
#: decimal, where it is not a count of anything.
COUNT = re.compile(
    r"(?<![\w.,:/-])(\d[\d,]*)\s+(" + "|".join(ENUMERABLE) + r")\b")

#: The marks that turn a claim into a measurement: a commit of seven or more
#: hex digits with at least one letter among them, so a seven-digit count is
#: not read as its own commit; a `#<n>` pull request or note number; a
#: `YYYY-MM-DD` date.
MEASURED_AGAINST = re.compile(
    r"\b(?=[0-9]*[a-f])[0-9a-f]{7,40}\b|(?<!\w)#\d+\b|\b\d{4}-\d{2}-\d{2}\b")

FENCE = re.compile(r"^\s*(?:```|~~~)")
CODE_SPAN = re.compile(r"`[^`\n]*`")

def tracked(root: pathlib.Path = REPO_ROOT) -> list[pathlib.Path]:
    """Every tracked markdown file the corpus names, as the index reports it.

    Resolved and contained before it is opened: a tracked symlink whose
    target is outside `root` is not a page of the corpus, whatever the index
    says, and is dropped here rather than read.
    """

    listed = subprocess.run(
        ["git", "-C", str(root), "ls-files", "-z", "--deduplicate", "--", *CORPUS],
        capture_output=True, text=True, check=True).stdout.split("\0")
    return contained(root, [root / name for name in listed if name.endswith(".md")])


def count_claims(text: str) -> list[tuple[int, str]]:
    """Every present-tense count in one document, as `(line, text)`.

    Fenced blocks are skipped whole and a count inside a code span is not
    read, because a command's output pasted into a page is a measurement by
    construction. The mark is read off the whole line, code spans included:
    a commit is written `` `ef7c0c7b` `` in this repository more often than
    bare. The scope is one line, as leg b's is: a count and a date in the same
    paragraph are not one claim about one measurement.
    """

    found = []
    fenced = False
    for number, line in enumerate(text.splitlines(), 1):
        if FENCE.match(line):
            fenced = not fenced
            continue
        if fenced:
            continue
        if COUNT.search(CODE_SPAN.sub("~", line)) and not MEASURED_AGAINST.search(line):
            found.append((number, line.strip()))
    return found


def warnings(root: pathlib.Path = REPO_ROOT) -> list[str]:
    """Each present-tense count claim, one line each, for `sd-docs-lint` (R13-D2)."""

    found = []
    for path in tracked(root):
        text = path.read_text(encoding="utf-8", errors="replace")
        for number, line in count_claims(text):
            found.append(f"present-tense count: {path.relative_to(root).as_posix()}:"
                         f"{number}: {line}: derive it, or name the commit, number"
                         " or date it was measured at")
    return found


def present_tense_counts(root: pathlib.Path = REPO_ROOT) -> dict[str, int]:
    """Present-tense count claims, counted per document."""

    counts: collections.Counter = collections.Counter()
    for path in tracked(root):
        text = path.read_text(encoding="utf-8", errors="replace")
        for _ in count_claims(text):
            counts[path.relative_to(root).as_posix()] += 1
    return dict(counts)


class TheCountPredicate(unittest.TestCase):
    """What is a claim and what is a measurement, on fixtures."""

    def claims(self, text: str) -> list[int]:
        return [number for number, _ in count_claims(text)]

    def test_a_count_of_an_enumerable_noun_is_a_claim(self) -> None:
        self.assertEqual(self.claims("The pack ships 16 tools.\n"), [1])
        self.assertEqual(self.claims("2,998 files and 3 skills\n"), [1])

    def test_a_commit_a_number_or_a_date_makes_it_a_measurement(self) -> None:
        for measured in ("16 tools on `ef7c0c7b`", "16 tools on ef7c0c7b",
                         "16 tools since #1011", "16 tools as of 2026-09-16"):
            with self.subTest(measured=measured):
                self.assertEqual(self.claims(measured + "\n"), [])

    def test_the_mark_has_to_be_on_the_claims_own_line(self) -> None:
        self.assertEqual(self.claims("Measured on 2026-09-16:\n16 tools.\n"), [2])

    def test_a_noun_outside_the_set_is_not_read(self) -> None:
        self.assertEqual(self.claims("768 lines, 45 commits, 3 people\n"), [])

    def test_a_run_of_digits_alone_is_not_a_commit(self) -> None:
        """A seven-digit count is not its own measurement (#1015 review)."""
        self.assertEqual(self.claims("The pack ships 1234567 tools.\n"), [1])
        self.assertEqual(self.claims("16 tools on 1234567a\n"), [])

    def test_a_number_inside_a_path_a_version_or_a_decimal_is_not_a_count(self) -> None:
        self.assertEqual(self.claims("v1.2 tools, 3.5 files, a/7 skills, 10:30 tests\n"),
                         [])

    def test_a_fence_and_a_code_span_are_measurements_by_construction(self) -> None:
        self.assertEqual(self.claims("```\n16 tools\n```\nsays `16 tools` here\n"), [])

    def test_the_word_boundary_keeps_the_noun_whole(self) -> None:
        self.assertEqual(self.claims("3 toolsmiths and 4 testsuites\n"), [])


class ProseCounts(unittest.TestCase):
    """R13-D2 over the live corpus."""

    def test_the_walk_reaches_the_corpus(self) -> None:
        """The control: a pathspec that matched nothing would warn on nothing.

        Two halves. The roots: every top-level name the corpus names is
        represented. The depth: the walk reaches a page more than one level
        under its root, and a page outside every pathspec is not reached --
        `docs/work` is tracked markdown under a corpus root's parent, and it
        is the one subtree the module docstring keeps out. The depth half
        holds the walk and not the spelling of `CORPUS`: a `*` in a git
        pathspec crosses `/` unless `:(glob)` is asked for, so
        `docs/spec/*.md` lists the same pages `docs/spec/**` does, and a
        walk that stopped one level down is what this would catch.
        """

        paths = [path.relative_to(REPO_ROOT).parts for path in tracked()]
        seen = {parts[:2] for parts in paths}
        self.assertLessEqual({"skills", "README.md", "AGENTS.md", "docs", ".claude"},
                             {parts[0] for parts in seen})
        self.assertIn((".claude", "rules"), seen,
                      "the rules subtree is a corpus root and the walk missed it")
        self.assertTrue([parts for parts in paths
                         if parts[:2] == ("docs", "spec") and len(parts) > 3],
                        "no page two levels under `docs/spec/` was reached")
        self.assertEqual([parts for parts in paths if parts[:2] == ("docs", "work")],
                         [], "a `docs/work` page is outside the corpus and was read")


class TheWalk(unittest.TestCase):
    """What `tracked` opens, on a repository built for the question."""

    def setUp(self) -> None:
        scratch = tempfile.mkdtemp(prefix="prose-counts-")
        self.addCleanup(shutil.rmtree, scratch, ignore_errors=True)
        self.root = pathlib.Path(scratch) / "tree"
        self.root.mkdir()
        self.outside = pathlib.Path(scratch) / "outside.md"
        self.outside.write_text("The pack ships 16 tools.\n", encoding="utf-8")

    def commit(self) -> None:
        environment = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull,
                           GIT_CONFIG_SYSTEM=os.devnull)
        for command in (["git", "init", "-q"], ["git", "add", "-A", "-f", "--", "."]):
            subprocess.run(command, cwd=self.root, env=environment, check=True,
                           capture_output=True)

    def page(self, relative: str, text: str = "no count here\n") -> pathlib.Path:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def test_a_tracked_symlink_out_of_the_repository_is_never_read(self) -> None:
        """The index lists the link; the census must not follow it.

        The target carries a claim, so a walk that followed the link would
        count it against a page the tree does not hold. Asserted on the
        walk and on the census both, because the census and the warnings
        read the same walk.
        """

        self.page("README.md", "The pack ships 3 skills.\n")
        (self.root / "skills").mkdir()
        (self.root / "skills" / "escape.md").symlink_to(self.outside)
        self.commit()
        self.assertEqual(tracked(self.root), [self.root / "README.md"])
        self.assertEqual(present_tense_counts(self.root), {"README.md": 1})
        self.assertEqual(len(warnings(self.root)), 1)
        self.assertTrue(warnings(self.root)[0].startswith(
            "present-tense count: README.md:1: The pack ships 3 skills."))

    def test_a_nested_page_is_reached_and_one_outside_the_corpus_is_not(self) -> None:
        """`**` reaches two levels down; a page under no pathspec is not read."""

        deep = self.page(".claude/rules/one/two/deep.md")
        self.page("docs/work/item/prd.md")
        self.page("bin/notes.md")
        self.commit()
        self.assertEqual(tracked(self.root), [deep])


if __name__ == "__main__":  # pragma: no cover - the suite runs this by module
    unittest.main()
