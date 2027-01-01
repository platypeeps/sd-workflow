"""Retention deletes only complete, unchanged backups with recorded ownership."""
import json
import os
import shutil
import subprocess
import sys
import unittest
from datetime import UTC, datetime, timedelta
from importlib import import_module
from unittest.mock import patch

from sd_db.errors import BackupError
from sd_db.jobs.backup import retention
from sd_db.testing.wire import hub_only

from . import support
from .test_backup import ENTRYPOINT, BackupCase

backup = import_module("sd_db.backup")

class Retention(BackupCase):
    def snapshot(self, day=0, **kwargs):
        return backup.run(home=self.home, when=datetime(2026, 1, 1, tzinfo=UTC) + timedelta(days=day), **kwargs)

    @hub_only
    def test_no_delete_mode_never_calls_rmtree(self):
        with patch.object(backup.shutil, "rmtree", side_effect=AssertionError("deletion reached")):
            first = self.snapshot()
            second = self.snapshot(1, keep=None)
            self.assertEqual(backup.prune(backup.backup_root(self.home), None), [])
        self.assertTrue(first.directory.exists())
        self.assertTrue(second.directory.exists())

    @hub_only
    def test_explicit_retention_removes_only_verified_owned_backups(self):
        snapshots = [self.snapshot(day) for day in range(3)]
        latest = self.snapshot(3, keep=2)
        self.assertEqual(latest.removed, [snapshot.directory for snapshot in snapshots[:2]])
        self.assertTrue(snapshots[2].directory.exists())
        self.assertTrue(latest.directory.exists())

    @hub_only
    def test_unrelated_and_unowned_dated_directories_are_preserved(self):
        owned = self.snapshot()
        root = backup.backup_root(self.home)
        protected = [root / name for name in ("personal", "worktrees", "2025-01-01", "2025-02-30")]
        for path in protected:
            path.mkdir()
            (path / "keep.txt").write_text("unowned data")
        self.assertEqual(backup.prune(root, 0), [owned.directory])
        for path in protected:
            self.assertEqual((path / "keep.txt").read_text(), "unowned data")

    @hub_only
    def test_runner_retention_and_dated_symlinks_are_preserved(self):
        owned = self.snapshot()
        root = backup.backup_root(self.home)
        target = self.home / "retained"
        target.mkdir()
        (target / "work").write_text("retained output")
        links = [root / "worktrees", root / "2025-01-01"]
        for path in links:
            path.symlink_to(target, target_is_directory=True)
        self.assertEqual(backup.prune(root, 0), [owned.directory])
        self.assertTrue(all(path.is_symlink() for path in links))
        self.assertEqual((target / "work").read_text(), "retained output")

    @hub_only
    def test_malformed_or_wrong_checkpoint_manifests_are_preserved(self):
        invalid = self.snapshot()
        (invalid.directory / backup.BACKUP_MANIFEST).write_text("not json")
        wrong_checkpoint = self.snapshot(1)
        path = wrong_checkpoint.directory / backup.BACKUP_MANIFEST
        manifest = json.loads(path.read_text())
        manifest["run_id"] = "0" * 32
        path.write_text(json.dumps(manifest))
        with patch.object(backup.shutil, "rmtree", side_effect=AssertionError("unowned deletion")):
            self.assertEqual(backup.prune(backup.backup_root(self.home), 0), [])
        self.assertTrue(invalid.directory.exists())
        self.assertTrue(wrong_checkpoint.directory.exists())

    @hub_only
    def test_changed_contents_and_added_empty_directories_are_preserved(self):
        changed = self.snapshot()
        with (changed.directory / "sd.db").open("ab") as stream:
            stream.write(b"changed")
        extended = self.snapshot(1)
        (extended.directory / "unrelated").mkdir()
        self.assertEqual(backup.prune(backup.backup_root(self.home), 0), [])

    @hub_only
    def test_moved_backup_cannot_claim_its_new_path(self):
        original = self.snapshot()
        moved = original.directory.with_name("2025-01-01")
        original.directory.rename(moved)
        self.assertEqual(backup.prune(backup.backup_root(self.home), 0), [])
        self.assertTrue(moved.exists())

    @hub_only
    def test_linked_manifest_or_internal_entry_blocks_deletion(self):
        linked = self.snapshot()
        manifest = linked.directory / backup.BACKUP_MANIFEST
        saved = self.home / "manifest.json"
        manifest.rename(saved)
        manifest.symlink_to(saved)
        internal = self.snapshot(1)
        (internal.directory / "external").symlink_to(self.home / "missing")
        self.assertEqual(backup.prune(backup.backup_root(self.home), 0), [])

    @hub_only
    def test_same_day_retention_sorts_numeric_suffixes(self):
        snapshots = [self.snapshot() for _ in range(12)]
        self.assertEqual(backup.prune(backup.backup_root(self.home), 2),
                         [snapshot.directory for snapshot in snapshots[:-2]])
        self.assertTrue(snapshots[-1].directory.exists())
        self.assertTrue(snapshots[-2].directory.exists())

    @hub_only
    def test_linked_root_refuses_numeric_retention(self):
        self.snapshot()
        link = self.home / "backup-link"
        link.symlink_to(backup.backup_root(self.home), target_is_directory=True)
        with self.assertRaises(BackupError):
            backup.prune(link, 0)

    def test_invalid_count_refuses_before_checkpoint(self):
        before = self.database.read_bytes()
        for value in (-1, True, "30"):
            with self.assertRaises(BackupError):
                self.snapshot(keep=value)
        self.assertEqual(self.database.read_bytes(), before)
        self.assertFalse(backup.backup_root(self.home).exists())

    def test_cli_forwards_explicit_no_delete_mode(self):
        result = subprocess.run([sys.executable, str(ENTRYPOINT), "db", "backup", "--keep", "all"],
                                env=support.isolated_lanes({**os.environ, "HOME": str(self.home), "PYTHON": sys.executable},
                                                           self.home.parent),
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("0 old snapshot(s) removed", result.stdout)
        root = backup.backup_root(self.home)
        self.assertEqual(len(list(root.glob("*/" + backup.BACKUP_MANIFEST))), 1)

    def test_cli_forwards_explicit_destination(self):
        destination = self.home / "external" / "sd-backups"
        result = subprocess.run(
            [sys.executable, str(ENTRYPOINT), "db", "backup", "--destination", str(destination)],
            env=support.isolated_lanes({**os.environ, "HOME": str(self.home), "PYTHON": sys.executable},
                                                           self.home.parent),
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(str(destination), result.stdout)
        self.assertFalse(backup.backup_root(self.home).exists())
        self.assertEqual(len(list(destination.glob("*/" + backup.BACKUP_MANIFEST))), 1)

    def test_cli_retention_parser_accepts_only_explicit_supported_values(self):
        self.assertIsNone(retention("all"))
        self.assertEqual(retention("30"), 30)
        import argparse
        # 0 is refused: the count includes the backup the run takes (sd:2599).
        for value in ("0", "-1", "yes", "", "٣٠", "3.0"):
            with self.assertRaises(argparse.ArgumentTypeError):
                retention(value)

    @hub_only
    def test_cli_forwards_explicit_numeric_retention(self):
        for day in range(3):
            self.snapshot(day)
        result = subprocess.run([sys.executable, str(ENTRYPOINT), "db", "backup", "--keep", "2"],
                                env=support.isolated_lanes({**os.environ, "HOME": str(self.home), "PYTHON": sys.executable},
                                                           self.home.parent),
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("2 old snapshot(s) removed", result.stdout)
        self.assertEqual(len(list(backup.backup_root(self.home).iterdir())), 2)

    @hub_only
    def test_a_count_prune_stopped_while_verifying_keeps_what_it_removed_before(self):
        # fleet sd:5543: every owned backup was verified before the first removal.
        snapshots = [self.snapshot(day) for day in range(3)]
        root = backup.backup_root(self.home)
        real = backup._owned_backup
        checked = []

        def bound(path, **kwargs):
            checked.append(path)
            if len(checked) == 3:
                raise KeyboardInterrupt  # the job's time bound, while the third backup is verified
            return real(path, **kwargs)

        with patch.object(backup, "_owned_backup", bound), self.assertRaises(KeyboardInterrupt):
            backup.prune(root, 1)

        self.assertFalse(snapshots[0].directory.exists())
        self.assertTrue(snapshots[1].directory.exists())
        self.assertTrue(snapshots[2].directory.exists())
        self.assertEqual([path for path in root.iterdir() if path.name.endswith(".removing")], [])
        self.assertEqual(backup.prune(root, 1), [snapshots[1].directory])

    @hub_only
    def test_a_count_prune_hashes_each_backup_once(self):
        snapshots = [self.snapshot(day) for day in range(3)]
        real = backup._retention_inventory
        hashed = []

        def counted(directory, **kwargs):
            hashed.append(directory)
            return real(directory, **kwargs)

        with patch.object(backup, "_retention_inventory", counted):
            self.assertEqual(backup.prune(backup.backup_root(self.home), 1),
                             [snapshot.directory for snapshot in snapshots[:2]])
        self.assertEqual(sorted(hashed), [snapshot.directory for snapshot in snapshots])

    @hub_only
    def test_changed_ownership_at_final_check_preserves_backup(self):
        snapshot = self.snapshot()
        real = backup._owned_backup

        def changed(path, **kwargs):
            identity = real(path, **kwargs)
            manifest = path / backup.BACKUP_MANIFEST
            manifest.write_bytes(manifest.read_bytes() + b"\n")  # between the check and the removal
            return identity

        with patch.object(backup, "_owned_backup", changed), \
                patch.object(backup.shutil, "rmtree", side_effect=AssertionError("deletion reached")):
            with self.assertRaisesRegex(BackupError, "changed before retention"):
                backup.prune(backup.backup_root(self.home), 0)
        self.assertTrue(snapshot.directory.exists())

    @hub_only
    def test_a_backup_replaced_while_it_is_hashed_stays(self):
        snapshot = self.snapshot()
        directory = snapshot.directory
        recopy = self.home / "recopy"
        real = backup._retention_inventory

        def replaced(path, **kwargs):
            inventory = real(path, **kwargs)
            shutil.copytree(directory, recopy, symlinks=True)
            (recopy / "added").write_bytes(b"never hashed")
            shutil.rmtree(directory)
            recopy.rename(directory)
            return inventory

        with patch.object(backup, "_retention_inventory", replaced):
            self.assertEqual(backup.prune(backup.backup_root(self.home), 0), [])
        self.assertEqual((directory / "added").read_bytes(), b"never hashed")


class SameDayNames(BackupCase):
    """A same-day name that retention freed never makes the newest backup the oldest (sd:16742)."""

    DAY = datetime(2026, 1, 1, tzinfo=UTC)

    def take(self, minutes, **kwargs):
        return backup.run(home=self.home, when=self.DAY + timedelta(minutes=minutes), **kwargs)

    def reused(self):
        """A root an older build left: the bare name freed, then taken again by the newest run."""
        first, *rest = [self.take(minute) for minute in range(3)]
        shutil.rmtree(first.directory)
        with patch.object(backup, "_dated_directory", lambda root, when: first.directory):
            return [*rest, self.take(3)]

    @hub_only
    def test_28_runs_in_a_day_each_keep_their_own_backup_and_the_latest_restores(self):
        taken = []
        for minute in range(28):
            taken.append(self.take(minute, keep=24))
            self.assertTrue(taken[-1].directory.is_dir(), f"run {minute + 1}: {taken[-1].directory.name}")
        root = backup.backup_root(self.home)
        self.assertEqual({path: backup._taken_at(path) for path in root.iterdir()},
                         {taken[minute].directory: self.DAY + timedelta(minutes=minute) for minute in range(4, 28)})
        newest = backup.restore_newest([root], home=self.home)
        self.assertEqual((newest.snapshot, newest.taken_at),
                         (taken[-1].directory, self.DAY + timedelta(minutes=27)))

    @hub_only
    def test_a_name_goes_past_the_day_s_highest_across_gaps_and_the_next_day_starts_bare(self):
        root = backup.backup_root(self.home)
        for name in ("2026-01-01.2", "2026-01-01.10", "2026-01-01.notes", "2025-12-31.40"):
            (root / name).mkdir(parents=True)
        (root / "2026-01-01.11").symlink_to(self.home / "missing")
        self.assertEqual(self.take(0).directory.name, "2026-01-01.12")
        self.assertEqual(self.take(24 * 60).directory.name, "2026-01-02")

    @hub_only
    def test_a_count_prune_orders_by_checkpoint_where_a_name_was_reused(self):
        older, newer, newest = self.reused()
        self.assertEqual(newest.directory.name, "2026-01-01")
        self.assertEqual(backup.prune(backup.backup_root(self.home), 1), [older.directory, newer.directory])
        self.assertTrue(newest.directory.is_dir())

    @hub_only
    def test_a_clock_set_back_does_not_remove_the_backup_the_run_took(self):
        ahead = [self.take(minute) for minute in (60, 61)]
        latest = self.take(0, keep=2)
        self.assertEqual(latest.removed, [ahead[0].directory])
        self.assertTrue(latest.directory.is_dir())

    @hub_only
    def test_a_backup_replaced_after_it_was_dated_stays(self):
        older, newer, newest = self.reused()
        real = backup._taken_at

        def replaced(path):
            taken = real(path)
            if path == older.directory:
                recopy = self.home / "recopy"
                shutil.copytree(path, recopy)
                shutil.rmtree(path)
                recopy.rename(path)
            return taken

        with patch.object(backup, "_taken_at", replaced):
            self.assertEqual(backup.prune(backup.backup_root(self.home), 1), [newer.directory])
        self.assertTrue(older.directory.is_dir())
        self.assertTrue(newest.directory.is_dir())

    @hub_only
    def test_a_run_whose_directory_is_gone_reports_no_backup(self):
        def emptied(root, newest):
            shutil.rmtree(newest)
            return [], []

        with patch.object(backup, "compress_older", emptied), self.assertRaisesRegex(BackupError, "is gone"):
            self.take(0)


if __name__ == "__main__":
    unittest.main()
