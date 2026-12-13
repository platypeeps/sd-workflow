"""`pins` resolves the sibling tree when it is asked for, not when it is imported.

`build_index` maps a pinned `owner/name` onto a checkout on this machine, and
one of the places it looks is the tree the user keeps their clones in. That
tree used to be a module constant -- `SEARCH_ROOT = Path(os.path.expanduser(
"~/repos"))` -- so the answer was frozen into the import and there was no
argument anywhere in the module that could name a different one. Nothing
misbehaved at runtime: a run has one home and the constant named it correctly.
What could not be done was to ask the function about a tree a test had built,
which is why no test called `build_index` at all.

The load-bearing case here is `TheRealHomeIsNeverConsulted`. A test that only
asserts "the injected tree was used" still passes while the import-time read
happens, because the read is not on the path the assertion watches. So the
proof is negative and structural instead: `os.path.expanduser` and
`Path.home` are replaced with functions that raise, the module is imported
fresh under them in a child interpreter, and `build_index` is driven end to
end. Put the constant back and that child does not reach a test -- it dies in
the import.
"""

from __future__ import annotations

import ast
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
MODULE = REPO_ROOT / "lib" / "sd_pack" / "sd_research_pins.py"

#: Two names no real `~/repos` carries, so a run that reached one would be
#: telling on itself rather than quietly agreeing with the seeded tree.
SEEDED = ("sd-pins-probe-alpha", "sd-pins-probe-beta")
SEEDED_OWNER = "sd-pins-probe-owner"


