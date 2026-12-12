"""`sd restore` — the verb group a restored database is settled through.

The library it reads, `sd_db`, reaches this virtualenv through the pack's
installer. So two things are tested here and they are different things: what
the verbs do **when the library is absent**, which is every machine before
`make setup`, and what they do against a real database, which is exercised
with `sd_db` put on `sys.path` from the pack's own `lib/` (sd:3278) when no
copy is installed.

Absence is now simulated rather than found. Before PR 5 the first class held
by stripping `local-sd-db` from `sys.path`, because nothing else could supply
the module; the installer provisions a built copy into this virtualenv's
site-packages, so that stripping stopped meaning anything and the refusal
under test went untested. `NoLibrary` on `sys.meta_path` refuses the import
by name, which is the state the refusal exists for and does not depend on
where the module happens to be installed today.

Where `lib/` is absent that second class skips, with the reason stated --
the only skip in this file, and one that says what it could not reach rather
than passing on nothing. Every checkout carries `lib/`, so it runs.
"""

from __future__ import annotations

import argparse
import contextlib
import importlib
import importlib.util
import io
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "bin") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "bin"))
    sys.path.insert(1, str(REPO_ROOT / "lib" / "sd_pack"))

import sd_restore  # noqa: E402

#: This checkout's library, `lib/` (sd:3280), put on `sys.path` when the run lacks it.
LIBRARY = REPO_ROOT / "lib" if (REPO_ROOT / "lib" / "sd_db" / "__init__.py").exists() else None


