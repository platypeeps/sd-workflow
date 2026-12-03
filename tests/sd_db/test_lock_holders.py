"""Pack sd:6948. A write a held lock refuses past its retries names the processes that hold the file."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any, cast
from unittest import mock

from sd_db import database, runner_journal
from sd_db.database import Patient, connect, transaction
from sd_db.migrate import initialise

from .test_wire import Served

#: A writer that opens a write transaction, says so, and holds it until its stdin closes.
HOLDER = """
import sqlite3, sys
connection = sqlite3.connect(sys.argv[1], isolation_level=None)
connection.execute("BEGIN IMMEDIATE")
print("held", flush=True)
sys.stdin.read()
"""


class LockHolders(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "sd.db"
        initialise(self.path)
        self.holder = subprocess.Popen([sys.executable, "-c", HOLDER, str(self.path)], stdin=subprocess.PIPE,
                                       stdout=subprocess.PIPE, text=True)
        assert self.holder.stdin is not None and self.holder.stdout is not None
        self.addCleanup(self.holder.wait, 10)
        self.addCleanup(self.holder.stdin.close)
        self.assertEqual(self.holder.stdout.readline().strip(), "held")
        self.connection = connect(self.path, busy_timeout=10)
        self.addCleanup(self.connection.close)

    def test_a_write_past_its_retries_names_the_holder(self):
        with mock.patch.object(database, "LOCK_WAITS", (0.01,)), \
                self.assertRaises(database.sqlite3.OperationalError) as caught:
            Patient(self.connection).execute("CREATE TABLE fixture (x)")
        self.assertIn("database is locked", str(caught.exception))
        self.assertIn(f"holders (pid, elapsed, command): {self.holder.pid} ", str(caught.exception))

    def test_a_transaction_the_lock_refuses_names_the_holder(self):
        with self.assertRaises(database.sqlite3.OperationalError) as caught, transaction(self.connection):
            pass
        self.assertIn(f"{self.holder.pid} ", str(caught.exception))
        self.assertEqual(str(caught.exception).count("holders"), 1)
        self.assertEqual(caught.exception.sqlite_errorname, "SQLITE_BUSY", "the code survives the report")

    def test_a_patient_transaction_names_the_holder_once(self):
        with mock.patch.object(database, "LOCK_WAITS", (0.01,)), \
                self.assertRaises(database.sqlite3.OperationalError) as caught, \
                transaction(cast(Any, Patient(self.connection))):
            pass
        self.assertEqual(str(caught.exception).count("holders"), 1)

    def test_a_second_refusal_within_the_minute_runs_no_lsof(self):
        """sd:11427. Each macOS lsof walks every process; ten refusals ran ten at once at load."""
        real = subprocess.run
        with mock.patch.object(database.subprocess, "run", side_effect=real) as ran:
            for _ in range(2):
                with self.assertRaises(database.sqlite3.OperationalError) as caught, transaction(self.connection):
                    pass
        lsofs = [call for call in ran.call_args_list if call.args[0][0] == "lsof"]
        self.assertEqual(len(lsofs), 1, "one listing per minute for every process")
        self.assertIn("unread: another refusal listed them within 60 s", str(caught.exception))


    def refuse(self):
        with self.assertRaises(database.sqlite3.OperationalError) as caught, transaction(self.connection):
            pass
        return str(caught.exception)

    def test_a_file_the_stamp_name_holds_is_never_deleted_or_rewritten(self):
        """sd:11427 review: a stale file at the stamp's name may be someone else's; it stays as it was."""
        stamp = Path(str(self.path) + "-holders")
        stamp.write_text("operator notes\n")
        database.os.utime(stamp, (0, 0))
        for _ in range(2):
            self.assertIn(f"{self.holder.pid} ", self.refuse(), "not ours: each refusal lists")
        self.assertEqual(stamp.read_text(), "operator notes\n")
        self.assertEqual(stamp.stat().st_mtime, 0)

    def test_a_symlink_at_the_stamp_name_is_not_followed_or_replaced(self):
        target = Path(str(self.path) + "-elsewhere")
        target.write_text("kept\n")
        database.os.utime(target, (0, 0))
        stamp = Path(str(self.path) + "-holders")
        stamp.symlink_to(target)
        self.assertIn(f"{self.holder.pid} ", self.refuse())
        self.assertTrue(stamp.is_symlink())
        self.assertEqual((target.read_text(), target.stat().st_mtime), ("kept\n", 0))

    def stamp(self) -> Path:
        return Path(str(self.path) + "-holders")

    def written(self, at: float) -> bytes:
        return f"{database.HOLDERS_MARK}{at:017.6f}\n".encode()

    def test_a_stamp_dated_in_the_future_lists_again(self):
        """A clock stepped back must not silence the listing for longer than the minute."""
        self.refuse()
        self.stamp().write_bytes(self.written(time.time() + 3600))
        self.assertIn(f"{self.holder.pid} ", self.refuse())

    def test_a_stale_stamp_is_rewritten_in_place_and_silences_the_next(self):
        self.stamp().write_bytes(self.written(time.time() - 3600))
        self.assertIn(f"{self.holder.pid} ", self.refuse())
        now = self.stamp().read_bytes()
        self.assertEqual(len(now), len(self.written(0)))
        self.assertLess(time.time() - float(now[len(database.HOLDERS_MARK):]), 60)
        self.assertIn("another refusal listed them", self.refuse())

    def test_a_stamp_an_earlier_build_wrote_is_replaced_not_kept_forever(self):
        """sd:11253 ruling on the sd:11427 review: an earlier build wrote the time unpadded (`repr`). Read as no
        stamp, it was never rewritten, so every refusal listed for good. It is ours: honoured, then replaced."""
        for name, digits in (("seven places", "%.7f"), ("one place", "%.1f")):
            with self.subTest(name):
                earlier = (database.HOLDERS_MARK + digits % (time.time() - 3600) + "\n").encode()
                self.stamp().write_bytes(earlier)
                self.stamp().chmod(0o600)
                self.assertIn(f"{self.holder.pid} ", self.refuse())
                self.assertRegex(self.stamp().read_text(), r"\Asd lock-holders listed at \d{10}\.\d{6}\n\Z")
                self.assertIn("another refusal listed them", self.refuse())
        self.stamp().write_bytes((database.HOLDERS_MARK + repr(time.time()) + "\n").encode())
        self.assertIn("another refusal listed them", self.refuse(), "a fresh earlier stamp still silences")
        self.assertEqual({p.name for p in self.path.parent.iterdir() if p.name.startswith(self.stamp().name)},
                         {self.stamp().name}, "no temporary file stays")

    def test_a_file_that_only_starts_like_a_stamp_keeps_every_byte(self):
        """Review round 2: the mark in the first bytes proves nothing about the rest of the file."""
        for name, foreign in (("mark then data", self.written(0) + b"operator data\n" * 40),
                              ("mark, long line", self.written(0).rstrip(b"\n") + b"9" * 300 + b"\n"),
                              ("empty", b""), ("mark alone", database.HOLDERS_MARK.encode()),
                              ("not a number", database.HOLDERS_MARK.encode() + b"00000000nan.00000\n")):
            with self.subTest(name):
                self.stamp().write_bytes(foreign)
                self.stamp().chmod(0o600)
                for _ in range(2):
                    self.assertIn(f"{self.holder.pid} ", self.refuse(), "not ours: each refusal lists")
                self.assertEqual(self.stamp().read_bytes(), foreign)

    def test_a_stamp_another_lister_holds_is_left_to_it(self):
        """sd:11427 gate: the stamp's flock goes through the one opener; a held one means another lists now."""
        stale = self.written(time.time() - 3600)
        self.stamp().write_bytes(stale)
        with runner_journal.lock(self.stamp(), blocking=False, create=False):
            self.assertIn("another refusal listed them", self.refuse())
        self.assertEqual(self.stamp().read_bytes(), stale)

    def test_a_fifo_at_the_stamp_name_lists_without_waiting(self):
        """A FIFO there is no stamp: the open must not wait for a writer, and the FIFO stays."""
        os.mkfifo(self.stamp())
        self.assertIn(f"{self.holder.pid} ", self.refuse())
        self.assertTrue(stat.S_ISFIFO(os.lstat(self.stamp()).st_mode))

    def test_a_first_stamp_appears_whole_and_leaves_nothing_else(self):
        """The stamp is linked into place complete: no reader meets an empty one, no temporary file stays."""
        before = set(self.path.parent.iterdir())
        self.refuse()
        self.assertRegex(self.stamp().read_text(), r"\Asd lock-holders listed at \d{10}\.\d{6}\n\Z")
        self.assertEqual({path.name for path in set(self.path.parent.iterdir()) - before}
                         - {self.path.name + "-wal", self.path.name + "-shm"}, {self.stamp().name})


