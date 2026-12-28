"""`make check` accepts a changed-files fast path; the full suite stays the default.

sd:10 criterion 16. `make check CHANGED="<paths>"` runs the test modules
those paths need plus an always-run set, and skips `coverage combine` and the
installer gate, which only the whole suite can meet. Without `CHANGED` on the
command line, `make check` is what it was. Every doubt runs the whole suite:
a path nobody names, a path most modules name, a path the full suite answers
for, a selector that fails, and a CI runner.

Three layers are tested, each against a throwaway tree rather than this
checkout, so a new test module here cannot move an expected set:

* `.github/scripts/select-tests.py`, the selection itself;
* `.github/scripts/run-tests.py`, copied into the tree, which runs only what
  the selection names and says so on the log's first line;
* the `Makefile`, copied in, which passes `CHANGED` through only from the
  command line and skips the coverage steps only for a narrowed run.
"""

from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import re
import runpy
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import types
import unicodedata
import unittest
import unittest.mock

from tests.clean_env import clean_environment

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / ".github/scripts"
SELECTOR = SCRIPTS / "select-tests.py"


def load_selector() -> types.ModuleType:
    spec = importlib.util.spec_from_file_location("select_tests", SELECTOR)
    if spec is None or spec.loader is None or not SELECTOR.is_file():
        raise AssertionError(f"{SELECTOR.relative_to(REPO_ROOT)} does not exist")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# The fixture's whole-tree modules. The names do not matter to the selector
# any more -- it reads the marker each one carries, not a list of names -- but
# they are kept as this checkout's, so a reader comparing the two sees the
# same words. `test_retired` is here because sd:1389 is that a whole-tree
# grep was left out of the hand-typed tuple and narrowed away by every fast
# path. The root walk and the citation sweep left the set with sd:11313; the
# fixture keeps them, and two shape modules, as ordinary modules naming nothing.
# The import gateway, the citation-free docs and the killpg sweep joined
# with sd:12838: each takes under 5 s, walks the tree, and failed ~20 lane
# gates its builder's narrowed run had skipped. `test_home_relative` joined
# with sd:15607: about 1 s, and no narrowed run picked it for a new path.
ALWAYS_RUN_NAMES = (
    "test_governed_pathspec", "test_home_relative", "test_live_docs_cite_no_items",
    "test_ls_files_form", "test_no_shipped_shell", "test_process_groups",
    "test_retired", "test_sd_db_import_gateway", "test_sd_env_names",
    "test_verb_inventory", "test_workflow_policy",
)

#: This checkout's repository-shape modules, always run too: 16 of 20 lane gate
#: failures in a week included one, which no builder had run (sd:15149).
#: The five censuses of about 1 s or less that a change under `lib/` can break
#: joined with sd:15960: the precheck passed, and the lane's full gate failed.
SHAPE_NAMES = (
    "sd_db.test_home_relative", "sd_db.test_hub_only", "sd_db.test_note_kind",
    "sd_db.test_runner_journal_lock", "test_bin_help", "test_code_health",
    "test_entrypoint_imports", "test_pack_bin_by_name", "test_skill_shape",
    "test_suite_shape", "test_vocabulary",
)

# Each optional module names what it tests the way real ones do: a path, a
# script name, a module stem. `sd_common` is named by six of the eleven, so it
# is shared. `sd-epsilon` imports `sd_beta`. `test_zeta` names the tooling
# paths, so a rule that sends them to the full suite is what does, and not
# the absence of any test naming them.
OPTIONAL_TESTS = {
    "test_alpha": 'SCRIPT = "bin/sd-alpha"\nSHARED = "sd_common"\n',
    "test_beta": 'MODULE = "sd_beta"  # sd_common\n',
    "test_gamma": 'GUIDE = "docs/guide.md"  # sd_common\n',
    "test_delta": 'NAME = "sd-alphabet"  # a longer name; sd_common\n',
    "test_epsilon": 'SCRIPT = "sd-epsilon"\n',
    "test_eta": 'SERVER = "dashboard/server.py"\n',
    "test_zeta": 'TOOLING = ("Makefile", ".coveragerc", "sd_install", ".github/workflows/tests.yml", "sitecustomize")\n',
    "test_code_health": "WHOLE_TREE = True  # sd_common\n",
    "test_suite_shape": "WHOLE_TREE = True  # sd_common\n",
    "test_no_root_walk": "WHOLE_TREE = True\n",
    "test_doc_citations": "WHOLE_TREE = True\n",
}

# Each fixture test leaves its module's name in `RAN_DIR`, which is how a run
# is read back: the published log says how many tests ran, not which.
FIXTURE_TEST = """import os
import pathlib
import unittest


class Only(unittest.TestCase):
    def test_it(self):
        pathlib.Path(os.environ["RAN_DIR"], __name__.rpartition(".")[2]).touch()
"""

COVERAGERC = "[run]\ninclude =\n    bin/nothing.py\nparallel = True\n"

#: What a whole-tree module writes to join the always-run set. Read off the
#: selector rather than spelled here: a fixture that declares the marker with
#: its own copy of the text would pass while the two drifted apart.
MARKER_LINE = load_selector().ALWAYS_RUN_MARKER


def build_tree(root: pathlib.Path) -> None:
    (root / "tests").mkdir(parents=True)
    for name in ALWAYS_RUN_NAMES:
        (root / "tests" / f"{name}.py").write_text(MARKER_LINE + "\n" + FIXTURE_TEST)
    for name, text in OPTIONAL_TESTS.items():
        (root / "tests" / f"{name}.py").write_text(text + FIXTURE_TEST)
    (root / "bin").mkdir()
    (root / "bin/sd-alpha").write_text("print('alpha')\n")
    (root / "bin/sd_beta.py").write_text("VALUE = 1\n")
    (root / "bin/sd-epsilon").write_text("import sd_beta\n")
    (root / "bin/sd_common.py").write_text("VALUE = 2\n")
    (root / "dashboard").mkdir()
    (root / "dashboard/collect.py").write_text("VALUE = 3\n")
    (root / "dashboard/server.py").write_text("from . import collect\n")
    (root / "docs").mkdir()
    (root / "docs/guide.md").write_text("# Guide\n")
    (root / "docs/nowhere.md").write_text("# Named by no test\n")
    (root / "docs/it's.md").write_text("# A name with a quote in it\n")
    (root / "bin/it's.py").write_text("VALUE = 5\n")
    (root / "bin/sd_nowhere.py").write_text("VALUE = 6\n")
    (root / "lib/sd_db").mkdir(parents=True)
    (root / "lib/sd_db/store.py").write_text("VALUE = 7\n")
    (root / ".coveragerc").write_text(COVERAGERC)


def ran_modules(ran_dir: pathlib.Path) -> set[str]:
    """The fixture modules whose single test ran."""

    return {path.name for path in ran_dir.iterdir()} if ran_dir.is_dir() else set()


class TreeCase(unittest.TestCase):
    def setUp(self) -> None:
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = pathlib.Path(scratch.name).resolve()
        build_tree(self.root)
        self.ran_dir = self.root / "ran"
        self.everything = set(ALWAYS_RUN_NAMES) | set(OPTIONAL_TESTS)

    def install_scripts(self) -> pathlib.Path:
        scripts = self.root / ".github/scripts"
        scripts.mkdir(parents=True)
        shutil.copy2(SCRIPTS / "run-tests.py", scripts / "run-tests.py")
        if SELECTOR.is_file():
            shutil.copy2(SELECTOR, scripts / "select-tests.py")
        return scripts

    def run_in_tree(self, command: list[str], *, expect: int = 0, **extra: str) -> subprocess.CompletedProcess:
        """Run `command` in the throwaway tree and assert its exit status.

        `expect` is asserted rather than defaulted away because the status is
        the subject of part of this module: a narrowed `make test` exits 2
        (sd:840), and a harness that only ever accepted 0 was how that went
        unnoticed. Every call names the status it expects.
        """

        shutil.rmtree(self.ran_dir, ignore_errors=True)
        self.ran_dir.mkdir()
        result = subprocess.run(command, cwd=self.root, text=True, capture_output=True, timeout=600,
                                env=clean_environment(RAN_DIR=str(self.ran_dir), **extra))
        self.assertEqual(result.returncode, expect, result.stdout + result.stderr)
        return result


