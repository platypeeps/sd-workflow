"""The nightly row prune: criterion 22's retention clauses.

Seeded rows past every retention age and a backup that passed; the counts
removed match the seeded excess and a `report` row carries them; with the
backup failed the prune refuses and removes nothing; an `exec` note past
ninety days survives marked `output expired` with its file gone and the
palette's read says so; a fourteen-month `cost` row on a `blocked`
build with a spent budget survives with the ledger intact; a clean run
report that sat in `planning` for a week is settled `done` by retention, and
an attention report or one with an open followup is not, however old.

Ages are seeded by backdating the rows and handing the prune its `now`;
nothing sleeps.
"""

import hashlib
import importlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

from sd_db import (
    reads,
    reporting,
    retention,
    runner,
    runner_exec,
    runner_journal,
    ship,
    workflow,
)
from sd_db.backup import Snapshot, passed, run
from sd_db.database import connect, transaction
from sd_db.migrate import initialise
from sd_db.retention import (
    CLEAN_REPORT_AGE,
    EXEC_OUTPUT_AGE,
    JOB,
    OUTPUT_EXPIRED,
    RETENTION,
    RetentionRefused,
    prune,
    settle_clean_reports,
)
from sd_db.testing import Stubs
from sd_db.testing.wire import hub_only
from sd_db.writes import (
    add_note,
    create_build,
    create_item,
    park,
    record_cost,
    record_state,
    resolve_note,
    transition,
    upsert_repo,
)

from . import support

PACKAGE_ROOT = support.LIB
ENTRYPOINT = support.SD

NOW = datetime(2026, 9, 12, 2, 10, tzinfo=UTC)


def ago(**delta) -> str:
    return (NOW - timedelta(**delta)).isoformat(timespec="seconds")


#: What may stand against a cited file name: nothing beside it may hide the citation (review of build/sd-3758).
GLUED = {"ansi": "\x1b[32m{}\x1b[0m", "ansi as json": "\\u001b[32m{}\\u001b[0m", "ansi as shell": "\\033[1;31m{}\\033[0m",
         "percent": "a%2F{}%20b", "letter before": "Z{}", "letter after": "{}Z", "digit before": "7{}",
         "underscores": "__{}__"}


class PruneCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "home"
        self.state = self.home / ".local/share/sd"
        self.state.mkdir(parents=True)
        initialise(home=self.home)
        self.db = connect(home=self.home)
        self.addCleanup(self.db.close)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        upsert_repo(self.db, str(self.repo), remote="https://example.invalid/repo.git")
        self.item = create_item(self.db, kind="task", title="Fixture", repo=str(self.repo), branch="item/one", status="ready")

    # -- seeds ---------------------------------------------------------------

    def heartbeats(self, key, count):
        """`count` ticks under one key, oldest first; the newest carries `count - 1`."""
        for tick in range(count):
            record_state(self.db, "heartbeat", key=key, body={"tick": tick}, timestamp=ago(hours=count - tick))

    def exec_note(self, *, days):
        """A palette command that really ran, then aged `days`: note, log and receipt."""
        program = self.root / f"command-{days}"
        program.write_text("#!/bin/sh\necho fixture output\nexit 3\n")
        program.chmod(0o755)
        catalog = self.root / f"commands-{days}.yaml"
        entry = {"argv": [str(program), "{item}"], "screens": ["item"], "mutates": False,
                 "scope": "worktree", "placeholders": {"item": "item"}}
        catalog.write_text("version: 1\ncommands:\n  inspect: " + json.dumps(entry) + "\n")
        prepared = runner_exec.prepare(
            self.db, self.item, "inspect", {"item": self.item},
            expected_revision=workflow.item_state(self.db, self.item)["revision"],
            expected_catalog=runner_exec.catalog(path=catalog)["sha256"], path=catalog, who="operator")["execution"]
        result = runner_exec.execute_immediate(self.db, prepared["note"], home=self.home)
        self.assertEqual(result["exit_code"], 3)
        self.db.execute("UPDATE note SET timestamp=?, started=?, ended=? WHERE id=?",
                        (ago(days=days), ago(days=days), ago(days=days), prepared["note"]))
        self.db.commit()
        return prepared["note"], Path(prepared["output_path"])

    def old_cost(self):
        """A `blocked` build whose one-dollar budget one fourteen-month-old call spent."""
        build = create_build(self.db, role="author", status="blocked", item=self.item, budget_usd=1.0)
        row = record_cost(self.db, source="run", build=build, usd=1.0, provider=None, call_id="call:old")
        self.db.execute("UPDATE cost SET timestamp=? WHERE id=?", (ago(days=14 * 30), row))
        self.db.commit()
        return build, row

    def kept_worktree(self):
        """A released run whose clone was kept, fifteen days old."""
        other = create_item(self.db, kind="task", title="Kept", repo=str(self.repo), branch="item/kept", status="ready")
        ident = runner.enqueue(self.db, [other], who="operator")[0]["id"]
        claimed = runner.claim(self.db, ident, owner="fixture", work_root=self.root / "work", retention_root=self.root / "retained")["run"]
        retained = Path(claimed["retained_path"])
        retained.mkdir(parents=True, exist_ok=True)
        (retained / "WORK").write_text("uncommitted\n")
        self.db.execute("UPDATE runner_run SET created_at=?, updated_at=?, released_at=? WHERE id=?",
                        (ago(days=15), ago(days=15), ago(days=15), claimed["id"]))
        self.db.commit()
        # The backup refuses runner rows without their durable journal.
        record = dict(self.db.execute("SELECT * FROM runner_run WHERE id=?", (claimed["id"],)).fetchone())
        runner_journal.persist(self.state / "sd.db", record)
        return claimed["id"], retained

    def report(self, *, days, attention=False, job="fixture-job"):
        """A cron report `ingest` opened as `planning`, then aged `days`."""
        ended = ago(days=days)
        state = reporting.ingest(self.db, job=job, run_id=f"{job}-{days}-{attention}", started=ended, ended=ended,
                                 exit_code=1 if attention else 0, text="fixture run\n",
                                 source_path=str(self.root / "log"), attention=attention)
        self.db.execute("UPDATE item SET created_at=? WHERE id=?", (ended, state["item"]["id"]))
        self.db.commit()
        return state["item"]["id"]

    def status_of(self, item):
        return self.db.execute("SELECT status FROM item WHERE id=?", (item,)).fetchone()[0]

    def backup(self):
        return run(home=self.home, when=NOW)

    def heartbeat_rows(self):
        return self.db.execute("SELECT key, body FROM state WHERE kind='heartbeat' ORDER BY key, id").fetchall()


@hub_only
class TheSeededExcess(PruneCase):
    def test_the_counts_removed_match_the_excess_and_the_report_row_carries_them(self):
        self.heartbeats("tracker-sync:github", 6)
        self.heartbeats("contribution-sync:github", 2)
        runner.heartbeat(self.db, {"ok": True})
        old_note, old_log = self.exec_note(days=91)
        young_note, young_log = self.exec_note(days=10)
        build, cost = self.old_cost()
        run_id, retained = self.kept_worktree()
        snapshot = self.backup()

        pruned = prune(self.db, snapshot, now=NOW)

        self.assertEqual(pruned.counts, {"exec_outputs": 1, "heartbeats": 6, "checkpoints": 0, "clean_reports": 0, "parked": 0, "build_logs": 0,
                         "journals": 0, "lane_logs": 0, "skill_uses": 0, "rows": 0})
        self.assertFalse(old_log.exists())
        self.assertFalse(old_log.with_suffix(".receipt.json").exists())
        self.assertTrue(young_log.exists())
        rows = self.heartbeat_rows()
        self.assertEqual([(row["key"], json.loads(row["body"])) for row in rows],
                         [("contribution-sync:github", {"tick": 1}), ("runner", {"ok": True}),
                          ("tracker-sync:github", {"tick": 5})])
        # Never pruned: the cost row and both exec notes.
        self.assertEqual(self.db.execute("SELECT count(*) FROM cost").fetchone()[0], 1)
        self.assertEqual(self.db.execute("SELECT count(*) FROM note WHERE kind='exec'").fetchone()[0], 2)
        # The kept worktree is the runner's business, and it is still there.
        self.assertTrue((retained / "WORK").is_file())
        self.assertEqual(self.db.execute("SELECT retained_path FROM runner_run WHERE id=?", (run_id,)).fetchone()[0], str(retained))

        report = self.db.execute("SELECT * FROM item WHERE id=?", (pruned.report,)).fetchone()
        self.assertEqual(report["kind"], "report")
        self.assertEqual(report["external_id"], f"{JOB}:{snapshot.run_id}")
        provenance = json.loads(report["fields"])["report"]
        self.assertEqual(provenance["removed"], {"exec_outputs": 1, "heartbeats": 6, "checkpoints": 0, "clean_reports": 0, "parked": 0, "build_logs": 0,
                         "journals": 0, "lane_logs": 0, "skill_uses": 0, "rows": 0})
        self.assertEqual(provenance["source_path"], str(snapshot.directory))
        self.assertIn(report["id"], [row["id"] for row in reporting.reports(self.db)])
        self.assertIn("1 exec output(s) expired, 6 stale heartbeat row(s) removed, 0 superseded checkpoint row(s) removed, 0 clean report(s) settled",
                      json.loads(report["body"])["text"])

    def test_a_second_night_finds_nothing_more_to_take_and_the_next_backup_still_passes(self):
        self.heartbeats("tracker-sync:github", 3)
        self.exec_note(days=100)
        prune(self.db, self.backup(), now=NOW)
        # The expired note has no file now; the next backup's evidence check must know why.
        later = run(home=self.home, when=NOW + timedelta(days=1))
        self.assertEqual(prune(self.db, later, now=NOW + timedelta(days=1)).counts,
                         {"exec_outputs": 0, "heartbeats": 0, "checkpoints": 0, "clean_reports": 0, "parked": 0, "build_logs": 0,
                         "journals": 0, "lane_logs": 0, "skill_uses": 0, "rows": 0})


@hub_only
class TheRefusal(PruneCase):
    def seed(self):
        self.heartbeats("tracker-sync:github", 4)
        note, log = self.exec_note(days=120)
        return note, log

    def untouched(self, log):
        self.assertTrue(log.is_file())
        self.assertEqual(len(self.heartbeat_rows()), 4)
        self.assertEqual(self.db.execute("SELECT count(*) FROM item WHERE kind='report'").fetchone()[0], 0)

    def test_no_backup_means_no_prune(self):
        _, log = self.seed()
        for backup in (None, "tonight", Snapshot(directory=self.root / "absent", run_id="0" * 32)):
            with self.subTest(backup=backup), self.assertRaisesRegex(RetentionRefused, "did not pass"):
                prune(self.db, backup, now=NOW)
        self.untouched(log)

    def test_a_backup_that_changed_after_it_passed_is_not_a_passed_backup(self):
        _, log = self.seed()
        snapshot = self.backup()
        self.assertTrue(passed(self.db, snapshot))
        (snapshot.directory / "sd.db").write_bytes(b"truncated")
        self.assertFalse(passed(self.db, snapshot))
        with self.assertRaisesRegex(RetentionRefused, "did not pass"):
            prune(self.db, snapshot, now=NOW)
        self.untouched(log)

    def test_another_database_s_backup_does_not_admit_this_one(self):
        _, log = self.seed()
        elsewhere = self.root / "elsewhere"
        (elsewhere / ".local/share/sd").mkdir(parents=True)
        initialise(home=elsewhere)
        foreign = run(home=elsewhere, when=NOW)
        self.assertFalse(passed(self.db, foreign))
        with self.assertRaisesRegex(RetentionRefused, "did not pass"):
            prune(self.db, foreign, now=NOW)
        self.untouched(log)

    def test_a_second_prune_against_one_backup_is_refused_before_anything_is_removed(self):
        """The report is the prune's last write, and `ingest` refuses a
        second one for the same run id with different evidence. So a second
        prune against the same snapshot expired outputs, compacted heartbeats
        and settled reports in three committed transactions, and only then
        failed -- every one of them irreversible, none of them reported."""
        snapshot = self.backup()
        prune(self.db, snapshot, now=NOW)
        # New stale rows since, so the second run's counts would differ.
        self.heartbeats("tracker-sync:github", 4)
        _, log = self.exec_note(days=120)
        with self.assertRaisesRegex(RetentionRefused, "already has its prune report"):
            prune(self.db, snapshot, now=NOW)
        self.assertTrue(log.is_file())
        self.assertEqual(len([row for row in self.heartbeat_rows() if row["key"] == "tracker-sync:github"]), 4)
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM item WHERE source='cron-report' AND external_id=?",
            (f"{JOB}:{snapshot.run_id}",)).fetchone()[0], 1)

    def test_an_executions_directory_replaced_by_a_symlink_is_refused(self):
        """`_output_files` compared the note's parent with `<db>/executions`
        as text, and `_unlink` rejects a symlinked file but never looked at
        the directory above it. A replaced `executions` directory therefore
        passed, and the prune deleted through the link into wherever it led.
        """
        _, log = self.seed()
        # The backup first: its own evidence capture refuses a linked
        # directory, and what is under test is the prune's check, not that one.
        snapshot = self.backup()
        executions = log.parent
        self.assertEqual(executions, self.state / "executions")
        elsewhere = self.root / "somewhere-else"
        executions.rename(elsewhere)
        executions.symlink_to(elsewhere, target_is_directory=True)
        target = elsewhere / log.name
        self.assertTrue(target.is_file())
        with self.assertRaisesRegex(RetentionRefused, "outside the executions directory"):
            prune(self.db, snapshot, now=NOW)
        self.assertTrue(target.is_file())

    def test_the_job_with_a_failed_backup_exits_one_and_prunes_nothing(self):
        _, log = self.seed()
        stubs = Stubs(self.root / "stubs", names=("local-notify",))
        shutil.copy2(stubs.bin / "local-notify", stubs.bin / "notify")
        backups = self.home / "Documents/sd-backups"
        backups.mkdir(parents=True)
        backups.chmod(0o500)
        self.addCleanup(backups.chmod, 0o700)
        environment = stubs.environment(base=dict(os.environ))
        environment.update({"HOME": str(self.home), "PYTHON": sys.executable})
        environment.pop("SD_NOTIFY", None)
        completed = subprocess.run([sys.executable, str(ENTRYPOINT), "db", "backup"], capture_output=True, text=True,
                                   input="", env=environment, check=False)
        self.assertEqual(completed.returncode, 1, completed.stdout + completed.stderr)
        self.assertNotIn("pruned:", completed.stdout + completed.stderr)
        self.untouched(log)


