"""The GitHub double of the `sd-ship` tests, from the sample dashboard's code, which runs the same commands.

A module of its own, so `test_sd_ship` does not name the dashboard's package: `select-tests.py` would then run it, and the
half of the suite that imports it, for every dashboard change.
"""

import os
import sys
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[1] / "dashboard"))
with mock.patch.dict(os.environ):  # `sd_dashboard` turns Git's optional locks off for its own process
    from sd_dashboard.sample_remote import LAGGING_HEAD, SHIM, ShipDouble, git_transport

__all__ = ["LAGGING_HEAD", "SHIM", "ShipDouble", "git_transport"]