class TheSelection(TreeCase):
    def setUp(self) -> None:
        super().setUp()
        self.selector = load_selector()
        self.always = {f"tests.{name}" for name in ALWAYS_RUN_NAMES}

    def select(self, *paths: str) -> list[str] | None:
        return self.selector.select(self.root, list(paths))[0]

    def always_run(self) -> set[str]:
        return set(self.selector.always_run(self.selector.test_modules(self.root)))

    def test_the_fixture_always_run_set_is_read_off_the_markers(self) -> None:
        self.assertEqual(self.always_run(), self.always)

    def test_a_module_joins_the_set_by_declaring_itself(self) -> None:
        """The point of the marker: no edit to the selector, no list to add to.

        `test_alpha` is an ordinary narrowable module. It carries the marker
        here and is thereby always run -- which is what a whole-tree grep
        could not do while the set was a tuple in the selector."""
        path = self.root / "tests/test_alpha.py"
        path.write_text(MARKER_LINE + "\n" + path.read_text())

        self.assertIn("tests.test_alpha", self.always_run())
        self.assertEqual(self.select("bin/sd_beta.py"),
                         sorted(self.always | {"tests.test_alpha", "tests.test_beta",
                                               "tests.test_epsilon"}))

    def test_the_marker_must_be_a_line_of_its_own(self) -> None:
        """A module quoting the marker inside a string does not join the set,
        which is how this test module itself stays narrowable."""
        path = self.root / "tests/test_alpha.py"
        path.write_text(f'QUOTED = "{MARKER_LINE}"\n' + path.read_text())

        self.assertNotIn("tests.test_alpha", self.always_run())

    def test_a_change_in_one_file_selects_its_tests(self) -> None:
        self.assertEqual(self.select("bin/sd-alpha"), sorted(self.always | {"tests.test_alpha"}))

    def test_a_changed_test_module_selects_itself(self) -> None:
        self.assertEqual(self.select("tests/test_zeta.py"), sorted(self.always | {"tests.test_zeta"}))

    def test_a_changed_sd_db_test_module_selects_itself(self) -> None:
        """`tests/sd_db/` holds the library's suite (sd:5987); the runner
        shards its modules, so a change there narrows like any other
        (sd:8553). A helper beside them is not a module: full run."""
        (self.root / "tests/sd_db").mkdir()
        (self.root / "tests/sd_db/test_kappa.py").write_text(FIXTURE_TEST)
        (self.root / "tests/sd_db/support.py").write_text("VALUE = 4\n")

        self.assertEqual(self.select("tests/sd_db/test_kappa.py"),
                         sorted(self.always | {"tests.sd_db.test_kappa"}))
        self.assertIsNone(self.select("tests/sd_db/support.py"))

    def test_a_test_module_importing_a_selected_one_comes_too(self) -> None:
        """`tests/test_sd_review_oversize.py` gets `sd_review` from
        `tests.test_sd_review`, which loads `bin/sd-review` by path and never
        names it again: the importing test module rides along, transitively."""
        (self.root / "tests/test_kappa.py").write_text(
            "from tests.test_alpha import Only\n" + FIXTURE_TEST)
        (self.root / "tests/test_lambda.py").write_text(
            "from tests.test_kappa import Only\n" + FIXTURE_TEST)

        self.assertEqual(self.select("bin/sd-alpha"),
                         sorted(self.always | {"tests.test_alpha", "tests.test_kappa",
                                               "tests.test_lambda"}))

    def test_a_module_importing_the_change_brings_its_tests(self) -> None:
        self.assertEqual(self.select("bin/sd_beta.py"),
                         sorted(self.always | {"tests.test_beta", "tests.test_epsilon"}))

    def test_a_path_given_twice_is_traversed_once(self) -> None:
        """sd:14221: `bin/sd_beta.py` and `./bin/sd_beta.py` are one change."""
        real = self.selector.modules_for
        with unittest.mock.patch.object(self.selector, "modules_for", side_effect=real) as spy:
            chosen, _ = self.selector.select(self.root, ["bin/sd_beta.py", "./bin/sd_beta.py", "bin/sd_beta.py"])
        self.assertEqual(chosen, sorted(self.always | {"tests.test_beta", "tests.test_epsilon"}))
        self.assertEqual(spy.call_count, 1)

    def test_a_helper_in_lib_sd_pack_selects_like_one_in_bin(self) -> None:
        """sd:11310: the helper modules moved to `lib/sd_pack/`, a flat folder
        `bin/` scripts import by bare name; the rest of `lib/` stays full."""
        (self.root / "lib/sd_pack").mkdir(parents=True)
        (self.root / "lib/sd_pack/sd_beta.py").write_text((self.root / "bin/sd_beta.py").read_text())
        (self.root / "bin/sd_beta.py").unlink()
        self.assertEqual(self.select("lib/sd_pack/sd_beta.py"),
                         sorted(self.always | {"tests.test_beta", "tests.test_epsilon"}))
        for path in ("lib/_build.py", "lib/pyproject.toml"):
            with self.subTest(path=path):
                self.assertIn("the full suite answers for", self.selector.select(self.root, [path])[1])

    def test_a_relative_import_is_an_import(self) -> None:
        """`dashboard/` imports its own modules as `from . import collect`."""

        self.assertEqual(self.select("dashboard/collect.py"), sorted(self.always | {"tests.test_eta"}))

    #: Each import form the closure must follow (sd:11313 review: a regex
    #: read only the first line of a parenthesized `from . import (...)`).
    IMPORT_FORMS = {
        "import": "import sd_kappa\n",
        "alias": "import sd_kappa as kappa\n",
        "from": "from sd_kappa import VALUE\n",
        "relative from": "from .sd_kappa import VALUE\n",
        "parenthesized": "from . import (\n    sd_beta,\n    sd_kappa,\n)\n",
        "backslash from": "from . import sd_beta, \\\n    sd_kappa\n",
        "backslash import": "import os, \\\n    sd_kappa\n",
        "in a function": "def load():\n    import sd_kappa\n    return sd_kappa\n",
        "in a try": "try:\n    from . import (sd_beta,\n                   sd_kappa)\nexcept ImportError:\n    pass\n",
    }

    def test_every_import_form_brings_the_importers_tests(self) -> None:
        (self.root / "bin/sd_kappa.py").write_text("VALUE = 8\n")
        (self.root / "tests/test_lambda.py").write_text('MODULE = "sd_lambda"\n' + FIXTURE_TEST)
        for form, source in self.IMPORT_FORMS.items():
            for name in ("bin/sd_lambda.py", "bin/sd_lambda"):
                with self.subTest(form=form, importer=name):
                    (self.root / "bin/sd_lambda.py").unlink(missing_ok=True)
                    (self.root / "bin/sd_lambda").unlink(missing_ok=True)
                    (self.root / name).write_text(source)
                    self.assertEqual(self.select("bin/sd_kappa.py"),
                                     sorted(self.always | {"tests.test_lambda"}))

    def test_a_multiline_package_import_brings_its_tests(self) -> None:
        """The case the review found: `today_mail` reached only through a
        parenthesized `from . import (...)` in `now_screen`."""
        (self.root / "dashboard/today_mail.py").write_text("VALUE = 9\n")
        (self.root / "dashboard/now_screen.py").write_text(
            "from . import (\n    collect,\n    today_mail,\n)\n")
        (self.root / "tests/test_now_screen.py").write_text('SCREEN = "now_screen"\n' + FIXTURE_TEST)

        self.assertEqual(self.select("dashboard/today_mail.py"),
                         sorted(self.always | {"tests.test_now_screen"}))

    def test_a_package_import_reaches_the_package_and_its_module(self) -> None:
        """`import pkg.sd_nu` loads `pkg/__init__.py` and `pkg/sd_nu.py`;
        `from pkg import sd_nu` may load either."""
        (self.root / "dashboard/pkg").mkdir()
        (self.root / "dashboard/pkg/__init__.py").write_text("VALUE = 10\n")
        (self.root / "dashboard/pkg/sd_nu.py").write_text("VALUE = 11\n")
        (self.root / "tests/test_mu.py").write_text('MODULE = "sd_mu"\n' + FIXTURE_TEST)
        for source in ("import pkg.sd_nu\n", "from pkg import sd_nu\n", "from pkg import VALUE\n"):
            for changed in ("dashboard/pkg/__init__.py", "dashboard/pkg/sd_nu.py"):
                if source == "from pkg import VALUE\n" and changed.endswith("sd_nu.py"):
                    continue
                with self.subTest(source=source, changed=changed):
                    (self.root / "dashboard/sd_mu.py").write_text(source)
                    self.assertEqual(self.select(changed), sorted(self.always | {"tests.test_mu"}))

    def test_a_source_that_does_not_parse_selects_the_full_run(self) -> None:
        """Its imports are unknown, so the closure cannot narrow (fail closed)."""
        for name in ("bin/sd_lambda.py", "bin/sd-lambda"):
            with self.subTest(importer=name):
                (self.root / name).write_text("from . import (sd_beta,\n")
                selection, reason = self.selector.select(self.root, ["bin/sd_beta.py"])
                self.assertIsNone(selection)
                self.assertIn(f"{name} does not parse", reason)
                (self.root / name).unlink()

    def test_a_file_that_is_not_python_but_reads_like_an_import_selects_the_full_run(self) -> None:
        (self.root / "dashboard/run.sh").write_text("#!/bin/sh\necho start\n")
        self.assertEqual(self.select("dashboard/collect.py"), sorted(self.always | {"tests.test_eta"}))

        (self.root / "dashboard/run.sh").write_text(
            "#!/bin/sh\npython3 - <<'EOF'\nfrom collect import VALUE\nEOF\n")
        selection, reason = self.selector.select(self.root, ["dashboard/collect.py"])
        self.assertIsNone(selection)
        self.assertIn("dashboard/run.sh reads like an import of collect", reason)

    def test_an_unmapped_file_selects_the_full_run(self) -> None:
        self.assertIsNone(self.select("bin/sd_nowhere.py"))
        self.assertIsNone(self.select("bin/sd-alpha", "bin/sd_nowhere.py"))

    def test_a_docs_path_selects_the_citation_sweep(self) -> None:
        """sd:11313: the sweep runs for a `.md` change, not on every fast path."""
        sweep = "tests.test_doc_citations"
        self.assertEqual(self.select("docs/nowhere.md"), sorted(self.always | {sweep}))
        self.assertEqual(self.select("docs/guide.md"), sorted(self.always | {sweep, "tests.test_gamma"}))
        self.assertNotIn(sweep, self.select("bin/sd-alpha") or [])

    def test_a_shared_file_selects_the_full_run(self) -> None:
        self.assertIsNone(self.select("bin/sd_common.py"))

    def test_the_paths_the_full_suite_answers_for_select_it(self) -> None:
        (self.root / "tests/coverage_sitecustomize").mkdir()
        # A dispatcher that exists, so path-only matching would narrow it (lane review of build/sd-13588-speed).
        (self.root / "bin/sd").write_text("import sd_beta\n")
        for path in ("Makefile", ".github/workflows/tests.yml", ".coveragerc", "bin/sd_install.py", "bin/sd",
                     "lib/sd_db/database.py", "lib/sd_pack/sd_lib.py", "bin/sd-check", "lib/sd_pack/sd_check_scope.py",
                     "tests/coverage_sitecustomize/sitecustomize.py", "bin", "/somewhere/else.py"):
            with self.subTest(path=path):
                self.assertIsNone(self.select(path))
                self.assertIsNone(self.select("bin/sd-alpha", path))
        # By reason, not only outcome: a dependency file no test module names
        # would fall back to the full run even if it left FULL_RUN_NAMES (sd:999).
        for path in ("pyproject.toml", "requirements-dev.txt", "requirements-security.txt"):
            with self.subTest(path=path):
                self.assertIn("the full suite answers for", self.selector.select(self.root, [path])[1])
        # Review of pack sd:15860: a file split out of the installer narrowed, and a narrowed run skips the
        # installer's coverage gate. A test names the file here, so only the gate's pathspec answers for it.
        (self.root / "bin/sd_install_machine.py").write_text("VALUE = 8\n")
        (self.root / "tests/test_split.py").write_text("import sd_install_machine\n" + FIXTURE_TEST)
        for path in ("bin/sd_install.py", "bin/sd_install_machine.py"):
            with self.subTest(path=path):
                self.assertEqual(self.selector.select(self.root, [path]),
                                 (None, f"{path} is a path the full suite answers for"))
        self.assertEqual(self.select("bin/sd_beta.py", "bin/sd_install_machine.py"), None)

    def test_a_git_ignored_file_is_no_source(self) -> None:
        """sd:13982: a stale mypy cache under `dashboard/` ran the full suite.

        The cache ignores itself with a `.gitignore` of its own, which has no
        suffix and so read as Python that does not parse. A name with a
        newline and one that is not ASCII are ignored files like any other,
        and an ignored entry nobody may read must not stop the selector."""
        expected = self.select("bin/sd_beta.py")
        self.assertIsNotNone(expected)
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True, capture_output=True,
                       env=clean_environment())
        cache = self.root / "dashboard/.mypy_cache"
        (cache / "3.14").mkdir(parents=True)
        (cache / ".gitignore").write_text("# Automatically created by mypy\n*\n")
        (cache / "3.14/stale").write_bytes(b"\xff\x00 no python here")
        locked = cache / "3.14/locked"
        locked.write_text("no python here")
        locked.chmod(0)
        (self.root / ".gitignore").write_text("*.local\nodd*\n")
        (self.root / "bin/odd\nn\u00e4me").write_text("no python here")

        selection, reason = self.selector.select(self.root, ["bin/sd_beta.py"])
        self.assertEqual(selection, expected, reason)

    def test_an_ignored_name_matches_in_either_unicode_form(self) -> None:
        """git on a Mac prints a composed name for a file the disk lists
        decomposed, as HFS+ lists every one; the two name one file. Both as
        the ignored file itself and as an ignored folder above one."""
        expected = self.select("bin/sd_beta.py")
        self.assertIsNotNone(expected)
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True, capture_output=True,
                       env=clean_environment())
        (self.root / ".gitignore").write_text("odd*\n")
        for form in ("NFC", "NFD"):
            name = unicodedata.normalize(form, "odd-n\u00e4me")
            folder = self.root / "dashboard" / name
            folder.mkdir()
            for path in (self.root / "bin" / name, folder / "entry"):
                with self.subTest(form=form, path=ascii(path.relative_to(self.root).as_posix())):
                    path.write_text("no python here")
                    selection, reason = self.selector.select(self.root, ["bin/sd_beta.py"])
                    path.unlink()
                    self.assertEqual(selection, expected, reason)
            folder.rmdir()

    def test_an_untracked_or_tracked_source_still_counts(self) -> None:
        """Only an ignored file is left out: a new file nobody added yet, and
        a tracked one an ignore pattern matches, are read as before."""
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True, capture_output=True,
                       env=clean_environment())
        broken = self.root / "bin/broken"
        broken.write_text("no python here")
        self.assertIsNone(self.select("bin/sd_beta.py"))

        subprocess.run(["git", "add", "bin/broken"], cwd=self.root, check=True, capture_output=True,
                       env=clean_environment())
        (self.root / ".gitignore").write_text("broken\n")
        self.assertIsNone(self.select("bin/sd_beta.py"))

    def test_an_empty_change_selects_the_full_run(self) -> None:
        """No path is what a failed or empty `git diff` produces; it must not narrow."""

        self.assertIsNone(self.select())

    def test_a_tree_with_no_declared_module_selects_the_full_run(self) -> None:
        """An empty always-run set is drift, not a narrow answer: every
        whole-tree module lost its marker, or the marker changed shape."""
        for name in ALWAYS_RUN_NAMES:
            (self.root / "tests" / f"{name}.py").unlink()

        self.assertIsNone(self.select("bin/sd-alpha"))


