"""Verified snapshots but the newest are zstd-compressed, and still verify and restore (sd:13607)."""
import hashlib
import json
from datetime import UTC, datetime, timedelta
from importlib import import_module
from unittest.mock import patch

from sd_db.jobs import backup as job
from sd_db.testing.wire import hub_only

from .test_backup import BackupCase

backup = import_module("sd_db.backup")


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


@hub_only
class Compression(BackupCase):
    def snapshot(self, day=0, **kwargs):
        return backup.run(home=self.home, when=datetime(2026, 1, 1, tzinfo=UTC) + timedelta(days=day), **kwargs)

    def manifest(self, directory):
        return json.loads((directory / backup.BACKUP_MANIFEST).read_bytes())

    def test_an_older_snapshot_is_compressed_and_the_newest_stays_raw(self):
        first = self.snapshot()
        raw = digest(first.directory / "sd.db")
        second = self.snapshot(1)
        self.assertEqual(second.compressed, [first.directory])
        self.assertEqual(second.kept_raw, [])
        self.assertFalse((first.directory / "sd.db").exists())
        self.assertTrue((first.directory / "sd.db.zst").is_file())
        self.assertTrue((second.directory / "sd.db").is_file())
        self.assertFalse((second.directory / "sd.db.zst").exists())
        manifest = self.manifest(first.directory)
        self.assertEqual(manifest["compressed"], "zstd")
        self.assertNotIn("sd.db", manifest["entries"])
        with backup._readable(first.directory, "sd.db") as unpacked:
            self.assertEqual(digest(unpacked), raw)

    def test_a_compressed_snapshot_is_still_owned_and_restores(self):
        first = self.snapshot()
        self.snapshot(1)
        self.assertIsNotNone(backup._owned_backup(first.directory))
        self.assertEqual(backup._taken_at(first.directory), datetime(2026, 1, 1, tzinfo=UTC))
        backup.restore(first.directory, home=self.home)
        self.assertTrue(self.database.is_file())

    def test_a_compressed_snapshot_is_pruned_by_age(self):
        first = self.snapshot()
        self.snapshot(1)
        self.assertTrue((first.directory / "sd.db.zst").is_file())
        latest = self.snapshot(100, keep_days=90)
        self.assertIn(first.directory, latest.removed)

    def test_a_manifest_whose_date_differs_from_its_row_does_not_verify(self):
        first = self.snapshot()
        self.snapshot(1)
        path = first.directory / backup.BACKUP_MANIFEST
        manifest = self.manifest(first.directory)
        manifest["taken"] = json.dumps({"at": "2030-01-01T00:00:00+00:00"})
        path.write_text(json.dumps(manifest))
        self.assertIsNone(backup._owned_backup(first.directory))

    def test_a_compression_failure_keeps_the_raw_file_and_names_it(self):
        first = self.snapshot()
        with patch.object(backup, "_file_hash", side_effect=OSError("disk full")):
            second = self.snapshot(1)
        self.assertEqual(second.compressed, [])
        self.assertEqual(len(second.kept_raw), 1)
        self.assertIn("disk full", second.kept_raw[0])
        self.assertIn("left raw", job.packed(second))
        self.assertTrue((first.directory / "sd.db").is_file())
        self.assertFalse((first.directory / "sd.db.zst").exists())
        self.assertEqual([path.name for path in first.directory.parent.iterdir() if path.name.startswith(".")], [])
        self.assertIsNotNone(backup._owned_backup(first.directory))

    def test_a_stop_after_the_rename_is_undone_by_the_next_run(self):
        first = self.snapshot()
        with patch.object(backup, "_write_recovery_record", side_effect=SystemExit("killed")):
            with self.assertRaises(SystemExit):
                backup._compress(first.directory)
        self.assertTrue((first.directory / "sd.db").is_file())
        self.assertTrue((first.directory / "sd.db.zst").is_file())
        second = self.snapshot(1)
        self.assertEqual(second.compressed, [first.directory])
        self.assertFalse((first.directory / "sd.db").exists())
        self.assertIsNotNone(backup._owned_backup(first.directory))

    def test_a_stop_before_the_unlink_is_finished_by_the_next_run(self):
        first = self.snapshot()
        raw = first.directory / "sd.db"
        with patch.object(backup.Path, "unlink", autospec=True,
                          side_effect=lambda path, **_: (_ for _ in ()).throw(SystemExit("killed"))
                          if path == raw else None):
            with self.assertRaises(SystemExit):
                backup._compress(first.directory)
        self.assertTrue(raw.is_file())
        self.assertEqual(self.manifest(first.directory)["compressed"], "zstd")
        self.snapshot(1)
        self.assertFalse(raw.exists())
        self.assertIsNotNone(backup._owned_backup(first.directory))

    def test_the_newest_restorable_walk_takes_a_compressed_snapshot(self):
        first = self.snapshot()
        second = self.snapshot(1)
        (second.directory / "sd.db").write_bytes(b"damaged")
        found = backup.newest_restorable([backup.backup_root(self.home)])
        self.assertEqual(found.snapshot, first.directory)
