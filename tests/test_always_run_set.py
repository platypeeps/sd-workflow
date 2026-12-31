"""The modules that declare themselves always-run are the ones listed here.

The list is a second record on purpose: read off the declarations alone, a module that lost its line would leave
every narrowed run and nothing would say so. This module declares itself, so `make precheck` compares the two; the
check sat in a slow module, and a build met it only in the lane's full gate, about 33 minutes in (sd:16540).
"""

# select-tests: always-run

from __future__ import annotations

import importlib.util
import pathlib
import types
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
SELECTOR = REPO_ROOT / ".github/scripts/select-tests.py"


def load_selector() -> types.ModuleType:
    spec = importlib.util.spec_from_file_location("select_tests", SELECTOR)
    if spec is None or spec.loader is None or not SELECTOR.is_file():
        raise AssertionError(f"{SELECTOR.relative_to(REPO_ROOT)} does not exist")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


#: This checkout's whole-tree modules. The changed-files fixture writes modules of
#: these names too. `test_retired` is here because sd:1389 is that a whole-tree
#: grep was left out of the hand-typed tuple and narrowed away by every fast
#: path. The root walk and the citation sweep left the set with sd:11313.
#: The import gateway, the citation-free docs and the killpg sweep joined
#: with sd:12838: each takes under 5 s, walks the tree, and failed ~20 lane
#: gates its builder's narrowed run had skipped. `test_home_relative` joined
#: with sd:15607: about 1 s, and no narrowed run picked it for a new path.
ALWAYS_RUN_NAMES = (
    "test_docs_site", "test_governed_pathspec", "test_home_relative", "test_live_docs_cite_no_items",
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
    "sd_db.test_runner_journal_lock", "test_always_run_set", "test_bin_help", "test_code_health",
    "test_entrypoint_imports", "test_pack_bin_by_name", "test_skill_shape",
    "test_suite_shape", "test_vocabulary",
)

#: The dashboard's modules that read its whole package: `test_criterion_12` joined with sd:16200, about 2 s, and the
#: other two with sd:16619, 14 s and 1 s, after both failed one lane gate 73 minutes into its prepare.
DASHBOARD_NAMES = ("test_classic_retired", "test_criterion_12", "test_feedback")


class TheDeclaredSet(unittest.TestCase):
    def test_this_checkouts_declared_modules_are_the_expected_ones(self) -> None:
        """Read off `tests/` here, not off a tuple in the selector. A module
        that declares itself is in the set; the names above are what this
        checkout currently declares, so losing one is visible. A module that joins is added there."""
        selector = load_selector()
        declared = selector.always_run(selector.test_modules(REPO_ROOT))

        missing = [name for name in declared
                   if not (REPO_ROOT / f"{name.replace('.', '/')}.py").is_file()]
        self.assertEqual(missing, [], "a declared module is not a file")
        self.assertEqual(set(declared), {f"tests.{name}" for name in ALWAYS_RUN_NAMES + SHAPE_NAMES}
                         | {f"dashboard.tests.{name}" for name in DASHBOARD_NAMES})


if __name__ == "__main__":
    unittest.main()
