"""`patch_family` patches a name in every module of a split family (pack sd:11310)."""

import sys
import types
import unittest
from unittest import mock

from sd_db.testing import family
from sd_db.testing.family import patch_family, patch_family_multiple


def clock():
    return "real"


class PatchFamily(unittest.TestCase):
    def setUp(self):
        self.facade = types.ModuleType("fake_facade")
        self.moved = types.ModuleType("fake_moved")
        self.other = types.ModuleType("fake_other")
        for module in (self.facade, self.moved):  # the facade imports what the moved module defines
            vars(module)["clock"] = clock
        modules = {"fake_facade": self.facade, "fake_moved": self.moved, "fake_other": self.other}
        for patcher in (mock.patch.dict(sys.modules, modules),
                        mock.patch.dict(family.FAMILIES, {"fake_facade": ("fake_moved", "fake_other")})):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_every_module_that_holds_the_name_reads_one_value_and_gets_it_back(self):
        with patch_family(self.facade, "clock", return_value="fake") as fake:
            self.assertIs(self.facade.clock, fake)
            self.assertIs(self.moved.clock, fake)
            self.assertFalse(hasattr(self.other, "clock"))
            self.assertEqual(self.moved.clock(), "fake")
        self.assertIs(self.facade.clock, clock)
        self.assertIs(self.moved.clock, clock)

    def test_a_moved_name_the_facade_no_longer_holds_is_still_patched(self):
        del self.facade.clock
        with patch_family(self.facade, "clock", "fixed"):
            self.assertEqual(self.moved.clock, "fixed")
            self.assertFalse(hasattr(self.facade, "clock"))
        self.assertIs(self.moved.clock, clock)

    def test_a_name_no_module_holds_raises(self):
        with self.assertRaisesRegex(AttributeError, "defines or imports 'gone'"):
            patch_family(self.facade, "gone", 1).start()

    def test_create_puts_a_missing_name_on_the_first_module(self):
        with patch_family(self.facade, "gone", 1, create=True):
            self.assertEqual(self.facade.gone, 1)
            self.assertFalse(hasattr(self.moved, "gone"))
        self.assertFalse(hasattr(self.facade, "gone"))

    def test_start_and_stop_work_as_a_patcher(self):
        patcher = patch_family(self.facade, "clock", "started")
        self.assertEqual(patcher.start(), "started")
        self.assertEqual(self.moved.clock, "started")
        patcher.stop()
        self.assertIs(self.moved.clock, clock)

    def test_a_module_outside_the_families_raises(self):
        with self.assertRaisesRegex(ValueError, "no split family"):
            patch_family(self.other, "clock", 1).start()

    def test_multiple_patches_each_name_and_undoes_all_on_a_failure(self):
        vars(self.moved)["beat"] = vars(self.facade)["beat"] = clock
        with patch_family_multiple(self.facade, clock="c", beat="b") as values:
            self.assertEqual(values, {"clock": "c", "beat": "b"})
            self.assertEqual((self.moved.clock, self.moved.beat), ("c", "b"))
        with self.assertRaises(AttributeError):
            patch_family_multiple(self.facade, clock="c", gone="g").start()
        self.assertIs(self.moved.clock, clock)


if __name__ == "__main__":
    unittest.main()