class TheJob(PruneCase):
    def test_the_backup_verb_prunes_after_it_passed_and_prints_the_counts(self):
        self.heartbeats("tracker-sync:github", 3)
        stubs = Stubs(self.root / "stubs", names=("local-notify",))
        shutil.copy2(stubs.bin / "local-notify", stubs.bin / "notify")
        environment = stubs.environment(base=dict(os.environ))
        environment = support.isolated_lanes(environment, self.root)
        environment.update({"HOME": str(self.home), "PYTHON": sys.executable})
        completed = subprocess.run([sys.executable, str(ENTRYPOINT), "db", "backup"], capture_output=True, text=True,
                                   input="", env=environment, check=False)
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertIn("pruned: 0 exec output(s) expired, 2 stale heartbeat row(s) removed, "
                      "0 superseded checkpoint row(s) removed, 0 clean report(s) settled, 0 untouched item(s) parked, 0 old build log file(s) removed, 0 old lane log(s) removed, 0 old runner journal file(s) rewritten, 0 path skill use row(s) removed, 0 aged row(s) removed (report #", completed.stdout)
        self.assertEqual(stubs.calls("notify"), [])
        self.assertEqual(len(self.heartbeat_rows()), 1)
        self.assertEqual(self.db.execute("SELECT count(*) FROM item WHERE kind='report' AND source='cron-report'").fetchone()[0], 1)


class TheExecNote(PruneCase):
    @hub_only
    def test_it_survives_marked_output_expired_and_the_palette_says_so(self):
        note, log = self.exec_note(days=91)
        before = dict(self.db.execute("SELECT * FROM note WHERE id=?", (note,)).fetchone())
        descriptor = json.loads(before["body"])
        self.assertTrue(log.is_file())

        pruned = prune(self.db, self.backup(), now=NOW)

        self.assertEqual(pruned.exec_outputs, 1)
        after = dict(self.db.execute("SELECT * FROM note WHERE id=?", (note,)).fetchone())
        self.assertFalse(log.exists())
        for column in ("id", "item", "kind", "started", "ended", "exit_code", "output_path", "session"):
            self.assertEqual(after[column], before[column], column)
        self.assertEqual(after["exit_code"], 3)
        marked = json.loads(after["body"])
        self.assertEqual(marked.pop(OUTPUT_EXPIRED), NOW.isoformat(timespec="seconds"))
        self.assertEqual(marked, descriptor, "entry, arguments and everything else are as recorded")
        self.assertEqual(marked["command"], "inspect")
        self.assertEqual(marked["argv"][1], str(self.item))

        # The read the dashboard's /api/activity/executions route and the palette's history share.
        read = runner_exec.read_execution(self.db, note)
        self.assertEqual(read["state"], "output expired")
        self.assertEqual(read["output_expired"], NOW.isoformat(timespec="seconds"))
        self.assertEqual(read["output"], "")
        self.assertEqual(read["exit_code"], 3)
        # The command log on the Operations screen.
        listed = [row for row in runner_exec.executions(self.db) if row["id"] == note]
        self.assertEqual(listed[0]["output_expired"], NOW.isoformat(timespec="seconds"))
        self.assertEqual(listed[0]["command"], "inspect")
        # Never run again: the marked descriptor is not a valid one to execute.
        with self.assertRaises(workflow.WorkflowError):
            runner_exec.verify_descriptor(marked | {OUTPUT_EXPIRED: read["output_expired"]})
        with self.assertRaisesRegex(workflow.WorkflowError, "already ended"):
            runner_exec.execute_immediate(self.db, note, home=self.home)

    @hub_only
    def test_a_note_one_day_inside_ninety_keeps_its_output(self):
        note, log = self.exec_note(days=89)
        self.assertEqual(prune(self.db, self.backup(), now=NOW).exec_outputs, 0)
        self.assertTrue(log.is_file())
        self.assertEqual(runner_exec.read_execution(self.db, note)["output"], "fixture output\n")
        self.assertIsNone(runner_exec.read_execution(self.db, note)["output_expired"])

    @hub_only
    def test_an_unfinished_note_is_never_aged(self):
        """`reconcile` needs the file to decide what happened; retention is not the judge."""
        note, log = self.exec_note(days=200)
        self.db.execute("UPDATE note SET ended=NULL, exit_code=NULL WHERE id=?", (note,))
        self.db.commit()
        self.assertEqual(prune(self.db, self.backup(), now=NOW).exec_outputs, 0)
        self.assertTrue(log.is_file())

    def test_the_age_is_the_table_s(self):
        self.assertEqual(EXEC_OUTPUT_AGE, timedelta(days=90))


class TheCleanReport(PruneCase):
    """`ingest` opens every report as `planning`; nothing but a person moved a clean one."""

    def test_a_clean_report_older_than_seven_days_is_settled_done_by_retention(self):
        item = self.report(days=8)
        self.assertEqual(self.status_of(item), "planning")
        self.assertEqual(settle_clean_reports(self.db, now=NOW), 1)
        self.assertEqual(self.status_of(item), "done")
        notes = [note["body"] for note in workflow.item_state(self.db, item)["notes"] if note["kind"] == "status_change"]
        self.assertEqual(notes[-1], f"planning -> done by {RETENTION}")
        # Settled, not removed: the row and its evidence are still there.
        self.assertIsNotNone(self.db.execute("SELECT id FROM item WHERE id=? AND kind='report'", (item,)).fetchone())
        # A second pass finds nothing to settle.
        self.assertEqual(settle_clean_reports(self.db, now=NOW), 0)

    def test_a_clean_report_six_days_old_waits(self):
        item = self.report(days=6)
        self.assertEqual(settle_clean_reports(self.db, now=NOW), 0)
        self.assertEqual(self.status_of(item), "planning")

    def test_an_attention_report_is_never_settled_however_old(self):
        item = self.report(days=40, attention=True)
        self.assertEqual(settle_clean_reports(self.db, now=NOW), 0)
        self.assertEqual(self.status_of(item), "planning")

    def test_a_clean_report_with_an_open_followup_waits_for_the_person(self):
        item = self.report(days=30)
        followup = add_note(self.db, item, "action", "look at this", session="user")
        self.assertEqual(settle_clean_reports(self.db, now=NOW), 0)
        self.assertEqual(self.status_of(item), "planning")
        # Resolved, the followup no longer holds it.
        resolve_note(self.db, followup)
        self.assertEqual(settle_clean_reports(self.db, now=NOW), 1)
        self.assertEqual(self.status_of(item), "done")

    def test_a_report_that_never_said_whether_it_needed_attention_is_left_alone(self):
        """Absent is not false: a row with no `attention` key never said it was clean."""
        unknown = self.report(days=30)
        self.db.execute("UPDATE item SET fields=json_remove(fields, '$.attention') WHERE id=?", (unknown,))
        self.db.commit()
        self.assertIsNone(self.db.execute("SELECT json_extract(fields, '$.attention') FROM item WHERE id=?",
                                          (unknown,)).fetchone()[0])
        # `IS NOT 1` would read this NULL as clean and settle it; `= 0` does not.
        self.assertEqual(settle_clean_reports(self.db, now=NOW), 0)
        self.assertEqual(self.status_of(unknown), "planning")
        # The same row with the key back, false, is what the sweep settles.
        self.db.execute("UPDATE item SET fields=json_set(fields, '$.attention', json('false')) WHERE id=?", (unknown,))
        self.db.commit()
        self.assertEqual(settle_clean_reports(self.db, now=NOW), 1)
        self.assertEqual(self.status_of(unknown), "done")

    def test_a_followup_landing_as_the_sweep_takes_its_lock_is_seen(self):
        """The candidate read runs under the write lock, not before it.

        Another connection files a followup on the report the instant the
        sweep opens its transaction. A read taken before the transaction
        would already hold the row and settle over the followup; the read
        inside it sees the followup and leaves the row alone.
        """
        item = self.report(days=30)
        other = connect(home=self.home)
        self.addCleanup(other.close)
        real = retention.transaction

        @contextmanager
        def followup_lands_first(connection):
            if not connection.in_transaction:
                add_note(other, item, "action", "one more thing", session="user")
            with real(connection) as inner:
                yield inner

        with mock.patch.object(retention, "transaction", followup_lands_first):
            self.assertEqual(settle_clean_reports(self.db, now=NOW), 0)
        self.assertEqual(self.status_of(item), "planning")

    @hub_only
    def test_the_prune_settles_them_and_its_report_row_counts_them(self):
        old = self.report(days=9, job="job-a")
        young = self.report(days=2, job="job-b")
        flagged = self.report(days=20, attention=True, job="job-c")
        snapshot = self.backup()

        pruned = prune(self.db, snapshot, now=NOW)

        self.assertEqual(pruned.clean_reports, 1)
        self.assertEqual(pruned.counts, {"exec_outputs": 0, "heartbeats": 0, "checkpoints": 0, "clean_reports": 1, "parked": 0, "build_logs": 0,
                         "journals": 0, "lane_logs": 0, "skill_uses": 0, "rows": 0})
        self.assertEqual([self.status_of(item) for item in (old, young, flagged)], ["done", "planning", "planning"])
        report = self.db.execute("SELECT * FROM item WHERE id=?", (pruned.report,)).fetchone()
        self.assertEqual(json.loads(report["fields"])["report"]["removed"]["clean_reports"], 1)
        self.assertIn("1 clean report(s) settled", json.loads(report["body"])["text"])
        # The prune's own report is clean and opened tonight, so it waits its week too.
        self.assertEqual(report["status"], "planning")
        self.assertEqual(str(pruned), "0 exec output(s) expired, 0 stale heartbeat row(s) removed, 0 superseded checkpoint row(s) removed, 1 clean report(s) settled, "
                                      "0 untouched item(s) parked, 0 old build log file(s) removed, "
                                      "0 old lane log(s) removed, 0 old runner journal file(s) rewritten, 0 path skill use row(s) removed, 0 aged row(s) removed")

    def test_the_age_is_the_table_s(self):
        self.assertEqual(CLEAN_REPORT_AGE, timedelta(days=7))


