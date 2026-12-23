"""`sd skill list` against a temporary database, and the render that reads no library.

The skill trial is gone (sd:13637): a skill installs because a path names it.

This file is also where hand-off 7 lands: `sd_db.testing` has to be importable
from *this* repository's test suite, not only from the library's own, and the
assertion belongs beside the first tests that need the library.
"""

import importlib.util
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.clean_env import clean_environment

REPO_ROOT = Path(__file__).resolve().parents[1]


def load(name: str):
    """Import a `bin/` module by path -- `bin/` is not a package."""
    # `bin/` keeps the installer; the helper modules moved to `lib/sd_pack/` (sd:11310).
    path = next(path for path in (REPO_ROOT / "bin" / f"{name}.py", REPO_ROOT / "lib" / "sd_pack" / f"{name}.py")
                if path.is_file())
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


sd_install = load("sd_install")
sd_skill = load("sd_skill")

import sd_db  # noqa: E402 - after the path juggling above
import sd_db.testing  # noqa: E402,F401 - hand-off 7's assertion is the import


class TheHarnessIsImportableHere(unittest.TestCase):
    """Criterion 23's pack half, asserted from the pack.

    The library's own suite asserts the same import. Both are needed: the
    library's proves the module exists, this one proves the pack's tests can
    reach it from the checkout's `lib/` (sd:3280).
    """

    def test_the_fixture_harness_is_reachable(self):
        self.assertTrue(hasattr(sd_db, "testing") or sd_db.testing is not None)


class TrialCase(unittest.TestCase):
    """A scratch home with a real database in it."""

    def setUp(self):
        self._scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self._scratch.cleanup)
        self.home = Path(self._scratch.name).resolve()
        sd_db.initialise(home=self.home)
        self.connection = sd_db.connect(sd_db.default_path(self.home))
        self.addCleanup(self.connection.close)


class TheTrialIsGone(TrialCase):
    def test_the_try_verb_is_gone(self):
        """sd:13637: `sd skill` lost its try verb with the trial table."""
        done = subprocess.run(
            [sys.executable, str(REPO_ROOT / "bin" / "sd"), "skill", "try", "sd-watchlist"],
            capture_output=True, text=True, env=clean_environment(HOME=str(self.home)),
            cwd=tempfile.gettempdir(),
        )
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertIn("invalid choice: 'try'", done.stderr)

    def test_a_contrib_skill_does_not_render(self):
        names = {surface.name for surface in sd_install.discover_surfaces(REPO_ROOT)}
        self.assertIn("sd-check", names)
        self.assertNotIn("sd-watchlist", names)


class TheListVerb(TrialCase):
    """`sd skill list --usage` prints each skill's recorded uses, so a roster decision reads the data."""

    def run_list(self, *flags: str) -> tuple[int, str]:
        done = subprocess.run(
            [sys.executable, str(REPO_ROOT / "bin" / "sd"), "skill", "list", *flags],
            capture_output=True,
            text=True,
            env=clean_environment(HOME=str(self.home)),
            cwd=tempfile.gettempdir(),
        )
        return done.returncode, done.stdout + done.stderr

    def line(self, output: str, name: str) -> str:
        return next(line for line in output.splitlines() if line.startswith(f"{name}  "))

    def test_usage_prints_the_count_recorded_for_each_skill(self):
        for surface in ("claude", "claude", "codex"):
            sd_db.record_skill_use(self.connection, "sd-check", surface=surface)
        rc, output = self.run_list("--usage")
        self.assertEqual(rc, 0, output)
        self.assertIn("uses=3", self.line(output, "sd-check"))
        self.assertIn("uses=0", self.line(output, "sd-ship"))

    def test_usage_prints_each_skills_last_use_for_the_weekly_audit(self):
        """pack sd:5992: the KISS audit lists unused skills; an all-time count cannot say "not lately"."""
        sd_db.record_skill_use(self.connection, "sd-check", surface="claude", timestamp="2026-08-01T09:00:00Z")
        sd_db.record_skill_use(self.connection, "sd-check", surface="codex", timestamp="2026-09-02T09:00:00Z")
        rc, output = self.run_list("--usage")
        self.assertEqual(rc, 0, output)
        self.assertIn("uses=2  last=2026-09-02", self.line(output, "sd-check"))
        self.assertIn("uses=0  last=never", self.line(output, "sd-ship"))
        rc, output = self.run_list("--json")
        skills = {skill["name"]: skill for skill in json.loads(output)["skills"]}
        self.assertEqual(skills["sd-check"]["last"][:19], "2026-09-02T09:00:00")
        self.assertIsNone(skills["sd-ship"]["last"])

    def test_the_default_listing_prints_no_count(self):
        sd_db.record_skill_use(self.connection, "sd-check", surface="claude")
        rc, output = self.run_list()
        self.assertEqual(rc, 0, output)
        self.assertNotIn("uses=", output)

    def test_the_default_listing_prints_each_skills_last_use(self):
        """pack sd:5992: the audit reads the last use with no flag; the operator wants no new flags."""
        sd_db.record_skill_use(self.connection, "sd-check", surface="claude", timestamp="2026-09-02T09:00:00Z")
        rc, output = self.run_list()
        self.assertEqual(rc, 0, output)
        self.assertIn("sd-check  path  last=2026-09-02  ", self.line(output, "sd-check"))
        self.assertIn("sd-ship  path  last=never  ", self.line(output, "sd-ship"))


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
