"""Each skill stays short and shallow (sd:11302).

A model reads a whole SKILL.md before it acts, and follows each reference it
cites; a long core or a deep chain spends its context before the work starts.
So every `SKILL.md` under `skills/` and `contrib/` holds at most `MAX_LINES`
lines, and every reference file it reaches sits at most `MAX_DEPTH` citations
from it. A citation is `references/<name>.md` (the skill's own, else the shared
copy `skills/_shared/references/`, as the installer resolves it) or a path to
another skill's reference, `skills/<skill>/references/<name>.md`.
"""

# A builder runs this shape check before its report, not the lane gate first (sd:15149).
# select-tests: always-run

from __future__ import annotations

import re
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
MAX_LINES = 200
MAX_DEPTH = 2
SKILL_FILE = "SKILL.md"
ROOTS = ("skills", "contrib")
# The installer's citation form, and the path form that names another skill's reference.
CITATION = re.compile(r"(?<![\w/])references/([\w.-]+\.md)")
ACROSS = re.compile(r"(?<![\w/])(?:contrib|skills)/([\w-]+)/references/([\w.-]+\.md)")


def skills(root: Path) -> list[Path]:
    return sorted(path for top in ROOTS for path in (root / top).glob(f"*/{SKILL_FILE}") if path.is_file())


def cited(root: Path, page: Path, home: Path) -> list[Path]:
    """The reference files `page` cites, `home` being the skill folder it ships in; a citation of no file is
    the installer's `missing_citations`, not this test's."""
    text = page.read_text(encoding="utf-8")
    found = []
    for name in CITATION.findall(text):
        for candidate in (home / "references" / name, root / "skills" / "_shared" / "references" / name):
            if candidate.is_file():
                found.append(candidate)
                break
    for skill, name in ACROSS.findall(text):
        for top in ROOTS:
            candidate = root / top / skill / "references" / name
            if candidate.is_file():
                found.append(candidate)
                break
    return found


def problems(root: Path = REPO_ROOT) -> list[str]:
    out = []
    for skill in skills(root):
        where = skill.relative_to(root).as_posix()
        lines = len(skill.read_text(encoding="utf-8").splitlines())
        if lines > MAX_LINES:
            out.append(f"{where}: {lines} lines, over {MAX_LINES}")
        home, depth, frontier = skill.parent, {skill: 0}, [skill]
        while frontier:  # breadth first, so each file's depth is its shortest chain
            page = frontier.pop(0)
            for reference in cited(root, page, home if depth[page] == 0 else page.parent.parent):
                if reference not in depth:
                    depth[reference] = depth[page] + 1
                    frontier.append(reference)
        for reference, hops in sorted(depth.items()):
            if hops > MAX_DEPTH:
                out.append(f"{where}: {reference.relative_to(root).as_posix()} is {hops} references deep,"
                           f" over {MAX_DEPTH}")
    return out


class SkillShapeTests(unittest.TestCase):
    def test_every_skill_is_short_and_shallow(self) -> None:
        found = problems()
        self.assertEqual(found, [], "\n" + "\n".join(found))

    def write(self, root: Path, relative: str, text: str) -> None:
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def test_a_201_line_skill_fails_and_a_200_line_one_passes(self) -> None:
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            self.write(root, "skills/sd-long/SKILL.md", "line\n" * 201)
            self.write(root, "contrib/sd-fits/SKILL.md", "line\n" * 200)
            self.assertEqual(problems(root), ["skills/sd-long/SKILL.md: 201 lines, over 200"])

    def test_a_third_reference_in_a_chain_fails(self) -> None:
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            self.write(root, "skills/sd-a/SKILL.md", "Read `references/one.md`.\n")
            self.write(root, "skills/sd-a/references/one.md", "Then `references/shared.md`.\n")
            self.write(root, "skills/_shared/references/shared.md", "Then skills/sd-b/references/far.md.\n")
            self.write(root, "skills/sd-b/SKILL.md", "Read `references/far.md`.\n")
            self.write(root, "skills/sd-b/references/far.md", "the end\n")
            self.assertEqual(problems(root), [
                "skills/sd-a/SKILL.md: skills/sd-b/references/far.md is 3 references deep, over 2"])

    def test_a_shorter_chain_to_the_same_file_is_its_depth_and_a_cycle_ends(self) -> None:
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            self.write(root, "skills/sd-a/SKILL.md", "`references/one.md` and `references/three.md`\n")
            self.write(root, "skills/sd-a/references/one.md", "`references/two.md`\n")
            self.write(root, "skills/sd-a/references/two.md", "`references/three.md` and `references/one.md`\n")
            self.write(root, "skills/sd-a/references/three.md", "`references/one.md`\n")
            self.assertEqual(problems(root), [])


if __name__ == "__main__":
    unittest.main()