class AnUnreadableReport(PruneCase):
    """A `planning` report whose `fields` is not JSON (sd:755).

    Before the guard, `json_extract` on it failed the settle's whole read, so
    one bad row stopped the nightly prune. Now it is not settled, and the
    prune report names it with attention, in a bounded list.
    """

    def unreadable(self, count=1, *, first_id=None):
        """`count` reports whose `fields` is the text `{not json`, eight days old.

        `first_id` raises the id floor, so the ids have as many digits as a
        live store's and the uncapped id list is as long as it would be there.
        """
        if first_id is not None:
            self.db.execute("INSERT INTO item (id, kind, title, status, created_at, updated_at)"
                            " VALUES (?, 'task', 'id floor', 'done', ?, ?)", (first_id - 1, ago(days=8), ago(days=8)))
        with transaction(self.db):
            items = [create_item(self.db, kind="report", title="broken: run report", fields={"attention": False},
                                 created_at=ago(days=8)) for _ in range(count)]
            self.db.execute(f"UPDATE item SET fields='{{not json' WHERE id IN ({','.join('?' * len(items))})", items)
        return items

    def prune_report(self):
        pruned = prune(self.db, self.backup(), now=NOW)
        row = self.db.execute("SELECT * FROM item WHERE id=?", (pruned.report,)).fetchone()
        return pruned, json.loads(row["fields"]), json.loads(row["body"])["text"], row

    def unreadable_line(self, text):
        return next(line for line in text.splitlines() if "unreadable fields" in line)

    def test_the_settle_skips_it_and_still_settles_the_clean_report(self):
        broken, = self.unreadable()
        clean = self.report(days=8)
        self.assertEqual(settle_clean_reports(self.db, now=NOW), 1)
        self.assertEqual((self.status_of(broken), self.status_of(clean)), ("planning", "done"))

    @hub_only
    def test_the_prune_names_it_and_asks_for_a_person(self):
        broken, = self.unreadable()
        clean = self.report(days=8)
        pruned, fields, text, row = self.prune_report()
        self.assertEqual(pruned.clean_reports, 1)
        self.assertEqual((self.status_of(broken), self.status_of(clean)), ("planning", "done"))
        self.assertIs(fields["attention"], True)
        followups = [note for note in workflow.item_state(self.db, row["id"])["notes"]
                     if note["kind"] == "action" and not note["resolved_at"]]
        self.assertEqual(len(followups), 1)
        line = f"1 report(s) in planning have unreadable fields: fleet sd:{broken}"
        self.assertIn(line + "\n", text)
        self.assertEqual(fields["report"]["attention_basis"], f"backup {fields['report']['run_id']}: {line}")

    @hub_only
    def test_absent_empty_and_malformed_fields_are_one_case_named_for_a_person(self):
        """sd:873. One meaning for a `fields` that cannot say the report is
        clean, whatever shape the column holds: NULL, the empty string, or
        text that is not JSON. `json_valid(NULL)` is NULL, not false, so `NOT
        json_valid` alone would miss the first; `json_valid('')` is 0. The
        same three inputs are pinned at the bulk clean
        (`test_report_bulk_acknowledge`), the backlog (`test_reads`) and the
        page (`local-project-dashboard`), so the predicate cannot drift at
        one site and stay green at the rest.
        """
        for value in (None, "", "{not json"):
            with self.subTest(fields=value):
                self.setUp()
                broken, = self.unreadable()
                self.db.execute("UPDATE item SET fields=? WHERE id=?", (value, broken))
                self.db.commit()
                self.assertEqual(settle_clean_reports(self.db, now=NOW), 0)
                _, fields, text, _ = self.prune_report()
                self.assertEqual(self.status_of(broken), "planning")
                self.assertIs(fields["attention"], True)
                line = f"1 report(s) in planning have unreadable fields: fleet sd:{broken}"
                self.assertIn(line + "\n", text)

    @hub_only
    def test_with_none_the_prune_report_is_the_one_it_always_was(self):
        """The values the prune writes for this fixture, spelled out; sd:3007 added the park count."""
        clean = self.report(days=8)
        snapshot = self.backup()
        pruned = prune(self.db, snapshot, now=NOW)
        row = self.db.execute("SELECT * FROM item WHERE id=?", (pruned.report,)).fetchone()
        text = (f"sd db prune after backup {snapshot.directory.name} ({snapshot.run_id}): 0 exec output(s) expired, "
                f"0 stale heartbeat row(s) removed, 0 superseded checkpoint row(s) removed, 1 clean report(s) settled, 0 untouched item(s) parked, 0 old build log file(s) removed, 0 old lane log(s) removed, 0 old runner journal file(s) rewritten, 0 path skill use row(s) removed, 0 aged row(s) removed; "
                f"cost rows and exec notes are never pruned.\n")
        stamp = NOW.isoformat(timespec="seconds")
        self.assertEqual(json.loads(row["body"])["text"], text)
        self.assertEqual(json.loads(row["fields"]), {"attention": False, "report": {
            "job": JOB, "run_id": snapshot.run_id, "started": stamp, "ended": stamp, "exit_code": 0,
            "source_path": str(snapshot.directory), "truncated": False,
            "text_sha256": hashlib.sha256(text.encode()).hexdigest(), "attention_basis": "explicit report",
            "removed": {"exec_outputs": 0, "heartbeats": 0, "checkpoints": 0, "clean_reports": 1, "parked": 0, "build_logs": 0,
                         "journals": 0, "lane_logs": 0, "skill_uses": 0, "rows": 0}}})
        self.assertEqual(row["title"], f"{JOB}: run report")
        self.assertEqual(self.status_of(clean), "done")

    @hub_only
    def test_three_hundred_are_all_named_in_the_text_and_twenty_in_the_basis(self):
        broken = self.unreadable(300, first_id=10000)
        _, fields, text, _ = self.prune_report()
        self.assertIs(fields["attention"], True)
        basis = fields["report"]["attention_basis"]
        self.assertEqual([int(item) for item in re.findall(r"fleet sd:(\d+)", basis)], broken[:20])
        self.assertTrue(basis.endswith(" and 280 more"), basis)
        self.assertLessEqual(len(basis), 2000)
        line = self.unreadable_line(text)
        self.assertEqual([int(item) for item in re.findall(r"fleet sd:(\d+)", line)], broken)
        self.assertNotIn("more", line)

    @hub_only
    def test_the_basis_says_more_only_past_twenty(self):
        self.unreadable(20)
        _, fields, _, _ = self.prune_report()
        basis = fields["report"]["attention_basis"]
        self.assertEqual(len(re.findall(r"fleet sd:\d+", basis)), 20)
        self.assertNotIn("more", basis)
        self.unreadable(1)
        later = NOW + timedelta(days=1)
        pruned = prune(self.db, run(home=self.home, when=later), now=later)
        basis = json.loads(self.db.execute("SELECT fields FROM item WHERE id=?",
                                           (pruned.report,)).fetchone()[0])["report"]["attention_basis"]
        self.assertEqual(len(re.findall(r"fleet sd:\d+", basis)), 20)
        self.assertTrue(basis.endswith(" and 1 more"), basis)

    @hub_only
    def test_the_text_names_a_thousand_and_says_how_many_more(self):
        broken = self.unreadable(1001, first_id=10000)
        _, _, text, _ = self.prune_report()
        line = self.unreadable_line(text)
        self.assertTrue(line.startswith("1001 report(s) in planning have unreadable fields: "), line)
        self.assertEqual([int(item) for item in re.findall(r"fleet sd:(\d+)", line)], broken[:1000])
        self.assertTrue(line.endswith(" and 1 more"), line)