class TheLibrarySelection(TreeCase):
    """pack sd:13588: a leaf `lib/sd_db/` module selects its import
    closure's tests; a core module, a module a core module imports and
    library data select the full suite."""

    #: The fixture library: a core module, a hub it imports lazily, a leaf
    #: two modules use, one eagerly and one in a function, and a package
    #: that re-exports a leaf name.
    LIBRARY = {
        "__init__.py": "from .database import connect\nfrom .leaf import shout as leaf_shout\n",
        "database.py": "def connect():\n    from . import hub\n    return hub\n",
        "hub.py": "VALUE = 1\n",
        "leaf.py": "def shout():\n    return 1\n",
        "user.py": "from . import leaf\n",
        "breaker.py": "def late():\n    from . import leaf  # leaf imports nothing back\n    return leaf\n",
        "top.py": "from . import breaker\n",
        "votes.py": "VALUE = 2\n",
    }
    #: One test module per way a test reaches the library.
    LIBRARY_TESTS = {
        "test_leaf": "from sd_db import leaf\n",
        "test_user": "from sd_db import user\n",
        "test_breaker": "from sd_db import breaker\n",
        "test_top": "from sd_db import top\n",
        "test_shout": "from sd_db import leaf_shout\n",
        "test_package": "import sd_db\n",
        "test_places": 'MODULE = "places"\n',
    }

    def setUp(self) -> None:
        super().setUp()
        self.selector = load_selector()
        self.always = {f"tests.{name}" for name in ALWAYS_RUN_NAMES}
        for name, text in self.LIBRARY.items():
            (self.root / "lib/sd_db" / name).write_text(text)
        for name, text in self.LIBRARY_TESTS.items():
            (self.root / "tests" / f"{name}.py").write_text(text + FIXTURE_TEST)

    def select(self, *paths: str) -> list[str] | None:
        return self.selector.select(self.root, list(paths))[0]

    def test_a_leaf_selects_the_tests_of_its_import_closure(self) -> None:
        self.assertEqual(self.select("lib/sd_db/leaf.py"),
                         sorted(self.always | {"tests.test_leaf", "tests.test_user",
                                               "tests.test_breaker", "tests.test_shout"}))

    def test_a_function_level_library_import_stops_the_closure(self) -> None:
        """`breaker` imports `leaf` in a function, the shape of a library
        cycle breaker: `breaker`'s tests run, `top`'s do not. Followed
        outward, such imports made every library module reach every
        other one, and each change ran the full suite."""
        selection = self.select("lib/sd_db/leaf.py") or []

        self.assertIn("tests.test_breaker", selection)
        self.assertNotIn("tests.test_top", selection)

    def test_the_package_is_no_importer_but_lends_its_names(self) -> None:
        """`sd_db/__init__.py` re-exports `leaf.shout` as `leaf_shout`: a test
        writing that name is selected, and one that only imports the package
        is not, or every leaf the package names ran the full suite."""
        selection = self.select("lib/sd_db/leaf.py") or []

        self.assertIn("tests.test_shout", selection)
        self.assertNotIn("tests.test_package", selection)

    def test_each_core_module_selects_the_full_suite(self) -> None:
        for name in ("__init__", "database", "schema", "reads", "writes", "paths", "remote"):
            path = f"lib/sd_db/{name}.py"
            (self.root / path).touch()
            with self.subTest(path=path):
                selection, reason = self.selector.select(self.root, [path])
                self.assertIsNone(selection)
                self.assertIn("is a core library module", reason)

    def test_a_module_a_core_module_imports_selects_the_full_suite(self) -> None:
        """`database.connect` runs `hub` on every call, so `hub` is a hub,
        though `database` imports it in a function."""
        selection, reason = self.selector.select(self.root, ["lib/sd_db/hub.py"])

        self.assertIsNone(selection)
        self.assertEqual(reason, "lib/sd_db/database.py imports lib/sd_db/hub.py, "
                                 "so the full suite answers for it")

    def test_library_data_selects_the_full_suite(self) -> None:
        (self.root / "lib/sd_db/schema").mkdir()
        (self.root / "lib/sd_db/schema/001_baseline.sql").write_text("CREATE TABLE t (x);\n")
        (self.root / "lib/sd_db/py.typed").touch()
        for path in ("lib/sd_db/schema/001_baseline.sql", "lib/sd_db/py.typed"):
            with self.subTest(path=path):
                selection, reason = self.selector.select(self.root, [path])
                self.assertIsNone(selection)
                self.assertIn("library data", reason)

    #: Each way a source loads a module named in a string.
    DYNAMIC_FORMS = {
        "literal": 'import importlib\nVOTES = importlib.import_module("sd_db.votes")\n',
        "bare": 'from importlib import import_module\nVOTES = import_module("sd_db.votes")\n',
        "dunder": 'VOTES = __import__("sd_db.votes")\n',
    }
    # An open end names no module: its tests join a named selection
    # (test_an_unnamed_load_joins_a_named_selection) and make none.

    def test_a_module_named_in_a_string_is_an_import(self) -> None:
        """`dashboard/sd_dashboard/places.py` loads `sd_db.votes` through
        `importlib.import_module`, which no `import` statement shows."""
        (self.root / "dashboard/places.py").unlink(missing_ok=True)
        for form, source in self.DYNAMIC_FORMS.items():
            with self.subTest(form=form):
                (self.root / "dashboard/places.py").write_text(source)
                self.assertIn("tests.test_places", self.select("lib/sd_db/votes.py") or [])

    def test_a_package_relative_string_is_an_import(self) -> None:
        (self.root / "lib/sd_db/removal.py").write_text(
            'import importlib\nBACKUP = importlib.import_module(f"{__package__}.votes")\n')
        (self.root / "tests/test_removal.py").write_text("from sd_db import removal\n" + FIXTURE_TEST)

        self.assertIn("tests.test_removal", self.select("lib/sd_db/votes.py") or [])

    #: Each way a source here may load a library module without naming it,
    #: with the module a test names it by (lane review round 5 of
    #: build/sd-13588-speed: `bin/sd-status:1273` loads `f"{...}.{name}"`).
    UNNAMED_LOADS = {
        "open end": ("dashboard/places.py",
                     'import importlib\n\ndef load(name):\n    return importlib.import_module(f"sd_db.{name}")\n'),
        "dunder open end": ("dashboard/dunder.py",
                            'def load(name):\n    return __import__(f"sd_db.{name}")\n'),
        "package-relative open end": ("lib/sd_db/removal.py",
                                      'import importlib\nLOAD = lambda name: '
                                      'importlib.import_module(f"{__package__}.{name}")\n'),
        "star": ("dashboard/star.py", "from sd_db.leaf import *\n"),
        "getattr on the package": ("dashboard/attr.py",
                                   "import sd_db.leaf\n\ndef load(name):\n    return getattr(sd_db, name)\n"),
        "runpy by path": ("dashboard/runs.py",
                          'import runpy\n\ndef load(name):\n    return runpy.run_path("lib/sd_db/" + name)\n'),
        "SourceFileLoader by path": ("dashboard/loads.py",
                                     "from importlib.machinery import SourceFileLoader\n\ndef load(path):\n"
                                     '    return SourceFileLoader("x", path).load_module()\n'),
    }

    def test_an_unmapped_library_file_selects_the_full_run_past_unnamed_loads(self) -> None:
        """A load that names no module reaches every library file, so it
        is no test of any one: a new or deleted file no named import or
        test reaches keeps the full-suite fallback."""
        for source, text in self.UNNAMED_LOADS.values():
            (self.root / source).write_text(text)
            stem = pathlib.PurePosixPath(source).stem
            (self.root / "tests" / f"test_{stem}.py").write_text(f'MODULE = "{stem}"\n' + FIXTURE_TEST)
        for path in ("lib/sd_db/fresh.py", "lib/sd_db/gone.py"):
            if path == "lib/sd_db/fresh.py":
                (self.root / path).write_text("VALUE = 10\n")
            with self.subTest(path=path):
                selection, reason = self.selector.select(self.root, [path])
                self.assertIsNone(selection, reason)
                self.assertEqual(reason, f"no test module names {path}")

    def test_an_unnamed_load_joins_a_named_selection(self) -> None:
        """Once a named import makes the selection, the open-ended loader's
        tests join it: the loader may still load the changed file."""
        source, text = self.UNNAMED_LOADS["open end"]
        (self.root / source).write_text(text)
        (self.root / "tests/test_places.py").write_text('MODULE = "places"\n' + FIXTURE_TEST)
        (self.root / "lib/sd_db/fresh.py").write_text("VALUE = 10\n")
        (self.root / "lib/sd_db/user.py").write_text("from . import leaf\nfrom . import fresh\n")

        selection = self.select("lib/sd_db/fresh.py") or []
        self.assertIn("tests.test_user", selection)
        self.assertIn("tests.test_places", selection)

    def test_a_comment_or_an_alias_reads_like_no_import(self) -> None:
        """In Python `ast` reads the code: `# from . import sd_beta` and
        `from . import build as sd_beta` name no import of `sd_beta`. A
        string still does: it may be a child script."""
        (self.root / "tests/test_lambda.py").write_text('MODULE = "sd_lambda"\n' + FIXTURE_TEST)
        for source, imports in (("# from . import sd_beta\n", False),
                                ("from . import sd_alphabet as sd_beta\n", False),
                                ("from . import os_path  # through sd_beta\n", False),
                                ('SCRIPT = """\nfrom sd_beta import VALUE\n"""\n', True)):
            with self.subTest(source=source):
                (self.root / "bin/sd_lambda.py").write_text(source)
                selected = "tests.test_lambda" in (self.select("bin/sd_beta.py") or [])
                self.assertEqual(selected, imports)

    def test_the_dispatcher_selects_by_its_path_alone(self) -> None:
        """`bin/sd` as the word `sd` selected 409 of 428 modules here:
        `sd:123`, `sd.db`, `.local/share/sd`."""
        (self.root / "bin/sd").write_text("import sd_beta\n")
        (self.root / "tests/test_cites.py").write_text(
            '"""sd:123 keeps ~/.local/share/sd/sd.db."""\n' + FIXTURE_TEST)
        (self.root / "tests/test_runs_sd.py").write_text(
            'SD = ROOT / "bin" / "sd"\n' + FIXTURE_TEST)
        (self.root / "tests/test_runs_path.py").write_text('SD = "bin/sd"\n' + FIXTURE_TEST)
        # Lead review of build/sd-13588-speed: tests/test_operator_prompt_references.py writes it single-quoted.
        (self.root / "tests/test_runs_quoted.py").write_text("SD = ROOT / 'bin' / 'sd'\n" + FIXTURE_TEST)

        selection = self.select("bin/sd_beta.py") or []
        self.assertNotIn("tests.test_cites", selection)
        self.assertIn("tests.test_runs_sd", selection)
        self.assertIn("tests.test_runs_path", selection)
        self.assertIn("tests.test_runs_quoted", selection)

    #: Each way a test here runs `bin/sd` without writing its path (lane
    #: review round 2 of build/sd-13588-speed): a bin folder held in a name,
    #: one taken from another module, and a loop over a tuple of tools.
    DISPATCHER_RUNS = {
        "test_bin_name": 'BIN = ROOT / "bin"\nARGV = [str(BIN / "sd"), "repo", "detect"]\n',
        "test_bin_attribute": "ARGV = [str(pathlib.Path(review._BIN) / 'sd'), 'gate', 'check']\n",
        "test_bin_tools": 'BIN = ROOT / "bin"\nTOOLS = ("sd-alpha", "sd")\nARGV = [[BIN / t] for t in TOOLS]\n',
    }

    def test_a_test_running_the_dispatcher_by_any_spelling_is_selected(self) -> None:
        """`tests/test_sd_repo_detect.py` runs `BIN / "sd"` and
        `tests/test_sd_review_gate_check.py` `Path(sd_review._BIN) / "sd"`:
        neither writes `bin/sd`, and a change `bin/sd` imports skipped both."""
        (self.root / "bin/sd").write_text("import sd_beta\n")
        (self.root / "tests/test_state_dir.py").write_text(
            'HUB = HOME / ".config" / "sd" / "hub.json"\n' + FIXTURE_TEST)
        for name, text in self.DISPATCHER_RUNS.items():
            (self.root / "tests" / f"{name}.py").write_text(text + FIXTURE_TEST)

        selection = self.select("bin/sd_beta.py") or []
        for name in self.DISPATCHER_RUNS:
            with self.subTest(name=name):
                self.assertIn(f"tests.{name}", selection)
        self.assertNotIn("tests.test_state_dir", selection)
        self.assertNotIn("tests.test_bin_name", self.select("dashboard/collect.py") or [])

    def test_a_test_running_the_dispatcher_through_a_helper_is_selected(self) -> None:
        """`tests/sd_db/support.py` holds `sd_db_argv`, which runs `bin/sd
        db`: `tests/sd_db/test_fence.py` calls it and names no path."""
        (self.root / "bin/sd").write_text("import sd_beta\n")
        (self.root / "tests/runner_support.py").write_text(
            'SD = PACK / "bin" / "sd"\n\ndef sd_argv(*args):\n    return [str(SD), *args]\n\n'
            'def unrelated():\n    return 1\n')
        (self.root / "tests/test_helper_runs.py").write_text(
            "from tests.runner_support import sd_argv\nARGV = sd_argv('db', 'status')\n" + FIXTURE_TEST)
        (self.root / "tests/test_helper_other.py").write_text(
            "from tests.runner_support import unrelated\n" + FIXTURE_TEST)

        selection = self.select("bin/sd_beta.py") or []
        self.assertIn("tests.test_helper_runs", selection)
        self.assertNotIn("tests.test_helper_other", selection)

    def test_a_test_running_every_command_it_finds_is_selected(self) -> None:
        """`tests/test_lane_chdir.py` runs each command it lists from `bin/`:
        a change one command imports reaches it, though it names none."""
        (self.root / "tests/test_every_command.py").write_text(
            "import subprocess\nBIN = ROOT / 'bin'\n"
            "RUNS = [subprocess.run([path, '--help']) for path in BIN.iterdir()]\n" + FIXTURE_TEST)

        self.assertIn("tests.test_every_command", self.select("bin/sd_beta.py") or [])
        self.assertNotIn("tests.test_every_command", self.select("dashboard/collect.py") or [])

    def test_an_unmapped_new_or_deleted_path_still_selects_the_full_run(self) -> None:
        """Lane review round 4 of build/sd-13588-speed: the Makefile hands
        new and deleted paths to the selector, and the tests that run
        every command, or run `bin/sd`, selected 39 modules for a new
        `bin/sd-new-tool` no test names. A runner joins a selection; it
        never makes one."""
        (self.root / "bin/sd").write_text("import sd_beta\n")
        (self.root / "tests/test_every_command.py").write_text(
            "import subprocess\nBIN = ROOT / 'bin'\n"
            "RUNS = [subprocess.run([path, '--help']) for path in BIN.iterdir()]\n" + FIXTURE_TEST)
        (self.root / "tests/test_bin_name.py").write_text(
            'BIN = ROOT / "bin"\nARGV = [str(BIN / "sd"), "repo", "detect"]\n' + FIXTURE_TEST)
        (self.root / "bin/sd-new-tool").write_text("import sd_beta\n")
        (self.root / "bin/sd-imports-new").write_text("import sd_new_helper\n")
        (self.root / "bin/sd_new_helper.py").write_text("VALUE = 8\n")
        (self.root / "dashboard/new_page.py").write_text("VALUE = 9\n")
        cases = {
            "new bin command": "bin/sd-new-tool",
            "deleted bin command": "bin/sd-gone",
            "new module only a new command imports": "bin/sd_new_helper.py",
            "new non-bin file": "dashboard/new_page.py",
            "deleted non-bin file": "dashboard/gone.py",
        }
        for case, path in cases.items():
            with self.subTest(case=case):
                selection, reason = self.selector.select(self.root, [path])
                self.assertIsNone(selection, reason)
                self.assertEqual(reason, f"no test module names {path}")

    def test_a_data_file_is_no_module_an_open_ended_load_reaches(self) -> None:
        """sd:13612: `import_module(f"sd_dashboard.{name}")` reached Help's `help.md`, so a Help edit
        selected 406 of 425 modules. An import loads no `.md`; the tests naming the file select it."""
        (self.root / "dashboard/app").mkdir()
        (self.root / "dashboard/app/__init__.py").write_text("")
        (self.root / "dashboard/app/page.py").write_text("VALUE = 1\n")
        (self.root / "dashboard/app/page.md").write_text("# Page\n")
        (self.root / "dashboard/load.py").write_text(
            'import importlib\n\ndef load(name):\n    return importlib.import_module(f"app.{name}")\n')
        (self.root / "tests/test_load.py").write_text('MODULE = "load"\n' + FIXTURE_TEST)
        (self.root / "tests/test_page.py").write_text('PAGE = "dashboard/app/page.md"\nMODULE = "page"\n'
                                                      + FIXTURE_TEST)

        self.assertIn("tests.test_load", self.select("dashboard/app/page.py") or [])
        selection = self.select("dashboard/app/page.md") or []
        self.assertIn("tests.test_page", selection)
        self.assertNotIn("tests.test_load", selection)

    def test_a_package_file_selects_by_the_package_name(self) -> None:
        """`__main__` is in every `if __name__ == "__main__"`: as a name,
        `dashboard/sd_dashboard/v2/__main__.py` selected 325 of 428 modules."""
        (self.root / "dashboard/app").mkdir()
        (self.root / "dashboard/app/__main__.py").write_text("from collect import VALUE\n")
        (self.root / "tests/test_main_guard.py").write_text(
            FIXTURE_TEST + 'if __name__ == "__main__":\n    unittest.main()\n')
        (self.root / "tests/test_app.py").write_text('MODULE = "app"\n' + FIXTURE_TEST)

        selection = self.select("dashboard/collect.py") or []
        self.assertNotIn("tests.test_main_guard", selection)
        self.assertIn("tests.test_app", selection)