def load():
    """Import `lib/sd_pack/sd_research_pins.py` by path -- `bin/` is not a package."""
    name = "sd_research_pins_under_test"
    loader = importlib.machinery.SourceFileLoader(name, str(MODULE))
    spec = importlib.util.spec_from_file_location(name, str(MODULE), loader=loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    loader.exec_module(module)
    return module


def module_level(tree: ast.Module):
    """Every statement that runs at import, including indented ones.

    A module-level `if` or `try` body executes on import exactly as the top
    level does, so "module level" is a matter of what encloses a statement,
    not of what column it starts in. Function and class bodies are the real
    boundary, and they are the only thing skipped here.
    """
    stack = list(tree.body)
    while stack:
        stmt = stack.pop(0)
        if isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            continue
        yield stmt
        for field in ("body", "orelse", "finalbody"):
            stack.extend(getattr(stmt, field, None) or [])


def seed(root: Path) -> Path:
    """A `<root>/<owner>/<name>` tree of checkouts, the shape `glob("*/*")` reads.

    `.git` is a directory and nothing else: `build_index` filters on its
    existence, and `slug` falls back to the directory name when `git remote`
    cannot answer. That keeps the fixture from depending on a real clone.
    """
    for name in SEEDED:
        (root / SEEDED_OWNER / name / ".git").mkdir(parents=True)
    return root


#: Run in a child interpreter, because the point is what happens at *import*
#: and this process has already imported the module. Both names are replaced
#: before the module is loaded, so an import-time read cannot slip past.
PROBE = r"""
import importlib.machinery, importlib.util, json, os, pathlib, sys

def fatal(*_args, **_kwargs):
    raise AssertionError("the real home was consulted")

os.path.expanduser = fatal
pathlib.Path.home = fatal

module_path, repo, siblings = sys.argv[1:4]
loader = importlib.machinery.SourceFileLoader("pins_probe", module_path)
spec = importlib.util.spec_from_file_location("pins_probe", module_path, loader=loader)
module = importlib.util.module_from_spec(spec)
loader.exec_module(module)

index = module.build_index(repo, siblings=siblings)
print(json.dumps(sorted(index)))
"""


class TheDefaultIsStillTheAgentsOwnRepos(unittest.TestCase):
    """An injection point, not a move. `pins` must keep finding real clones."""

    def test_search_root_names_the_users_repos_directory(self) -> None:
        self.assertEqual(load().search_root(), Path(os.path.expanduser("~/repos")))

    def test_the_module_holds_no_home_at_import_time(self) -> None:
        """The constant is gone, and nothing may put one back under another name.

        This asks the syntax tree, not the text. The first version of this
        test skipped any line starting with a space, which is the same
        column-zero assumption that made the first sweep for this defect miss
        `bin/sd-dashboard` -- a module-level read nested in an `if` or a `try`
        is indented, executes at import all the same, and a `startswith` guard
        cannot see it. Walking the module body catches it wherever it sits.
        """
        tree = ast.parse(MODULE.read_bytes())
        for stmt in module_level(tree):
            if not isinstance(stmt, ast.Assign | ast.AnnAssign | ast.AugAssign):
                continue
            if stmt.value is None:
                continue
            shown = ast.unparse(stmt)
            for mark in ("expanduser", "Path.home"):
                self.assertNotIn(
                    mark, shown, f"module level home read at line {stmt.lineno}: {shown}")


class TheSiblingTreeIsTheOneTheCallerNames(unittest.TestCase):
    """What the injection buys: `build_index` against a tree the test built."""

    def test_the_index_is_exactly_the_seeded_checkouts(self) -> None:
        with tempfile.TemporaryDirectory() as scratch:
            siblings = seed(Path(scratch) / "repos")
            (Path(scratch) / "doc").mkdir()
            index = load().build_index(Path(scratch) / "doc", siblings=siblings)
        self.assertEqual(sorted(index), sorted(SEEDED))
        self.assertEqual(index[SEEDED[0]], siblings / SEEDED_OWNER / SEEDED[0])

    def test_a_tree_that_is_not_there_is_not_an_error(self) -> None:
        with tempfile.TemporaryDirectory() as scratch:
            (Path(scratch) / "doc").mkdir()
            index = load().build_index(
                Path(scratch) / "doc", siblings=Path(scratch) / "absent")
        self.assertEqual(index, {})


class TheRealHomeIsNeverConsulted(unittest.TestCase):
    """The structural half, and the one that cannot be satisfied by accident.

    Asserting that the seeded names came back proves the injected tree was
    read. It does not prove the real home was not *also* read on the way --
    an import-time constant is off to one side of that assertion and survives
    it intact. Making the two ways of spelling "home" raise, and then getting
    all the way to an answer, is what proves the absence.
    """

    def probe(self, repo: Path, siblings: Path) -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory() as home:
            script = Path(home) / "probe.py"
            script.write_text(PROBE, encoding="utf-8")
            return subprocess.run(
                [sys.executable, str(script), str(MODULE), str(repo), str(siblings)],
                capture_output=True, text=True, timeout=120)

    def test_import_and_build_index_survive_a_fatal_home(self) -> None:
        with tempfile.TemporaryDirectory() as scratch:
            siblings = seed(Path(scratch) / "repos")
            (Path(scratch) / "doc").mkdir()
            done = self.probe(Path(scratch) / "doc", siblings)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotIn("the real home was consulted", done.stderr)
        self.assertEqual(json.loads(done.stdout), sorted(SEEDED))


WORKFLOW = """\
name: probe
jobs:
  probe:
    env:
      SYSTEM_REVISION: 1111111111111111111111111111111111111111
      PACK_REVISION: 2222222222222222222222222222222222222222
    steps:
      - uses: owner/pack-repo/actions/review-route@3333333333333333333333333333333333333333
      - uses: actions/checkout@4444444444444444444444444444444444444444 # v7.0.1
        with:
          repository: owner/system-repo
          ref: 5555555555555555555555555555555555555555
      - uses: actions/checkout@4444444444444444444444444444444444444444 # v7.0.1
        with:
          repository: owner/pack-repo
          ref: ${{ env.PACK_REVISION }}
"""


class FleetPinFormsTests(unittest.TestCase):
    """The four forms no ecosystem can see, read out of one workflow file.

    `uses:` names its repository; `ref:` does not, and `<NAME>_REVISION:` names
    only a word. The item's inventory was assembled by hand; this pins the
    reading so the next one is not.
    """

    def setUp(self) -> None:
        self.module = load()

    def sites(self):
        return self.module.workflow_sites(WORKFLOW)

    def test_a_uses_pin_is_read_through_a_subdirectory_action(self) -> None:
        self.assertIn(("owner/pack-repo", "3" * 40, "uses", 8), self.sites())

    def test_a_literal_ref_takes_the_repository_of_its_with_block(self) -> None:
        self.assertIn(("owner/system-repo", "5" * 40, "ref", 12), self.sites())

    def test_a_revision_env_resolves_through_the_ref_that_reads_it(self) -> None:
        """`PACK_REVISION` means the command pack because the file says so."""

        self.assertIn(("owner/pack-repo", "2" * 40, "env", 6), self.sites())

    def test_an_unconsumed_revision_env_falls_back_to_its_name(self) -> None:
        self.assertIn(("system", "1" * 40, "env", 5), self.sites())

    def test_a_third_party_action_pin_is_still_read_here(self) -> None:
        """Filtering third parties is `fleet`'s job, not the reader's."""

        self.assertIn(("actions/checkout", "4" * 40, "uses", 9), self.sites())

    def test_a_tarball_manifest_takes_its_repository_from_its_filename(self) -> None:
        found = self.module.manifest_sites(
            "/x/.github/dependencies/system-source.json",
            '{\n  "archive_sha256": "ab",\n  "source_commit": "%s"\n}\n' % ("6" * 40),
        )
        self.assertEqual(found, [("system", "6" * 40, "manifest", 3)])


class CheckoutsAtBothDepthsTests(unittest.TestCase):
    """`~/repos/system` is one level deep and is half of what the fleet pins.

    `build_index` walked `*/*` only, so the one repository that sits beside the
    org directories rather than inside one was invisible to it, and every pin
    of `system` answered "no checkout".
    """

    def test_a_checkout_directly_under_the_root_is_found(self) -> None:
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            (root / "system" / ".git").mkdir(parents=True)
            (root / "owner" / "nested" / ".git").mkdir(parents=True)
            found = [p.name for p in load().checkouts(root)]
        self.assertEqual(sorted(found), ["nested", "system"])

    def test_an_org_directory_is_not_itself_a_checkout(self) -> None:
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            (root / "owner" / "nested" / ".git").mkdir(parents=True)
            found = [p.name for p in load().checkouts(root)]
        self.assertEqual(found, ["nested"])


def git_in(cwd, *args):
    subprocess.run(["git", "-C", str(cwd), *args], check=True,
                   capture_output=True, text=True)


def seed_repo(root: Path, name: str, commits: int) -> str:
    """A checkout under `root/owner`, and the SHA of its first commit.

    Module level rather than a method because three classes build the same
    tree now, and a second copy of it is a second fixture that can disagree
    with this one about what a fleet looks like.
    """
    repo = root / "owner" / name
    repo.mkdir(parents=True)
    git_in(repo, "init", "-q", "-b", "main")
    git_in(repo, "config", "user.email", "probe@example.invalid")
    git_in(repo, "config", "user.name", "probe")
    first = ""
    for n in range(commits):
        (repo / "f.txt").write_text(str(n))
        git_in(repo, "add", "f.txt")
        git_in(repo, "commit", "-q", "-m", f"c{n}")
        if not first:
            first = subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "HEAD"],
                capture_output=True, text=True, check=True).stdout.strip()
    return first


