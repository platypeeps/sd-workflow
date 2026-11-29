"""The fixture case itself: what of this machine it lets through (sd:11055)."""

from __future__ import annotations

import os
import unittest
from unittest import mock

from .support import ScreenCase


class ExportedUploadSettings(unittest.TestCase):
    def test_an_exported_shared_upload_setting_does_not_reach_a_fixture(self):
        """sd:11055: Management reads `SHARED_UPLOAD_*` over <config>/shared-upload/.env, so an export
        in the shell running the tests overrode every fixture's file; the case unsets them and puts
        them back after."""
        seen = {}

        class Probe(ScreenCase):
            def runTest(self):
                seen.update({name: os.environ.get(name) for name in ("SHARED_UPLOAD_BUCKET", "SHARED_UPLOAD_MAX_MB")})

        exported = {"SHARED_UPLOAD_BUCKET": "bucket.example.test", "SHARED_UPLOAD_MAX_MB": "7"}
        with mock.patch.dict(os.environ, exported):
            result = unittest.TestResult()
            Probe().run(result)
            self.assertEqual((result.errors, result.failures), ([], []))
            self.assertEqual(seen, {"SHARED_UPLOAD_BUCKET": None, "SHARED_UPLOAD_MAX_MB": None})
            self.assertEqual(os.environ["SHARED_UPLOAD_BUCKET"], "bucket.example.test")