class TheDashboardArea(TreeCase):
    """pack sd:15860: in a change inside the dashboard alone, a path the closure cannot narrow runs the
    dashboard's area, not the full suite; a path it narrows keeps its answer.

    The closure follows every module that loads the dashboard by name and takes each one's bare stem
    (`notes`, `server`, `today`) for a name a test writes: one screen selected 389 of 406 modules, and a
    style sheet no test names selected the full suite.
    """

    #: The fixture dashboard: a screen, a page's style sheet and Help's text in the package, two test modules
    #: and their shared helper.
    DASHBOARD = {
        "dashboard/sd_dashboard/__init__.py": "",
        "dashboard/sd_dashboard/screen.py": "VALUE = 1\n",
        "dashboard/sd_dashboard/v2/static/page.css": "body { margin: 0 }\n",
        "dashboard/sd_dashboard/v2/static/bare.css": "p { margin: 0 }\n",
        "dashboard/sd_dashboard/v2/help.md": "# Help\n",
        "dashboard/tests/test_screen.py": FIXTURE_TEST,
        "dashboard/tests/test_page.py": FIXTURE_TEST,
        "dashboard/tests/support.py": "VALUE = 2\n",
        "dashboard/sd_dashboard/other.py": "from . import screen\n",
        # Two commands that load a dashboard module by name, as `sd_operations` does, and one that loads
        # the package. `sd_elsewhere` reaches the screen through `other`.
        "bin/sd_caller.py": 'import importlib\nSCREEN = importlib.import_module("sd_dashboard.screen")\n',
        "bin/sd_elsewhere.py": 'import importlib\nOTHER = importlib.import_module("sd_dashboard.other")\n',
        "bin/sd_whole.py": "import sd_dashboard\n",
    }
    #: One pack test module per way a test outside the dashboard reaches it, and one that only writes a word.
    PACK_TESTS = {
        "test_names_the_package": "from sd_dashboard import screen\n",
        "test_runs_a_caller": 'MODULE = "sd_caller"\n',
        "test_runs_another_caller": 'MODULE = "sd_elsewhere"\n',
        "test_runs_the_whole": 'MODULE = "sd_whole"\n',
        "test_writes_the_sheet": 'SHEET = "page.css"\n',
        "test_writes_a_word": 'WORD = "screen"  # a word, not the dashboard\n',
    }

    def setUp(self) -> None:
        super().setUp()
        self.selector = load_selector()
        # The fixture's callers and the verb each loads the dashboard under; `sd_whole` is no verb's module.
        verbs = unittest.mock.patch.dict(
            self.selector.AREA_VERBS, {"sd_caller": ("call",), "sd_elsewhere": ("else",), "sd_whole": ()}, clear=True)
        verbs.start()
        self.addCleanup(verbs.stop)
        for name, text in self.DASHBOARD.items():
            (self.root / name).parent.mkdir(parents=True, exist_ok=True)
            (self.root / name).write_text(text)
        for name, text in self.PACK_TESTS.items():
            (self.root / "tests" / f"{name}.py").write_text(text + FIXTURE_TEST)
        #: The declared modules, the dashboard's own, the one naming the package and the callers' three.
        self.area = {f"tests.{name}" for name in ALWAYS_RUN_NAMES} | {
            "dashboard.tests.test_screen", "dashboard.tests.test_page", "tests.test_names_the_package",
            "tests.test_runs_a_caller", "tests.test_runs_another_caller", "tests.test_runs_the_whole"}

    def select(self, *paths: str) -> list[str] | None:
        return self.selector.select(self.root, list(paths))[0]

    def a_common_word(self) -> None:
        """Twenty pack test modules that write the screen's bare stem, as a hundred here write `server`:
        with them the closure selects most of the suite for the screen."""
        for number in range(20):
            (self.root / "tests" / f"test_word_{number}.py").write_text('WORD = "screen"\n' + FIXTURE_TEST)

    def area_of(self, *paths: str) -> set[str]:
        modules = self.selector.test_modules(self.root)
        tokens = {name: frozenset(self.selector.TOKEN_RUN.findall(text)) for name, text in modules.items()}
        return self.selector.area_modules(self.root, list(paths), modules, tokens)

    def test_a_screen_the_closure_cannot_narrow_runs_the_dashboards_area(self) -> None:
        """Every dashboard test module, the modules naming the package, and the ones naming a command that
        imports the dashboard, whichever module of it: `sd_elsewhere` imports `other`, which imports the
        screen, and its test ran for no change to the screen. A test that only writes the screen's bare
        stem is not one of them."""
        self.a_common_word()
        selection, reason = self.selector.select(self.root, ["dashboard/sd_dashboard/screen.py"])
        self.assertEqual(selection, sorted(self.area))
        self.assertEqual(reason, "1 changed path(s), the dashboard's area for 1")

    def test_a_test_that_imports_a_module_of_the_area_runs_with_it(self) -> None:
        """A test module reaches the dashboard through another's loaded copy: one that imports a pack test
        naming the package, and one that imports a dashboard test. Neither names the package itself."""
        for name, source in (("test_reuses_a_namer", "tests.test_names_the_package"),
                             ("test_reuses_a_dashboard_test", "dashboard.tests.test_page")):
            (self.root / "tests" / f"{name}.py").write_text(f"from {source} import Only as Theirs\n" + FIXTURE_TEST)
        self.assertEqual(self.select("dashboard/sd_dashboard/v2/static/bare.css"),
                         sorted(self.area | {"tests.test_reuses_a_namer", "tests.test_reuses_a_dashboard_test"}))

    def test_a_path_the_closure_narrows_keeps_its_answer(self) -> None:
        """No dashboard change runs more than it did: the screen few tests name, a sheet one test names,
        a dashboard test module and Help's text select what the closure selected before the area."""
        always = {f"tests.{name}" for name in ALWAYS_RUN_NAMES}
        for path, expected in (
                ("dashboard/sd_dashboard/screen.py",
                 {"tests.test_names_the_package", "tests.test_runs_a_caller", "tests.test_runs_another_caller",
                  "tests.test_writes_a_word"}),
                ("dashboard/sd_dashboard/v2/static/page.css", {"tests.test_writes_the_sheet"}),
                ("dashboard/tests/test_page.py", {"dashboard.tests.test_page"}),
                ("dashboard/sd_dashboard/v2/help.md", {"tests.test_doc_citations"})):
            with self.subTest(path=path):
                selection, reason = self.selector.select(self.root, [path])
                self.assertEqual(selection, sorted(always | expected))
                self.assertEqual(reason, "1 changed path(s)")

    def test_a_style_sheet_no_test_names_runs_the_area_not_the_full_suite(self) -> None:
        self.assertEqual(self.select("dashboard/sd_dashboard/v2/static/bare.css"), sorted(self.area))
        # Beside a path the closure narrows, each path adds its own answer.
        self.assertEqual(self.select("dashboard/sd_dashboard/v2/static/bare.css",
                                     "dashboard/sd_dashboard/v2/static/page.css"),
                         sorted(self.area | {"tests.test_writes_the_sheet"}))

    def test_a_test_that_writes_a_callers_verb_runs_with_the_area(self) -> None:
        """A test runs a command through the dispatcher by its verb and names no module: `sd today` loads
        the dashboard, and no test names `sd_today`. The verb as a quoted word selects it; the word in
        a sentence does not, and a caller no verb is named for is the full suite."""
        (self.root / "tests/test_runs_the_verb.py").write_text('ARGV = ["sd", "call"]\n' + FIXTURE_TEST)
        (self.root / "tests/test_says_the_word.py").write_text("# the call came late\n" + FIXTURE_TEST)
        self.assertEqual(self.select("dashboard/sd_dashboard/v2/static/bare.css"),
                         sorted(self.area | {"tests.test_runs_the_verb"}))
        del self.selector.AREA_VERBS["sd_whole"]
        selection, reason = self.selector.select(self.root, ["dashboard/sd_dashboard/v2/static/bare.css"])
        self.assertIsNone(selection, reason)
        self.assertEqual(reason, "bin/sd_whole.py loads the dashboard, and AREA_VERBS names no verb for it")

    def test_the_area_holds_every_caller_for_any_path_and_the_citation_sweep(self) -> None:
        """A command that imports the dashboard brings its tests for a module, the package's own file and a
        sheet alike; Help's text keeps the citation sweep."""
        area = self.area - {f"tests.{name}" for name in ALWAYS_RUN_NAMES}
        for path in ("dashboard/sd_dashboard/other.py", "dashboard/sd_dashboard/__init__.py",
                     "dashboard/sd_dashboard/v2/static/bare.css"):
            with self.subTest(path=path):
                self.assertEqual(self.area_of(path), area)
        self.assertEqual(self.area_of("dashboard/sd_dashboard/v2/help.md"), area | {"tests.test_doc_citations"})

    def test_what_the_gate_is_made_of_still_runs_the_full_suite(self) -> None:
        """The selector, the runner, the make file, CI configuration and a shared test helper, alone and
        beside a dashboard path: the area rule places none of them."""
        (self.root / ".github/scripts").mkdir(parents=True)
        (self.root / "tests/clean_env.py").write_text("VALUE = 3\n")
        for path in ("Makefile", ".github/scripts/select-tests.py", ".github/scripts/run-tests.py",
                     ".github/workflows/tests.yml", ".coveragerc", "dashboard/tests/support.py",
                     "tests/clean_env.py", "lib/sd_db/store.txt", "dashboard"):
            with self.subTest(path=path):
                self.assertIsNone(self.select(path))
                self.assertIsNone(self.select("dashboard/sd_dashboard/screen.py", path))
                self.assertIsNone(self.select(path, "dashboard/tests/test_page.py"))

    def test_a_path_outside_the_area_keeps_the_closures_answer(self) -> None:
        """A dashboard path beside one outside it is not the area's alone: each path selects as it did, so
        the dashboard test module nothing names stays out, as before the rule."""
        closure = {f"tests.{name}" for name in ALWAYS_RUN_NAMES} | {
            "tests.test_names_the_package", "tests.test_runs_a_caller", "tests.test_runs_another_caller",
            "tests.test_writes_a_word", "tests.test_beta", "tests.test_epsilon"}
        self.assertEqual(self.select("dashboard/sd_dashboard/screen.py", "bin/sd_beta.py"), sorted(closure))
        self.assertEqual(self.select("bin/sd_beta.py"),
                         sorted({f"tests.{name}" for name in ALWAYS_RUN_NAMES}
                                | {"tests.test_beta", "tests.test_epsilon"}))
        # A screen the closure cannot narrow, beside a path outside the area, is the full suite as before.
        self.a_common_word()
        selection, reason = self.selector.select(self.root, ["dashboard/sd_dashboard/screen.py", "bin/sd_beta.py"])
        self.assertIsNone(selection, reason)
        self.assertRegex(reason, r"^the change selects \d+ of \d+ modules, so it is shared$")
        # A file of the dashboard's folder that is not its package or a test of it is outside the area too.
        self.assertEqual(self.select("dashboard/server.py"),
                         sorted({f"tests.{name}" for name in ALWAYS_RUN_NAMES} | {"tests.test_eta"}))

    def test_an_area_past_half_the_modules_runs_the_full_suite(self) -> None:
        """The shared-path rule holds for the area as for a path: most of the suite without its coverage
        gate is a slower full run that proves less."""
        for number in range(20):
            (self.root / f"dashboard/tests/test_more_{number}.py").write_text(FIXTURE_TEST)
        selection, reason = self.selector.select(self.root, ["dashboard/sd_dashboard/v2/static/bare.css"])
        self.assertIsNone(selection, reason)
        self.assertRegex(reason, r"^the change selects \d+ of \d+ modules, so it is shared$")


