"""One flock pool for the gate's slots and the review's (sd:13645), and its best-effort mirror for Health.

The holder is a real process holding a real kernel lock, killed by its pid: the claim is what the kernel frees.
"""

from __future__ import annotations

import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "bin"))
sys.path.insert(1, str(REPO_ROOT / "lib" / "sd_pack"))
sys.path.insert(2, str(REPO_ROOT / "lib"))

import sd_gate_slots  # noqa: E402
import sd_review_slots  # noqa: E402
import sd_slot_pool as pool  # noqa: E402
from sd_db import connect, initialise  # noqa: E402

from tests.clean_env import clean_environment  # noqa: E402

HOLDER = (
    "import os, sys, time; sys.path.insert(0, sys.argv[1]); import sd_review_slots as s; "
    "slot = s.take_review_slot(os.environ, lambda: None, stream=sys.stderr, label='holder'); "
    "print(slot.report['slot'], flush=True); time.sleep(600)"
)


class Case(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(self.tmp)], check=False))
        self.gate, self.review = self.tmp / "gate", self.tmp / "review"
        self.environ = {"SD_GATE_SLOTS_DIR": str(self.gate), "SD_REVIEW_SLOTS_DIR": str(self.review),
                        "SD_REVIEW_SLOTS": "1", "HOME": str(self.tmp)}


class OnePool(Case):
    def test_both_pools_take_their_primitives_from_the_one_helper(self):
        for name in ("try_lock", "write_info", "read_holders"):
            with self.subTest(name=name):
                self.assertIs(getattr(sd_gate_slots, name), getattr(pool, name))
        self.assertIs(sd_review_slots.try_lock, pool.try_lock)

    def test_a_review_holder_reads_as_the_gate_reads_its_holders(self):
        slot = sd_review_slots.take_review_slot(self.environ, lambda: None, stream=io.StringIO(), label="review t")
        self.addCleanup(slot.give_back)
        held = pool.read_holders(self.review)
        self.assertEqual([(row["slot"], row["pid"], row["label"]) for row in held], [(1, os.getpid(), "review t")])

    def test_a_killed_holder_frees_its_slot(self):
        child = subprocess.Popen([sys.executable, "-c", HOLDER, str(REPO_ROOT / "lib" / "sd_pack")],
                                 stdout=subprocess.PIPE, text=True, env=clean_environment(**self.environ))
        self.addCleanup(child.wait)
        self.addCleanup(lambda: child.poll() is None and child.kill())
        self.assertEqual(child.stdout.readline().strip(), "1")
        self.assertEqual([row["pid"] for row in pool.read_holders(self.review)], [child.pid])
        child.kill()
        child.wait()
        self.assertEqual(pool.read_holders(self.review), [])
        slot = sd_review_slots.take_review_slot(self.environ, lambda: None, stream=io.StringIO(), label="next",
                                                deadline=sd_review_slots.clock())
        self.assertIsNotNone(slot)
        slot.give_back()


class StandsAlone(Case):
    """Review of build/sd-3793: `sd_gate_slots.py` is stdlib only; `run-tests.py` fixtures copy it alone."""

    def test_the_gate_module_imports_with_no_sibling(self):
        folder = self.tmp / "alone"
        folder.mkdir()
        (folder / "sd_gate_slots.py").write_bytes((REPO_ROOT / "lib" / "sd_pack" / "sd_gate_slots.py").read_bytes())
        done = subprocess.run([sys.executable, "-I", "-c", "import sys; sys.path.insert(0, sys.argv[1]); "
                               "import sd_gate_slots as g; print(g.try_lock.__module__)", str(folder)],
                              capture_output=True, text=True, timeout=60, env=clean_environment())
        self.assertEqual((done.returncode, done.stdout.strip()), (0, "sd_gate_slots"), done.stderr)

    def test_a_standalone_gate_takes_and_gives_back_a_slot_without_a_mirror(self):
        with mock.patch.dict(sys.modules, {"sd_slot_pool": None}):
            slot = sd_gate_slots.acquire(1, self.environ, stream=io.StringIO(),
                                         rule=sd_gate_slots.LoadRule(0.0, 0.0, "none"))
            self.assertIsNotNone(slot)
            slot.release()


class NoMirrorFromTests(Case):
    """Review of build/sd-3793: a test run's own slot never writes the operator's live heartbeat."""

    def test_a_test_run_slot_mirrors_nothing(self):
        written = []
        environ = {"HOME": str(self.tmp), "XDG_STATE_HOME": str(self.tmp / "state"),
                   "XDG_CONFIG_HOME": str(self.tmp / "config")}
        with mock.patch.object(pool, "mirror_slots", lambda *args, **kwargs: written.append(args)), \
                mock.patch.object(sd_gate_slots, "runs_a_suite", lambda: True):
            slot = sd_gate_slots.hold_for_tests(environ, io.StringIO(), "tests: example")
            self.assertIsNotNone(slot)
            slot.release()
        self.assertEqual(written, [])