class FleetReportTests(unittest.TestCase):
    """End to end against a tree the test built, with real commits behind it."""

    def upstream(self, root: Path, name: str, commits: int) -> str:
        return seed_repo(root, name, commits)

    def test_the_report_names_the_stale_site_and_leaves_third_parties_out(self) -> None:
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            old = self.upstream(root, "system-probe", commits=4)
            consumer = root / "owner" / "consumer-probe"
            flow = consumer / ".github" / "workflows"
            flow.mkdir(parents=True)
            (consumer / ".git").mkdir()
            (flow / "tests.yml").write_text(
                "jobs:\n  t:\n    steps:\n"
                "      - uses: actions/checkout@%s # v7.0.1\n"
                "        with:\n"
                "          repository: owner/system-probe\n"
                "          ref: %s\n" % ("4" * 40, old)
            )
            rows = load().fleet(root)

        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(rows[0]["target"], "system-probe")
        self.assertEqual(rows[0]["where"], ".github/workflows/tests.yml:7")
        self.assertEqual(rows[0]["status"], "behind 3")

    def test_a_pin_at_the_tip_reads_current(self) -> None:
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            self.upstream(root, "system-probe", commits=1)
            tip = subprocess.run(
                ["git", "-C", str(root / "owner" / "system-probe"), "rev-parse", "HEAD"],
                capture_output=True, text=True, check=True).stdout.strip()
            consumer = root / "owner" / "consumer-probe"
            flow = consumer / ".github" / "workflows"
            flow.mkdir(parents=True)
            (consumer / ".git").mkdir()
            (flow / "x.yml").write_text(
                "jobs:\n  t:\n    steps:\n      - uses: owner/system-probe@%s\n" % tip
            )
            rows = load().fleet(root)

        self.assertEqual([r["status"] for r in rows], ["current"])

    def test_a_repo_pinning_itself_is_not_a_fleet_pin(self) -> None:
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            sha = self.upstream(root, "self-probe", commits=2)
            flow = root / "owner" / "self-probe" / ".github" / "workflows"
            flow.mkdir(parents=True)
            (flow / "x.yml").write_text(
                "jobs:\n  t:\n    steps:\n      - uses: owner/self-probe@%s\n" % sha
            )
            self.assertEqual(load().fleet(root), [])


    def test_a_commented_out_uses_line_is_not_a_pin(self) -> None:
        """sd:1000 (73d356fdf90f): `# - uses: x@sha` read as a live pin."""
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            old = self.upstream(root, "system-probe", commits=2)
            flow = root / "owner" / "consumer-probe" / ".github" / "workflows"
            flow.mkdir(parents=True)
            (root / "owner" / "consumer-probe" / ".git").mkdir()
            (flow / "x.yml").write_text(
                "jobs:\n  t:\n    steps:\n      # - uses: owner/system-probe@%s\n      - run: true\n" % old
            )
            self.assertEqual(load().fleet(root), [])

    def test_an_unreadable_workflow_is_a_row_not_silence(self) -> None:
        """sd:1000 (73d356fdf90f): an unreadable file was skipped without a word,
        so the report said "no fleet pins found" over a pin it never read."""
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            self.upstream(root, "system-probe", commits=1)
            flow = root / "owner" / "consumer-probe" / ".github" / "workflows"
            flow.mkdir(parents=True)
            (root / "owner" / "consumer-probe" / ".git").mkdir()
            locked = flow / "x.yml"
            locked.write_text("jobs: {}\n")
            locked.chmod(0)
            try:
                module = load()
                rows = module.fleet(root)
                lines = module.fleet_lines(rows)
            finally:
                locked.chmod(0o644)
        self.assertEqual([(r["where"], r["status"].split(" (")[0]) for r in rows],
                         [(".github/workflows/x.yml", "unreadable, not checked")])
        self.assertNotIn("no fleet pins found", lines)
        self.assertIn("0 pin site(s) across 1 repo(s); 0 behind; 1 file(s) unreadable.", lines[-1])

    def test_the_document_report_names_an_unreadable_file(self) -> None:
        with tempfile.TemporaryDirectory() as scratch:
            repo = Path(scratch) / "research"
            repo.mkdir()
            locked = repo / "notes.md"
            locked.write_text("`owner/x` @ `%s`\n" % ("a" * 40))
            locked.chmod(0)
            said = io.StringIO()
            try:
                with contextlib.redirect_stdout(said):
                    load().report(repo)
            finally:
                locked.chmod(0o644)
        self.assertIn("unreadable, not checked: notes.md", said.getvalue())