class TheSelectorHere(unittest.TestCase):
    def test_this_checkouts_declared_modules_are_the_expected_ones(self) -> None:
        """Read off `tests/` here, not off a tuple in the selector. A module
        that declares itself is in the set; the names above are what this
        checkout currently declares, so losing one is visible."""
        selector = load_selector()
        declared = selector.always_run(selector.test_modules(REPO_ROOT))

        missing = [name for name in declared
                   if not (REPO_ROOT / f"{name.replace('.', '/')}.py").is_file()]
        self.assertEqual(missing, [], "a declared module is not a file")
        # The dashboard's one joined with sd:16200: about 2 s, and it reads the whole package.
        self.assertEqual(set(declared), {f"tests.{name}" for name in ALWAYS_RUN_NAMES + SHAPE_NAMES}
                         | {"dashboard.tests.test_criterion_12"})

    def test_one_changed_file_runs_every_declared_module(self) -> None:
        """sd:12838: `make check CHANGED=<one file>` runs the fast
        whole-tree modules, so a builder meets their failure before the
        lane gate does."""
        own = pathlib.Path(__file__).relative_to(REPO_ROOT).as_posix()
        selection, reason = load_selector().select(REPO_ROOT, [own])
        self.assertIsNotNone(selection, reason)
        self.assertLessEqual({f"tests.{name}" for name in ALWAYS_RUN_NAMES}, set(selection))

    def test_the_denylist_grep_is_declared(self) -> None:
        """sd:1389: a whole-tree grep was once the one left out."""
        selector = load_selector()
        declared = selector.always_run(selector.test_modules(REPO_ROOT))

        self.assertIn("tests.test_retired", declared)

    def test_a_dashboard_change_here_runs_the_dashboards_area(self) -> None:
        """pack sd:15860. Each Python file of the dashboard's package selected 389 of 406 modules, so the
        full suite. A change to two of them now runs every dashboard test module, the modules naming the
        package and the declared ones, under half the suite. sd:11313 review: `now_screen` imports
        `today_reports` inside a multiline import, and a scoped run left its tests out; the area holds
        every dashboard module, whatever imports what, and the tests naming a command that loads the
        dashboard, as `sd_shadow` loads `sd_dashboard.issue_filing`, or writing its verb as a quoted
        word, as the tests of `sd today` do: no test names `sd_today`."""
        selector = load_selector()
        modules = selector.test_modules(REPO_ROOT)
        dashboard = {name for name in modules if name.startswith("dashboard.tests.")}
        package = {name for name, text in modules.items() if re.search(r"(?<![\w-])sd_dashboard(?![\w-])", text)}
        selection, reason = selector.select(REPO_ROOT, ["dashboard/sd_dashboard/today_reports.py",
                                                        "dashboard/sd_dashboard/issue_filing.py"])
        self.assertEqual(reason, "2 changed path(s), the dashboard's area for 2")
        callers = selector.area_callers(REPO_ROOT)
        self.assertIn("lib/sd_pack/sd_shadow.py", callers)
        named = {name for name, text in modules.items()
                 if any(re.search(rf"(?<![\w-]){pathlib.PurePosixPath(caller).stem}(?![\w-])", text)
                        for caller in callers)}
        self.assertIn("tests.test_sd_shadow", named)
        # Every caller has its verbs named, and no name outlives its caller.
        self.assertEqual({pathlib.PurePosixPath(caller).stem for caller in callers}, set(selector.AREA_VERBS))
        verbs = {verb for group in selector.AREA_VERBS.values() for verb in group}
        quoted = {name for name, text in modules.items()
                  if any(f'"{verb}"' in text or f"'{verb}'" in text for verb in verbs)}
        self.assertLessEqual({"tests.test_sd_folded_verbs", "tests.test_sd_views"}, quoted, "the tests of `sd today`")
        self.assertLessEqual(dashboard | package | named | quoted | set(selector.always_run(modules)),
                             set(selection or ()))
        self.assertNotIn("tests.test_sd_ship", selection or ())

    def test_every_installer_file_here_runs_the_full_suite(self) -> None:
        """Review of pack sd:15860: the selector named `bin/sd_install.py` alone, while the installer's
        coverage gate holds `bin/sd_install*.py`. `bin/sd_install_machine.py`, split out of the installer,
        selected a module list, so a change to it never met that gate. `bin/sd_install_codex.py` answered
        the full suite only because no test module names it. One spelling for both now, held by its reason."""
        selector = load_selector()
        pathspec = runpy.run_path(str(SCRIPTS / "check-installer-coverage.py"))["PATHSPEC"]
        files = sorted(path.relative_to(REPO_ROOT).as_posix() for path in REPO_ROOT.glob(pathspec))
        self.assertLessEqual({"bin/sd_install.py", "bin/sd_install_codex.py", "bin/sd_install_machine.py"}, set(files))
        for path in files:
            with self.subTest(path=path):
                self.assertEqual(selector.select(REPO_ROOT, [path]),
                                 (None, f"{path} is a path the full suite answers for"))
        self.assertEqual(selector.INSTALLER, pathspec)

    def test_a_dispatcher_change_selects_the_tests_that_run_the_dispatcher(self) -> None:
        """Lane review of build/sd-13588-speed: `bin/sd` imports `sd_main`,
        which imports `sd_main_gate`; these tests run `bin/sd` by a path
        no name of either module is in, and a change to one skipped them."""
        callers = {"tests.test_sd_repo_detect", "tests.test_sd_review_gate_check", "tests.test_lane_chdir",
                   "tests.sd_db.test_fence", "tests.test_entrypoint_imports"}
        for path in ("lib/sd_pack/sd_main.py", "lib/sd_pack/sd_main_gate.py"):
            with self.subTest(path=path):
                selection, reason = load_selector().select(REPO_ROOT, [path])
                self.assertLessEqual(callers, set(selection or callers), reason)

    def test_the_command_line_prints_full_or_module_names(self) -> None:
        load_selector()
        result = subprocess.run([sys.executable, str(SELECTOR), "--", "Makefile"], cwd=REPO_ROOT,
                                env=clean_environment(), text=True, capture_output=True, timeout=120)
        self.assertEqual((result.returncode, result.stdout), (0, "full\n"), result.stderr)
        own = pathlib.Path(__file__).relative_to(REPO_ROOT).as_posix()
        result = subprocess.run([sys.executable, str(SELECTOR), own], cwd=REPO_ROOT,
                                env=clean_environment(), text=True, capture_output=True, timeout=120)
        self.assertIn("tests.test_changed_files_fast_path", result.stdout.split(), result.stderr)


