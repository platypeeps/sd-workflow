"""Health's Machine view with no system checkout (sd:11287).

The doctor, Ports and Containers read `machine-setup.sh` from the system
checkout (`SYSTEM_TOOLS_ROOT`). A newcomer has none, and each area used to
answer with an error. Now each says it is not configured, and nothing fails.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import collectors
from sd_dashboard import health_collectors, health_screen


class NoSystemCheckout(unittest.TestCase):
    def setUp(self) -> None:
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.missing = Path(scratch.name) / "no-system" / "local-machine-setup" / "machine-setup.sh"

    def test_the_doctor_is_not_configured(self) -> None:
        found = health_collectors.doctor_scan(script=self.missing)
        rows, _ = health_screen._doctor_rows(found)
        self.assertEqual([row["state"] for row in rows], ["ok"])
        self.assertIn("not configured", rows[0]["what"])
        self.assertIn("SYSTEM_TOOLS_ROOT", rows[0]["detail"])

    def test_ports_and_containers_are_not_configured(self) -> None:
        nothing = {"ports": {}, "complete": True}
        with patch.object(collectors, "MACHINE_SETUP", self.missing), \
                patch.object(collectors, "collect_tcp_listeners", return_value=nothing):
            snapshot = collectors.collect_ports()
        for reader in (health_screen._port_rows, health_screen._container_rows):
            with self.subTest(area=reader.__name__):
                rows, _ = reader(snapshot)
                self.assertEqual([row["state"] for row in rows], ["ok"])
                self.assertIn("SYSTEM_TOOLS_ROOT", rows[0]["detail"])


if __name__ == "__main__":
    unittest.main()
