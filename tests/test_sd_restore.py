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
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "bin") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "bin"))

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

    def test_reimport_refuses_the_same_way(self) -> None:
        with self.assertRaises(sd_restore.RestoreRefusal) as raised:
            sd_restore.reimport(argparse.Namespace(repository="/repos/one"))
        self.assertIn("sd_db is not installed", str(raised.exception))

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
    def test_the_group_is_registered_with_both_verbs(self) -> None:
        completed = subprocess.run(
            [str(REPO_ROOT / "bin" / "sd"), "restore", "--help"],
            capture_output=True, text=True, input="",
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("reimport", completed.stdout)
        self.assertIn("resume", completed.stdout)

    def test_reimport_help_names_preview_default_and_required_apply_fingerprint(self) -> None:
        completed = subprocess.run(
            [str(REPO_ROOT / "bin" / "sd"), "restore", "reimport", "--help"],
            capture_output=True, text=True, input="",
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        help_text = " ".join(completed.stdout.split())
        self.assertIn("the default", help_text)
        self.assertIn("required to apply", help_text)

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
        item = self.sd_db.create_item(self.connection, kind="work", title="A thing")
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

    def test_resume_refuses_while_a_repository_is_still_retiring(self) -> None:
        self.sd_db.upsert_repo(self.connection, "/repos/one", pieces_source="retiring")
        self.open_restore()
        with self.assertRaises(sd_restore.RestoreRefusal) as raised:
            sd_restore.resume(argparse.Namespace())
        message = str(raised.exception)
        self.assertIn("/repos/one (pieces_source)", message)
        self.assertIn("sd restore reimport", message)
        self.assertEqual(len(self.sd_db.unresolved_state(self.connection, "restore")), 1)

    def test_old_verified_row_does_not_clear_a_still_retiring_authority(self) -> None:
        self.sd_db.upsert_repo(self.connection, "/repos/one", pieces_source="retiring")
        self.sd_db.record_state(self.connection, "verified", key="/repos/one:pieces_source", body="old hash")
        self.open_restore()
        with self.assertRaisesRegex(sd_restore.RestoreRefusal, "still retiring"):
            sd_restore.resume(argparse.Namespace())

    def test_two_unresolved_restores_are_not_this_command_s_call(self) -> None:
        self.open_restore("2026-09-05")
        self.open_restore("2026-09-06")
        with self.assertRaises(sd_restore.RestoreRefusal) as raised:
            sd_restore.resume(argparse.Namespace())
        self.assertIn("2 unresolved restores", str(raised.exception))

    def test_reimport_refuses_an_unregistered_repository(self) -> None:
        self.open_restore()
        with self.assertRaises(sd_restore.RestoreRefusal) as raised:
            sd_restore.reimport(argparse.Namespace(repository="/repos/absent"))
        self.assertIn("not a registered repository", str(raised.exception))

    def test_reimport_refuses_a_repository_that_is_not_awaiting_one(self) -> None:
        self.sd_db.upsert_repo(self.connection, "/repos/one")
        self.open_restore()
        with self.assertRaises(sd_restore.RestoreRefusal) as raised:
            sd_restore.reimport(argparse.Namespace(repository="/repos/one"))
        self.assertIn("not awaiting a reimport", str(raised.exception))

    def test_reimport_refuses_unavailable_sources_without_a_traceback(self) -> None:
        self.sd_db.upsert_repo(self.connection, "/repos/one", pieces_source="retiring")
        self.open_restore()
        with self.assertRaisesRegex(sd_restore.RestoreRefusal, "repository is unavailable"):
            sd_restore.reimport(argparse.Namespace(repository="/repos/one"))

    def test_unqualified_reimport_previews_and_only_a_fingerprint_requests_apply(self) -> None:
        self.open_restore()
        result = {"authorities": {"pieces_source": 1}, "fingerprint": "fixture-fingerprint",
                  "dry_run": True, "warning": "Preview only."}
        for arguments, preview in (({}, True), ({"if_fingerprint": "fixture-fingerprint"}, False),
                                   ({"if_fingerprint": "fixture-fingerprint", "dry_run": True}, True)):
            with self.subTest(arguments=arguments), patch("sd_db.recovery.reimport", return_value=result) as recover:
                status, _, _ = run(sd_restore.reimport, repository="/repos/one", **arguments)
                self.assertEqual(status, 0)
                self.assertEqual(recover.call_args.kwargs["dry_run"], preview)
                self.assertEqual(recover.call_args.kwargs["expected_fingerprint"], arguments.get("if_fingerprint"))


class AgainstARepoTableWithoutStatusSource(unittest.TestCase):
    """System sd:3231 dropped the column; the read works on a table without it."""

    def test_the_unproven_read_names_no_column_the_table_lacks(self) -> None:
        connection = sqlite3.connect(":memory:")
        connection.row_factory = sqlite3.Row
        self.addCleanup(connection.close)
        connection.execute("CREATE TABLE repo (path TEXT PRIMARY KEY, pieces_source TEXT NOT NULL)")
        connection.executemany(
            "INSERT INTO repo (path, pieces_source) VALUES (?, ?)",
            [("/repos/one", "retiring"), ("/repos/two", "row")],
        )

        self.assertEqual(sd_restore.unproven_repositories(connection, None), [("/repos/one", "pieces_source")])


if __name__ == "__main__":
    unittest.main()