class TheRunner(TreeCase):
    """`run-tests.py` runs what the selection names, and everything on any doubt."""

    def setUp(self) -> None:
        super().setUp()
        self.install_scripts()

    def run_harness(self, **extra: str) -> tuple[set[str], str, str]:
        result = self.run_in_tree([sys.executable, str(self.root / ".github/scripts/run-tests.py")],
                                  PYTHON_BIN=sys.executable, **extra)
        log = (self.root / "unittest-output.log").read_text()
        return ran_modules(self.ran_dir), (log.splitlines() or [""])[0], result.stderr

    def test_without_the_argument_every_module_runs(self) -> None:
        ran, first, _ = self.run_harness()
        self.assertEqual(ran, self.everything)
        self.assertNotIn("test selection", first)

    def test_a_change_runs_its_tests_and_the_always_run_set(self) -> None:
        ran, first, _ = self.run_harness(TEST_CHANGED_FILES="bin/sd-alpha")
        self.assertEqual(ran, set(ALWAYS_RUN_NAMES) | {"test_alpha"})
        self.assertTrue(first.startswith("test selection: changed files"), first)

    def test_an_empty_or_blank_change_runs_everything(self) -> None:
        """A set-but-empty variable is what an empty diff gives; it runs the full suite."""

        for value in ("", "   ", "\n \n"):
            with self.subTest(value=repr(value)):
                ran, first, _ = self.run_harness(TEST_CHANGED_FILES=value)
                self.assertEqual(ran, self.everything)
                self.assertNotIn("test selection", first)

    def test_an_unmapped_change_runs_everything(self) -> None:
        ran, first, _ = self.run_harness(TEST_CHANGED_FILES="bin/sd-alpha\nbin/sd_nowhere.py")
        self.assertEqual(ran, self.everything)
        self.assertNotIn("test selection", first)

    def test_ci_never_takes_the_fast_path(self) -> None:
        """Any value, not only `true`: a runner is free to export `CI=1`."""

        for variable, value in (("CI", "true"), ("CI", "1"), ("GITHUB_ACTIONS", "true")):
            with self.subTest(variable=variable, value=value):
                ran, first, stderr = self.run_harness(TEST_CHANGED_FILES="bin/sd-alpha", **{variable: value})
                self.assertEqual(ran, self.everything)
                self.assertNotIn("test selection", first)
                self.assertIn("ignored under CI", stderr)

    def test_a_selection_naming_a_module_this_tree_lacks_matches_nothing(self) -> None:
        """A name matches a whole line of the selection, never a substring.

        `tests.test_alphabet` is not a module here. Matched as a substring it
        would pull in `tests.test_alpha`, which the selection never named, and
        the run would report a count the selector did not give. The same
        relaxation is what turns a selection nothing here matches -- which
        must fall back to the full suite -- into a narrowed run under skipped
        coverage gates.
        """

        names = [f"tests.{name}" for name in (*ALWAYS_RUN_NAMES, "test_alphabet")]
        (self.root / ".github/scripts/select-tests.py").write_text(
            f"print({chr(10).join(names)!r})\n")
        ran, first, _ = self.run_harness(TEST_CHANGED_FILES="bin/sd-alpha")
        self.assertEqual(ran, set(ALWAYS_RUN_NAMES))
        self.assertTrue(first.startswith("test selection: changed files"), first)

    def test_a_selection_no_module_here_matches_runs_everything(self) -> None:
        """The whole answer is a name this tree lacks, so nothing is selected."""

        (self.root / ".github/scripts/select-tests.py").write_text(
            "print('tests.test_alphabet')\n")
        ran, first, _ = self.run_harness(TEST_CHANGED_FILES="bin/sd-alpha")
        self.assertEqual(ran, self.everything)
        self.assertNotIn("test selection", first)

    def test_a_long_selection_is_read_to_its_end_for_every_module(self) -> None:
        """A selection longer than a pipe buffer still selects each module it names.

        Matched through `printf | grep -q` under `set -o pipefail`, a name near
        the top of a long selection is found, `grep` exits, `printf` takes
        SIGPIPE on the rest, and the pipeline's 141 reads as "not selected":
        the module the change needs is dropped from a narrowed run. A real
        selection is a few kilobytes and cannot reach it today; the padding
        here is a megabyte of names this tree does not hold.
        """

        always = [f"tests.{name}" for name in ALWAYS_RUN_NAMES]
        padding = [f"tests.not_here_{index:06d}" for index in range(40000)]
        names = ["tests.test_alpha", *padding, *always]
        (self.root / ".github/scripts/select-tests.py").write_text(
            f"print({chr(10).join(names)!r})\n")
        ran, first, _ = self.run_harness(TEST_CHANGED_FILES="bin/sd-alpha")
        self.assertEqual(ran, set(ALWAYS_RUN_NAMES) | {"test_alpha"})
        # Counted off the fixture's own selection rather than written out: the
        # number is the always-run set plus `test_alpha`, and a literal here
        # goes stale the day that set grows, which is what it did.
        selected = len(names) - len(padding)
        self.assertTrue(
            first.startswith(f"test selection: changed files, {selected} of"), first)

    def test_a_failing_selector_runs_everything(self) -> None:
        (self.root / ".github/scripts/select-tests.py").write_text("import sys\nsys.exit(2)\n")
        ran, first, _ = self.run_harness(TEST_CHANGED_FILES="bin/sd-alpha")
        self.assertEqual(ran, self.everything)
        self.assertNotIn("test selection", first)


