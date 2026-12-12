"""`sd-ship reconcile` follows the hub's pins on a build mismatch (sd:13206)."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import os
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bin"))
sys.path.insert(1, str(ROOT / "lib" / "sd_pack"))
loader = importlib.machinery.SourceFileLoader("sd_ship_follow_tested", str(ROOT / "bin/sd-ship"))
ship = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
loader.exec_module(ship)
sd_lib = ship.sd_lib


class ReconcileFollowsTheHub(unittest.TestCase):
    extra_env: dict = {}

    def installed(self, *argv: str):
        """The `on_mismatch` main has set when it first imports `sd_db`, run as from the command line."""
        seen = []

        def stop(*_args, **_kwargs):
            seen.append(sd_lib.on_mismatch)
            return sd_lib.Imported(None, "stopped here by the test", "")
        # The ambient env is a lane gate's: its child marker would hide the verb's own answer.
        env = {key: value for key, value in os.environ.items() if key != ship.sd_lane.LANE_CHILD}
        with patch.object(sys, "argv", ["sd-ship", *argv]), patch.object(sd_lib, "import_sd_db", stop), \
                patch.object(sd_lib, "on_mismatch", None), patch("builtins.print"), \
                patch.dict(os.environ, {**env, **self.extra_env}, clear=True):
            ship.main()
        return seen[0]

    def test_reconcile_installs_the_follow(self):
        self.assertIsNotNone(self.installed("reconcile", "--item", "1"))

    def test_a_verb_that_moves_state_keeps_the_refusal(self):
        for argv in (("prepare", "--item", "1"), ("merge", "--item", "1", "--expected-head", "a" * 40)):
            with self.subTest(verb=argv[0]):
                self.assertIsNone(self.installed(*argv))

    def test_a_lane_child_keeps_the_refusal(self):
        with patch.object(self, "extra_env", {ship.sd_lane.LANE_CHILD: "1"}):
            self.assertIsNone(self.installed("reconcile", "--item", "1"))

    def test_reconcile_follows_even_under_a_lane_gate_env(self):
        # sd-ship's own tests run inside a lane gate, whose env carries the child marker.
        with patch.dict(os.environ, {ship.sd_lane.LANE_CHILD: "1"}):
            self.assertIsNotNone(self.installed("reconcile", "--item", "1"))

    def test_a_follow_that_stands_is_not_tried_again(self):
        from sd_db import follow, hub, remote
        mismatch = remote.BuildMismatch("package", "1.0", "1.1", hub_build="hub-digest")
        tries = []
        handler = ship.hub_follower(os.getcwd())
        with patch.object(follow, "attempt", lambda *args, **kwargs: tries.append(args)), \
                patch.object(sd_lib, "on_mismatch", handler), patch.object(hub, "on_mismatch", handler), \
                patch.object(sd_lib, "machine_config", return_value={}):
            for _open in range(2):  # a second hub open after the refusal stood, as a retry or a gate handover
                if hub.on_mismatch is not None:
                    hub.on_mismatch(mismatch)
            self.assertEqual((len(tries), sd_lib.on_mismatch, hub.on_mismatch), (1, None, None))

    def test_the_follow_reruns_the_command_from_where_it_started(self):
        from sd_db import follow, remote
        mismatch = remote.BuildMismatch("package", "1.0", "1.1", hub_build="hub-digest")
        start = os.getcwd()
        with tempfile.TemporaryDirectory() as origin, tempfile.TemporaryDirectory() as elsewhere:
            handler = ship.hub_follower(origin)
            calls = []

            def attempt(got, roots, *, rerun):
                calls.append((got, roots))
                os.chdir(elsewhere)  # as `-C` moved the run
                rerun(["sd-ship", "reconcile"], {"SD_FOLLOWED": "1"})
            ran = []
            try:
                with patch.object(follow, "attempt", attempt), \
                        patch.object(follow, "_exec", lambda argv, env: ran.append((os.getcwd(), argv))), \
                        patch.object(sd_lib, "machine_config", return_value={"plugins": ["/plugins/system"]}):
                    handler(mismatch)
            finally:
                os.chdir(start)
        self.assertEqual(calls, [(mismatch, ["/plugins/system"])])
        self.assertEqual(ran, [(os.path.realpath(origin), ["sd-ship", "reconcile"])])


if __name__ == "__main__":
    unittest.main()
