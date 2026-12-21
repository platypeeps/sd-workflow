"""sd:13039. An approved rebase branch lands on a base that moved, without a push.

One test per row of the failure table in `docs/work/2026-12-21-landing-receipt/design.md`. The rig is
`test_sd_ship`'s: real bare Git and the shared GitHub double, with a base that allows only rebase merges,
needs one approval and does not require strict checks.
"""

from __future__ import annotations

import json
import sqlite3
import unittest
from unittest.mock import patch

from sd_db import create_item
from sd_db import ship as receipts
from sd_db.repos import set_declaration
from sd_db.testing.family import patch_family
from sd_db.testing.remote import RemoteRefusal, _git

from tests import test_sd_ship as fixture

ship = fixture.ship
LATER = "later main work\n\nAuthored-with: human"


class LandingGate(unittest.TestCase):
    # Borrowed, not inherited: a subclass would run every `DeclaredGapCase` test again.
    args, operation, prepare = fixture.ShipCase.args, fixture.ShipCase.operation, fixture.ShipCase.prepare
    puts, gate_posts = fixture.DeclaredGapCase.puts, fixture.DeclaredGapCase.gate_posts
    accepted = staticmethod(fixture.DeclaredGapCase.accepted)
    gating_rules = staticmethod(fixture.DeclaredGapCase.gating_rules)

    def setUp(self):
        fixture.DeclaredGapCase.setUp(self)
        self.set_rules(strict=False)
        self.double.review_decision = "APPROVED"
        set_declaration(self.connection, str(self.operator), "status",
                        {"accepted_gaps": [self.accepted("strict", {"strict": False, "bypass": []})]})
        self.ci = "local"
        reader = patch.object(ship.sd_lib, "repo_ci", lambda connection, root: self.ci)
        reader.start()
        self.addCleanup(reader.stop)
        sleep = patch.object(ship.time, "sleep")
        sleep.start()
        self.addCleanup(sleep.stop)
        fixture.ShipCase.rebase_branch(self)

    def set_rules(self, *, strict):
        rules = self.gating_rules()
        rules[1]["parameters"].update(required_approving_review_count=1, allowed_merge_methods=["rebase"])
        rules[2]["parameters"].update(strict_required_status_checks_policy=strict)
        self.double.rules = [*rules, {"type": "required_linear_history", "ruleset_id": 42}]
        self.double.rulesets = {42: {"id": 42, "name": "main", "enforcement": "active", "bypass_actors": []}}

    def deliver(self, *extra):
        """The lane's prepare, `--deliver --catch-up`, or a review restart, which refuses that flag. Answers the head."""
        acceptance = self.directory / "acceptance.json"
        acceptance.write_text(json.dumps({"item": self.item, "complete": True, "criteria": [
            {"criterion": "actual scope", "passed": True, "evidence": "fixture-check-pass"}]}))
        result = self.prepare("--deliver", "--acceptance-file", str(acceptance),
                              *([] if "--restart-review" in extra else ["--catch-up"]), *extra)
        self.assertEqual(result["phase"], "ready_to_send")
        pull = next(iter(self.remote.pull_requests.values()))
        pull.checks = [{"name": "route", "status": "completed", "conclusion": "success",
                        "head_sha": self.head(), "app": {"id": 7}}]
        return self.head()

    def merge(self):
        return self.operation("merge", "--manual", "--expected-head", self.head()).merge()

    def head(self):
        return _git(self.root, "rev-parse", "HEAD")

    def published(self):
        return self.remote.rev_parse("topic")

    def main_moves(self, files=None):
        return self.remote.commit_on("main", LATER, files=files or {"later.py": "later = 1\n"})

    def receipt(self):
        return receipts.read(self.connection, receipts.receipt_key(self.remote.slug, "topic", self.item))[1]

    def status(self):
        return self.connection.execute("SELECT status FROM item WHERE id = ?", (self.item,)).fetchone()[0]

    def refused(self, code):
        with self.assertRaises(ship.Refusal) as caught:
            self.merge()
        self.assertEqual(caught.exception.workflow["blocker"]["code"], code, caught.exception)
        return caught.exception

    def pushes(self):
        """Every `git push` this process runs from here on."""
        seen, real = [], ship.git

        def git(root, *args, **kwargs):
            if args[0] == "push" and "--delete" not in args:  # reconcile removes the merged branch
                seen.append(args)
            return real(root, *args, **kwargs)
        door = patch_family(ship, "git", git)
        door.start()
        self.addCleanup(door.stop)
        return seen

    def main_moves_after_the_gate(self):
        real, moved = ship.sd_local_gate.local_gate, []

        def gate(*args, **kwargs):
            result = real(*args, **kwargs)
            if not moved:
                moved.append(self.main_moves({"raced.py": "raced = 1\n"}))
            return result
        door = patch.object(ship.sd_local_gate, "local_gate", gate)
        door.start()
        self.addCleanup(door.stop)

    def test_a_published_rebase_tip_is_not_caught_up(self):
        head = self.deliver()
        passes = len(self.receipt()["passes"])
        moved, pushes = self.main_moves(), self.pushes()
        self.assertEqual(self.deliver(), head)
        self.assertEqual((self.published(), pushes), (head, []))
        self.assertNotEqual(_git(self.root, "merge-base", head, moved), moved)
        self.assertEqual(len(self.receipt()["passes"]), passes, "the stored review pass stands")

    def test_a_crash_after_the_rebase_push_prepares_again(self):
        self.double.no_create_result = True
        with self.assertRaises(ship.Refusal):
            self.deliver()
        self.assertEqual(self.published(), self.head())
        self.double.no_create_result = False
        self.assertEqual(self.published(), self.deliver())

    def test_a_commit_above_the_tip_is_pushed_and_waits_on_review(self):
        head = self.deliver()
        fixture.ShipCase.changed(self, "fix.py")
        _git(self.root, "commit", "-q", "-m", f"fix: the finding\n\nRefs: sd:{self.item}\nAuthored-with: human")
        self.assertNotEqual(self.takes_the_base_in(), head)
        self.double.review_decision = "REVIEW_REQUIRED"  # GitHub dismissed the approval on the push
        self.refused("approval_required")
        self.assertEqual(self.puts(), 0)

    def test_a_changed_claim_writes_the_tip_again(self):
        head = self.deliver()
        other = create_item(self.connection, kind="task", title="other", status="in_progress",
                            repo=str(self.operator), branch="topic")
        self.orphaned("--item", str(other))
        changed = self.deliver("--restart-review", "the claim changed", "--item", str(other))
        self.assertNotEqual(changed, head)
        self.assertEqual(self.published(), changed)
        self.assertIn(f"Delivers: sd:{other}", _git(self.root, "show", "-s", "--format=%B", changed))

    def orphaned(self, *extra):
        """A prepare that writes the tip again, which the review it had does not cover."""
        with self.assertRaises(ship.Refusal) as caught:
            self.deliver(*extra)
        self.assertEqual(caught.exception.workflow["blocker"]["code"], "reviewed_head_orphaned", caught.exception)

    def takes_the_base_in(self):
        """The path before sd:13039 once the base moves: prepare refuses, then a rebase by hand is pushed."""
        moved = self.main_moves()
        self.orphaned()
        _git(self.root, "fetch", "-q", "origin")
        _git(self.root, "rebase", "-q", "origin/main")
        head = self.deliver("--restart-review", "the branch was rebased")
        self.assertEqual(self.published(), head)
        self.assertEqual(_git(self.root, "merge-base", head, moved), moved)
        return head

    def test_strict_or_unread_rules_take_the_old_path(self):
        for name in ("strict", "unread", "remote ci"):
            with self.subTest(name):
                self.doCleanups()
                self.setUp()
                self.deliver()
                if name == "strict":
                    self.set_rules(strict=True)
                elif name == "unread":
                    self.remote.protection = RemoteRefusal(500, "no answer")
                else:
                    self.ci = "github"
                self.takes_the_base_in()

    def test_a_pull_request_not_open_at_the_tip_takes_the_old_path(self):
        self.deliver()
        next(iter(self.remote.pull_requests.values())).state = "CLOSED"
        self.main_moves()
        self.orphaned()

    def test_a_behind_head_gates_the_merge_tree(self):
        """The item's check: one approval, a base that moved, no push, and the item closes."""
        head = self.deliver()
        moved, pushes = self.main_moves(), self.pushes()
        self.deliver()
        result = self.merge()
        self.assertEqual((result["phase"], result["delivery_pending"]), ("merged", False), result)
        self.assertEqual((self.published(), pushes), (head, []))
        self.assertEqual([call.path.rsplit("/", 1)[1] for call in self.gate_posts()], [head])
        stored = self.receipt()
        gated = stored["local_gate"]["head"]
        self.assertEqual(_git(self.root, "show", "-s", "--format=%P", gated).split(), [moved, head])
        self.assertEqual(_git(self.root, "show", f"{gated}:later.py"), "later = 1")
        tree = _git(self.root, "rev-parse", f"{gated}^{{tree}}")
        self.assertEqual(stored["landing_gate"], {"head": head, "onto": moved, "tree": tree})
        self.assertEqual(self.remote.rev_parse("main^{tree}"), tree)
        self.assertEqual(self.status(), "done")

    def commits(self, *steps):
        """The branch as one commit per `{file: text}` above the fixture's first, the last one the tip."""
        _git(self.root, "reset", "-q", "--hard", "HEAD~2")
        for files in steps:
            for name, text in files.items():
                (self.root / name).write_text(text)
            _git(self.root, "add", *files)
            _git(self.root, "commit", "-q", "-m", f"fix: {', '.join(files)}\n\nRefs: sd:{self.item}\nAuthored-with: human")
        _git(self.root, "push", "-q", "--force", "origin", "topic")  # as `lane enqueue` pushes the tip

    def test_a_replay_that_undoes_main_refuses_before_the_gate(self):
        """The branch sets a value and puts it back; main sets it too. A merge keeps main's value, a rebase undoes
        it, and the approved diff shows neither."""
        self.remote.commit_on("main", LATER, files={"x.py": "x = 0\n"})
        _git(self.root, "fetch", "-q", "origin")
        _git(self.root, "rebase", "-q", "origin/main")
        self.commits({"x.py": "x = 1\n", "y.py": "y = 1\n"}, {"x.py": "x = 0\n"})
        head = self.deliver()
        self.main_moves({"x.py": "x = 1\n"})
        self.deliver()
        self.assertIn("--restart-review", self.refused("merge_conflict").workflow["next_action"])
        self.assertEqual((self.gate_posts(), self.puts(), self.published()), ([], 0, head))

    def test_a_commit_main_already_holds_refuses_before_the_gate(self):
        """The rebase would drop the tip as empty, and the item's trailers with it."""
        self.commits({"fresh.py": "fresh = 1\n"}, {"shared.py": "shared = 1\n"})
        head = self.deliver()
        self.main_moves({"shared.py": "shared = 1\n"})
        self.deliver()
        self.assertIn(head[:12], str(self.refused("empty_commit")))
        self.assertEqual((self.gate_posts(), self.puts(), self.published()), ([], 0, head))

    def test_a_landing_conflict_refuses_before_the_gate(self):
        head = self.deliver()
        self.main_moves({"src.py": "value = 9\n"})
        self.deliver()
        self.assertIn("--restart-review", self.refused("merge_conflict").workflow["next_action"])
        self.assertEqual((self.gate_posts(), self.puts(), self.published()), ([], 0, head))

    def test_a_failed_landing_gate_saves_no_receipt(self):
        """The branch's own check passes; main's new GNUmakefile fails, so only the merge of both is red."""
        self.deliver()
        self.main_moves({"GNUmakefile": "check:\n\t@exit 1\n"})
        self.deliver()
        self.refused("ci_not_passing")
        self.assertEqual([call.body["state"] for call in self.gate_posts()], ["failure"])
        self.assertFalse(self.receipt().get("landing_gate"))
        self.assertEqual(self.puts(), 0)

    def test_a_base_moved_during_the_gate_refuses(self):
        head = self.deliver()
        self.main_moves()
        self.main_moves_after_the_gate()
        self.assertIn("merge again", self.refused("base_moved").workflow["next_action"])
        self.assertEqual(self.puts(), 0)
        self.assertEqual(self.merge()["phase"], "merged")
        self.assertEqual((self.published(), self.status()), (head, "done"))
        self.assertEqual(self.remote.rev_parse("main^{tree}"), self.receipt()["landing_gate"]["tree"])

    def test_a_base_moved_after_the_readiness_check_refuses(self):
        self.deliver()
        self.main_moves()
        real = ship.Ship.freeze_hold
        reads = []

        def moves(operation):  # the second read of the rules is after `ready`, before the last gate read
            real(operation)
            reads.append(1)
        with patch.object(ship.Ship, "require_copilot_clearance", lambda *_: self.main_moves({"raced.py": "x = 1\n"})), \
                patch.object(ship.Ship, "freeze_hold", moves):
            self.refused("base_moved")
        self.assertEqual((self.puts(), len(reads)), (0, 1))

    def test_a_refused_rebase_put_lands_nothing(self):
        head = self.deliver()
        moved = self.main_moves()
        self.double.fail_merge = RemoteRefusal(405, "This branch can't be rebased")
        with self.assertRaisesRegex(ship.Refusal, "has not confirmed"):
            self.merge()
        self.assertEqual((self.remote.rev_parse("main"), self.published(), self.status()), (moved, head, "in_progress"))
        self.double.fail_merge = None
        self.assertEqual(self.deliver(), head)
        self.assertEqual(self.merge()["phase"], "merged")

    def test_a_crash_after_the_put_reconciles(self):
        self.deliver()
        self.main_moves()
        with patch.object(ship.Ship, "reconcile", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.merge()
        self.assertEqual((self.puts(), self.status()), (1, "in_progress"))
        self.assertFalse(self.merge()["delivery_pending"])
        self.assertEqual((self.puts(), self.status()), (1, "done"))

    def test_a_landed_tree_that_was_not_gated_is_held(self):
        self.deliver()
        self.main_moves()
        real = self.double._route

        def route(method, path, body):
            if method == "PUT":
                self.main_moves({"raced.py": "raced = 1\n"})
            return real(method, path, body)
        self.double._route = route
        result = self.merge()
        self.assertEqual((result["phase"], result["delivery_pending"]), ("merged", True))
        self.assertEqual(result["workflow"]["blocker"]["code"], "base_advanced_at_merge")
        self.assertEqual(self.status(), "in_progress")

    def test_a_gated_landing_delivers_and_owes_closes(self):
        self.deliver()
        self.main_moves()
        commit = self.merge()["merge_commit"]
        self.assertEqual(self.status(), "done")
        self.assertEqual(self.receipt()["closing_owed"],
                         {"item": self.item, "commit": commit, "branch": "topic"})
        self.assertNotEqual(ship.sd_lib.delivered(self.operator, f"sd:{self.item}"), ship.sd_lib.YES)
        self.assertFalse(self.operation("reconcile").reconcile()["delivery_pending"], "a second reconcile agrees")

    def test_a_gated_landing_owes_nothing_until_it_is_delivered(self):
        """A debt saved before a delivery that fails would put `Closes:` for an open item on the next landing."""
        self.deliver()
        self.main_moves()
        with patch("sd_db.workflow.change_status", side_effect=sqlite3.OperationalError("DB write unavailable")):
            self.assertTrue(self.merge()["delivery_pending"])
        self.assertEqual(self.status(), "in_progress")
        self.assertFalse(self.receipt().get("closing_owed"))
        self.assertFalse(self.operation("reconcile").reconcile()["delivery_pending"])
        self.assertEqual((self.status(), self.receipt()["closing_owed"]["item"]), ("done", self.item))

    def test_a_later_debt_keeps_the_tip(self):
        head = self.deliver()
        owed = create_item(self.connection, kind="task", title="owed", status="done", repo=str(self.operator))
        fixture.ShipCase.owe(self, self.remote.slug, owed, "earlier")
        self.main_moves()
        self.assertEqual(self.deliver(), head)
        result = self.merge()
        self.assertEqual(result["phase"], "merged")
        self.assertNotIn(f"Closes: sd:{owed}", _git(self.remote.path, "log", "-1", "--format=%B", "main"))
        debt = receipts.read(self.connection, receipts.receipt_key(self.remote.slug, "earlier", owed))[1]
        self.assertFalse(debt.get("closing_paid"), "the debt waits for the next landing")

    def test_a_carried_debt_that_moved_repository_makes_the_tip_stale(self):
        """The tip's `Closes:` names an item this repository no longer holds, so it must not land."""
        owed = create_item(self.connection, kind="task", title="owed", status="done", repo=str(self.operator))
        fixture.ShipCase.owe(self, self.remote.slug, owed, "earlier")
        self.assertIn(f"Closes: sd:{owed}", _git(self.root, "show", "-s", "--format=%B", self.deliver()))
        identity = receipts.identity
        moved = patch.object(receipts, "identity", lambda connection, item: {"repo": {"remote": "https://github.com/else/where"}}
                             if item == owed else identity(connection, item))
        moved.start()
        self.addCleanup(moved.stop)
        self.refused("rebase_tip_stale")
        self.assertEqual(self.puts(), 0)

    def test_a_kept_tip_still_holds_its_earlier_commits_to_the_convention(self):
        """The convention changed since the first prepare: a kept branch lands its earlier commits as they are."""
        self.commits({"a_long_file_name.py": "a = 1\n"}, {"b.py": "b = 1\n"})
        head = self.deliver()
        set_declaration(self.connection, str(self.operator), "policy",
                        {"merge_method": "rebase", "commit_convention": {"title_max": 20}})
        with self.assertRaisesRegex(ship.Refusal, "refuses commit .*a_long_file_name") as caught:
            self.deliver()
        self.assertEqual(caught.exception.workflow["blocker"]["code"], "commit_convention")
        self.assertEqual(self.published(), head)


if __name__ == "__main__":
    unittest.main()