class TheSuiteRunner(TreeCase):
    """sd:14781: `TEST_SUITE` runs the modules it names, matched whole, and nothing else."""

    def setUp(self) -> None:
        super().setUp()
        self.install_scripts()

    def run_harness(self, *, expect: int = 0, **extra: str) -> tuple[set[str], str, str]:
        result = self.run_in_tree([sys.executable, str(self.root / ".github/scripts/run-tests.py")],
                                  expect=expect, PYTHON_BIN=sys.executable, **extra)
        log = self.root / "unittest-output.log"
        return ran_modules(self.ran_dir), ((log.read_text() if log.exists() else "").splitlines() or [""])[0], result.stderr

    def test_a_suite_runs_only_that_module(self) -> None:
        for name in ("tests.test_alpha", "tests/test_alpha.py", "tests.test_alpha tests/test_alpha.py"):
            with self.subTest(name=name):
                ran, first, _ = self.run_harness(TEST_SUITE=name)
                self.assertEqual(ran, {"test_alpha"})
                self.assertEqual(first, "test selection: suite tests.test_alpha")

    def test_a_suite_wins_over_changed_files(self) -> None:
        ran, _, _ = self.run_harness(TEST_SUITE="tests.test_beta", TEST_CHANGED_FILES="bin/sd-alpha")
        self.assertEqual(ran, {"test_beta"})

    def test_a_name_no_module_matches_whole_runs_nothing_and_fails(self) -> None:
        """A prefix, a glob or a stray name selects nothing: no silent full run."""

        for name in ("tests.test_alph", "tests.test_*", "test_alpha", "tests.test_alpha tests.test_nowhere"):
            with self.subTest(name=name):
                ran, _, stderr = self.run_harness(TEST_SUITE=name, expect=1)
                self.assertEqual(ran, set())
                self.assertIn("no test module named", stderr)

    def test_a_suite_the_outer_run_names_does_not_reach_a_child_run(self) -> None:
        """`make test SUITE=<this module>` exports TEST_SUITE; the harness under test must not read it."""

        with unittest.mock.patch.dict(os.environ, {"TEST_SUITE": "tests.test_changed_files_fast_path"}):
            ran, first, _ = self.run_harness()
        self.assertEqual(ran, self.everything)
        self.assertNotIn("test selection", first)

    def test_a_selected_module_does_not_see_the_selector(self) -> None:
        """A selected module that starts its own runner must not hand it the outer TEST_SUITE."""

        seen = self.root / "seen"
        (self.root / "tests/test_alpha.py").write_text(
            FIXTURE_TEST + f"        pathlib.Path({str(seen)!r}).write_text(os.environ.get('TEST_SUITE', '<unset>'))\n")
        ran, _, _ = self.run_harness(TEST_SUITE="tests.test_alpha")
        self.assertEqual(ran, {"test_alpha"})
        self.assertEqual(seen.read_text(), "<unset>")


class MakefileTree(TreeCase):
    """The repository's own `Makefile`, over a throwaway tree and a venv that only reports."""

    def setUp(self) -> None:
        super().setUp()
        if shutil.which("make") is None:
            self.fail("make is not on PATH")
        scripts = self.install_scripts()
        shutil.copy2(REPO_ROOT / "Makefile", self.root / "Makefile")
        (scripts / "check-installer-coverage.py").write_text('print("installer gate ran")\n')
        # A venv whose python is this one, except that `-m coverage combine`
        # only says it ran: the fixture measures nothing there is to combine.
        venv_bin = self.root / "venv/bin"
        venv_bin.mkdir(parents=True)
        python = venv_bin / "python"
        python.write_text(
            "#!/bin/sh\n"
            'if [ "$1 $2 $3" = "-m coverage combine" ]; then printf "%s\\n" "coverage combine ran"; exit 0; fi\n'
            f'exec "{sys.executable}" "$@"\n')
        python.chmod(python.stat().st_mode | stat.S_IXUSR)

    def run_make(self, *arguments: str, expect: int = 0, **extra: str) -> subprocess.CompletedProcess:
        return self.run_in_tree(["make", "--no-print-directory", "test", "VENV=venv", *arguments],
                                expect=expect, **extra)

    def make(self, *arguments: str, expect: int = 0, **extra: str) -> tuple[set[str], str]:
        result = self.run_make(*arguments, expect=expect, **extra)
        return ran_modules(self.ran_dir), result.stdout

    def assert_coverage_steps(self, stdout: str, ran: bool) -> None:
        check = self.assertIn if ran else self.assertNotIn
        check("coverage combine ran", stdout)
        check("installer gate ran", stdout)


class TheMakefile(MakefileTree):
    """`CHANGED` counts only from the command line; the coverage steps skip only for a narrowed run."""

    def test_without_changed_the_full_suite_and_its_gates_run(self) -> None:
        ran, stdout = self.make()
        self.assertEqual(ran, self.everything)
        self.assert_coverage_steps(stdout, ran=True)

    def test_changed_on_the_command_line_takes_the_fast_path(self) -> None:
        ran, stdout = self.make("CHANGED=bin/sd-alpha", expect=2)
        self.assertEqual(ran, set(ALWAYS_RUN_NAMES) | {"test_alpha"})
        self.assert_coverage_steps(stdout, ran=False)
        self.assertIn("Run make check without CHANGED before a push", stdout)

    def test_changed_from_the_environment_is_ignored(self) -> None:
        ran, stdout = self.make(CHANGED="bin/sd-alpha")
        self.assertEqual(ran, self.everything)
        self.assert_coverage_steps(stdout, ran=True)

    def test_an_inherited_runner_variable_is_removed(self) -> None:
        """`TEST_CHANGED_FILES` left in the environment does not narrow a plain `make test`."""

        ran, stdout = self.make(TEST_CHANGED_FILES="bin/sd-alpha")
        self.assertEqual(ran, self.everything)
        self.assert_coverage_steps(stdout, ran=True)

    def test_a_quote_in_a_path_does_not_reach_the_shell(self) -> None:
        ran, stdout = self.make("CHANGED=bin/sd-alpha bin/it's.py")
        self.assertEqual(ran, self.everything, "an unmapped path runs everything")
        self.assert_coverage_steps(stdout, ran=True)

    def test_a_change_widened_to_the_full_suite_keeps_the_gates(self) -> None:
        ran, stdout = self.make("CHANGED=Makefile")
        self.assertEqual(ran, self.everything)
        self.assert_coverage_steps(stdout, ran=True)

    def test_an_empty_changed_runs_everything_with_its_gates(self) -> None:
        """`CHANGED=` is what the documented `$(git diff ...)` recipe gives on an empty diff."""

        ran, stdout = self.make("CHANGED=")
        self.assertEqual(ran, self.everything)
        self.assert_coverage_steps(stdout, ran=True)

    def test_a_blank_changed_runs_everything_with_its_gates(self) -> None:
        """The same for a `CHANGED` holding only whitespace."""

        ran, stdout = self.make("CHANGED=   ")
        self.assertEqual(ran, self.everything)
        self.assert_coverage_steps(stdout, ran=True)


class TheSuiteMakefile(MakefileTree):
    """sd:14781: `make test SUITE=<name>` runs one module and skips the whole-suite coverage steps."""

    def test_suite_on_the_command_line_runs_one_module(self) -> None:
        ran, stdout = self.make("SUITE=tests.test_alpha")
        self.assertEqual(ran, {"test_alpha"})
        self.assert_coverage_steps(stdout, ran=False)
        self.assertIn("One suite ran", stdout)

    def test_check_refuses_a_suite(self) -> None:
        """sd:14821: one suite cannot stand in for `make check`'s full test and coverage gates."""

        result = self.run_in_tree(["make", "--no-print-directory", "check", "VENV=venv",
                                   "SUITE=tests.test_alpha"], expect=2)
        self.assertIn("make check runs every suite", result.stderr)
        self.assertEqual(ran_modules(self.ran_dir), set())

    def test_suite_from_the_environment_is_ignored(self) -> None:
        for variable in ("SUITE", "TEST_SUITE"):
            with self.subTest(variable=variable):
                ran, stdout = self.make(**{variable: "tests.test_alpha"})
                self.assertEqual(ran, self.everything)
                self.assert_coverage_steps(stdout, ran=True)


