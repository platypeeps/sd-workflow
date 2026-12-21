"""Verified snapshots but the newest are zstd-compressed, and still verify and restore (sd:13607)."""
import hashlib
import json
import shutil
import sqlite3
import sys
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
        with backup._readable(first.directory, manifest) as unpacked:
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

    def stopped_after_rename(self, directory):
        with patch.object(backup, "_write_recovery_record", side_effect=SystemExit("killed")):
            with self.assertRaises(SystemExit):
                backup._compress(directory)

    def stopped_before_unlink(self, directory):
        raw = directory / "sd.db"
        with patch.object(backup.Path, "unlink", autospec=True,
                          side_effect=lambda path, **_: (_ for _ in ()).throw(SystemExit("killed"))
                          if path == raw else None):
            with self.assertRaises(SystemExit):
                backup._compress(directory)

    # Class: a file deleted before the backup is proven to own it (review round 1).

    def test_a_stray_zst_in_a_changed_backup_is_not_deleted(self):
        first = self.snapshot()
        self.stopped_after_rename(first.directory)
        (first.directory / "extra.txt").write_text("not the backup's")
        with self.assertRaises(backup.BackupError):
            backup._compress(first.directory)
        self.assertTrue((first.directory / "sd.db.zst").is_file())

    def test_a_raw_file_beside_an_unverified_zst_is_not_deleted(self):
        from compression import zstd  # type: ignore[import-untyped,unused-ignore]
        first = self.snapshot()
        self.stopped_before_unlink(first.directory)
        packed = first.directory / "sd.db.zst"
        packed.write_bytes(zstd.compress(b"not a database"))
        manifest = self.manifest(first.directory)
        manifest["entries"]["sd.db.zst"] = digest(packed)
        (first.directory / backup.BACKUP_MANIFEST).write_text(json.dumps(manifest))
        with self.assertRaises(backup.BackupError):
            backup._compress(first.directory)
        self.assertTrue((first.directory / "sd.db").is_file())

    def test_a_foreign_file_with_a_staging_name_stays_and_is_named(self):
        first = self.snapshot()
        foreign = first.directory.parent / f".{first.directory.name}.{'0' * 32}.compressing"
        foreign.write_text("someone else's")
        second = self.snapshot(1)
        self.assertEqual(foreign.read_text(), "someone else's")
        self.assertEqual(second.compressed, [first.directory])
        self.assertTrue(any(foreign.name in reason for reason in second.kept_raw), second.kept_raw)

    # Class: a compressed copy dated by its manifest, not its own row (review round 1).

    def test_a_stale_manifest_date_does_not_age_out_a_recent_mirror_copy(self):
        first = self.snapshot(100)
        self.snapshot(101)
        mirror = self.home / "mirror"
        mirror.mkdir()
        copy = mirror / "2026-01-01"
        shutil.copytree(first.directory, copy)
        manifest = self.manifest(copy)
        manifest["taken"] = json.dumps({"at": "2026-01-01T00:00:00+00:00"})
        (copy / backup.BACKUP_MANIFEST).write_text(json.dumps(manifest))
        removed = backup.prune_older(mirror, 7, now=datetime(2026, 4, 12, tzinfo=UTC), moved=True)
        self.assertEqual(removed, [])
        self.assertTrue(copy.is_dir())

    def test_a_compressed_copy_is_dated_by_its_own_checkpoint_row(self):
        first = self.snapshot()
        self.snapshot(1)
        manifest = self.manifest(first.directory)
        manifest["taken"] = json.dumps({"at": "2030-01-01T00:00:00+00:00"})
        (first.directory / backup.BACKUP_MANIFEST).write_text(json.dumps(manifest))
        self.assertEqual(backup._taken_at(first.directory), datetime(2026, 1, 1, tzinfo=UTC))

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

    # Class: a compressed copy read before it is bound to its manifest, or whose
    # read failure leaves its own directory (review round 3).

    def truncated(self):
        """Three snapshots: the first compressed and cut short, the second compressed, the third raw."""
        first, second, third = self.snapshot(), self.snapshot(1), self.snapshot(2)
        packed = first.directory / "sd.db.zst"
        packed.write_bytes(packed.read_bytes()[:-20])
        return first, second, third

    def test_a_truncated_copy_does_not_stop_the_age_prune(self):
        first, second, _ = self.truncated()
        said: list[str] = []
        root = backup.backup_root(self.home)
        removed = backup.prune_older(root, 7, now=datetime(2026, 6, 1, tzinfo=UTC), report=said.append)
        self.assertIn(second.directory, removed)
        self.assertTrue(first.directory.is_dir())
        self.assertTrue(any(first.directory.name in line and "kept" in line for line in said), said)

    def test_a_truncated_copy_does_not_stop_the_moved_age_prune(self):
        first, second, third = self.truncated()
        mirror = self.home / "mirror"
        shutil.copytree(backup.backup_root(self.home), mirror)
        removed = backup.prune_older(mirror, 7, now=datetime(2026, 6, 1, tzinfo=UTC), moved=True)
        self.assertEqual(sorted(path.name for path in removed), [second.directory.name, third.directory.name])
        self.assertTrue((mirror / first.directory.name).is_dir())

    def test_a_truncated_copy_does_not_stop_the_count_prune(self):
        first, second, third = self.truncated()
        self.assertEqual(backup.prune(backup.backup_root(self.home), 1), [second.directory])
        self.assertTrue(first.directory.is_dir())
        self.assertTrue(third.directory.is_dir())

    def test_a_truncated_copy_does_not_stop_the_newest_restorable_walk(self):
        first, _, third = self.truncated()
        found = backup.newest_restorable([backup.backup_root(self.home)])
        self.assertEqual(found.snapshot, third.directory)
        self.assertIn(first.directory, [path for path, _ in found.refused])

    def test_a_truncated_copy_is_a_backup_error_to_restore(self):
        first, _, _ = self.truncated()
        with self.assertRaises(backup.BackupError):
            backup.restore(first.directory, home=self.home)

    def test_a_read_back_that_ends_early_keeps_the_raw_file_and_the_run(self):
        first = self.snapshot()
        with patch.object(backup, "_file_hash", side_effect=EOFError("ended early")):
            second = self.snapshot(1)
        self.assertEqual(second.compressed, [])
        self.assertIn("ended early", second.kept_raw[0])
        self.assertTrue((first.directory / "sd.db").is_file())

    def test_a_zst_that_is_no_copy_of_the_raw_file_is_not_deleted(self):
        from compression import zstd  # type: ignore[import-untyped,unused-ignore]
        first = self.snapshot()
        foreign = first.directory / "sd.db.zst"
        foreign.write_bytes(zstd.compress(b"someone else's"))
        second = self.snapshot(1)
        self.assertTrue(foreign.is_file())
        self.assertTrue((first.directory / "sd.db").is_file())
        self.assertTrue(any(first.directory.name in reason for reason in second.kept_raw), second.kept_raw)

    def test_a_raw_file_that_differs_from_the_zst_is_not_deleted(self):
        first = self.snapshot()
        self.stopped_before_unlink(first.directory)
        raw = first.directory / "sd.db"
        raw.write_bytes(raw.read_bytes() + b"written since")
        with self.assertRaises(backup.BackupError):
            backup._compress(first.directory)
        self.assertTrue(raw.is_file())

    def test_a_zst_that_does_not_hash_to_its_manifest_dates_nothing(self):
        from compression import zstd  # type: ignore[import-untyped,unused-ignore]
        first = self.snapshot()
        self.snapshot(1)
        packed = first.directory / "sd.db.zst"
        packed.write_bytes(zstd.compress(zstd.decompress(packed.read_bytes()), level=19))
        with self.assertRaises(backup.BackupError):
            backup._taken_at(first.directory)
        mirror = self.home / "mirror"
        shutil.copytree(backup.backup_root(self.home), mirror)
        removed = backup.prune_older(mirror, 7, now=datetime(2026, 6, 1, tzinfo=UTC), moved=True)
        self.assertNotIn(mirror / first.directory.name, removed)
        self.assertTrue((mirror / first.directory.name).is_dir())

    def test_the_newest_restorable_walk_takes_a_compressed_snapshot(self):
        first = self.snapshot()
        second = self.snapshot(1)
        (second.directory / "sd.db").write_bytes(b"damaged")
        found = backup.newest_restorable([backup.backup_root(self.home)])
        self.assertEqual(found.snapshot, first.directory)

    # Class: a compression stopped between two writes leaves both files, and a
    # recovery that runs before the next backup must still take the snapshot
    # (lane review, ruling #135833).

    def interrupted(self, stop):
        """An older snapshot whose compression `stop` ended, under a newest one that is damaged."""
        first = self.snapshot()
        stop(first.directory)
        self.assertTrue((first.directory / "sd.db").is_file())
        self.assertTrue((first.directory / "sd.db.zst").is_file())
        with patch.object(backup, "compress_older", return_value=([], [])):
            second = self.snapshot(1)
        (second.directory / "sd.db").write_bytes(b"damaged")
        return first.directory

    def listing(self, directory):
        return {path.name: digest(path) for path in directory.iterdir() if path.is_file()}

    def test_restore_newest_takes_a_snapshot_stopped_at_either_point(self):
        for number, stop in enumerate((self.stopped_after_rename, self.stopped_before_unlink)):
            with self.subTest(stop=stop.__name__):
                if number:
                    shutil.rmtree(backup.backup_root(self.home))
                directory = self.interrupted(stop)
                before = self.listing(directory)
                found = backup.newest_restorable([backup.backup_root(self.home)])
                self.assertEqual(found.snapshot, directory, found.refused)
                restored = backup.restore_newest([backup.backup_root(self.home)], home=self.home)
                self.assertEqual(restored.snapshot, directory)
                # Recovery judges its private copy: the backup itself keeps both files.
                self.assertEqual(self.listing(directory), before)

    def test_restore_newest_takes_a_mirror_copy_stopped_at_either_point(self):
        for number, stop in enumerate((self.stopped_after_rename, self.stopped_before_unlink)):
            with self.subTest(stop=stop.__name__):
                if number:
                    shutil.rmtree(backup.backup_root(self.home))
                directory = self.interrupted(stop)
                mirror = self.home / f"mirror-{number}"
                shutil.copytree(backup.backup_root(self.home), mirror)
                found = backup.newest_restorable([mirror])
                self.assertEqual(found.snapshot, mirror / directory.name, found.refused)

    def test_the_walk_refuses_a_second_file_that_is_no_copy_of_the_first(self):
        from compression import zstd  # type: ignore[import-untyped,unused-ignore]
        for number, name in enumerate(("sd.db.zst", "sd.db")):
            with self.subTest(changed=name):
                if number:
                    shutil.rmtree(backup.backup_root(self.home))
                directory = self.interrupted((self.stopped_after_rename, self.stopped_before_unlink)[number])
                foreign = b"someone else's"
                (directory / name).write_bytes(zstd.compress(foreign) if name.endswith(".zst") else foreign)
                found = backup.newest_restorable([backup.backup_root(self.home)])
                self.assertIsNone(found.snapshot)
                self.assertIn("no copy of the other", dict(found.refused)[directory])

    def test_a_stopped_snapshot_of_a_newer_schema_still_stops_the_walk(self):
        older = self.snapshot()
        newer = self.snapshot(1)
        self.stopped_before_unlink(newer.directory)
        with patch.object(backup, "SCHEMA_VERSION", backup.SCHEMA_VERSION - 1):
            found = backup.newest_restorable([backup.backup_root(self.home)])
        self.assertIsNone(found.snapshot)
        self.assertEqual(found.newer[0], newer.directory, found.refused)
        self.assertTrue(older.directory.is_dir())

    # Class: a reader that takes a compressed copy without proving it is the
    # one its manifest names (review round 4, ruling #136139). `_unpack` is the
    # one door; these cover both ways a restore reaches it.

    def rows(self, database):
        """The runs a store holds a checkpoint of: each snapshot's copy has one more than the one before."""
        connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
        try:
            return {row[0] for row in connection.execute("SELECT key FROM state WHERE kind = 'checkpoint'")}
        finally:
            connection.close()

    def rewrite(self, directory, change):
        value = self.manifest(directory)
        change(value)
        (directory / backup.BACKUP_MANIFEST).write_text(json.dumps(value))

    def swap(self, older, newer):
        shutil.copy2(older / "sd.db.zst", newer / "sd.db.zst")

    def swap_and_relist(self, older, newer):
        """The manifest's entry follows the swap, so only the raw database's recorded digest still tells."""
        self.swap(older, newer)
        packed = newer / "sd.db.zst"
        self.rewrite(newer, lambda value: value["entries"].update({"sd.db.zst": digest(packed)})
                     or value.update(packed_size=packed.stat().st_size))

    def truncate(self, older, newer):
        packed = newer / "sd.db.zst"
        packed.write_bytes(packed.read_bytes()[:-20])

    def unlist(self, older, newer):
        self.rewrite(newer, lambda value: value["entries"].pop("sd.db.zst"))

    def unsize(self, older, newer):
        self.rewrite(newer, lambda value: value.update(packed_size=value.get("packed_size", 0) + 1))

    def undigest(self, older, newer):
        self.rewrite(newer, lambda value: value.pop("raw_sha256", None))

    def unname(self, older, newer):
        self.rewrite(newer, lambda value: value.pop("compressed"))

    UNPROVEN = ("swap", "swap_and_relist", "truncate", "unlist", "unsize", "undigest", "unname")

    def unproven(self, damage):
        """Two compressed snapshots under a raw newest one; `damage` unbinds the second from its manifest."""
        shutil.rmtree(backup.backup_root(self.home), ignore_errors=True)
        first, second, third = self.snapshot(), self.snapshot(1), self.snapshot(2)
        getattr(self, damage)(first.directory, second.directory)
        return first.directory, second.directory, third.directory

    def test_restore_of_a_directory_refuses_a_zst_its_manifest_does_not_prove(self):
        for damage in self.UNPROVEN:
            with self.subTest(damage=damage):
                _, second, _ = self.unproven(damage)
                live = self.rows(self.database)
                before = digest(self.database)
                with self.assertRaises(backup.BackupError):
                    backup.restore(second, home=self.home)
                self.assertEqual(digest(self.database), before)
                self.assertEqual(self.rows(self.database), live)

    def test_restore_newest_passes_over_a_zst_its_manifest_does_not_prove(self):
        for damage in self.UNPROVEN:
            with self.subTest(damage=damage):
                first, second, third = self.unproven(damage)
                wanted = self.manifest(first)["run_id"]
                (third / "sd.db").write_bytes(b"damaged")
                restored = backup.restore_newest([backup.backup_root(self.home)], home=self.home)
                self.assertEqual(restored.snapshot, first)
                self.assertIn(second, [path for path, _ in restored.refused])
                self.assertIn(wanted, self.rows(self.database))
                self.assertNotIn(self.manifest(second)["run_id"], self.rows(self.database))

    def test_a_zst_with_no_readable_manifest_is_refused_and_a_raw_file_is_taken(self):
        for text in (None, "{", "[]"):
            with self.subTest(manifest=text):
                first, _, third = self.unproven("unname")
                for directory in (first, third):
                    manifest = directory / backup.BACKUP_MANIFEST
                    manifest.unlink() if text is None else manifest.write_text(text)
                before = digest(self.database)
                with self.assertRaisesRegex(backup.BackupError, "sd.db.zst"):
                    backup.restore(first, home=self.home)
                self.assertEqual(digest(self.database), before)
                wanted = self.rows(third / "sd.db")
                backup.restore(third, home=self.home)
                self.assertEqual(self.rows(self.database), wanted)

    def test_restore_of_a_stopped_compression_takes_the_file_its_manifest_names(self):
        first = self.snapshot()
        self.stopped_before_unlink(first.directory)
        wanted = self.rows(first.directory / "sd.db")
        self.snapshot(1, keep=None)
        # A raw file the manifest no longer names, holding another database.
        shutil.copy2(self.database, first.directory / "sd.db")
        backup.restore(first.directory, home=self.home)
        self.assertEqual(self.rows(self.database), wanted)

    def test_a_python_without_zstd_refuses_the_compressed_copy_and_takes_the_raw_newest(self):
        first, third = self.snapshot(), self.snapshot(1)
        with patch.dict(sys.modules, {"compression": None}):
            with self.assertRaisesRegex(backup.BackupError, "compression.zstd"):
                backup.restore(first.directory, home=self.home)
            found = backup.newest_restorable([backup.backup_root(self.home)])
        self.assertEqual(found.snapshot, third.directory)
        self.assertIn("compression.zstd", dict(found.refused)[first.directory])

    # Class: a snapshot taken before `migrate` checked as a checkpointed one
    # (lead ruling, note #136385): every check `compress_older` and
    # `_settle_compression` run on it reads it `read_only`.

    def pre_migration(self):
        """A snapshot of a store one migration back, then the store migrated."""
        from sd_db.migrate import migrate

        from .test_backup import one_migration_back
        one_migration_back(self.database)
        old = self.snapshot()
        self.assertIs(self.manifest(old.directory)["checkpoint"], False)
        migrate(self.database, home=self.home)
        return old

    def test_a_valid_pre_migration_snapshot_stays_raw_and_quiet_on_two_nights(self):
        old = self.pre_migration()
        for day in (1, 2):
            night = self.snapshot(day)
            self.assertEqual(night.kept_raw, [], day)
            self.assertNotIn(old.directory, night.compressed)
        self.assertTrue((old.directory / "sd.db").is_file())
        self.assertFalse((old.directory / "sd.db.zst").exists())

    def test_a_corrupted_pre_migration_snapshot_is_reported_once_per_night(self):
        old = self.pre_migration()
        raw = old.directory / "sd.db"
        raw.write_bytes(raw.read_bytes()[:-4096])
        for day in (1, 2):
            reasons = [reason for reason in self.snapshot(day).kept_raw if old.directory.name in reason]
            self.assertEqual(len(reasons), 1, reasons)
        self.assertTrue(raw.is_file())

    def test_a_pre_migration_snapshot_with_a_stopped_twin_is_settled_quietly(self):
        from compression import zstd  # type: ignore[import-untyped,unused-ignore]
        old = self.pre_migration()
        raw = old.directory / "sd.db"
        (old.directory / "sd.db.zst").write_bytes(zstd.compress(raw.read_bytes()))
        night = self.snapshot(1)
        self.assertEqual(night.kept_raw, [])
        self.assertFalse((old.directory / "sd.db.zst").exists())
        self.assertTrue(raw.is_file())
