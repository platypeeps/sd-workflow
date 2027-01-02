"""What `sd_install` renders: the skills a path names, and never the virtualenv it renders from.

This file is also where hand-off 7 lands: `sd_db.testing` has to be importable
from *this* repository's test suite, not only from the library's own.
"""

import importlib.util
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

import sd_db
import sd_db.testing  # noqa: F401 - hand-off 7's assertion is the import

REPO_ROOT = Path(__file__).resolve().parents[1]


def load(name: str):
    """Import a `bin/` module by path -- `bin/` is not a package."""
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / "bin" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


sd_install = load("sd_install")


class TheHarnessIsImportableHere(unittest.TestCase):
    """Criterion 23's pack half, asserted from the pack.

    The library's own suite asserts the same import. Both are needed: the
    library's proves the module exists, this one proves the pack's tests can
    reach it from the checkout's `lib/` (sd:3280).
    """

    def test_the_fixture_harness_is_reachable(self):
        self.assertTrue(hasattr(sd_db, "testing") or sd_db.testing is not None)


class TheRoster(unittest.TestCase):
    def test_a_contrib_skill_does_not_render(self):
        names = {surface.name for surface in sd_install.discover_surfaces(REPO_ROOT)}
        self.assertIn("sd-check", names)
        self.assertNotIn("sd-watchlist", names)


class RenderingInstallsNothing(unittest.TestCase):
    """Rendering skills must not rebuild the virtualenv it renders from.

    An early version of this work did: `cmd_user` called `provision_library`, so each
    of the hundreds of fixture installs in this suite shelled out to `pip`.
    In a parallel run that replaced `sd_db` in site-packages while another
    shard was importing it, which surfaced as `No module named
    'sd_db.testing.home'` in a file that touches neither.

    The interpreter here is a script that records being called. If a render
    ever installs again, the marker appears and this fails at the cause.
    """

    def setUp(self) -> None:
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.home = Path(scratch.name).resolve()
        self.checkout = self.home / "checkout"
        self.marker = self.home / "pip-was-run"

        # A checkout with one skill, one path naming it, and a virtualenv
        # whose interpreter is a recorder rather than a Python.
        skill = self.checkout / "skills" / "sd-probe"
        skill.mkdir(parents=True)
        (skill / sd_install.SKILL_FILE).write_text(
            "---\nname: sd-probe\n---\n\nprobe surface\n", encoding="utf-8"
        )
        (self.checkout / "skills" / sd_install.PATHS_FILE).write_text(
            json.dumps({"paths": {
                "research": {"summary": "sources to brief", "skills": ["sd-probe"]},
                "development": {"summary": "plan to ship", "skills": []},
                "act": {"summary": "brief to send", "skills": []},
            }}),
            encoding="utf-8",
        )
        interpreter = self.checkout / ".venv" / "bin" / "python"
        interpreter.parent.mkdir(parents=True)
        interpreter.write_text(
            f'#!/bin/sh\nprintf "%s\\n" "$@" >> "{self.marker}"\n', encoding="utf-8"
        )
        interpreter.chmod(0o755)

    def context(self) -> "sd_install.Context":
        return sd_install.Context(
            checkout=self.checkout,
            home=self.home,
            environ={
                "XDG_STATE_HOME": str(self.home / ".local" / "state"),
                "XDG_CONFIG_HOME": str(self.home / ".config"),
            },
        )

    def test_a_render_does_not_shell_out_to_pip(self) -> None:
        out = io.StringIO()
        self.assertEqual(sd_install.cmd_user(self.context(), out), 0)
        self.assertFalse(
            self.marker.exists(),
            f"the render installed: {self.marker.read_text() if self.marker.exists() else ''}",
        )

if __name__ == "__main__":
    unittest.main()