class TheLaneGate(MakefileTree):
    """sd:11313: in gate mode the merge base `sd-check --base` exports narrows `make test`.

    The fixture is a git repository: `base` is its first commit, and each
    test commits one change on top. Gate mode builds `.venv` through
    `gate-env`, stubbed here to do nothing, over a `.venv` like `venv`.
    It narrows only behind a passing nightly full run of the last 48 h,
    the record `nightly-full-run.py` leaves in the git directory; setUp
    writes a fresh pass.
    """

    def setUp(self) -> None:
        super().setUp()
        (self.root / ".github/scripts/provision-gate-env.py").write_text("")
        shutil.copy2(SCRIPTS / "nightly-full-run.py", self.root / ".github/scripts/nightly-full-run.py")
        shutil.copytree(self.root / "venv", self.root / ".venv", symlinks=True)
        for args in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-q", "-m", "base"]):
            self.git(*args)
        self.base = self.git("rev-parse", "HEAD")
        self.nightly("pass", int(time.time()) - 3600)

    def nightly(self, verdict: str | None, ended: object = None) -> None:
        """The nightly record: `verdict` None removes it."""
        record = self.root / ".git/sd-nightly-full-run.json"
        if verdict is None:
            record.unlink(missing_ok=True)
            return
        record.write_text(json.dumps({"verdict": verdict, "head": self.base, "ended": ended}))

    def git(self, *args: str) -> str:
        result = subprocess.run(["git", "-c", "user.name=operator", "-c", "user.email=operator@example.test",
                                 *args], cwd=self.root, env=clean_environment(), text=True,
                                capture_output=True, check=True, timeout=60)
        return result.stdout.strip()

    def commit(self, path: str) -> None:
        target = self.root / path
        target.write_text(target.read_text() + "CHANGED = True\n")
        self.git("commit", "-q", "-am", f"change {path}")

    def gate(self, expect: int = 0, **extra: str) -> tuple[set[str], str]:
        return self.make(expect=expect, **{"SD_LOCAL_GATE": "1", "SD_CHECK_FORK": self.base, **extra})

    def test_a_dashboard_change_runs_its_tests_and_the_always_run_set(self) -> None:
        self.commit("dashboard/collect.py")
        ran, stdout = self.gate()
        self.assertEqual(ran, set(ALWAYS_RUN_NAMES) | {"test_eta"})
        self.assert_coverage_steps(stdout, ran=False)
        self.assertIn("Lane gate scoped to the changed paths", stdout)
        log = (self.root / "unittest-output.log").read_text().splitlines()[0]
        self.assertTrue(log.startswith("test selection: changed files"), log)

    def test_no_nightly_record_runs_everything(self) -> None:
        """The review blocker: a scoped gate must not merge before the nightly job runs."""
        self.nightly(None)
        self.commit("dashboard/collect.py")
        result = self.run_make(SD_LOCAL_GATE="1", SD_CHECK_FORK=self.base)
        self.assertEqual(ran_modules(self.ran_dir), self.everything)
        self.assert_coverage_steps(result.stdout, ran=True)
        # On stderr: `make -n` stdout is the recipe test_gate_env reads (sd:11313).
        self.assertIn("no passing nightly full run in the last 48 h", result.stderr)
        self.assertNotIn("no passing nightly full run", result.stdout)

    def test_a_nightly_record_that_cannot_back_a_scope_runs_everything(self) -> None:
        now = int(time.time())
        cases = (("fail", now - 3600), ("pass", now - 49 * 3600), ("pass", now + 3600),
                 ("pass", "yesterday"), ("pass", True), ("pass", None))
        self.commit("dashboard/collect.py")
        for verdict, ended in cases:
            with self.subTest(verdict=verdict, ended=ended):
                self.nightly(verdict, ended)
                ran, _ = self.gate()
                self.assertEqual(ran, self.everything)
        (self.root / ".git/sd-nightly-full-run.json").write_text("{not json")
        ran, _ = self.gate()
        self.assertEqual(ran, self.everything)

    def test_a_nightly_failure_during_a_scoped_run_fails_the_gate(self) -> None:
        """A narrowed pass that outlived its backstop authorizes nothing: the next gate runs in full."""
        flip = ("import json, os, pathlib\n"
                "pathlib.Path(os.environ['RAN_DIR']).parent.joinpath('.git/sd-nightly-full-run.json')"
                ".write_text(json.dumps({'verdict': 'fail', 'ended': 0}))\n")
        path = self.root / "tests/test_eta.py"
        path.write_text(flip + path.read_text())
        self.commit("tests/test_eta.py")
        ran, stdout = self.gate(expect=2)
        self.assertEqual(ran, set(ALWAYS_RUN_NAMES) | {"test_eta"})
        self.assertIn("the nightly full run stopped passing during this scoped run", stdout)

    def test_a_fork_from_a_lagging_main_widens_the_run(self) -> None:
        """sd:11313 review: a stale `origin/main` gives an older fork, so more paths, never fewer."""
        self.commit("dashboard/collect.py")  # landed on main; the local tracking ref missed it
        landed = self.git("rev-parse", "HEAD")
        self.commit("bin/sd-alpha")  # the change under the gate
        ran, _ = self.gate()  # the fork is `base`, the lagging ref
        self.assertTrue({"test_eta", "test_alpha"} <= ran, ran)
        ran, _ = self.gate(SD_CHECK_FORK=landed)
        self.assertIn("test_alpha", ran)
        self.assertNotIn("test_eta", ran)

    def test_a_stale_base_still_selects_a_file_the_topic_restored(self) -> None:
        """sd:11313 review: the local origin/main lags at `base` (A). Newer
        main B changes dashboard/collect.py; the topic, based on B, restores
        A's version and edits docs/guide.md. The net diff from A omits
        collect.py, so a diff-only list skipped test_eta."""
        original = (self.root / "dashboard/collect.py").read_text()
        self.commit("dashboard/collect.py")  # main B; the tracking ref missed it
        (self.root / "dashboard/collect.py").write_text(original)
        self.commit("docs/guide.md")  # the topic: the restore and a docs edit
        self.assertEqual(self.git("diff", "--name-only", self.base, "HEAD"), "docs/guide.md")
        ran, _ = self.gate()  # the fork is `base`, the stale ref
        self.assertTrue(ran == self.everything or "test_eta" in ran, ran)

    def test_a_fork_git_cannot_read_runs_everything(self) -> None:
        """A hex fork that names no commit: git fails, no path, the full suite."""
        self.commit("dashboard/collect.py")
        ran, _ = self.gate(SD_CHECK_FORK="0" * 40)
        self.assertEqual(ran, self.everything)

    def test_a_lib_change_runs_everything_with_its_gates(self) -> None:
        self.commit("lib/sd_db/store.py")
        ran, stdout = self.gate()
        self.assertEqual(ran, self.everything)
        self.assert_coverage_steps(stdout, ran=True)

    def test_no_change_since_the_fork_runs_everything(self) -> None:
        ran, stdout = self.gate()
        self.assertEqual(ran, self.everything)
        self.assert_coverage_steps(stdout, ran=True)

    def test_without_the_fork_the_gate_runs_everything(self) -> None:
        self.commit("dashboard/collect.py")
        ran, _ = self.make(SD_LOCAL_GATE="1")
        self.assertEqual(ran, self.everything)

    def test_a_fork_outside_the_gate_narrows_nothing(self) -> None:
        """An operator's inherited `SD_CHECK_FORK` does not narrow a plain `make test`."""
        self.commit("dashboard/collect.py")
        ran, _ = self.make(SD_CHECK_FORK=self.base)
        self.assertEqual(ran, self.everything)

    def test_a_fork_that_is_not_hex_reaches_no_git(self) -> None:
        """Anything but a hex name is no diff, so the full suite; an option never reaches git."""
        self.commit("dashboard/collect.py")
        for fork in ("HEAD~1", "--output=leak.txt", "$(touch leak.txt)"):
            with self.subTest(fork=fork):
                ran, _ = self.gate(SD_CHECK_FORK=fork)
                self.assertEqual(ran, self.everything)
                self.assertFalse((self.root / "leak.txt").exists())


class TheNarrowedExitStatus(MakefileTree):
    """sd:840 -- a narrowed run exits 2, and only a full run with both gates exits 0.

    The notice said the coverage gates had not run, and the target exited 0
    all the same: the status a caller reads -- a script, a hook, the left half
    of an `&&` -- said the same thing for a partial run as for a green one,
    and only the transcript held the difference. It says 2 now.

    `make` reports 2 for any failed recipe whatever the recipe itself exited,
    so the status alone cannot tell this 2 from a 1; the recipe's own number
    is on make's `*** [test] Error 2` line, and that line is asserted here so
    the constant in the `Makefile` is pinned rather than swallowed. What the
    status carries, which is what the item asked for, is 0 for the full suite
    with both gates and non-zero for anything less.
    """

    def test_a_narrowed_run_exits_two(self) -> None:
        result = self.run_make("CHANGED=bin/sd-alpha", expect=2)
        self.assertEqual(ran_modules(self.ran_dir), set(ALWAYS_RUN_NAMES) | {"test_alpha"})
        self.assert_coverage_steps(result.stdout, ran=False)
        self.assertIn("Run make check without CHANGED before a push", result.stdout,
                      "the notice stays; the exit status is what changed")
        self.assertRegex(result.stderr, r"\*\*\* \[[^]]*\btest\] Error 2")

    def test_the_full_suite_with_both_gates_is_what_exits_zero(self) -> None:
        """The other half of the contract: 0 still means the gates ran."""

        result = self.run_make(expect=0)
        self.assertEqual(ran_modules(self.ran_dir), self.everything)
        self.assert_coverage_steps(result.stdout, ran=True)


class TheCheckOrder(unittest.TestCase):
    """`check` runs `test` last, so a narrowed run still reaches the other three lanes.

    sd:840. `test` exits 2 when the selector narrowed the run, and `make`
    stops at the first prerequisite that fails -- so the last prerequisite is
    the one whose status `check` carries, and anything listed after `test`
    would not run at all on the changed-files fast path. With `test` last,
    `make check CHANGED="<paths>"` still runs `lint`, `audit` and `docs-lint`
    whole, which is what CONTRIBUTING.md promises of the fast path, and still
    comes out non-zero. Move `test` back to the front and both halves break
    without a sound: three lanes stop running on the fast path, that promise
    becomes false, and nothing fails to say so. Hence a test for the order of
    four words.

    Only the position of `test` is pinned. The three cheap lanes may be
    reordered among themselves; nothing depends on which of them goes first.
    """

    def prerequisites(self) -> list[str]:
        rules = re.findall(r"^check:(.*)$", (REPO_ROOT / "Makefile").read_text(encoding="utf-8"),
                           flags=re.MULTILINE)
        self.assertEqual(len(rules), 1, "the Makefile has exactly one `check` rule")
        return rules[0].split()

    def test_test_is_the_last_gate_check_runs(self) -> None:
        self.assertEqual(self.prerequisites()[-1], "test")

    def test_check_still_runs_all_four_gates(self) -> None:
        self.assertEqual(set(self.prerequisites()), {"lint", "audit", "docs-lint", "test"})


class TheGateMark(MakefileTree):
    """The mark that skips the coverage steps counts on the first line, at its start.

    `test selection: changed files` is written by `run-tests.py` and by this
    module. The realistic way a *full* run's log carries it is a failing
    assertion in this module printing its expected value -- exactly when the
    coverage steps must not be skipped. `head -n 1` and the `^` anchor are
    what hold that, so each is pinned here with a log this test writes.
    """

    def setUp(self) -> None:
        super().setUp()
        (self.root / ".github/scripts/run-tests.py").write_text(
            'import os\nopen("unittest-output.log", "w").write(os.environ["LOG_FIXTURE"])\n')

    def with_log(self, log: str, expect: int = 0) -> str:
        return self.make(LOG_FIXTURE=log, expect=expect)[1]

    def test_the_mark_on_the_first_line_skips_the_coverage_steps(self) -> None:
        stdout = self.with_log("test selection: changed files, 7 of 85 modules\n...\nOK\n", expect=2)
        self.assert_coverage_steps(stdout, ran=False)

    def test_the_mark_below_the_first_line_keeps_the_coverage_steps(self) -> None:
        """A failed `assertTrue(first.startswith(...), first)` prints the mark at column 1."""

        stdout = self.with_log("...\ntest selection: changed files, 7 of 85 modules\nOK\n")
        self.assert_coverage_steps(stdout, ran=True)

    def test_the_mark_inside_the_first_line_keeps_the_coverage_steps(self) -> None:
        stdout = self.with_log("AssertionError: test selection: changed files, 7 of 85 modules\nOK\n")
        self.assert_coverage_steps(stdout, ran=True)


class TheFixtureHarnesses(unittest.TestCase):
    """The harnesses that copy `run-tests.py` drop the fast-path variable.

    `make check CHANGED="<paths>"` exports `TEST_CHANGED_FILES` to every
    recipe and so to every test process. Both modules below build a throwaway
    tree, copy `run-tests.py` into it and run it, and that copy reads the
    variable it inherits. It is inert only while neither copies
    `select-tests.py` as well -- the selector call then fails and the nested
    run widens to the whole fixture suite -- so an outer narrowed run would
    start narrowing its own nested runs the day one of them copies
    `.github/scripts` whole. The scrub is pinned here rather than left to
    that accident.
    """

    def test_an_inherited_fast_path_variable_does_not_reach_a_fixture_run(self) -> None:
        from tests import test_gate_harness_isolation, test_run_tests_split_fixtures

        builders = (
            ("test_gate_harness_isolation", test_gate_harness_isolation._fixture_env),
            ("test_run_tests_split_fixtures", test_run_tests_split_fixtures.fixture_env),
        )
        ambient = {"TEST_CHANGED_FILES": "bin/sd-alpha", "CHANGED": "bin/sd-alpha"}
        with unittest.mock.patch.dict(os.environ, ambient):
            for name, builder in builders:
                with self.subTest(module=name):
                    # The names alone: a failed assertion prints what it compares, and the values hold secrets.
                    self.assertEqual(ambient.keys() & builder().keys(), set())


if __name__ == "__main__":
    unittest.main()
