"""`sd-ship hotfix pin --item N` (sd:12912): the prerequisites at the head, the hub pin, then the super mark."""

from __future__ import annotations

import os
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from sd_db import connect, create_item, initialise, upsert_repo, workflow
from sd_db.database import Patient

from tests.clean_env import clean_environment

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bin"))
sys.path.insert(1, str(ROOT / "lib" / "sd_pack"))

import sd_ship_hotfix  # noqa: E402
from sd_ship_remote import Refusal  # noqa: E402


def git(cwd: pathlib.Path, *argv: str) -> str:
    return subprocess.run(["git", *argv], cwd=cwd, check=True, capture_output=True, text=True,
                          env=clean_environment(GIT_AUTHOR_NAME="operator", GIT_AUTHOR_EMAIL="operator@example.test",
                                                GIT_COMMITTER_NAME="operator",
                                                GIT_COMMITTER_EMAIL="operator@example.test")).stdout.strip()


class Pin(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.tmp = pathlib.Path(scratch.name).resolve()
        self.repo = self.tmp / "pack"
        (self.repo / "lib/sd_db").mkdir(parents=True)
        (self.repo / "bin").mkdir()
        (self.repo / "bin/sd_install.py").write_text("# the pack's installer: repo-sync's mark of a pack\n")
        git(self.tmp, "init", "-q", "-b", "main", str(self.repo))
        git(self.repo, "remote", "add", "origin", "https://github.com/example/pack.git")
        (self.repo / "lib/sd_db/schema.py").write_text("SCHEMA_VERSION = 1\n")
        (self.repo / "README.md").write_text("pack\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-q", "-m", "base")
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        git(self.repo, "checkout", "-q", "-b", "topic")
        (self.repo / "README.md").write_text("pack, fixed\n")
        git(self.repo, "commit", "-q", "-am", "fix: the lane")
        self.head = git(self.repo, "rev-parse", "HEAD")
        before = os.getcwd()
        os.chdir(self.repo)
        self.addCleanup(os.chdir, before)
        self.database = self.tmp / "sd.db"
        initialise(self.database)
        self.connection = Patient(connect(self.database))  # as `sd-ship` holds it
        self.addCleanup(self.connection.close)
        # The hub's pack checkout, the one repo-sync refreshes, is the registered row; the item's worktree is a
        # worktree of it that no row names, as a builder's is, so the origin finds the row (`registered_for`).
        self.hub = self.tmp / "sd-workflow"  # a hotfix mark is for the pack and system only (sd:12792)
        git(self.repo, "worktree", "add", "-q", "--detach", str(self.hub), "main")
        upsert_repo(self.connection, str(self.hub), remote="https://github.com/example/pack.git")
        self.item = create_item(self.connection, kind="task", title="Lane fix", status="in_progress",
                                repo=str(self.hub))
        # The branch delivers the item, as a builder's commit does: its trailer names it.
        git(self.repo, "commit", "-q", "--amend", "-m", f"fix: the lane\n\nCloses: sd:{self.item}")
        self.head = git(self.repo, "rev-parse", "HEAD")
        self.environ = {"XDG_STATE_HOME": str(self.tmp / "state"), "HOME": str(self.tmp)}
        self.calls: list[tuple] = []
        self.record_for: tuple[str, int] | None = None  # what the fake refresh writes; None writes nothing
        self.published: tuple[bool, str] = (True, "")
        for name, fake in (("head_review", self.review), ("head_gate", self.gate), ("sync", self.sync),
                           ("push_pin_head", self.publish)):
            patcher = patch.object(sd_ship_hotfix, name, fake)
            patcher.start()
            self.addCleanup(patcher.stop)
        # The clone the installed sd-ship serves from: an older commit, its origin the pack's former name, which
        # GitHub redirects. Neither its origin nor its head says which checkout is the pack or what the hub runs.
        self.serving = self.tmp / "serving"
        git(self.tmp, "clone", "-q", str(self.repo), str(self.serving))
        git(self.serving, "remote", "set-url", "origin", "git@github.com:example/old-pack.git")
        git(self.serving, "checkout", "-q", "--detach", "origin/main")
        patcher = patch.object(sd_ship_hotfix, "BIN", self.serving / "bin", create=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.reviewed: tuple[dict | None, str] = ({"status": "clean"}, "the clean pass covers it")
        self.gated = {"status": "success", "summary": "sd-check passed"}
        self.synced: tuple[int | None, str] = (0, "hotfix pin: set")
        self.records_anyway = False  # the fake refresh writes the record even when it fails after
        self.interrupt = False  # the fake refresh is interrupted once it wrote what it writes

    def review(self, connection, root, repository, branch, head):
        self.calls.append(("review", repository, branch, head))
        return self.reviewed

    def gate(self, root, head, database):
        self.calls.append(("gate", head))
        return self.gated

    def publish(self, root, branch, head):
        self.calls.append(("publish", branch, head))
        return self.published

    def sync(self, head, item, environ):
        self.calls.append(("sync", head, item))
        if self.synced[0] == 0 or self.records_anyway:
            commit, number = self.record_for or (head, item)
            record = sd_ship_hotfix.pin_record(environ)
            record.parent.mkdir(parents=True, exist_ok=True)
            record.write_text(f"commit={commit}\nitem={number}\nstarted=1\nmain={'b' * 40}\n")
        if self.interrupt:
            raise KeyboardInterrupt
        return self.synced

    def pin(self) -> dict:
        return sd_ship_hotfix.pin(self.connection, self.item, self.database, self.environ)

    def mark(self) -> str | None:
        return workflow.item_hotfix(workflow.item_state(self.connection, self.item)["item"])

    def refused(self, said: str) -> Refusal:
        with self.assertRaises(Refusal) as caught:
            self.pin()
        self.assertIn(said, str(caught.exception))
        self.assertIsNone(self.mark(), "a refused pin marks nothing")
        return caught.exception

    def test_a_reviewed_gated_head_is_pinned_then_marked_super(self):
        result = self.pin()
        self.assertEqual(self.calls, [("review", "example/pack", "topic", self.head), ("gate", self.head),
                                      ("publish", "topic", self.head), ("sync", self.head, self.item)])
        self.assertTrue(result["ok"])
        self.assertEqual((result["head"], result["pin"]["commit"], result["pin"]["item"]),
                         (self.head, self.head, str(self.item)))
        self.assertEqual(self.mark(), "super")
        notes = workflow.item_state(self.connection, self.item)["notes"]
        self.assertTrue(notes[-1]["body"].endswith(f"the hub is pinned at {self.head}"))

    def test_no_review_pass_at_the_head_refuses_before_the_gate(self):
        self.reviewed = (None, "none recorded for topic")
        self.refused("no passing branch review covers")
        self.assertEqual([call[0] for call in self.calls], ["review"])

    def test_a_failing_gate_refuses_and_nothing_moves(self):
        self.gated = {"status": "failure", "summary": "make check failed"}
        self.refused("the gate did not pass")
        self.assertNotIn("sync", [call[0] for call in self.calls])

    def test_a_head_that_changes_the_sd_db_build_refuses_before_any_check(self):
        (self.repo / "lib/sd_db/schema.py").write_text("SCHEMA_VERSION = 2\n")
        git(self.repo, "commit", "-q", "-am", "feat: schema 2")
        self.refused("changes the sd_db build")
        self.assertEqual(self.calls, [])

    def test_a_head_behind_the_hub_refuses_before_any_check_even_with_a_stale_origin_ref(self):
        """Pinning a head that lacks what the hub runs would roll the hub back past fixes that landed; the
        worktree's cached origin/main is stale here, as it is when the hub refreshed after the branch fetched."""
        (self.hub / "NOTES.md").write_text("a landed lane fix\n")
        git(self.hub, "add", "NOTES.md")
        git(self.hub, "commit", "-q", "-m", "fix: landed on main")
        self.refused("the commit the hub runs")
        self.assertEqual(self.calls, [])

    def test_a_push_that_fails_refuses_before_the_refresh(self):
        """Refresh fetches the head from origin: a head only this worktree holds would never pin."""
        self.published = (False, "rejected: non-fast-forward")
        self.refused("could not push")
        self.assertNotIn("sync", [call[0] for call in self.calls])

    def test_a_refused_or_stopped_refresh_marks_nothing(self):
        self.synced = (1, "!!! refused: --to: the hotfix pin of sd:9 at abc is live")
        self.assertIn("hotfix pin of sd:9", str(self.refused("exited 1")))
        self.synced = (None, "waiting for the lane hold")
        self.assertEqual(self.refused("was stopped").workflow["blocker"]["code"], "hotfix_pin_unknown")

    def test_a_refresh_that_failed_after_writing_the_pin_marks_the_item_and_says_so(self):
        """A refresh that wrote the pin record for this head and item, then failed or was stopped (the hub-pin
        publication failed, a timeout, a Ctrl-C), leaves a live pin: the item is marked super so the two agree,
        and the failure is still reported, never as a refusal that moved nothing."""
        self.records_anyway = True
        for synced, said in (((1, "!!! failed: hub-pin not published"), "exited 1"),
                             ((None, "waiting for the satellites"), "was stopped")):
            with self.subTest(synced=synced):
                self.connection.execute("UPDATE item SET fields = NULL WHERE id = ?", (self.item,))
                self.connection.commit()
                self.synced = synced
                with self.assertRaises(Refusal) as caught:
                    self.pin()
                self.assertIn(said, str(caught.exception))
                self.assertIn(f"the hub is pinned at {self.head} and sd:{self.item} is marked super",
                              str(caught.exception))
                self.assertEqual(caught.exception.workflow["blocker"]["code"], "hotfix_pin_partial")
                self.assertEqual(self.mark(), "super")
        self.connection.execute("UPDATE item SET fields = NULL WHERE id = ?", (self.item,))
        self.connection.commit()
        self.synced, self.interrupt = (0, ""), True
        with self.assertRaises(KeyboardInterrupt):
            self.pin()
        self.assertEqual(self.mark(), "super", "an interrupt after the record was written still marks the item")

    def test_a_refresh_that_exits_0_with_another_record_marks_nothing(self):
        self.record_for = ("c" * 40, self.item)
        self.refused("the pin record names commit " + "c" * 40)

    def failing_mark(self, error: Exception):
        """`edit_item` that fails once the refresh ran, as the real mark after the pin; the dry runs before pass."""
        real = workflow.edit_item

        def edit(*args, **kwargs):
            if any(call[0] == "sync" for call in self.calls[self.before:]):
                raise error
            return real(*args, **kwargs)
        self.before = len(self.calls)
        return patch.object(workflow, "edit_item", edit)

    def test_a_mark_that_failed_after_the_pin_is_set_by_the_next_pin(self):
        """Whatever fails the mark once the hub moved, the refusal says the hub is pinned, and a second pin sets
        the mark: a workflow refusal, a database error, a hub that stopped answering."""
        for error in (workflow.WorkflowError("item changed"), sqlite3.OperationalError("database is locked"),
                      OSError("the hub did not answer")):
            with self.subTest(error=error), self.failing_mark(error):
                refusal = self.refused(f"the hub is pinned at {self.head}, but sd:{self.item} was not marked super")
                self.assertEqual(refusal.workflow["blocker"]["code"], "hotfix_mark_failed")
        self.pin()
        self.assertEqual(self.mark(), "super")
        self.assertEqual([call for call in self.calls if call[0] == "sync"], [("sync", self.head, self.item)] * 4)

    def test_a_recurring_item_the_edit_refuses_refuses_before_any_check_or_pin(self):
        """The mark is asked of the real edit, so a refusal no copy of its rules names still moves nothing: every
        edit of a recurring item with no due date is refused (`workflow._recurring`)."""
        self.connection.execute("UPDATE item SET recurrence = 'FREQ=WEEKLY', due = NULL WHERE id = ?", (self.item,))
        self.connection.commit()
        refusal = self.refused("a recurring item needs a due date")
        self.assertIn("nothing moved", str(refusal))
        self.assertEqual(self.calls, [], "no review, gate or refresh ran")

    def test_an_item_that_changed_during_the_gate_refuses_before_the_pin(self):
        """The item is read again once the gate passed: one closed or reclassified meanwhile moves nothing."""
        for change, said in (("status = 'done'", "is done"), ("status = 'planning', kind = 'idea'", "idea items")):
            self.calls.clear()
            self.connection.execute("UPDATE item SET status = 'in_progress', kind = 'task' WHERE id = ?", (self.item,))
            self.connection.commit()

            def gate(root, head, database, change=change):
                self.connection.execute(f"UPDATE item SET {change} WHERE id = ?", (self.item,))
                self.connection.commit()
                return self.gate(root, head, database)
            with self.subTest(change=change), patch.object(sd_ship_hotfix, "head_gate", gate):
                self.assertIn("nothing moved", str(self.refused(said)))
                self.assertEqual([call[0] for call in self.calls], ["review", "gate"], "no refresh ran")

    def enqueue(self, item: int, status: str, seq: int, closes: tuple[int, ...] = (), branch: str = "topic") -> None:
        """A row of lane entry `e<seq>` of the pack's queue, with the keys `sd_lane.enqueue_entry` stores: no
        `enqueue_seq`, which `lane list` adds from the order of each entry's first row. Call in enqueue order."""
        workflow.lane_store(self.connection, "example/pack",
                            {"id": f"e{seq}", "repository": "example/pack", "item": item, "closes": list(closes),
                             "status": status, "position": seq, "branch": branch})
        self.connection.commit()

    def test_an_item_whose_newest_lane_entry_ended_refuses_before_any_check_or_pin(self):
        """repo-sync returns a pin once the item's newest entry reads merged or cancelled: a pin made after a
        cancellation, before the replacement entry, would be returned by the next refresh."""
        for status in ("cancelled", "merged"):
            self.calls.clear()
            self.enqueue(self.item, "pending", 1)
            self.enqueue(self.item, status, 2)
            with self.subTest(status=status):
                self.assertIn("nothing moved", str(self.refused(f"newest lane entry is {status}")))
                self.assertEqual(self.calls, [])
        self.enqueue(self.item, "pending", 3)
        self.assertTrue(self.pin()["ok"], "a replacement entry, newest, lets the pin through")

    def test_a_bundle_member_refuses_and_names_the_lead_to_pin(self):
        """The lane orders an entry by its lead item's mark: a member marked super would not lead the queue."""
        lead = create_item(self.connection, kind="task", title="Bundle lead", status="in_progress",
                           repo=str(self.hub))
        self.enqueue(lead, "pending", 1, closes=(self.item,))
        self.assertIn(f"--item {lead}", self.refused(f"bundle lead sd:{lead}").workflow["next_action"])
        self.assertEqual(self.calls, [])

    def test_an_item_the_branch_does_not_name_refuses_before_any_check_or_pin(self):
        """A mistyped item with no lane entry: no commit of the branch names it, so its pin would never return."""
        other = create_item(self.connection, kind="task", title="Unrelated", status="in_progress",
                            repo=str(self.hub))
        self.connection.commit()
        self.item = other
        self.assertIn("nothing moved", str(self.refused(f"names sd:{other}")))
        self.assertEqual(self.calls, [])

    def test_a_satellite_refuses_before_anything_runs(self):
        """The pin moves the hub's own checkout: a machine a hub serves moves nothing."""
        from sd_db.remote import HubOnly
        with patch("sd_db.database.served_by", return_value="hub.example.test"):
            with self.assertRaises(HubOnly):
                self.pin()
        self.assertEqual(self.calls, [])
        self.assertIsNone(self.mark())

    def test_a_hub_already_pinned_at_the_head_needs_no_trailer_range(self):
        """A retry after a failed mark: the hub runs the head, the range is empty, and the pin record rules."""
        git(self.hub, "checkout", "-q", "--detach", self.head)
        self.assertIsNone(sd_ship_hotfix.refuse_undelivered(self.repo, self.hub, self.head, 999999))

    def test_an_item_queued_on_another_branch_refuses_before_any_check_or_pin(self):
        """Its lane entry returns the pin, so a pin of this branch under it runs code that entry never delivers."""
        self.enqueue(self.item, "pending", 1, branch="build/sd-other")
        self.assertIn("nothing moved", str(self.refused("rides build/sd-other, not topic")))
        self.assertEqual(self.calls, [])

    def test_a_lane_entry_that_ended_during_the_gate_refuses_before_the_pin(self):
        """The lane is read again once the gate passed, with the item: an entry cancelled meanwhile moves nothing."""
        self.enqueue(self.item, "pending", 1)

        def gate(root, head, database):
            self.enqueue(self.item, "cancelled", 1)
            return self.gate(root, head, database)
        with patch.object(sd_ship_hotfix, "head_gate", gate):
            self.refused("newest lane entry is cancelled")
        self.assertEqual([call[0] for call in self.calls], ["review", "gate"], "no push or refresh ran")

    def test_the_dry_runs_of_the_mark_write_nothing(self):
        """A pin refused after its dry run leaves the item as it was: no mark, no note, the same revision."""
        before = workflow.item_state(self.connection, self.item)
        self.gated = {"status": "failure", "summary": "make check failed"}
        self.refused("the gate did not pass")
        after = workflow.item_state(self.connection, self.item)
        self.assertEqual((after["revision"], len(after["notes"])), (before["revision"], len(before["notes"])))
        self.assertFalse(self.connection.in_transaction)

    def test_a_user_name_that_does_not_read_refuses_before_any_check_or_pin(self):
        with patch.object(sd_ship_hotfix.getpass, "getuser", side_effect=KeyError("uid")):
            self.assertIn("nothing moved", str(self.refused("the user's name does not read")))
        self.assertEqual(self.calls, [])

    def test_an_item_the_mark_would_refuse_refuses_before_any_check_or_pin(self):
        """Every row the super mark refuses is refused before the hub moves, so no pin is left locking out the
        intended one: a kind with its own editing workflow, and fields that do not read as an object."""
        idea = create_item(self.connection, kind="idea", title="Lane idea", status="planning", repo=str(self.hub))
        for item, said in ((idea, "idea items use their own editing workflow"),
                           (self.item, "has unreadable fields")):
            if item == self.item:
                self.connection.execute("UPDATE item SET fields = '[' WHERE id = ?", (item,))
                self.connection.commit()
            with self.subTest(item=item), self.assertRaises(Refusal) as caught:
                sd_ship_hotfix.pin(self.connection, item, self.database, self.environ)
            self.assertIn(said, str(caught.exception))
            self.assertIn("nothing moved", str(caught.exception))
        self.assertEqual(self.calls, [], "no review, gate or refresh ran")

    def test_an_item_of_another_repository_refuses_before_any_check_or_pin(self):
        """The item must belong to the pinned checkout's repository, as `sd-ship` asks of `--item` elsewhere: a pin
        for another repository's item would mark it super while the hub runs this branch."""
        other = self.tmp / "other"
        upsert_repo(self.connection, str(other), remote="https://github.com/example/other.git")
        foreign = create_item(self.connection, kind="task", title="Other fix", status="in_progress", repo=str(other))
        loose = create_item(self.connection, kind="task", title="No repo", status="in_progress")
        for item, said in ((foreign, f"belongs to {other}, not {self.hub}"),
                           (loose, "registered repository")):
            with self.subTest(item=item), self.assertRaises(Refusal) as caught:
                sd_ship_hotfix.pin(self.connection, item, self.database, self.environ)
            self.assertIn(said, str(caught.exception))
            self.assertIn("nothing moved", str(caught.exception))
            self.assertIsNone(workflow.item_hotfix(workflow.item_state(self.connection, item)["item"]))
        self.assertEqual(self.calls, [], "no review, gate or refresh ran")

    def test_the_pack_is_the_registered_checkout_not_the_serving_clones_origin(self):
        """The installed sd-ship serves from a clone whose origin is the pack's former name: the registry, not that
        origin, names the pack, so the pin of the real pack worktree goes ahead."""
        self.assertTrue(self.pin()["ok"])
        self.assertEqual(self.mark(), "super")

    def test_a_registered_repository_that_is_no_pack_refuses(self):
        """A registered checkout with no `bin/sd_install.py` is no pack to repo-sync (`hub_checkout`)."""
        git(self.hub, "rm", "-q", "bin/sd_install.py")
        git(self.hub, "commit", "-q", "-m", "chore: not a pack")
        git(self.repo, "merge", "-q", "--no-edit", git(self.hub, "rev-parse", "HEAD"))
        self.refused("is not the pack")
        self.assertEqual(self.calls, [])

    def test_the_sd_db_build_is_compared_with_the_hub_commit_not_a_stale_origin_ref(self):
        """The hub already runs schema 2 and the head merged it: against the worktree's stale origin/main the
        head would seem to move the sd_db build, against the hub commit it moves nothing."""
        (self.hub / "lib/sd_db/schema.py").write_text("SCHEMA_VERSION = 2\n")
        git(self.hub, "commit", "-q", "-am", "feat: schema 2, landed")
        git(self.repo, "merge", "-q", "--no-edit", git(self.hub, "rev-parse", "HEAD"))
        self.head = git(self.repo, "rev-parse", "HEAD")
        self.assertTrue(self.pin()["ok"])

    def test_a_head_that_moves_the_sd_db_build_past_the_hub_commit_refuses(self):
        """origin/main already holds schema 2 (fetched), the hub still runs 1: the pin would move the build."""
        (self.repo / "lib/sd_db/schema.py").write_text("SCHEMA_VERSION = 2\n")
        git(self.repo, "commit", "-q", "-am", "feat: schema 2")
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        self.refused("changes the sd_db build")
        self.assertEqual(self.calls, [])

    def test_another_repository_a_done_item_and_a_detached_head_refuse(self):
        git(self.repo, "remote", "set-url", "origin", "https://github.com/example/unregistered.git")
        self.refused("is not the pack")
        git(self.repo, "remote", "set-url", "origin", "https://github.com/example/pack.git")
        git(self.repo, "checkout", "-q", "--detach")
        self.refused("HEAD is detached")
        git(self.repo, "checkout", "-q", "topic")
        self.connection.execute("UPDATE item SET status = 'done' WHERE id = ?", (self.item,))
        self.connection.commit()
        self.refused("is done")
        self.assertEqual(self.calls, [])

    def test_a_pin_on_the_default_branch_refuses_before_anything_runs(self):
        """sd:15852: the pin pushes its head to the branch's own name on origin, and nothing named the default
        branch: on `main`, with a review and a gate that pass, the push went to `origin/main` with no merge lane."""
        git(self.repo, "checkout", "-q", "main")
        git(self.repo, "commit", "-q", "--allow-empty", "-m", f"fix: on main\n\nCloses: sd:{self.item}")
        refused = self.refused("HEAD is on main")
        self.assertIn("never to main", str(refused))
        self.assertEqual(self.calls, [], "a review, a gate or a push ran for a pin on the default branch")
        self.assertIsNone(self.mark())


class Command(unittest.TestCase):
    """`sd-ship hotfix pin`'s JSON: a fault of the machine's set-up is a refusal like any other, not a trace."""

    def test_a_config_error_is_reported_as_json(self):
        import io  # noqa: PLC0415
        import json  # noqa: PLC0415
        from contextlib import redirect_stdout  # noqa: PLC0415
        from types import SimpleNamespace  # noqa: PLC0415

        import sd_lib  # noqa: PLC0415
        import sd_ship_cli as ship  # noqa: PLC0415 - the verbs, split from bin/sd-ship (sd:11310)
        printed = io.StringIO()
        with patch.object(sd_ship_hotfix, "pin", side_effect=sd_lib.GitUnavailable("git timed out")), \
                redirect_stdout(printed):
            code = ship.hotfix_command(SimpleNamespace(command="hotfix", database=":memory:", item=1),
                                       lambda connection: connection, lambda path, write: sqlite3.connect(path),
                                       lambda: ":memory:", ())
        self.assertEqual(code, 3)
        result = json.loads(printed.getvalue())
        self.assertFalse(result["ok"])
        self.assertIn("git timed out", json.dumps(result))


class Sync(unittest.TestCase):
    """The real `sync`: the script's arguments, its exit, and a timeout that stops its children too."""

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.tmp = pathlib.Path(scratch.name)
        (self.tmp / "local-repo-sync").mkdir()
        self.script = self.tmp / "local-repo-sync" / "repo-sync.sh"
        self.environ = {**os.environ, "SYSTEM_TOOLS_ROOT": str(self.tmp)}

    def write(self, body: str) -> None:
        self.script.write_text("#!/bin/sh\n" + body)
        self.script.chmod(0o755)

    def test_it_passes_the_head_and_item_and_reports_the_exit(self):
        self.write('echo "args: $*"; exit 4\n')
        code, output = sd_ship_hotfix.sync("a" * 40, 12, self.environ)
        self.assertEqual((code, output.strip()), (4, f"args: refresh --to {'a' * 40} --item 12"))

    def test_a_timeout_stops_the_script_and_its_children(self):
        pid = self.tmp / "child.pid"
        self.write(f'sleep 60 & echo $! > "{pid}"; wait\n')
        with patch.object(sd_ship_hotfix, "SYNC_SECONDS", 1):
            code, _ = sd_ship_hotfix.sync("a" * 40, 12, self.environ)
        self.assertIsNone(code)
        child = int(pid.read_text())
        for _ in range(50):
            try:
                os.kill(child, 0)
            except ProcessLookupError:
                break
            time.sleep(0.1)
        else:
            os.kill(child, 9)
            self.fail("the refresh's child outlived the timeout")

    def test_an_interrupt_stops_the_script_and_its_children_then_propagates(self):
        """Ctrl-C while the refresh runs stops its process group before `pin` exits: the refresh leads its own
        session, so the terminal's interrupt never reaches it, and left running it would pin the hub with no mark
        to return it by."""
        pid = self.tmp / "child.pid"
        self.write(f'sleep 60 & echo $! > "{pid}"; wait\n')
        real = subprocess.Popen

        class Interrupted(real):
            def communicate(self, *args, **kwargs):
                if kwargs.get("timeout") == sd_ship_hotfix.SYNC_SECONDS:
                    for _ in range(50):
                        if pid.exists() and pid.read_text().strip():
                            break
                        time.sleep(0.1)
                    raise KeyboardInterrupt
                return super().communicate(*args, **kwargs)
        with patch.object(sd_ship_hotfix.subprocess, "Popen", Interrupted), self.assertRaises(KeyboardInterrupt):
            sd_ship_hotfix.sync("a" * 40, 12, self.environ)
        self.assertStopped(int(pid.read_text()))

    def assertStopped(self, child: int) -> None:
        for _ in range(50):
            try:
                os.kill(child, 0)
            except ProcessLookupError:
                return
            time.sleep(0.1)
        os.kill(child, 9)
        self.fail("the refresh's child outlived its stop")


if __name__ == "__main__":
    unittest.main()