def seeded_fleet(root: Path, commits: int = 3) -> Path:
    """One consumer pinning one upstream at its first of `commits` commits."""
    old = seed_repo(root, "system-probe", commits)
    consumer = root / "owner" / "consumer-probe"
    flow = consumer / ".github" / "workflows"
    flow.mkdir(parents=True)
    (consumer / ".git").mkdir()
    (flow / "x.yml").write_text(
        "jobs:\n  t:\n    steps:\n      - uses: owner/system-probe@%s\n" % old
    )
    return consumer


class GivenCheckoutsTests(unittest.TestCase):
    """`fleet(trees=...)` takes the fleet a caller has already walked.

    A caller that has enumerated the checkouts for its own reasons asks for
    the pins in the same ones. Passing that list is what makes the two halves
    of one report incapable of disagreeing about which repositories exist;
    discovering the tree a second time here would let them.
    """

    def test_the_given_checkouts_are_the_ones_resolved(self) -> None:
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            seeded_fleet(root)
            trees = [root / "owner" / "consumer-probe", root / "owner" / "system-probe"]
            rows = load().fleet(trees=trees)
        self.assertEqual([(r["target"], r["status"]) for r in rows],
                         [("system-probe", "behind 2")])

    def test_a_root_holding_nothing_is_the_control_and_finds_no_pins(self) -> None:
        """Without this the case above could be passing on a walk of the real
        `~/repos`, which on this machine does carry fleet pins."""
        with tempfile.TemporaryDirectory() as scratch:
            self.assertEqual(load().fleet(root=Path(scratch)), [])

    def test_the_given_checkouts_outrank_the_root_beside_them(self) -> None:
        """A caller that named its fleet gets that fleet, not a second walk."""
        with tempfile.TemporaryDirectory() as scratch, \
                tempfile.TemporaryDirectory() as elsewhere:
            root = Path(scratch)
            seeded_fleet(root)
            trees = [root / "owner" / "consumer-probe", root / "owner" / "system-probe"]
            rows = load().fleet(root=Path(elsewhere), trees=trees)
        self.assertEqual(len(rows), 1, rows)


