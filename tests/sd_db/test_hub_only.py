"""Step 6 of the second-machine plan: what runs only on the hub refuses by name.

`docs/work/2026-09-22-run-the-framework-from-a-second-machine/implement.md`.
Under a remote connection, or a path a hub serves, the two file locks and
every directory beside the database raise `HubOnly` naming the verb and the
hub (seam 2, gap (b)). `ledger.reserve` raises `LedgerRefused` naming the
hub, and `ledger.release_orphans` sweeps nothing (gap C1).

Ruling Q2 = A keeps criterion 1: a test marked `hub_only` runs local under
`sd-db.sh test --remote`. `TheMarks` runs each marked test over the wire and
fails one that meets no hub-only refusal there.
"""

from __future__ import annotations

import ast
import contextlib
import io
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sd_db import (
    create_item,
    database,
    initialise,
    ledger,
    publication_journal,
    remote,
    removal,
    repos,
    retention,
    runner_exec,
    seed,
    ship,
    writing,
)
from sd_db.backup import restore
from sd_db.backup import run as take_backup
from sd_db.database import default_path
from sd_db.operations import control_gate
from sd_db.registry import parse
from sd_db.testing import wire

from . import support
from .test_hub import Satellite
from .test_ledger import REGISTRY
from .test_wire import HERE, Served

PACKAGE = HERE / "sd_db"

#: Functions that read `PRAGMA database_list` and need no refusal, with the reason.
ALLOWED = {
    ("registry.py", "beside"): "seam 7: the registry's bytes are the one exception, served by the protocol (step 9)",
    ("migrate.py", "migrate"): "opens with create=True, which `hub.Hub.open` refuses with HubOnly first",
    ("database.py", "lock_holders"): "names the file of a connection a local SQLite lock just refused; "
                                     "it reads no rows (pack sd:6948)",
}


def rows(path: Path, sql: str) -> list[tuple]:
    raw = sqlite3.connect(path)
    try:
        return raw.execute(sql).fetchall()
    finally:
        raw.close()