class TheCheckpointRows(PruneCase):
    """One row per newest-only checkpoint key once the key sat a week (sd:3472).

    A dropped row is deleted outright; no copy goes anywhere (sd:9064).
    """

    def compact(self):
        return retention.compact_checkpoints(self.db, now=NOW)

    def rows(self, key, *, days, count=3):
        """`count` receipts under `key`, the newest written `days` ago; returns their ids, oldest first."""
        return [record_state(self.db, "checkpoint", key=key, body={"protocol": 1, "step": step},
                             timestamp=ago(days=days, hours=count - 1 - step)) for step in range(count)]

    def ids(self, key):
        return [row[0] for row in self.db.execute("SELECT id FROM state WHERE key=? ORDER BY id", (key,))]

    def test_an_idle_newest_only_key_keeps_its_newest_row_and_ship_read_still_answers(self):
        # A `ship:` key sits a day, not a week (`test_retention_checkpoints.TheShipRule`): the live key is another's.
        idle, live = self.rows("ship:idle", days=8), self.rows("review:live", days=6)
        receipt = self.rows("sd-check-receipt:idle", days=30, count=2)
        removed = self.compact()
        self.assertEqual(removed, 3)
        self.assertEqual(self.ids("ship:idle"), idle[-1:])
        self.assertEqual(self.ids("review:live"), live)
        self.assertEqual(self.ids("sd-check-receipt:idle"), receipt[-1:])
        self.assertEqual(ship.read(self.db, "ship:idle"), (idle[-1], {"protocol": 1, "step": 2}))
        # The revision a waiting `ship.save` holds is the row that stayed.
        self.assertGreater(ship.save(self.db, "ship:idle", idle[-1], {"step": 3}), idle[-1])
        self.assertEqual(self.compact(), 0)

    def receipt(self, key, *, days, **body):
        return record_state(self.db, "checkpoint", key=key, timestamp=ago(days=days), body={"protocol": 1, **body})

    def test_a_stale_merged_ship_or_gate_receipt_key_loses_its_newest_row_too(self):
        """Past `STALE_KEY_AGE` a merged `ship:` key goes whole (sd:8879); a gate receipt went at `GATE_KEY_AGE`
        (`test_retention_checkpoints.TheGateRule`, where a failed gate's record, pack sd:14153, ages as it does)."""
        self.rows("ship:stale", days=32, count=2)
        self.receipt("ship:stale", days=31, phase="merged")
        self.rows("sd-gate-receipt:v1:stale", days=31, count=1)
        recent = self.receipt("ship:recent", days=29, phase="merged")
        other = self.rows("sd-check-receipt:stale", days=31)
        self.receipt("ship:paid", days=60, phase="merged", closing_owed={"item": 8}, closing_paid="abc")
        self.assertEqual(self.compact(), 3 + 1 + 2 + 1)
        self.assertEqual(self.ids("ship:stale") + self.ids("sd-gate-receipt:v1:stale") + self.ids("ship:paid"), [])
        self.assertEqual(self.ids("ship:recent"), [recent])
        self.assertEqual(self.ids("sd-check-receipt:stale"), other[-1:])
        self.assertEqual(ship.read(self.db, "ship:stale"), (0, {}))
        self.assertEqual(retention.STALE_KEY_AGE, timedelta(days=30))

    def test_an_unmerged_receipt_idle_past_the_age_goes_whole_before_any_side_effect(self):
        """sd:12283 (ruling on sd:12175): an unmerged receipt idle past `STALE_KEY_AGE` that opened no pull
        request goes whole, old shapes included (a binding before manifest schema 2); a younger one stays, and a
        new prepare starts fresh. One with a review pass, such as a request before sd:10008, keeps its newest
        row: the review cap counts it (lane review of build/sd-3042)."""
        old = {"binding": {"head": "a" * 40}, "binding_manifest": {"schema": 1}}
        request = {"passes": [{"review_request": {"verify": "x"}}]}
        for phase, shape in (("new", old), ("reviewing", {}), ("reviewed", {"passes": []}),
                             ("requested", {**request, "phase": "reviewed"})):
            self.rows(f"ship:{phase}", days=40, count=2)
            self.receipt(f"ship:{phase}", days=31, **{"phase": phase, "item": 9, **shape})
        recent = self.receipt("ship:recent", days=29, phase="reviewed", item=9, **old)
        self.assertEqual(self.compact(), 3 * 3 + 2)
        for phase in ("new", "reviewing", "reviewed"):
            with self.subTest(phase=phase):
                self.assertEqual((self.ids(f"ship:{phase}"), ship.read(self.db, f"ship:{phase}")), ([], (0, {})))
        self.assertEqual(ship.read(self.db, "ship:requested")[1]["passes"], request["passes"])
        self.assertEqual(self.ids("ship:recent"), [recent])

    def test_an_idle_receipt_with_review_history_keeps_its_newest_row_and_the_cap_still_counts(self):
        """Lane review of build/sd-3042: a branch left in `reviewed` after a blocked prepare and resumed after
        `STALE_KEY_AGE` must still see its spent passes, or the review cap (`ItemHistory.spent`) reads zero and
        grants a fresh budget. A receipt with `passes` or `superseded_reviews` keeps its newest row; only its
        superseded rows go. One whose history is empty still ages out."""
        # The bin module the review cap reads, found as `make test` and the gate run it, with bin on the path.
        with mock.patch("sys.path", [str(Path(__file__).resolve().parents[2] / "bin"), str(Path(__file__).resolve().parents[2] / "lib" / "sd_pack"), *sys.path]):
            history = importlib.import_module("sd_ship_history").ItemHistory()
        passes = [{"head": "a" * 40, "report": {"status": "blocking"}}, {"head": "b" * 40, "report": {}}]
        restart = {"reason": "privacy amend", "passes": [{"head": "c" * 40}]}
        kept = {}
        for name, shape in (("passes", {"passes": passes}),
                            ("restart", {"passes": [], "superseded_reviews": [restart]})):
            self.rows(f"ship:{name}", days=40, count=2)
            kept[name] = self.receipt(f"ship:{name}", days=31, phase="reviewed", item=9, **shape)
        self.rows("ship:empty", days=40, count=2)
        self.receipt("ship:empty", days=31, phase="reviewing", item=9, passes=[], superseded_reviews=[])
        self.assertEqual(self.compact(), 2 + 2 + 3)
        self.assertEqual([self.ids("ship:passes"), self.ids("ship:restart"), self.ids("ship:empty")],
                         [[kept["passes"]], [kept["restart"]], []])
        spent = [history.spent(ship.read(self.db, f"ship:{name}")[1])
                 for name in ("passes", "restart")]
        self.assertEqual(spent, [2, 1])
        shapes: list[dict] = [{"passes": passes}, {"superseded_reviews": [restart]}, {"passes": []}]
        self.assertEqual([retention._unsent({"phase": "reviewed", **shape}) for shape in shapes],
                         [False, False, True])

    def test_an_idle_receipt_with_review_history_goes_once_its_item_is_done(self):
        """sd:15852: the pass is kept for the review cap of a prepare that resumes, and none resumes for an item
        that is done; such a receipt stayed for ever. An item still open keeps it, as does one with no row or none
        named: nothing says that work is over. A pull request opened or asked for keeps it at any age."""
        open_item = create_item(self.db, kind="task", title="open", status="ready")
        done_item = create_item(self.db, kind="task", title="shipped", status="ready")
        transition(self.db, done_item, "done", who="operator")
        passed = {"phase": "reviewed", "passes": [{"head": "a" * 40, "report": {"status": "blocking"}}]}
        kept = {}
        for name, shape in (("open", {"item": open_item}), ("absent", {"item": 9}), ("unnamed", {}),
                            ("asked", {"item": done_item, "create_dispatched": True}),
                            ("restart", {"item": done_item, "passes": [], "superseded_reviews": [{"passes": [{}]}]}),
                            ("done", {"item": done_item})):
            self.rows(f"ship:{name}", days=40, count=2)
            kept[name] = self.receipt(f"ship:{name}", days=31, **{**passed, **shape})
        young = self.receipt("ship:young", days=29, item=done_item, **passed)
        self.assertEqual(self.compact(), 6 * 2 + 2)
        self.assertEqual([self.ids(f"ship:{name}") for name in ("done", "restart")], [[], []])
        self.assertEqual([self.ids(f"ship:{name}") for name in ("open", "absent", "unnamed", "asked", "young")],
                         [[kept["open"]], [kept["absent"]], [kept["unnamed"]], [kept["asked"]], [young]])

    def test_an_idle_receipt_with_a_copilot_direction_keeps_its_newest_row(self):
        """Lead review of build/sd-3042: prepare saves `--copilot-review request` or `skip` before lint runs, so a
        failed lint leaves a `new` receipt holding that direction and no pass. Pruned, a retry with the default
        `auto` loses it. A receipt with either flag true keeps its newest row; one with both false still goes."""
        kept = {}
        for name in ("copilot_review_owed", "copilot_review_suppressed"):
            self.rows(f"ship:{name}", days=40, count=2)
            kept[name] = self.receipt(f"ship:{name}", days=31, phase="new", item=9, **{name: True})
        self.rows("ship:auto", days=40, count=2)
        self.receipt("ship:auto", days=31, phase="new", item=9, copilot_review_owed=False,
                     copilot_review_suppressed=False)
        self.assertEqual(self.compact(), 2 + 2 + 3)
        self.assertEqual([self.ids("ship:copilot_review_owed"), self.ids("ship:copilot_review_suppressed"),
                          self.ids("ship:auto")],
                         [[kept["copilot_review_owed"]], [kept["copilot_review_suppressed"]], []])
        flags = ("copilot_review_owed", "copilot_review_suppressed")
        self.assertEqual([retention._unsent({"phase": "new", key: True}) for key in flags]
                         + [retention._unsent({"phase": "new", "copilot_review_owed": False})], [False, False, True])

    def test_an_idle_unsent_receipt_goes_only_once_its_item_is_done(self):
        """Lead review of build/sd-3042, round 4: prepare saves its title, body, delivery flag and acceptance before
        lint runs, so a failed lint leaves a `new` receipt a retry reads its inputs from: pruned, a retry with only
        `--item` lost the body and turned a delivery into an association. Each round found another saved input, so
        the class rule: an unsent receipt waits for its item to be done, when no retry can need it."""
        open_item = create_item(self.db, kind="task", title="open", status="ready")
        done_item = create_item(self.db, kind="task", title="shipped", status="ready")
        transition(self.db, done_item, "done", who="operator")
        inputs = {"phase": "new", "deliver": True, "title": "fix: x", "body": "## Summary"}
        self.rows("ship:open", days=40, count=2)
        kept = self.receipt("ship:open", days=31, item=open_item, **inputs)
        self.rows("ship:done", days=40, count=2)
        self.receipt("ship:done", days=31, item=done_item, **inputs)
        self.assertEqual(self.compact(), 2 + 3)
        self.assertEqual([self.ids("ship:open"), self.ids("ship:done")], [[kept], []])

    def test_a_receipt_whose_item_reopens_after_the_scan_stays(self):
        """Lead review of build/sd-3042: the victims are read before the write lock, and the re-check under it
        compared row metadata only. An item reopened between the two lost the receipt prepare reads its saved
        body from. Under the lock each newest `ship:` row asks `_delivered` again."""
        unsent, merged = (create_item(self.db, kind="task", title=title, status="ready") for title in "ab")
        for item in (unsent, merged):
            transition(self.db, item, "done", who="operator")
        kept = [self.receipt("ship:unsent", days=31, phase="new", item=unsent, title="fix: x", body="## Summary"),
                self.receipt("ship:merged", days=31, phase="merged", item=merged, deliver=True,
                             closing={"items": [merged]})]
        scan = retention._victims

        def reopened_after(connection, *, now):
            found = scan(connection, now=now)
            self.assertEqual([row[0] for row in found], kept, "both go while their items are done")
            for item in (unsent, merged):
                transition(self.db, item, "ready", who="operator", reason="reopened")
            return found

        with mock.patch.object(retention, "_victims", reopened_after):
            self.assertEqual(self.compact(), 0)
        self.assertEqual([self.ids("ship:unsent"), self.ids("ship:merged")], [kept[:1], kept[1:]])

    def test_a_receipt_whose_pull_request_exists_or_may_keeps_its_newest_row_at_any_age(self):
        """Review of build/sd-3042: merge and reconcile read the receipt of a prepared pull request. Once a create
        was dispatched, a pull request opened or recorded, the receipt stays, whatever its phase: a re-review
        after the create goes back to `reviewing` and `reviewed` with its pull request still recorded."""
        pull = {"number": 7, "repository": "example/repo", "base": "main",
                "url": "https://github.com/example/repo/pull/7"}
        kept: dict[tuple[str, str | None], int] = {}
        for phase in ("new", "reviewing", "reviewed", "ready_to_send", "ci_passed"):
            for key, value in (("pull_request", pull), ("opened_pull_request", pull), ("create_dispatched", True)):
                kept[phase, key] = self.receipt(f"ship:{phase}:{key}", days=90, phase=phase, item=9,
                                                branch=f"b-{phase}-{key}", repository="example/repo", **{key: value})
        for phase in ("ready_to_send", "ci_passed"):
            kept[phase, None] = self.receipt(f"ship:{phase}", days=90, phase=phase, item=9)
        kept["reviewed", "null"] = self.receipt("ship:reviewed:null", days=90, phase="reviewed", pull_request=None)
        self.assertEqual(self.compact(), 0)
        unsent = {"phase": "reviewed", "item": 9}
        self.assertEqual([retention._unsent(body) for body in (unsent, {**unsent, "pull_request": None},
                                                                {**unsent, "phase": "ci_passed"})],
                         [True, False, False])
        for (shown, field), ident in kept.items():
            with self.subTest(phase=shown, key=field):
                self.assertEqual(self.ids(f"ship:{shown}" + (f":{field}" if field else "")), [ident])
        self.assertEqual(ship.for_item(self.db, "example/repo", 9, "b-ci_passed-pull_request")[1],
                         kept["ci_passed", "pull_request"])

    def test_an_unfinished_or_owing_ship_receipt_keeps_its_newest_row_at_any_age(self):
        """Review of sd:8879: idle is not finished. An interrupted push, create or merge must still resume,
        and `ship.for_item` must still find it; a merged receipt that owes a close waits for its carrier.
        An unmerged one that dispatched nothing ages out (sd:12283)."""
        kept = {}
        for phase in ("push_dispatch", "create_dispatch", "ready_to_send", "ci_passed", "merge_dispatch",
                      "train_joined", "held", None):
            body = {"repository": "example/repo", "branch": f"b-{phase}", "item": 9}
            kept[phase] = self.receipt(f"ship:{phase}", days=90, **body, **({"phase": phase} if phase else {}))
        owed = self.receipt("ship:owed", days=60, phase="merged", closing_owed={"item": 7})
        self.assertEqual(self.compact(), 0)
        for phase, ident in kept.items():
            with self.subTest(phase=phase):
                self.assertEqual(ship.read(self.db, f"ship:{phase}")[0], ident)
        self.assertEqual(ship.for_item(self.db, "example/repo", 9, "b-merge_dispatch")[1], kept["merge_dispatch"])
        self.assertEqual(self.ids("ship:owed"), [owed])

    def test_a_merged_receipt_keeps_its_newest_row_until_each_item_it_delivers_is_done(self):
        """Review of sd:8879: `sd-ship` saves `merged` before it records delivery or closes the co-delivered items,
        so a delivery error or a landed-tree hold leaves a merged receipt that reconcile still needs."""
        done = create_item(self.db, kind="task", title="Done", repo=str(self.repo), status="done")
        open_ = create_item(self.db, kind="task", title="Open", repo=str(self.repo), status="ready")
        merged = {"phase": "merged", "repository": "example/repo"}
        pending = self.receipt("ship:pending", days=60, **merged, item=open_, deliver=True, branch="b-pending")
        closes = self.receipt("ship:closes", days=60, **merged, item=done, deliver=True,
                              closing={"items": [done, open_]})
        self.receipt("ship:legacy", days=60, **merged, item=done, deliver=True,
                              title=f"fix: two (sd:{done}, sd:{open_})")
        gone = self.receipt("ship:gone", days=60, **merged, item=done + 1000, deliver=True)
        self.receipt("ship:settled", days=60, **merged, item=done, deliver=True, closing={"items": [done]},
                     title=f"fix: one (sd:{done})")
        self.receipt("ship:undelivered", days=60, **merged, item=open_, deliver=False)
        mid_publish = self.receipt("ship:mid", days=60, **merged, item=done, deliver=True,
                                   pending={"closing": {"items": [open_]}})
        # Clean break 2 (sd:12176): a title names no close, so a receipt with no closing set (migration 059
        # gave each stored one an empty set) waits on its delivered item alone; a pending set still counts.
        self.assertEqual(self.compact(), 3)
        self.assertEqual([self.ids(key) for key in ("ship:pending", "ship:closes", "ship:gone", "ship:mid")],
                         [[pending], [closes], [gone], [mid_publish]])
        self.assertEqual(self.ids("ship:settled") + self.ids("ship:undelivered") + self.ids("ship:legacy"), [])
        self.assertEqual(ship.for_item(self.db, "example/repo", open_, "b-pending")[1], pending)

    def test_a_kept_key_and_a_lookalike_keep_every_row(self):
        lane = self.rows("lane:v1:example/repo:entry", days=29)
        operator = self.rows("operator-action", days=30)
        lookalike = self.rows("Ship:upper", days=30) + self.rows("shipX:wildcard", days=30)
        self.assertEqual(self.compact(), 0)
        self.assertEqual(self.ids("lane:v1:example/repo:entry"), lane)
        self.assertEqual(self.ids("operator-action"), operator)
        self.assertEqual(self.ids("Ship:upper") + self.ids("shipX:wildcard"), lookalike)

    @hub_only
    def test_the_prune_compacts_them_and_its_report_counts_them(self):
        kept = self.rows("ship:idle", days=10)[-1]
        pruned = prune(self.db, self.backup(), now=NOW)
        self.assertEqual(pruned.counts["checkpoints"], 2)
        self.assertEqual(self.ids("ship:idle"), [kept])
        report = self.db.execute("SELECT * FROM item WHERE id=?", (pruned.report,)).fetchone()
        self.assertEqual(json.loads(report["fields"])["report"]["removed"]["checkpoints"], 2)
        self.assertIn("2 superseded checkpoint row(s) removed", json.loads(report["body"])["text"])

    @hub_only
    def test_the_prune_deletes_them_outright_and_writes_no_archive(self):
        """sd:9064: no bulk root, no archive; the rows still go, and no file is written beside the database."""
        kept = self.rows("ship:idle", days=10)[-1]
        before = sorted(path for path in self.root.rglob("*") if "backups" not in path.parts)
        pruned = prune(self.db, self.backup(), now=NOW)
        self.assertEqual((pruned.counts["checkpoints"], self.ids("ship:idle")), (2, [kept]))
        written = [path for path in self.root.rglob("*") if "backups" not in path.parts and path not in before]
        self.assertEqual([path for path in written if path.name.endswith(".jsonl.gz")], [])
        text = json.loads(self.db.execute("SELECT body FROM item WHERE id=?", (pruned.report,)).fetchone()[0])["text"]
        self.assertNotIn("archive", text.lower())

    @hub_only
    def test_a_prune_stopped_after_the_compaction_is_finished_by_the_next_run(self):
        """The compaction commits alone; a stop before the report leaves one row per key, and the rerun reports."""
        kept = self.rows("ship:idle", days=10)[-1]
        snapshot = self.backup()
        with mock.patch.object(retention, "settle_clean_reports", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                prune(self.db, snapshot, now=NOW)
        self.assertEqual(self.ids("ship:idle"), [kept])
        self.assertEqual(self.db.execute("SELECT count(*) FROM item WHERE kind='report'").fetchone()[0], 0)
        pruned = prune(self.db, snapshot, now=NOW)
        self.assertEqual((pruned.counts["checkpoints"], self.ids("ship:idle")), (0, [kept]))
        self.assertTrue(pruned.report)


@hub_only
class TheRunnerJournal(PruneCase):
    def test_the_prune_rewrites_an_old_released_journal_and_counts_it(self):
        """sd:12283: a released run's journal written before 042 takes today's shape; the next backup passes."""
        ident, _ = self.kept_worktree()
        path = runner_journal.directory(self.state / "sd.db") / f"{ident}.json"
        record = {name: value for name, value in json.loads(path.read_text())["record"].items()
                  if name not in runner_journal.LATER_COLUMNS}
        body = json.dumps(record, sort_keys=True, separators=(",", ":")).encode()
        path.write_text(json.dumps({"record": record, "sha256": hashlib.sha256(body).hexdigest()}) + "\n")
        pruned = prune(self.db, self.backup(), now=NOW)
        self.assertEqual(pruned.counts["journals"], 1)
        self.assertTrue(set(runner_journal.LATER_COLUMNS) <= set(json.loads(path.read_text())["record"]))
        self.assertTrue(passed(self.db, run(home=self.home, when=NOW + timedelta(hours=1))))


@hub_only
class ThePathSkillUse(PruneCase):
    def test_the_prune_drops_a_skill_use_a_pasted_path_wrote(self):
        """sd:13583: a prompt opening with a file path once wrote its path as a skill; no skill name holds
        a slash, so the prune drops each such row, keeps every other, and a second night finds none."""
        from sd_db.writes import record_skill_use

        for skill in ("tmp/a/b.jpg", "/private/tmp/x.sh", "/", "sd-next", "plugin:skill", "sd.example"):
            record_skill_use(self.db, skill, surface="claude", mode="direct")
        pruned = prune(self.db, self.backup(), now=NOW)
        self.assertEqual(pruned.counts["skill_uses"], 3)
        self.assertEqual(sorted(row[0] for row in self.db.execute("SELECT skill FROM skill_use")),
                         ["plugin:skill", "sd-next", "sd.example"])
        later = run(home=self.home, when=NOW + timedelta(days=1))
        self.assertEqual(prune(self.db, later, now=NOW + timedelta(days=1)).counts["skill_uses"], 0)


class EveryCheckpointWriter(unittest.TestCase):
    """Every file that writes a checkpoint names its key prefixes, and retention classifies each one.

    A new writer fails here until its prefixes go in `NEWEST_ONLY_CHECKPOINTS`,
    which compacts them, or `KEPT_CHECKPOINTS`, which says why not (sd:3472).
    """

    ROOT = Path(__file__).resolve().parents[2]
    WRITE = re.compile(r"record_state\(\s*[\w.]+,\s*[\"']checkpoint[\"']|VALUES\s*\(\s*'checkpoint'|\b(?:ship|store)\.save\(")
    WRITERS = {
        "bin/sd-review": ("review:",),
        "lib/sd_pack/sd_ship_cli_close.py": ("ship:",),  # bin/sd-ship's body (sd:11310)
        "lib/sd_pack/sd_check_receipts.py": ("sd-check-receipt:",),
        "lib/sd_pack/sd_gate_receipts.py": ("sd-gate-receipt:",),
        # A failed gate's record for a later test-only fix (pack sd:14153).
        "lib/sd_pack/sd_gate_fix.py": ("sd-gate-failure:",),
        "lib/sd_pack/sd_ship_dispositions.py": ("ship-adjudication:", "ship-adjudication-no-item:"),
        "lib/sd_pack/sd_ship_no_item.py": ("ship:", "ship-review-no-item:", "ship-review-no-item-index:",
                                   "ship-adjudication-no-item:"),
        "lib/sd_pack/sd_ship_review.py": ("ship:", "ship-review-no-item:"),
        # The lane's early pass of a queued entry, under `sd_lib.early_review_key` (sd:13935).
        "lib/sd_pack/sd_lane_train.py": ("review:",),
        "lib/sd_db/backup.py": ("<backup run id>",),
        # Fix hands a failed lane entry back to its builder, in the build's own transaction (pack sd:8584).
        "lib/sd_db/build_base.py": ("lane:",),
        # A build run writes through `self.db`, which `WRITE` read past until sd:15852.
        "lib/sd_db/build_run_fix.py": ("build-round-head:", "build-cap-split:"),
        "lib/sd_db/build_run_review.py": ("build-rulings-applied:", "build-run-ruled:", "build-run-filed:", "ship-adjudication:", "review:"),
        # `store_reading` writes every `contribution:` row for `contributions._save` (sd:15852).
        "lib/sd_db/contribution_sync.py": ("contribution-refresh-queue", "contribution:"),
        "lib/sd_db/jira_moves.py": ("jira-moves",),
        "lib/sd_db/operations.py": ("operations:",),
        "lib/sd_db/provider_controls.py": ("provider-orders:",),
        "lib/sd_db/reporting.py": ("operator-action",),
        "lib/sd_db/services.py": ("operations:",),
        "lib/sd_db/ship.py": ("ship:",),
        # Closing an item cancels its stale failed lane entry (pack sd:8850).
        "lib/sd_db/writes.py": ("lane:",),
        # The lane queue's own rows, which `lib/sd_pack/sd_lane.py` and a hotfix edit share (pack sd:12719),
        # split from `workflow.py` (sd:14319).
        "lib/sd_db/lane_rows.py": ("lane:",),
    }

    def sources(self):
        for path in sorted([*(self.ROOT / "lib").rglob("*.py"), *(self.ROOT / "bin").iterdir()]):
            if path.is_file() and not path.is_symlink():
                text = path.read_text(encoding="utf-8", errors="replace")
                if path.suffix == ".py" or text.startswith("#!/usr/bin/env python"):
                    yield path.relative_to(self.ROOT).as_posix(), text

    def test_every_writer_is_listed(self):
        found = sorted(name for name, text in self.sources() if self.WRITE.search(text))
        self.assertEqual(found, sorted(self.WRITERS))

    def test_a_write_through_an_attribute_or_on_the_next_line_is_seen(self):
        for call in ('record_state(connection, "checkpoint", key=key)', 'record_state(self.db, "checkpoint", key=key)',
                     'record_state(\n    self.db, "checkpoint", key=key)'):
            with self.subTest(call=call):
                self.assertIsNotNone(self.WRITE.search(call))
        self.assertIsNone(self.WRITE.search('record_state(self.db, "heartbeat", key=key)'))

    def test_every_prefix_is_classified_once_and_every_class_entry_has_a_writer(self):
        written = {prefix for prefixes in self.WRITERS.values() for prefix in prefixes}
        classes = [set(retention.NEWEST_ONLY_CHECKPOINTS), set(retention.NEWEST_AND_RESOLVED_CHECKPOINTS),
                   set(retention.FIRST_AND_NEWEST_CHECKPOINTS), set(retention.KEPT_CHECKPOINTS)]
        self.assertEqual(sum(len(each) for each in classes), len(set().union(*classes)))
        self.assertEqual(written, set().union(*classes))

    def test_every_listed_prefix_is_spelled_in_the_tree(self):
        text = "\n".join(text for _, text in self.sources())
        for prefix in {prefix for prefixes in self.WRITERS.values() for prefix in prefixes} - {"<backup run id>"}:
            with self.subTest(prefix=prefix):
                self.assertIn(prefix, text)


@hub_only
class TheCostRow(PruneCase):
    def test_a_fourteen_month_row_on_a_spent_blocked_build_survives(self):
        build, cost = self.old_cost()
        ledger_before = [dict(row) for row in reads.item_builds(self.db, self.item)]
        total_before = sum(row["usd"] for row in ledger_before)
        self.assertEqual(total_before, 1.0)

        prune(self.db, self.backup(), now=NOW)

        row = self.db.execute("SELECT * FROM cost WHERE id=?", (cost,)).fetchone()
        self.assertIsNotNone(row, "the ledger row is gone")
        self.assertEqual(row["usd"], 1.0)
        self.assertEqual(row["timestamp"], ago(days=14 * 30))
        held = runner.queue_state(self.db, build)
        self.assertEqual(held["status"], "blocked")
        # What a `budget spent` refusal reads: the build's rows summed
        # against its budget. The refusal itself is requirement 6's
        # reservation and is not in this library yet; the sum it will read is.
        ledger = [dict(row) for row in reads.item_builds(self.db, self.item)]
        self.assertEqual(ledger, ledger_before)
        spent = next(row for row in ledger if row["id"] == build)
        self.assertGreaterEqual(spent["usd"], spent["budget_usd"], "the budget reads as spent")
        self.assertEqual(sum(row["usd"] for row in ledger), total_before, "the item screen's total")


class TheCitations(unittest.TestCase):
    """What `_words` reads from a note or a lane entry."""

    def test_a_run_cited_against_other_characters_keeps_its_file(self):
        """Lead review of build/sd-3758 at dec81844a: a terminal color code ends in a letter, so the name after
        it read as another word and its file was deleted. Nothing beside a name may hide it."""
        from sd_db.retention import _words

        run = "0123456789abcdef" * 2
        for label, form in GLUED.items():
            for stem in (run, "sd-123"):
                with self.subTest(form=label, stem=stem):
                    self.assertIn(stem, _words(form.format(f"{stem}.jsonl")))
        self.assertNotIn("sd-12", _words("build/sd-123.jsonl"), "a longer number is another build's")
        self.assertNotIn(run, _words(run[:31]), "a prefix of a run id cites no run")

    def test_a_long_run_of_name_characters_is_read_in_linear_time(self):
        from sd_db.retention import _words

        for text in ("a-" * 500_000, "a-" * 500_000 + "-dark-1", "prepare-" * 100_000, "-dark-1" * 20_000,
                     "g" * 1_000_000, "1" * 1_000_000):
            with self.subTest(text=text[:20]):
                start = time.process_time()
                _words(text)
                self.assertLess(time.process_time() - start, 5)


@hub_only
class TheBuildLogs(PruneCase):
    """sd:11320: build run files under the local and the bulk root age out after 30 days unless an open
    item's note or an open lane entry cites the run id or the file."""

    def released_run(self, title, *, released=True):
        """A build run of its own build, ended 40 days ago; its journal persisted, as the backup asks."""
        build = create_build(self.db, role="author", status="done", item=self.item)
        ident = hashlib.md5(title.encode()).hexdigest()
        stamp = ago(days=40)
        self.db.execute(
            "INSERT INTO runner_run (id, build, run, repo, branch, owner, outcome, work_path, retained_path, "
            "created_at, updated_at, released_at) VALUES (?, ?, 1, ?, ?, 'fixture', 'done', ?, ?, ?, ?, ?)",
            (ident, build, str(self.repo), f"build/{title}", str(self.root / "work" / title),
             str(self.root / "retained" / title), stamp, stamp, stamp if released else None))
        self.db.commit()
        record = dict(self.db.execute("SELECT * FROM runner_run WHERE id=?", (ident,)).fetchone())
        runner_journal.persist(self.state / "sd.db", record)
        return ident

    def log(self, root, name, *, days):
        path = root / "example-repo" / "build" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("fixture log\n")
        stamp = (NOW - timedelta(days=days)).timestamp()
        os.utime(path, (stamp, stamp))
        return path

    def test_an_old_uncited_run_goes_and_a_cited_or_new_one_stays(self):
        local, bulk = self.root / "state" / "sd" / "builds", self.root / "bulk"
        old, noted, laned, young = (self.released_run(name) for name in ("old", "noted", "laned", "young"))
        gone = [self.log(local, f"{old}.supervisor.log", days=31), self.log(bulk, f"{old}.jsonl", days=31)]
        kept = [self.log(bulk, f"{noted}.jsonl", days=31), self.log(local, f"{laned}.review.out", days=40),
                self.log(local, f"{young}.jsonl", days=10), self.log(local, "notes.txt", days=90)]
        add_note(self.db, self.item, "comment", f"the failure is in build/{noted}.jsonl")
        closed = create_item(self.db, kind="task", title="Closed", repo=str(self.repo), branch="item/closed",
                             status="ready")
        add_note(self.db, closed, "comment", f"old run {old}")
        self.db.execute("UPDATE item SET status='done' WHERE id=?", (closed,))
        record_state(self.db, "checkpoint", key="lane:v1:example/one", timestamp=ago(days=1),
                     body={"id": "one", "item": self.item, "status": "pending", "run": laned})
        record_state(self.db, "checkpoint", key="lane:v1:example/two", timestamp=ago(days=1),
                     body={"id": "two", "item": self.item, "status": "merged", "run": old})
        self.db.commit()

        pruned = prune(self.db, self.backup(), now=NOW, build_roots=[local, bulk, self.root / "unmounted"])

        self.assertEqual(pruned.counts["build_logs"], 2)
        self.assertEqual([path.exists() for path in gone], [False, False])
        self.assertEqual([path.exists() for path in kept], [True] * 4)

    def test_a_citation_in_running_text_keeps_its_files(self):
        """Lead review of build/sd-2754: the word splitter kept a sentence's closing punctuation on the word,
        and its run id alternative never ran, so a run or file cited at the end of a sentence, or a run cited
        by one of its files, read as uncited and was deleted."""
        local = self.root / "state"
        ended, named, filed, laned, other = (self.released_run(name) for name in (
            "ended", "named", "filed", "laned", "other"))
        kept = [self.log(local, f"{ended}.jsonl", days=40), self.log(local, f"{named}.supervisor.log", days=40),
                self.log(local, f"{filed}.review.out", days=40), self.log(local, f"{laned}.lint.out", days=40)]
        gone = self.log(local, f"{other}.jsonl", days=40)
        add_note(self.db, self.item, "comment", f"The failure is in build/{ended}.jsonl.")
        add_note(self.db, self.item, "comment", f"Rerun of {named}, then (see {other[:31]}).")
        add_note(self.db, self.item, "comment", f"Its log, {filed}.jsonl, shows the review.")
        record_state(self.db, "checkpoint", key="lane:v1:example/three", timestamp=ago(days=1),
                     body={"id": "three", "item": self.item, "status": "pending", "note": f"see {laned}."})
        self.db.commit()

        pruned = prune(self.db, self.backup(), now=NOW, build_roots=[local])

        self.assertEqual([path.exists() for path in kept], [True] * 4)
        self.assertFalse(gone.exists(), "a prefix of a run id cites no run")
        self.assertEqual(pruned.counts["build_logs"], 1)

    def test_a_lane_entry_cites_a_run_after_a_newline_or_a_non_ascii_letter(self):
        """Class pass on the review of build/sd-2754: the lane entry was read as `json.dumps` text, whose
        escapes (`\\n`, `\\u00e9`) put a letter against the run id, so its citation was lost."""
        local = self.root / "state"
        lined, accented = self.released_run("lined"), self.released_run("accented")
        kept = [self.log(local, f"{lined}.jsonl", days=40), self.log(local, f"{accented}.jsonl", days=40)]
        record_state(self.db, "checkpoint", key="lane:v1:example/four", timestamp=ago(days=1), body={
            "id": "four", "item": self.item, "status": "pending",
            "notes": [f"first line\n{lined}", {"why": f"caf\u00e9{accented}"}]})
        self.db.commit()

        pruned = prune(self.db, self.backup(), now=NOW, build_roots=[local])

        self.assertEqual([path.exists() for path in kept], [True, True])
        self.assertEqual(pruned.counts["build_logs"], 0)

    def lane_row(self, name, body):
        self.db.execute("INSERT INTO state (kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                        (f"lane:v1:example/{name}", ago(days=1), body))
        self.db.commit()

    def test_a_deep_lane_entry_is_walked_whole_and_the_prune_still_runs(self):
        """Last class pass on build/sd-2754: an entry nested past the recursion limit fell back to its raw
        JSON text, whose `\\n` escape glued a letter onto the run id, so the cited log was deleted."""
        local = self.root / "state"
        deep, other = self.released_run("deep"), self.released_run("other")
        kept, gone = self.log(local, f"{deep}.jsonl", days=40), self.log(local, f"{other}.jsonl", days=40)
        self.lane_row("five", '{"status": "pending", "id": "five", "why": "first line\\n%s", "deep": %s}'
                      % (deep, "[" * 5000 + "]" * 5000))

        pruned = prune(self.db, self.backup(), now=NOW, build_roots=[local])

        self.assertTrue(kept.exists())
        self.assertFalse(gone.exists(), "an entry that reads holds no other run's files")
        self.assertEqual(pruned.counts["build_logs"], 1)

    def test_a_lane_entry_that_does_not_read_keeps_every_build_log_and_asks(self):
        """The same class: a body that is no JSON was read as raw text, escapes and all, and a cited log
        went. What an unread entry cites is unknown, so nothing is deleted and the report asks."""
        local = self.root / "state"
        cut, other = self.released_run("cut"), self.released_run("other")
        kept = [self.log(local, f"{cut}.jsonl", days=40), self.log(local, f"{other}.jsonl", days=40)]
        self.lane_row("six", '{"status": "pending", "why": "first line\\n%s"' % cut)

        pruned = prune(self.db, self.backup(), now=NOW, build_roots=[local])

        self.assertEqual([path.exists() for path in kept], [True, True])
        self.assertEqual(pruned.counts["build_logs"], 0)
        report = self.db.execute("SELECT body, fields FROM item WHERE id=?", (pruned.report,)).fetchone()
        self.assertIn("lane:v1:example/six does not read", json.loads(report["body"])["text"])
        self.assertIs(json.loads(report["fields"])["attention"], True)

    def test_only_a_merged_or_cancelled_lane_entry_is_closed(self):
        """The same class: an entry whose status was none of the open ones, or that was no object, read as
        closed, so its citation was lost. Only a status known to be closed drops an entry."""
        local = self.root / "state"
        runs = {name: self.released_run(name) for name in ("error", "bare", "listed", "odd", "merged", "cancelled")}
        logs = {name: self.log(local, f"{run}.jsonl", days=40) for name, run in runs.items()}
        self.lane_row("a", json.dumps({"status": "error", "why": runs["error"]}))
        self.lane_row("b", json.dumps({"why": runs["bare"]}))
        self.lane_row("c", json.dumps([f"see {runs['listed']}"]))
        self.lane_row("d", json.dumps({"status": ["merged"], "why": runs["odd"]}))
        self.lane_row("e", json.dumps({"status": "merged", "why": runs["merged"]}))
        self.lane_row("f", json.dumps({"status": "cancelled", "why": runs["cancelled"]}))

        prune(self.db, self.backup(), now=NOW, build_roots=[local])

        self.assertEqual({name: path.exists() for name, path in logs.items()},
                         {"error": True, "bare": True, "listed": True, "odd": True, "merged": False,
                          "cancelled": False})

    def test_a_note_stored_as_bytes_still_cites(self):
        """The same class: a note body that was not text read as empty."""
        local = self.root / "state"
        run = self.released_run("blob")
        kept = self.log(local, f"{run}.jsonl", days=40)
        note = add_note(self.db, self.item, "comment", "placeholder")
        self.db.execute("UPDATE note SET body=? WHERE id=?", (f"see {run}.".encode(), note))
        self.db.commit()

        prune(self.db, self.backup(), now=NOW, build_roots=[local])

        self.assertTrue(kept.exists())

    def test_a_run_not_yet_released_and_a_symlink_stay(self):
        local = self.root / "state"
        held = self.log(local, f"{self.released_run('live', released=False)}.jsonl", days=60)
        target = self.root / "elsewhere.txt"
        target.write_text("not a build file\n")
        link = local / "example-repo" / "build" / f"{self.released_run('linked')}.jsonl"
        link.symlink_to(target)

        pruned = prune(self.db, self.backup(), now=NOW, build_roots=[local])

        self.assertEqual(pruned.counts["build_logs"], 0)
        self.assertTrue(held.exists())
        self.assertTrue(link.is_symlink() and target.exists())


class TheLaneLogs(PruneCase):
    """sd:13650: a lane's logs under `<lane root>/<repo>/lane/logs/` age out after 30 days unless their item
    is open or an open lane entry or an open item's note cites them; a name the lane does not write stays."""

    def setUp(self):
        super().setUp()
        self.lanes = self.root / "lanes"
        self.logs = self.lanes / self.repo.name / "lane" / "logs"
        self.logs.mkdir(parents=True)
        self.done = create_item(self.db, kind="task", title="Landed", repo=str(self.repo), branch="item/landed",
                                status="ready")
        self.db.execute("UPDATE item SET status='done' WHERE id=?", (self.done,))
        self.db.commit()

    def aged(self, path, days):
        stamp = (NOW - timedelta(days=days)).timestamp()
        os.utime(path, (stamp, stamp), follow_symlinks=False)
        return path

    def log(self, name, *, days):
        path = self.logs / name
        path.write_text("$ sd-ship prepare\n")
        return self.aged(path, days)

    def shots(self, name, *, days, files=("home-light-1.png", "home-dark-1.png")):
        folder = self.logs / name
        folder.mkdir()
        for file in files:
            (folder / file).write_bytes(b"png")
        return self.aged(folder, days)

    @hub_only
    def test_an_old_landed_log_goes_and_an_open_cited_young_or_foreign_one_stays(self):
        done, item = self.done, self.item
        gone = [self.log(f"prepare-{done}-20260801T010203.log", days=40),
                self.log(f"merge-{done}-20260801T010203.log", days=40),
                self.log(f"train-join-{done}-20260801T010203.log", days=40),
                self.log(f"prepare-{done}-20260801T010203-retry.log", days=40),
                self.shots(f"shots-{done}-20260801T010203", days=40)]
        cited = create_item(self.db, kind="task", title="Cited", repo=str(self.repo), branch="item/cited",
                            status="ready")
        self.db.execute("UPDATE item SET status='done' WHERE id=?", (cited,))
        kept = [self.log(f"prepare-{item}-20260801T010203.log", days=40),
                self.log(f"prepare-{cited}-20260801T010203.log", days=40),
                self.log(f"merge-{done}-20260901T010203.log", days=10),
                self.log("notes.txt", days=90),
                self.shots(f"shots-{done}-20260802T010203", days=40, files=("home-1.png", "keep.txt"))]
        record_state(self.db, "checkpoint", key="lane:v1:example/blocked", timestamp=ago(days=1),
                     body={"id": "blocked", "item": cited, "status": "blocked", "prepare_log": str(kept[1])})
        self.db.commit()

        pruned = prune(self.db, self.backup(), now=NOW, lane_root=self.lanes)

        self.assertEqual([path.exists() for path in gone], [False] * 5)
        self.assertEqual([path.exists() for path in kept], [True] * 5)
        self.assertEqual(pruned.counts["lane_logs"], 5)
        report = self.db.execute("SELECT body FROM item WHERE id=?", (pruned.report,)).fetchone()
        self.assertIn("5 old lane log(s) removed", json.loads(report["body"])["text"])

    def test_a_shots_folder_whose_rmdir_fails_keeps_its_pngs_and_is_reported(self):
        """sd:14399: the PNGs went, then the folder's rmdir failed and the prune said nothing."""
        from sd_db import retention as module

        folder = self.shots(f"shots-{self.done}-20260801T010203", days=40)
        self.logs.chmod(0o555)  # the folder's own rmdir is refused; its PNGs could still go
        self.addCleanup(self.logs.chmod, 0o755)

        removed, problems = module.expire_lane_logs(self.db, self.lanes, now=NOW)

        self.assertEqual(removed, 0)
        self.assertEqual(sorted(path.name for path in folder.iterdir()), ["home-dark-1.png", "home-light-1.png"])
        self.assertEqual(len(problems), 1)
        self.assertIn(f"{self.repo.name}/{folder.name}: Permission denied", problems[0])

    def test_a_file_that_reaches_a_shots_folder_mid_prune_is_reported(self):
        """sd:14399: a file written while the PNGs went failed the rmdir; the prune hid it."""
        from sd_db import retention as module

        folder = self.shots(f"shots-{self.done}-20260801T010203", days=40)
        original = module._unlink

        def unlink(path):
            (folder / "late.png").write_bytes(b"png")
            return original(path)

        with mock.patch.object(module, "_unlink", unlink):
            removed, problems = module.expire_lane_logs(self.db, self.lanes, now=NOW)

        self.assertEqual(removed, 0)
        self.assertEqual([path.name for path in folder.iterdir()], ["late.png"])
        self.assertEqual(len(problems), 1)
        self.assertIn(f"{self.repo.name}/{folder.name}: Directory not empty", problems[0])

    @hub_only
    def test_a_log_cited_after_an_escaped_newline_in_a_json_note_stays(self):
        """sd:13650 lead review: a note that holds JSON writes a newline as two letters, and the `n` joined the file
        name after it, so a cited log and a cited shot both went."""
        log = self.log(f"prepare-{self.done}-20260801T010203.log", days=40)
        shots = self.shots(f"shots-{self.done}-20260801T010203", days=40, files=("root-dark-1440.png",))
        dashed = self.log(f"merge-{self.done}-20260801T010203.log", days=40)
        add_note(self.db, self.item, "comment", json.dumps(
            {"detail": f"See logs:\n{log.name}\nroot-dark-1440.png\u2014{dashed.name}"}))
        self.db.commit()

        pruned = prune(self.db, self.backup(), now=NOW, lane_root=self.lanes)

        self.assertEqual([path.exists() for path in (log, shots, dashed)], [True] * 3)
        self.assertEqual(pruned.counts["lane_logs"], 0)

    @hub_only
    def test_a_symlink_stays_and_its_target_too(self):
        target = self.root / "elsewhere.log"
        target.write_text("not a lane log\n")
        link = self.logs / f"prepare-{self.done}-20260801T010203.log"
        link.symlink_to(target)
        self.aged(link, 60)
        other = self.lanes / "linked-repo"
        other.symlink_to(self.lanes / self.repo.name)

        pruned = prune(self.db, self.backup(), now=NOW, lane_root=self.lanes)

        self.assertEqual(pruned.counts["lane_logs"], 0)
        self.assertTrue(link.is_symlink() and target.exists())

    @hub_only
    def test_a_lane_entry_that_does_not_read_keeps_every_lane_log(self):
        old = self.log(f"prepare-{self.done}-20260801T010203.log", days=40)
        self.db.execute("INSERT INTO state (kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                        ("lane:v1:example/cut", ago(days=1), '{"status": "pending"'))
        self.db.commit()

        pruned = prune(self.db, self.backup(), now=NOW, lane_root=self.lanes)

        self.assertTrue(old.exists())
        self.assertEqual(pruned.counts["lane_logs"], 0)

    @hub_only
    def test_only_what_the_lane_writes_goes(self):
        """Review of build/sd-3758: a loose step pattern, a folder named like a log, a PNG no shots run names,
        and a lane folder of another repository were each removed though the lane never wrote them."""
        done, stamp = self.done, "20260801T010203"
        foreign = self.lanes / "other-repo" / "lane" / "logs"
        foreign.mkdir(parents=True)
        elsewhere = foreign / f"prepare-{done}-{stamp}.log"
        elsewhere.write_text("x")
        self.aged(elsewhere, 40)
        named = self.log(f"notes-{done}-{stamp}.log", days=40)
        folder = self.logs / f"merge-{done}-{stamp}.log"
        folder.mkdir()
        (folder / "home-light-1.png").write_bytes(b"png")
        self.aged(folder, 40)
        odd = self.shots(f"shots-{done}-{stamp}", days=40, files=("home-light-1.png", "secret.png"))
        gone = self.log(f"prepare-{done}-{stamp}.log", days=40)

        pruned = prune(self.db, self.backup(), now=NOW, lane_root=self.lanes)

        self.assertEqual([path.exists() for path in (elsewhere, named, folder, odd)], [True] * 4)
        self.assertTrue((folder / "home-light-1.png").exists() and (odd / "home-light-1.png").exists())
        self.assertFalse(gone.exists())
        self.assertEqual(pruned.counts["lane_logs"], 1)

    def test_the_backup_verb_in_a_test_never_reads_the_inherited_lane_root(self):
        """Review of build/sd-3758: a backup verb test inherited `XDG_STATE_HOME` or `SD_LANE_ROOT` and pruned
        that machine's lane root; `support.isolated_lanes` points it at the test's own."""
        inherited = self.root / "machine-state"
        logs = inherited / "sd" / "lanes" / self.repo.name / "lane" / "logs"
        logs.mkdir(parents=True)
        real = logs / f"prepare-{self.done}-20260801T010203.log"
        real.write_text("x")
        os.utime(real, (0, 0))
        base = {**os.environ, "XDG_STATE_HOME": str(inherited), "SD_LANE_ROOT": str(inherited / "sd" / "lanes")}
        environment = support.isolated_lanes(base, self.root)
        environment.update({"HOME": str(self.home), "PYTHON": sys.executable, "SD_NOTIFY": "/usr/bin/true"})

        completed = subprocess.run([sys.executable, str(ENTRYPOINT), "db", "backup"], capture_output=True,
                                   text=True, input="", env=environment, check=False)

        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertTrue(real.exists())

    def test_a_png_an_open_note_cites_by_its_name_keeps_its_shots_folder(self):
        """Lane review of build/sd-3758 at a222698ed2c4: `_cited` held the PNG name, the prune checked only the
        folder's, and `_remove_shots` deleted the cited PNG (repro: `(1, []) ['root-dark-1440.png']`)."""
        from sd_db.retention import expire_lane_logs

        folder = self.shots(f"shots-{self.done}-20260801T010203", days=40,
                            files=("root-dark-1440.png", "root-light-1440.png"))
        add_note(self.db, self.item, "comment", f"See root-dark-1440.png from item {self.done}.")

        removed = expire_lane_logs(self.db, self.lanes, now=NOW)

        self.assertEqual((removed, sorted(path.name for path in folder.glob("*"))),
                         ((0, []), ["root-dark-1440.png", "root-light-1440.png"]))

    def test_every_way_a_note_names_a_lane_file_keeps_it(self):
        """Each citation form for each file the lane prune deletes: the folder, a PNG in it and a step log, by
        whole name, stem, nested path, odd punctuation or case; a lane entry cites the same way."""
        from sd_db.retention import expire_lane_logs

        stamp = "20260801T010203"
        names = {"folder": f"shots-{self.done}-{stamp}", "png": "root-dark-1440.png",
                 "log": f"prepare-{self.done}-{stamp}-retry2.log"}
        forms = {"whole": "{}", "stem": "{stem}", "nested": "a/b/../c//{}", "url": "file:///x/{}?y=1#z",
                 "quoted": "'{}', \"{}\"; ({}).", "markdown": "[x]({})", "upper": "{upper}",
                 "unicode": "é—{}—é", "control": "\x00\t{}\r\n", "long": "x" * 5000 + " {}", **GLUED}
        for source in ("note", "entry"):
            for target, name in names.items():
                for label, form in forms.items():
                    with self.subTest(source=source, target=target, form=label):
                        shutil.rmtree(self.logs)
                        self.logs.mkdir()
                        self.db.execute("DELETE FROM note WHERE item=?", (self.item,))
                        self.db.execute("DELETE FROM state WHERE key LIKE 'lane:v1:%'")
                        self.db.commit()
                        folder = self.shots(names["folder"], days=40, files=("root-dark-1440.png",))
                        log = self.log(names["log"], days=40)
                        text = form.format(name, name, name, stem=name.split(".", 1)[0], upper=name.upper())
                        if source == "note":
                            add_note(self.db, self.item, "comment", text)
                        else:
                            record_state(self.db, "checkpoint", key="lane:v1:example/open", timestamp=ago(days=1),
                                         body={"id": "open", "status": "pending", "detail": text})
                            self.db.commit()

                        removed, problems = expire_lane_logs(self.db, self.lanes, now=NOW)

                        kept = {"folder": folder.is_dir() and (folder / names["png"]).exists(),
                                "png": (folder / names["png"]).exists(), "log": log.exists()}
                        self.assertEqual(problems, [])
                        self.assertTrue(kept[target], f"a {label} citation of {name} kept nothing")
                        self.assertEqual(removed, (not kept["folder"]) + (not kept["log"]))

    def test_a_note_written_between_the_citation_read_and_the_unlink_keeps_its_file(self):
        """Lead review of build/sd-3758 at 5bc999525: `_cited` read the notes once, an `add_note` committed
        after that read, and the prune then removed the log the new open note cites. Whatever a writer
        commits before a lane file goes, the prune must see: no file goes while a committed open note
        cites it."""
        from sd_db import retention as module

        logs = [self.log(f"prepare-{self.done}-20260801T010203.log", days=40),
                self.shots(f"shots-{self.done}-20260801T010203", days=40, files=("root-dark-1440.png",))]
        other = connect(home=self.home, busy_timeout=0)
        self.addCleanup(other.close)
        tried: list[bool] = []
        original = module._unlink

        def unlink(path):
            if not tried:
                try:
                    add_note(other, self.item, "comment", f"keep {logs[0]} and {logs[1].name}")
                    tried.append(True)
                except sqlite3.OperationalError:  # the prune holds the write lock: the writer waits
                    tried.append(False)
            return original(path)

        with mock.patch.object(module, "_unlink", unlink):
            module.expire_lane_logs(self.db, self.lanes, now=NOW)

        self.assertEqual(len(tried), 1)
        if tried[0]:
            self.assertEqual([path.exists() for path in logs], [True, True],
                             "a lane file went after an open note citing it committed")

    def test_each_lock_reads_the_citations_again(self):
        """The prune lets writers in every `LANE_LOCK_SECONDS`; a note committed between two locks keeps
        what it cites. With no time per lock, each file takes its own lock and its own read."""
        from sd_db import retention as module

        first = self.log(f"merge-{self.done}-20260801T010203.log", days=40)
        second = self.log(f"prepare-{self.done}-20260801T010203.log", days=40)
        original, reads = module._cited, []

        def cited(connection):
            reads.append(1)
            if len(reads) == 2:  # what a writer committed while the prune let go of the lock
                add_note(connection, self.item, "comment", f"keep {second.name}")
            return original(connection)

        with mock.patch.object(module, "LANE_LOCK_SECONDS", 0), mock.patch.object(module, "_cited", cited):
            removed, problems = module.expire_lane_logs(self.db, self.lanes, now=NOW)

        self.assertEqual((removed, problems, len(reads)), (1, [], 2))
        self.assertEqual((first.exists(), second.exists()), (False, True))

    def test_a_file_that_does_not_go_is_named_and_the_rest_still_go(self):
        """Lead review advisory at 5bc999525: a failed unlink read as `lane logs ... not read` and stopped the
        sweep. Each failure names its file, counts nothing, and the next file still goes."""
        from sd_db import retention as module

        stuck = self.log(f"merge-{self.done}-20260801T010203.log", days=40)
        other = self.log(f"prepare-{self.done}-20260801T010203.log", days=40)
        original = os.unlink

        def unlink(path, *args, **kwargs):
            if Path(path) == stuck:
                raise PermissionError(13, "Permission denied", str(path))
            return original(path, *args, **kwargs)

        with mock.patch.object(module.os, "unlink", unlink):
            removed, problems = module.expire_lane_logs(self.db, self.lanes, now=NOW)

        self.assertEqual((removed, stuck.exists(), other.exists()), (1, True, False))
        self.assertEqual(len(problems), 1)
        self.assertEqual(problems[0], f"1 lane log(s) not removed: {self.repo.name}/{stuck.name}: Permission denied"
                                      f" (under {self.lanes})")

    def denied(self, only=None):
        """`os.unlink` refusing every lane log, or `only` that one, as a file the job may not remove refuses it."""
        from sd_db import retention as module

        original = os.unlink

        def unlink(path, *args, **kwargs):
            if Path(path).suffix == ".log" and "lane" in Path(path).parts and only in (None, Path(path)):
                raise PermissionError(13, "Permission denied", str(path))
            return original(path, *args, **kwargs)

        return mock.patch.object(module.os, "unlink", unlink)

    @hub_only
    def test_twelve_denied_logs_still_file_the_prune_report(self):
        """Lead review of build/sd-3758 at 4d207b9bc: 12 denied lane logs gave 12 problems, each cut to 200
        characters but joined unbounded; the 2422-character basis failed `reporting.ingest` (`report
        provenance exceeds its size limit`) after the removals committed, and the nightly job failed."""
        logs = [self.log(f"prepare-{self.done}-202608{day:02d}T010203.log", days=40) for day in range(1, 13)]

        with self.denied():
            pruned = prune(self.db, self.backup(), now=NOW, lane_root=self.lanes)

        fields = json.loads(self.db.execute("SELECT fields FROM item WHERE id=?", (pruned.report,)).fetchone()[0])
        basis = fields["report"]["attention_basis"]
        self.assertLessEqual(len(basis), reporting.MAX_BASIS)
        self.assertIn(logs[0].name, basis)
        self.assertIn("and 9 more", basis)
        self.assertTrue(all(path.exists() for path in logs))

    def receipt(self, snapshot):
        """The report row the one-backup-one-prune guard looks for, or None."""
        return self.db.execute("SELECT id, fields FROM item WHERE source='cron-report' AND external_id=?",
                               (f"{JOB}:{snapshot.run_id}",)).fetchone()

    @hub_only
    def test_a_file_denied_on_two_nights_leaves_each_prune_its_own_receipt(self):
        """Lead review of build/sd-3758 at 5c703be48: one log denied on two nights gave one basis, so `ingest`
        folded night two into night one's report. Night two's counts were lost, and its snapshot, with no
        report of its own, admitted a second destructive prune. The lane folder's name is long because night
        one's followup cites the denied file: a name the basis holds whole is kept, not tried, on night two,
        and one the 200-character cut breaks is denied again."""
        repo = self.root / ("r" * 180)
        repo.mkdir()
        upsert_repo(self.db, str(repo), remote="https://example.invalid/long.git")
        done = create_item(self.db, kind="task", title="Long", repo=str(repo), branch="item/long", status="ready")
        self.db.execute("UPDATE item SET status='done' WHERE id=?", (done,))
        self.db.commit()
        self.logs = self.lanes / repo.name / "lane" / "logs"
        self.logs.mkdir(parents=True)
        stuck = self.log(f"merge-{done}-20260801T010203.log", days=40)
        later = NOW + timedelta(days=1)
        with self.denied(only=stuck):
            first = prune(self.db, self.backup(), now=NOW, lane_root=self.lanes)
            expired = self.log(f"prepare-{done}-20260802T010203.log", days=40)
            snapshot = run(home=self.home, when=later)
            second = prune(self.db, snapshot, now=later, lane_root=self.lanes)
            unreported = self.log(f"prepare-{done}-20260803T010203.log", days=40)

            self.assertEqual((first.lane_logs, second.lane_logs, expired.exists()), (0, 1, False))
            row = self.receipt(snapshot)
            self.assertIsNotNone(row, "night two left no receipt of its own")
            self.assertNotEqual(first.report, second.report)
            self.assertEqual(json.loads(row["fields"])["report"]["removed"]["lane_logs"], 1)
            with self.assertRaisesRegex(RetentionRefused, "already has its prune report"):
                prune(self.db, snapshot, now=later, lane_root=self.lanes)
        self.assertTrue(stuck.exists() and unreported.exists())

    @hub_only
    def test_every_basis_the_prune_emits_twice_leaves_two_receipts(self):
        """Each problem the prune can ask a person about, the same on two nights: no basis folds."""
        from sd_db import retention as module

        bases = {
            "lane files denied": ([], ["2 lane log(s) not removed: repo/a.log: Permission denied (under /lanes)"]),
            "lane root not read": ([], ["lane logs under /lanes not read: denied"]),
            "lane entry not read, lane logs": ([], ["no lane log removed: lane entry lane:v1:x does not read"]),
            "lane entry not read, build logs": (["no build log removed: lane entry lane:v1:x does not read"], []),
            "build root not read": (["build logs under /bulk not read: denied"], []),
            "cut basis": ([f"build logs under /{'x' * 300}/{index} not read: denied" for index in range(20)], []),
            "unreadable reports": ([], []),
        }
        day = 0
        for name, (build, lane) in bases.items():
            with self.subTest(basis=name), mock.patch.object(module, "expire_build_logs", return_value=(0, build)), \
                    mock.patch.object(module, "expire_lane_logs", return_value=(1, lane)):
                if name == "unreadable reports":  # last: the row stays for the nights after it
                    broken = create_item(self.db, kind="report", title="broken", status="planning")
                    self.db.execute("UPDATE item SET fields='{not json' WHERE id=?", (broken,))
                    self.db.commit()
                for _ in range(2):
                    day += 1
                    when = NOW + timedelta(days=day)
                    snapshot = run(home=self.home, when=when)
                    prune(self.db, snapshot, now=when)
                    row = self.receipt(snapshot)
                    self.assertIsNotNone(row, f"{name}: the report folded")
                    fields = json.loads(row["fields"])
                    self.assertIs(fields["attention"], True)
                    self.assertEqual(fields["report"]["removed"]["lane_logs"], 1)
                    self.assertLessEqual(len(fields["report"]["attention_basis"]), reporting.MAX_BASIS)
                    with self.assertRaisesRegex(RetentionRefused, "already has its prune report"):
                        prune(self.db, snapshot, now=when)

    @hub_only
    def test_many_problem_lines_still_fit_the_basis(self):
        """Every problem line goes in the text whole; the basis joins 200 characters of each, so 20 lines
        from many build roots, beside the lane's, still file the report, cut to `reporting.MAX_BASIS`."""
        from sd_db import retention as module

        lines = [f"build logs under /{'x' * 300}/{index} not read: denied" for index in range(20)]
        with mock.patch.object(module, "expire_build_logs", return_value=(0, lines)):
            pruned = prune(self.db, self.backup(), now=NOW, lane_root=self.lanes)

        row = self.db.execute("SELECT body, fields FROM item WHERE id=?", (pruned.report,)).fetchone()
        basis = json.loads(row["fields"])["report"]["attention_basis"]
        self.assertLessEqual(len(basis), reporting.MAX_BASIS)
        self.assertTrue(basis.endswith("[cut: the report text holds the rest]"))
        self.assertTrue(all(line in json.loads(row["body"])["text"] for line in lines))

    @hub_only
    def test_any_count_of_denied_files_under_any_root_files_a_bounded_report(self):
        """Property over extreme counts and path lengths: the report files, its basis within the limit
        `reporting` enforces, naming the first file and how many more."""
        deep = self.root / ("r" * 200) / ("s" * 200) / ("t" * 200) / "lanes"
        for count in (1, 3, 4, 40, 400):
            for lanes in (self.lanes, deep):
                with self.subTest(count=count, root=len(str(lanes))):
                    shutil.rmtree(self.lanes, ignore_errors=True)
                    shutil.rmtree(deep, ignore_errors=True)
                    self.logs = lanes / self.repo.name / "lane" / "logs"
                    self.logs.mkdir(parents=True)
                    self.db.execute("DELETE FROM item WHERE kind='report'")
                    self.db.commit()
                    logs = [self.log(f"prepare-{self.done}-2026{index // 28 % 12 + 1:02d}{index % 28 + 1:02d}"
                                     f"T{index // 336:06d}.log", days=40) for index in range(count)]

                    with self.denied():
                        pruned = prune(self.db, self.backup(), now=NOW, lane_root=lanes)

                    fields = json.loads(self.db.execute("SELECT fields FROM item WHERE id=?",
                                                        (pruned.report,)).fetchone()[0])
                    basis = fields["report"]["attention_basis"]
                    self.assertLessEqual(len(basis), reporting.MAX_BASIS)
                    self.assertIn(sorted(logs)[0].name, basis)
                    self.assertEqual(f"and {count - 3} more" in basis, count > 3)

    def test_empty_or_odd_citations_keep_nothing_the_lane_prune_would_remove(self):
        """Extreme notes name no lane file: an empty body, bare punctuation, or a prefix
        or suffix of a name. Each removes the folder and the log as if no note were there."""
        from sd_db.retention import expire_lane_logs

        stamp = "20260801T010203"
        notes = ["", ".", "/", "../..", "\x00", "root-dark", "dark-1440.png", f"shots-{self.done}", f"prepare-{self.done}-{stamp}-retry", "\u0000" * 3]
        for text in notes:
            with self.subTest(text=text):
                shutil.rmtree(self.logs)
                self.logs.mkdir()
                self.db.execute("DELETE FROM note WHERE item=?", (self.item,))
                self.db.commit()
                folder = self.shots(f"shots-{self.done}-{stamp}", days=40, files=("root-dark-1440.png",))
                log = self.log(f"prepare-{self.done}-{stamp}-retry2.log", days=40)
                if text:
                    add_note(self.db, self.item, "comment", text)

                self.assertEqual(expire_lane_logs(self.db, self.lanes, now=NOW), (2, []))
                self.assertFalse(folder.exists() or log.exists())

    @hub_only
    def test_a_log_of_an_item_this_database_does_not_hold_stays(self):
        stranger = self.log("prepare-99999-20260801T010203.log", days=40)

        pruned = prune(self.db, self.backup(), now=NOW, lane_root=self.lanes)

        self.assertTrue(stranger.exists())
        self.assertEqual(pruned.counts["lane_logs"], 0)

    def test_the_lane_root_is_the_variable_else_the_state_default(self):
        from sd_db.retention import lane_log_root

        home = str(self.root / "nohome")
        self.assertEqual(lane_log_root({"HOME": home, "SD_LANE_ROOT": "/lanes"}), Path("/lanes"))
        self.assertEqual(lane_log_root({"HOME": home, "XDG_STATE_HOME": "/state"}), Path("/state/sd/lanes"))

    @hub_only
    def test_a_missing_lane_root_removes_nothing(self):
        pruned = prune(self.db, self.backup(), now=NOW, lane_root=self.root / "unmounted")

        self.assertEqual(pruned.counts["lane_logs"], 0)


class ParkCase(PruneCase):
    """Items seeded with a backdated last touch, for the park rules."""

    def seed(self, *, days, priority=4, status="planning", note_days=None, piece=None, due=None, kind="task",
             seconds=0, ran=False, recurrence=None):
        item = create_item(self.db, kind=kind, title=f"P{priority} {status} {days}d", repo=str(self.repo),
                           status=status, priority=priority, due=due)
        if ran:
            create_build(self.db, role="author", status="done", item=item)
        touched = ago(days=days, seconds=seconds)
        self.db.execute("UPDATE item SET created_at=?, updated_at=?, piece=?, recurrence=? WHERE id=?",
                        (touched, touched, piece, recurrence, item))
        self.db.execute("UPDATE note SET timestamp=? WHERE item=?", (touched, item))
        self.db.commit()
        if note_days is not None:
            note = add_note(self.db, item, "comment", "still wanted", session="operator")
            self.db.execute("UPDATE note SET timestamp=? WHERE id=?", (ago(days=note_days), note))
            self.db.commit()
        return item

    def parked_at(self, item):
        """The time `item` parked, or None while it is not parked (sd:11275)."""
        row = self.db.execute("SELECT status, fields FROM item WHERE id=?", (item,)).fetchone()
        return json.loads(row["fields"])["park"]["at"] if row["status"] == "parked" else None

    def parked_from(self, item):
        return json.loads(self.db.execute("SELECT fields FROM item WHERE id=?", (item,)).fetchone()[0])["park"]["from"]


class TheUntouchedP4(ParkCase):
    """sd:3007: a P4 item untouched for thirty days is parked, and stays readable."""

    def test_only_an_open_p4_untouched_for_thirty_days_is_parked(self):
        stale = self.seed(days=31)
        blocked = self.seed(days=40, status="blocked")
        young = self.seed(days=29)
        noted = self.seed(days=31, note_days=5)
        p3 = self.seed(days=31, priority=3)
        done = self.seed(days=31, status="done")
        piece = self.seed(days=31, piece="essay-one")
        dated = self.seed(days=31, due="2027-01-01")

        self.assertEqual(retention.park_untouched(self.db, now=NOW), [stale, blocked])

        self.assertEqual([self.parked_at(item) is not None for item in (stale, blocked)], [True, True])
        for item in (young, noted, p3, done, piece, dated):
            self.assertIsNone(self.parked_at(item), item)
        # The status moves to parked, the one it left kept for Unpark, with a note saying who and why (sd:11275).
        self.assertEqual((self.status_of(blocked), self.parked_from(blocked)), ("parked", "blocked"))
        note = self.db.execute("SELECT kind, session, body FROM note WHERE item=? ORDER BY id DESC LIMIT 1",
                               (stale,)).fetchone()
        self.assertEqual((note["kind"], note["session"]), ("comment", RETENTION))
        self.assertIn("untouched for 30 days", note["body"])
        # A second night finds nothing more.
        self.assertEqual(retention.park_untouched(self.db, now=NOW + timedelta(days=1)), [])

    def test_an_item_with_unreadable_fields_is_skipped_not_the_whole_sweep(self):
        """Lead review of build/sd-3003: one stale row with fields '{not json' refused its park and rolled back
        every park of the night, before the prune wrote its report."""
        healthy = self.seed(days=31)
        broken = self.seed(days=31)
        self.db.execute("UPDATE item SET fields='{not json' WHERE id=?", (broken,))
        self.db.commit()
        self.assertEqual(retention.park_untouched(self.db, now=NOW), [healthy])
        self.assertIsNotNone(self.parked_at(healthy))
        self.assertEqual(self.status_of(broken), "planning")

    def test_a_parked_item_leaves_the_backlog_and_stays_searchable(self):
        stale = self.seed(days=31)
        retention.park_untouched(self.db, now=NOW)
        self.assertNotIn(stale, [row["id"] for row in reads.backlog_items(self.db)])
        self.assertIn(stale, [row["id"] for row in reads.capture_items(self.db)])
        self.assertEqual(workflow.item_state(self.db, stale)["item"]["id"], stale)

    @hub_only
    def test_the_prune_parks_and_its_report_names_the_items(self):
        stale = self.seed(days=31)
        pruned = prune(self.db, self.backup(), now=NOW)
        self.assertEqual(pruned.counts["parked"], 1)
        report = self.db.execute("SELECT * FROM item WHERE id=?", (pruned.report,)).fetchone()
        self.assertEqual(json.loads(report["fields"])["report"]["removed"]["parked"], 1)
        text = json.loads(report["body"])["text"]
        self.assertIn("1 untouched item(s) parked", text)
        self.assertIn(f"Parked: {self.repo.name} sd:{stale}\n", text)


class TheIdlePlanningItem(ParkCase):
    """sd:6008, sd:11319: a planning item untouched ninety days is parked, run or not."""

    def last_note(self, item):
        return self.db.execute("SELECT kind, session, body FROM note WHERE item=? ORDER BY id DESC LIMIT 1",
                               (item,)).fetchone()

    def test_an_item_with_an_open_question_is_never_parked(self):
        """Lane review of build/sd-3052: a draft's open question went quiet for ninety days, the prune parked its
        item, and Decisions, which skips parked items, hid the question the operator still owed."""
        asked = self.seed(days=91, priority=2, ran=True)
        p4 = self.seed(days=31)
        for item in (asked, p4):
            note = add_note(self.db, item, "question", "Which reading?\nOption: a (Recommended)\nOption: b",
                            session="operator")
            self.db.execute("UPDATE note SET timestamp=? WHERE id=?", (ago(days=200), note))
        self.db.commit()
        self.assertEqual(retention.park_untouched(self.db, now=NOW), [])

    def test_an_item_with_an_open_action_is_never_parked(self):
        """Lead review of build/sd-3052: Followups skips parked items too, so an open action hid the same way."""
        owed = self.seed(days=91, priority=2, ran=True)
        note = add_note(self.db, owed, "action", "Look at the log, then requeue or cancel.", session="operator")
        self.db.execute("UPDATE note SET timestamp=? WHERE id=?", (ago(days=200), note))
        self.db.commit()
        self.assertEqual(retention.park_untouched(self.db, now=NOW), [])

    def test_a_drafted_item_waiting_on_decide_is_never_parked(self):
        """Lead review of build/sd-3052: Decide's Drafts group lists a planning item whose draft is done, parked or
        not; Mark ready then left it parked, and pickup skipped it. A done draft waits on the operator."""
        drafted = self.seed(days=91, priority=2)
        build = create_build(self.db, role="author", status="done", item=drafted)
        self.db.execute("UPDATE build SET scope = 'draft' WHERE id = ?", (build,))
        self.db.commit()
        self.assertEqual(retention.park_untouched(self.db, now=NOW), [])

    def test_only_a_planning_item_idle_past_ninety_days_is_parked(self):
        idle = self.seed(days=91, priority=2)
        unprioritised = self.seed(days=91, priority=None, kind="idea")
        past = self.seed(days=90, seconds=1, priority=1)
        exact = self.seed(days=90, priority=2)
        ran = self.seed(days=200, priority=2, ran=True)
        ready = self.seed(days=200, priority=2, status="ready")
        blocked = self.seed(days=200, priority=3, status="blocked")
        recurring = self.seed(days=200, priority=2, recurrence="FREQ=WEEKLY")
        dated = self.seed(days=200, priority=2, due="2026-01-01")
        report = self.seed(days=200, priority=None, kind="report")
        followup = self.seed(days=200, priority=None, kind="followup")
        piece = self.seed(days=200, priority=2, piece="essay-two")
        noted = self.seed(days=200, priority=2, note_days=89)

        self.assertEqual(retention.park_untouched(self.db, now=NOW), [idle, unprioritised, past, ran])

        for item in (exact, ready, blocked, recurring, dated, report, followup, piece, noted):
            self.assertIsNone(self.parked_at(item), item)
        note = self.last_note(idle)
        self.assertEqual((note["kind"], note["session"]), ("comment", RETENTION))
        self.assertEqual(note["body"], "Parked: stale: untouched 90 days")
        self.assertEqual((self.status_of(idle), self.parked_from(idle)), ("parked", "planning"))
        # A second run finds nothing more; the next day the exact one is past.
        self.assertEqual(retention.park_untouched(self.db, now=NOW), [])
        self.assertEqual(retention.park_untouched(self.db, now=NOW + timedelta(days=1)), [exact])

    def test_a_parked_item_keeps_its_stamp_and_gets_no_second_note(self):
        item = self.seed(days=200, priority=2)
        park(self.db, item, who="operator")
        self.db.commit()
        earlier = self.parked_at(item)
        notes = self.db.execute("SELECT count(*) FROM note WHERE item=?", (item,)).fetchone()[0]

        self.assertEqual(retention.park_untouched(self.db, now=NOW), [])

        self.assertEqual(self.parked_at(item), earlier)
        self.assertEqual(self.db.execute("SELECT count(*) FROM note WHERE item=?", (item,)).fetchone()[0], notes)

    def test_a_stale_p4_planning_item_is_parked_once_by_the_p4_rule(self):
        item = self.seed(days=200)

        self.assertEqual(retention.park_untouched(self.db, now=NOW), [item])

        bodies = [row[0] for row in self.db.execute(
            "SELECT body FROM note WHERE item=? AND session=?", (item, RETENTION))]
        self.assertEqual(bodies, ["planning -> parked by retention", "Parked: P4 untouched for 30 days"])


if __name__ == "__main__":
    unittest.main()