class Mirror(Case):
    def setUp(self) -> None:
        super().setUp()
        initialise(self.tmp / "sd.db")
        self.db = connect(self.tmp / "sd.db")
        self.addCleanup(self.db.close)

    def rows(self):
        return [(row["key"], json.loads(row["body"])) for row in self.db.execute(
            "SELECT key, body FROM state WHERE kind = 'heartbeat' AND key LIKE 'slots:%' ORDER BY id")]

    def test_the_mirror_overwrites_one_bounded_row_per_host(self):
        slot = sd_review_slots.take_review_slot(self.environ, lambda: None, stream=io.StringIO(),
                                                label="x" * 500 + "\nmarkup <b>")
        self.addCleanup(slot.give_back)
        pool.mirror_slots(self.environ, connection=self.db, host="host-a.example.test")
        pool.mirror_slots(self.environ, connection=self.db, host="host-a.example.test")
        rows = self.rows()
        self.assertEqual([key for key, _ in rows], ["slots:host-a.example.test"])
        body = rows[0][1]
        self.assertEqual(body["pools"]["gate"]["held"], [])
        [held] = body["pools"]["review"]["held"]
        self.assertEqual(held["pid"], os.getpid())
        self.assertLessEqual(len(held["label"]), pool.MIRROR_LABEL)
        self.assertNotIn("\n", held["label"])

    def test_the_mirror_keeps_at_most_its_bound_of_holders(self):
        self.review.mkdir()
        handles = []
        for number in range(1, pool.MIRROR_HOLDERS + 4):
            handle = open(self.review / f"slot.{number}.lock", "a")
            self.addCleanup(handle.close)
            self.assertTrue(pool.try_lock(handle.fileno()))
            handles.append(handle)
        pool.mirror_slots(self.environ, connection=self.db, host="host-b.example.test")
        body = self.rows()[0][1]
        self.assertEqual(len(body["pools"]["review"]["held"]), pool.MIRROR_HOLDERS)
        self.assertEqual(body["pools"]["review"]["more"], 3)

    def test_a_mirror_that_fails_or_hangs_never_blocks_a_slot(self):
        environ = {**self.environ}
        for problem in (OSError("hub unreachable"), None):
            def _stub(*_args, problem=problem, **_kwargs):
                if problem is not None:
                    raise problem
                time.sleep(30)
            with self.subTest(problem=problem), mock.patch.object(pool, "MIRROR_SECONDS", 0.5), \
                    mock.patch.object(pool, "_write", _stub), mock.patch.object(pool, "_default_mirror", lambda _environ: True):
                started = time.monotonic()
                slot = sd_gate_slots.acquire(1, environ, stream=io.StringIO(), label="t",
                                              rule=sd_gate_slots.LoadRule(0, 0, "test"))
                self.assertIsNotNone(slot)
                slot.release()
                self.assertLess(time.monotonic() - started, 5)

    def test_a_review_slot_writes_no_mirror(self):
        """Lane gate on build/sd-3793: a review resolves its providers read-only, so its slot writes no database
        row; the gate's mirror carries the review pool (test_sd_review_fallbacks)."""
        written = []
        with mock.patch.object(pool, "_write", lambda *args, **kwargs: written.append(args)), \
                mock.patch.object(pool, "_default_mirror", lambda _environ: True):
            slot = sd_review_slots.take_review_slot(self.environ, lambda: None, stream=io.StringIO(), label="t")
            self.assertIsNotNone(slot)
            slot.give_back()
        self.assertEqual(written, [])

    def test_a_satellite_mirror_never_fires_the_build_mismatch_hook(self):
        """Review of build/sd-3793: `hub.on_mismatch` re-execs the process; a mirror thread must not run it."""
        from sd_db import hub, remote

        config = self.tmp / ".config" / "sd" / "hub.json"
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({"hub": "hub.example.test", "port": hub.DEFAULT_PORT}))
        fired = []

        def mismatch(*_args, **_kwargs):
            raise remote.BuildMismatch("build", "a", "b")
        with mock.patch.object(hub, "on_mismatch", fired.append), mock.patch.object(remote, "connect", mismatch):
            with self.assertRaises(remote.BuildMismatch):
                pool._write(None, {"HOME": str(self.tmp)}, "host-c.example.test")
        self.assertEqual(fired, [])

    def test_a_private_pool_directory_mirrors_nothing_by_itself(self):
        written = []
        with mock.patch.object(pool, "_write", lambda *args, **kwargs: written.append(args)):
            pool.mirror_slots(self.environ)
        self.assertEqual(written, [])


if __name__ == "__main__":
    unittest.main()