class OverTheWire(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.served = Served(self.root)
        self.addCleanup(self.served.stop)
        self.hub = f"127.0.0.1:{self.served.port}"
        self.connection = self.served.connect()
        self.addCleanup(self.connection.close)

    def assertHubOnly(self, verb: str, attempt) -> None:
        with self.assertRaises(remote.HubOnly) as caught:
            attempt()
        self.assertEqual((caught.exception.verb, caught.exception.hub), (verb, self.hub))
        self.assertIn(f"{verb} runs on the sd hub only", str(caught.exception))
        self.assertIn(self.hub, str(caught.exception))


LOG = "0" * 32 + ".log"


def _enter(gate):
    with gate:
        raise AssertionError("the gate was entered")


#: Every verb that refuses by the connection's kind, as `(verb, attempt)`.
#: `attempt(connection, case)` reads `case.root`, the database's folder, and
#: `case.note`, an exec note. `TheVerbs` runs each over the wire and expects
#: `HubOnly`; `TheSameVerbsOnTheHub` runs each on the hub's own file and
#: expects it to reach its own checks.
VERBS = [
    ("service controls and restore", lambda c, t: _enter(control_gate(c))),
    ("the publication journal", lambda c, t: publication_journal.root(c)),
    ("repo and item remove", lambda c, t: removal._store_directory(c)),
    ("repo and item remove", lambda c, t: removal._main_file(c)),
    ("the retention prune", lambda c, t: retention.prune(c, object())),
    ("the executions prune",
     lambda c, t: retention._output_files(c, {"id": 1, "output_path": str(t.root / "executions" / LOG)})),
    ("the runner's executions directory", lambda c, t: runner_exec.read_execution(c, t.note)),
    ("runner controls", lambda c, t: runner_exec.reconcile(c, t.note)),
    ("the runner's executions directory", lambda c, t: runner_exec.prepare(
        c, 1, "command", {}, expected_revision=0, expected_catalog="", who="test")),
    ("the runner's executions directory", lambda c, t: runner_exec._validate(c, [1], "{}")),
    ("the writing cutover",
     lambda c, t: writing.cutover_pieces(c, str(t.root / "repo"), expected_fingerprint="", who="test")),
    ("the writing cutover journal", lambda c, t: writing._journal_path(c, str(t.root / "repo"))),
    # sd:3075 part 1: a move holds the lane host's ship flock, beside the hub's file.
    ("repo lane-host", lambda c, t: repos.set_lane_host(c, str(t.root / "repo"), "hub")),
]


def exec_note(path: Path) -> int:
    """An exec note whose log would sit in `executions/` beside `path`."""
    local = database.connect(path)
    try:
        item = create_item(local, kind="task", title="exec")
        local.execute(
            "INSERT INTO note (item, timestamp, kind, body, started, output_path) VALUES (?, ?, 'exec', '{}', ?, ?)",
            (item, "2026-10-04T00:00:00+00:00", "2026-10-04T00:00:00+00:00",
             str(path.parent / "executions" / LOG)))
        note = local.execute("SELECT id FROM note WHERE kind = 'exec'").fetchone()[0]
        local.commit()
        return note
    finally:
        local.close()


def state(path: Path) -> tuple[list[str], list[str]]:
    """The database's rows and the names in its folder: a refusal changes neither."""
    raw = sqlite3.connect(path)
    try:
        dump = list(raw.iterdump())
    finally:
        raw.close()
    return dump, sorted(str(p.relative_to(path.parent)) for p in path.parent.rglob("*")
                        if not p.name.startswith(path.name + "-"))


class TheVerbs(OverTheWire):
    """Each hub-only verb, reached over the wire, refuses and writes nothing."""

    def test_each_verb_refuses_naming_itself_and_the_hub_and_writes_nothing(self):
        self.note = exec_note(self.served.database)
        for verb, attempt in VERBS:
            with self.subTest(verb=verb, attempt=attempt.__code__.co_firstlineno):
                before = state(self.served.database)
                self.assertHubOnly(verb, lambda attempt=attempt: attempt(self.connection, self))
                self.assertEqual(state(self.served.database), before)


@wire.hub_only
class TheSameVerbsOnTheHub(unittest.TestCase):
    """The same calls on the hub's own file pass the refusal and reach their own checks.

    The arguments are not a real run, so most then refuse for their own
    reason; the suites that mark these paths `hub_only` run them for real.
    """

    def test_each_verb_passes_the_refusal_on_the_hubs_own_file(self):
        with tempfile.TemporaryDirectory() as folder:
            self.root = Path(folder)
            path = self.root / "sd.db"
            initialise(path)
            self.note = exec_note(path)
            for verb, attempt in VERBS:
                with self.subTest(verb=verb, attempt=attempt.__code__.co_firstlineno):
                    connection = database.connect(path)
                    try:
                        attempt(connection, self)
                    except remote.HubOnly as error:
                        self.fail(f"{verb} refused on the hub's own file: {error}")
                    except Exception:  # noqa: BLE001 - its own refusal, past the hub check
                        pass
                    finally:
                        connection.close()


class TheSatellitePaths(Satellite):
    """The pack passes a path, not a connection: `default_path()` or its string."""

    def setUp(self):
        super().setUp()
        self.served = Served(self.root)
        self.addCleanup(self.served.stop)
        self.name_hub(self.served.port, self.served.token_file)
        self.hub = f"127.0.0.1:{self.served.port}"

    def test_the_repository_lock_refuses_the_default_path_and_creates_nothing(self):
        """sd:3075: a lane no row moves is the hub's, so a satellite refuses it as `lane_elsewhere`."""
        before = sorted(p for p in self.home.rglob("*"))
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            shapes = (default_path(self.home), default_path(), Path(str(default_path())))
            for shape in shapes:
                with self.subTest(shape=type(shape).__name__), self.assertRaises(ship.LaneElsewhere) as caught:
                    with ship.repository_lock(shape, "example/repo"):
                        self.fail("the repository lock was taken on a satellite")
                self.assertEqual((caught.exception.code, caught.exception.host), ("lane_elsewhere", None))
                self.assertIn("runs on the hub, not on this machine", str(caught.exception))
        self.assertEqual(sorted(p for p in self.home.rglob("*")), before)
        self.assertFalse((self.home / ".local").exists())

    def test_control_gate_refuses_the_default_path(self):
        with self.assertRaises(remote.HubOnly):
            with control_gate(default_path(self.home)):
                self.fail("the gate was entered on a satellite")

    def test_the_backup_refuses_before_it_probes_the_destination(self):
        destination = self.root / "backups"
        with self.assertRaises(remote.HubOnly) as caught:
            take_backup(home=self.home, destination=destination)
        self.assertEqual((caught.exception.verb, caught.exception.hub), ("the backup", self.hub))
        self.assertFalse(destination.exists())
        self.assertFalse((self.home / ".local").exists())

    def test_the_restore_refuses_before_it_reads_the_snapshot(self):
        with self.assertRaises(remote.HubOnly) as caught:
            restore(self.root / "no-such-backup", home=self.home)
        self.assertEqual((caught.exception.verb, caught.exception.hub), ("the restore", self.hub))
        self.assertFalse((self.home / ".local").exists())

    def test_init_and_migrate_refuse_and_create_nothing(self):
        with self.assertRaises(remote.HubOnly) as caught:
            initialise(home=self.home)
        self.assertEqual((caught.exception.verb, caught.exception.hub), ("init and migrate", self.hub))
        self.assertFalse((self.home / ".local").exists())

    def test_another_path_is_not_the_hubs(self):
        # `sd-db.sh test --remote` serves every path; this asks about a satellite's.
        self.enterContext(mock.patch.object(database, "_opener", None))
        other = self.root / "elsewhere.db"
        self.assertIsNone(database.served_by(other, self.home))
        self.assertEqual(database.served_by(default_path(self.home)), self.hub)


class TheLedger(OverTheWire):
    def reservations(self) -> list[tuple]:
        return rows(self.served.database, "SELECT id, call_id, source, owner_pid FROM cost ORDER BY id")

    def test_reserve_refuses_naming_the_hub_and_writes_nothing(self):
        with self.assertRaises(ledger.LedgerRefused) as caught:
            ledger.reserve(self.connection, bill="open", bound=0.5, call_id="call-1", owner_pid=os.getpid())
        self.assertEqual(caught.exception.scope, "hub")
        self.assertIn("charged on the sd hub only", str(caught.exception))
        self.assertIn(self.hub, str(caught.exception))
        self.assertEqual(self.reservations(), [])

    # Its setup reserves on the hub's own file; `sd-db.sh test --remote` would send that over the wire.
    @wire.hub_only
    def test_release_orphans_sweeps_nothing_and_leaves_every_reservation(self):
        local = database.connect(self.served.database)
        try:
            seed(local, parse(REGISTRY, "providers.yaml"))
            ledger.reserve(local, bill="open", bound=0.5, call_id="call-1", owner_pid=os.getpid())
        finally:
            local.close()
        before = self.reservations()
        self.assertEqual(len(before), 1)
        released = ledger.release_orphans(self.connection, is_alive=lambda pid: False)
        self.assertEqual(released, ledger.Released())
        self.assertEqual(self.reservations(), before)


@wire.hub_only
class TheLocalHub(unittest.TestCase):
    """The same verbs on the hub's own file pass: the refusal is the connection's kind."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "sd.db"
        initialise(self.path)

    def test_control_gate_enters_on_the_hubs_own_file(self):
        connection = database.connect(self.path)
        try:
            with control_gate(connection):
                pass
        finally:
            connection.close()
        self.assertTrue((self.path.parent / "operation-locks" / "control.lock").exists())

    def test_the_repository_lock_is_taken_on_the_hubs_own_file(self):
        with ship.repository_lock(self.path, "example/repo"):
            pass
        self.assertTrue((self.path.parent / "ship-locks").is_dir())


class TheSites(unittest.TestCase):
    """Every function that reads `PRAGMA database_list` refuses first."""

    def test_each_database_list_read_is_behind_a_refusal(self):
        missing, allowed = [], set()
        for path in sorted(PACKAGE.rglob("*.py")):
            if "testing" in path.relative_to(PACKAGE).parts:
                continue
            source = path.read_text()
            for node in ast.walk(ast.parse(source)):
                if not isinstance(node, ast.FunctionDef):
                    continue
                reads = [n.lineno for n in ast.walk(node)
                         if isinstance(n, ast.Constant) and n.value == "PRAGMA database_list"]
                if not reads:
                    continue
                key = (str(path.relative_to(PACKAGE)), node.name)
                if key in ALLOWED:
                    allowed.add(key)
                    continue
                refusals = [n.lineno for n in ast.walk(node)
                            if isinstance(n, ast.Call) and getattr(n.func, "id", getattr(n.func, "attr", None))
                            == "refuse_hub_only"]
                if not refusals or min(refusals) > min(reads):
                    missing.append(f"{key[0]}::{key[1]}")
        self.assertEqual(missing, [], "these read PRAGMA database_list without refusing a hub first")
        self.assertEqual(allowed, set(ALLOWED), "an ALLOWED entry names no function that reads the pragma")


def _tests(suite):
    for entry in suite:
        if isinstance(entry, unittest.TestSuite):
            yield from _tests(entry)
        else:
            yield entry


class TheMarks(unittest.TestCase):
    """A `hub_only` mark is honest: over the wire, the test meets a refusal.

    A refusal is a `HubOnly`, a `LedgerRefused` with scope `hub`, or the
    ship lock's `LaneElsewhere` (sd:3075: a satellite does not host a NULL
    lane), built while the test runs; the test's own outcome does not count.
    """

    def test_every_marked_test_meets_a_hub_only_refusal_over_the_wire(self):
        loaded = unittest.TestLoader().discover(start_dir=str(support.PACK / "tests" / "sd_db"), top_level_dir=str(support.PACK))
        marked = [test for test in _tests(loaded) if wire.is_hub_only(test)]
        self.assertTrue(marked, "no test is marked hub_only")
        with tempfile.TemporaryDirectory() as folder:
            served = Served(Path(folder))
            previous = database._opener
            refuse, refused = remote.HubOnly.__init__, ledger.LedgerRefused.__init__
            elsewhere = ship.LaneElsewhere.__init__
            try:
                wire.install("127.0.0.1", served.port, served.token, marks=False)
                hits = []

                def hub_only(error, *args, **kwargs):
                    hits.append(type(error).__name__)
                    refuse(error, *args, **kwargs)

                def ledger_refused(error, message, *args, **kwargs):
                    if kwargs.get("scope") == "hub":
                        hits.append(type(error).__name__)
                    refused(error, message, *args, **kwargs)

                def lane_elsewhere(error, *args, **kwargs):
                    hits.append(type(error).__name__)
                    elsewhere(error, *args, **kwargs)

                for test in marked:
                    hits.clear()
                    with (self.subTest(test=test.id()),
                          mock.patch.object(remote.HubOnly, "__init__", hub_only),
                          mock.patch.object(ship.LaneElsewhere, "__init__", lane_elsewhere),
                          mock.patch.object(ledger.LedgerRefused, "__init__", ledger_refused)):
                        # A refused CLI verb prints its refusal; the guard reads the hits instead.
                        with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
                            unittest.TestSuite([test]).run(unittest.TestResult())
                        self.assertTrue(hits, f"{test.id()} is marked hub_only, but over the wire it "
                                              f"met no hub-only refusal; remove the mark")
            finally:
                database._opener = previous
                served.stop()


if __name__ == "__main__":
    unittest.main()