def run(handler, **arguments):
    """Call a handler and capture what a person would see."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        status = handler(argparse.Namespace(**arguments))
    return status, out.getvalue(), err.getvalue()


class NoLibrary:
    """A `sys.meta_path` finder that refuses `sd_db` wherever it is installed."""

    def find_module(self, name, path=None):  # pragma: no cover - legacy hook
        return None

    def find_spec(self, name, path=None, target=None):
        if name == "sd_db" or name.startswith("sd_db."):
            raise ImportError("sd_db is not installed (blocked by the test)")
        return None


class WithoutTheLibrary(unittest.TestCase):
    """Every machine before `make setup`, and any whose checkout has moved."""

    def setUp(self) -> None:
        self.saved = dict(sys.modules)
        self.saved_path = list(sys.path)
        sys.modules.pop("sd_db", None)
        self.blocker = NoLibrary()
        sys.meta_path.insert(0, self.blocker)

    def tearDown(self) -> None:
        sys.meta_path.remove(self.blocker)
        sys.modules.clear()
        sys.modules.update(self.saved)
        sys.path[:] = self.saved_path

    def test_the_block_is_what_it_claims_to_be(self) -> None:
        """Without this, the two refusals below can pass for the wrong reason.

        Both assert a refusal, and `sd restore` refuses for several reasons --
        no database, no unresolved row. If the block ever stopped working the
        library would import, a different refusal would be raised, and only
        one of the two tests would notice. This one notices directly.
        """
        with self.assertRaises(ImportError):
            importlib.import_module("sd_db")

    def test_resume_refuses_with_the_remedy_and_not_a_traceback(self) -> None:
        with self.assertRaises(sd_restore.RestoreRefusal) as raised:
            sd_restore.resume(argparse.Namespace())
        message = str(raised.exception)
        self.assertIn("sd_db is not installed", message)
        self.assertIn("pack's bin/ from its checkout", message)

    def test_a_provisioned_copy_that_will_not_import_is_not_sent_to_the_installer(self) -> None:
        """sd:746. The installer has run; telling its owner to run it again is wrong.

        `NOT_INSTALLED` names `sd-install` as the remedy, which is right only
        when there was nothing to try. With the checkout's `lib/` copy there and
        refusing, the helper's sentence names that copy and quotes its error.
        """
        import sd_lib

        broken = sd_lib.Imported(None, "sd_db is provisioned at /pack/lib but will not import: broken", "/pack/lib")
        with patch("sd_lib.import_sd_db", return_value=broken):
            with self.assertRaises(sd_restore.RestoreRefusal) as raised:
                sd_restore.resume(argparse.Namespace())
        message = str(raised.exception)
        self.assertIn("provisioned at /pack/lib", message)
        self.assertIn("will not import: broken", message)
        self.assertNotIn("sd-install", message)


class TheCommandLine(unittest.TestCase):
    def test_the_group_is_registered_with_resume_alone(self) -> None:
        """sd:11977. No repository's source authority is left to reimport."""
        completed = subprocess.run(
            [str(REPO_ROOT / "bin" / "sd"), "restore", "--help"],
            capture_output=True, text=True, input="",
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertNotIn("reimport", completed.stdout)
        self.assertIn("resume", completed.stdout)

    def test_a_refusal_exits_one_and_says_why(self) -> None:
        with tempfile.TemporaryDirectory() as fixture_home:
            completed = subprocess.run(
                [str(REPO_ROOT / "bin" / "sd"), "restore", "resume"],
                capture_output=True, text=True, input="",
                env={**os.environ, "HOME": fixture_home, "PYTHONPATH": ""},
            )
        # Not which refusal -- that depends on whether this machine has run
        # the installer and whether it has a database. That it is a refusal
        # and not a traceback is the contract, and it holds either way.
        self.assertEqual(completed.returncode, 1)
        self.assertTrue(completed.stderr.startswith("sd: "), completed.stderr)
        self.assertNotIn("Traceback", completed.stderr)

    def test_a_missing_verb_is_a_usage_error(self) -> None:
        completed = subprocess.run(
            [str(REPO_ROOT / "bin" / "sd"), "restore"],
            capture_output=True, text=True, input="",
        )
        self.assertEqual(completed.returncode, 2)


class AgainstADatabase(unittest.TestCase):
    """The verbs against real rows, with `sd_db` from the sibling checkout."""

    #: Set when this class put the source on `sys.path` and must take it off.
    added = False

    @classmethod
    def setUpClass(cls) -> None:
        try:
            cls.sd_db = importlib.import_module("sd_db")
            return
        except ImportError:
            pass
        if LIBRARY is None:
            raise unittest.SkipTest(
                "sd_db is neither installed nor in this checkout's lib/; "
                "these tests would assert nothing. Run `make setup`"
            )
        sys.path.insert(0, str(LIBRARY))
        cls.added = True
        cls.sd_db = importlib.import_module("sd_db")

    @classmethod
    def tearDownClass(cls) -> None:
        if cls.added and str(LIBRARY) in sys.path:
            sys.path.remove(str(LIBRARY))
            cls.added = False

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = pathlib.Path(self.tmp.name)
        (self.home / ".local/share/sd").mkdir(parents=True)
        self.saved_home = os.environ.get("HOME")
        os.environ["HOME"] = str(self.home)
        self.addCleanup(self._restore_home)
        self.sd_db.initialise(home=self.home)
        self.connection = self.sd_db.connect(home=self.home)
        self.addCleanup(self.connection.close)

    def _restore_home(self) -> None:
        if self.saved_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = self.saved_home

    def open_restore(self, key: str = "2026-09-06") -> int:
        return self.sd_db.record_state(self.connection, "restore", key=key)

    def test_resume_with_no_restore_says_there_is_nothing_to_clear(self) -> None:
        with self.assertRaises(sd_restore.RestoreRefusal) as raised:
            sd_restore.resume(argparse.Namespace())
        self.assertIn("no unresolved restore", str(raised.exception))

    def test_resume_names_what_is_blocked_and_what_is_frozen(self) -> None:
        self.sd_db.upsert_repo(self.connection, "/repos/one")
        item = self.sd_db.create_item(self.connection, kind="task", title="A thing")
        build = self.sd_db.create_build(
            self.connection, role="reviewer", status="queued", item=item)
        self.sd_db.update_build(self.connection, build, status="blocked")
        self.connection.execute(
            "INSERT INTO bill (name, cost_basis, cap_usd_month) VALUES ('baseten', 'company', 50)")
        row = self.open_restore()
        restored_at = self.sd_db.unresolved_state(self.connection, "restore")[0]["timestamp"]

        status, out, _err = run(sd_restore.resume)

        self.assertEqual(status, 0)
        self.assertIn(f"restore of 2026-09-06, restored at {restored_at}.", out)
        self.assertNotIn("taken", out)
        self.assertIn(f"build {build} (reviewer)", out)
        self.assertIn("baseten", out)
        self.assertIn("Dispatch resumes", out)
        self.assertEqual(self.sd_db.unresolved_state(self.connection, "restore"), [])
        del row

    def test_resume_names_a_register_command_that_parses_for_each_piece(self) -> None:
        """The remedy is a command the operator can run as printed: `--piece`, and
        `--path` for a parked piece, whose default path would be content/."""
        repo = self.home / "writing"
        for tree, slug in (("content", "a-piece"), ("content-parked", "b-piece")):
            index = repo / f"{tree}/2026/{slug}/index.md"
            index.parent.mkdir(parents=True)
            index.write_text("---\ntitle: A piece\n---\nText.\n", encoding="utf-8")
        self.sd_db.upsert_repo(self.connection, self.sd_db.paths.key(str(repo)))
        self.open_restore()
        with self.assertRaises(sd_restore.RestoreRefusal) as raised:
            sd_restore.resume(argparse.Namespace())
        said = str(raised.exception)
        self.assertIn("sd writing register --piece 2026/a-piece`", said)
        self.assertIn("sd writing register --piece 2026/b-piece --path content-parked/2026/b-piece/index.md`", said)

    def test_resume_refuses_while_a_piece_file_has_no_row(self) -> None:
        """sd:11977: a snapshot from before a piece's row (before the
        cutover, or before a promote) holds no row for a file the checkout
        has. Resume names it; once registered, resume clears the hold."""
        repo = self.home / "writing"
        index = repo / "content/2026/a-piece/index.md"
        index.parent.mkdir(parents=True)
        index.write_text("---\ntitle: A piece\n---\nText.\n", encoding="utf-8")
        key = self.sd_db.paths.key(str(repo))
        self.sd_db.upsert_repo(self.connection, key)
        self.open_restore()
        with self.assertRaises(sd_restore.RestoreRefusal) as raised:
            sd_restore.resume(argparse.Namespace())
        self.assertIn(f"{key}: 2026/a-piece", str(raised.exception))
        self.assertIn("sd writing register", str(raised.exception))
        self.assertEqual(len(self.sd_db.unresolved_state(self.connection, "restore")), 1)
        index.write_text("---\ntitle: A piece\nstatus: idea\n---\nText.\n", encoding="utf-8")
        from sd_db import writing
        writing.import_piece(self.connection, key, "2026/a-piece", who="operator")
        status, out, _err = run(sd_restore.resume)
        self.assertEqual(status, 0)
        self.assertIn("Dispatch resumes", out)

    def test_two_unresolved_restores_are_not_this_command_s_call(self) -> None:
        self.open_restore("2026-09-05")
        self.open_restore("2026-09-06")
        with self.assertRaises(sd_restore.RestoreRefusal) as raised:
            sd_restore.resume(argparse.Namespace())
        self.assertIn("2 unresolved restores", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