class FleetLinesTests(unittest.TestCase):
    """One renderer, so the standalone verb and any other caller cannot drift apart."""

    def test_the_standalone_verb_prints_exactly_the_shared_lines(self) -> None:
        module = load()
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            seeded_fleet(root, commits=2)
            expected = module.fleet_lines(module.fleet(root))
            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                module.fleet_report(root)
        self.assertEqual(buffer.getvalue(), "".join(f"{line}\n" for line in expected))
        self.assertIn("  Report only — the repin stays a hand decision.", expected)

    def test_an_empty_fleet_says_so_rather_than_rendering_a_header(self) -> None:
        self.assertEqual(load().fleet_lines([]), ["no fleet pins found"])


KIT = REPO_ROOT / "bin" / "sd-research-kit"


class FleetPinsVerbTests(unittest.TestCase):
    """`sd-research-kit fleet-pins` is the one surface that prints the report.

    `sd sweep --fleet` was the other, and its suite carried the only test that
    ran the report end to end as a process; sd:10's criterion 21 cut both.
    This is that coverage on the surface that remains: the verb, not
    `fleet_report(root)`, so the dispatch in the kit and `search_root()`'s
    `~/repos` are both under the assertion. `HOME` is the only handle the
    verb takes, so the fleet is seeded under a scratch home's `repos/`.
    """

    def run_verb(self, home: Path) -> subprocess.CompletedProcess[str]:
        env = {**os.environ, "HOME": str(home), "XDG_CACHE_HOME": str(home / "cache")}
        return subprocess.run(
            [sys.executable, str(KIT), "fleet-pins"],
            capture_output=True, text=True, env=env, cwd=str(home))

    def test_the_verb_reports_the_pin_behind_and_never_gates(self) -> None:
        with tempfile.TemporaryDirectory() as scratch:
            home = Path(scratch)
            seeded_fleet(home / "repos", commits=3)
            result = self.run_verb(home)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("consumer-probe", result.stdout)
        self.assertIn("system-probe", result.stdout)
        self.assertIn("behind 2", result.stdout)
        self.assertIn("1 pin site(s) across 1 repo(s); 1 behind.", result.stdout)
        self.assertIn("Report only", result.stdout)

    def test_a_home_with_no_fleet_says_so_and_exits_zero(self) -> None:
        """The control: an empty `~/repos` must not be reading the real one."""
        with tempfile.TemporaryDirectory() as scratch:
            home = Path(scratch)
            (home / "repos").mkdir()
            result = self.run_verb(home)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "no fleet pins found\n")


if __name__ == "__main__":
    unittest.main()