class OverTheWire(unittest.TestCase):
    """Pack sd:7196. A satellite cannot list the hub's holders; the report names the hub."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.served = Served(Path(tmp.name))
        self.addCleanup(self.served.stop)
        self.hub = f"127.0.0.1:{self.served.port}"
        self.holder = subprocess.Popen([sys.executable, "-c", HOLDER, str(self.served.database)],
                                       stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        assert self.holder.stdin is not None and self.holder.stdout is not None
        self.addCleanup(self.holder.wait, 10)
        self.addCleanup(self.holder.stdin.close)
        self.assertEqual(self.holder.stdout.readline().strip(), "held")
        self.connection = self.served.connect(busy_timeout=10)
        self.addCleanup(self.connection.close)
        # On a satellite the hub's file is not on this disk.
        absent = mock.patch.object(database.os.path, "exists", return_value=False)
        absent.start()
        self.addCleanup(absent.stop)

    def test_a_remote_transaction_the_lock_refuses_names_the_hub(self):
        with self.assertRaises(database.sqlite3.OperationalError) as caught, \
                transaction(cast(Any, self.connection)):
            pass
        self.assertIn("database is locked", str(caught.exception))
        self.assertIn(f"holders (pid, elapsed, command): unread: the lock is on the hub {self.hub}",
                      str(caught.exception))
        self.assertNotIn("no database file", str(caught.exception))

    def test_a_patient_remote_connection_names_the_hub(self):
        self.assertIn(self.hub, database.lock_holders(Patient(self.connection)))


if __name__ == "__main__":
    unittest.main()
