"""Bundle drop (pack sd:9709): one item out of an ended bundle, its lead included, on real git branches.

The revert recipe it replaces failed twice on one bundle (sd:9651): a subset Retry must name the lead, and a
reverted commit keeps its `Closes: sd:N`, so the merge would close the dropped item undone.
"""
import importlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from sd_db import (
    build,
    build_run,
    build_run_dispatch,
    operations,
    paths,
    runner,
    today,
    workflow,
    writes,
)
from sd_db.testing.family import patch_family, patch_family_multiple
from sd_db.writes import add_note, create_build, record_state, upsert_repo

from tests.clean_env import GIT_ISOLATION

from .test_build import START, Case, Kill, Probe

BIN = Path(__file__).resolve().parents[2] / "bin"
with mock.patch("sys.path", [str(BIN), str(BIN.parent / "lib" / "sd_pack"), *sys.path]):
    DROP = importlib.import_module("sd_bundle_drop")

IDENTITY = {"GIT_AUTHOR_NAME": "operator", "GIT_AUTHOR_EMAIL": "operator@example.test",
            "GIT_COMMITTER_NAME": "operator", "GIT_COMMITTER_EMAIL": "operator@example.test",
            **GIT_ISOLATION}


def git(cwd, *argv):
    return subprocess.run(["git", "-C", str(cwd), *argv], check=True, capture_output=True, text=True).stdout.strip()


class Repo(Case):
    """A real repository with an origin, and a three-item bundle built on it."""

    def setUp(self):
        super().setUp()
        # Every git child, the fixture's and the drop's own, inherits this process's environment: a hook's
        # `GIT_DIR` or `GIT_WORK_TREE` would point them at the operator's repository and its origin (round 25).
        kept = paths.git_env()
        env = mock.patch.dict("os.environ", {**kept, **IDENTITY}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        origin, self.repo = self.root / "origin.git", self.root / "repo"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
        subprocess.run(["git", "clone", "-q", str(origin), str(self.repo)], check=True, capture_output=True)
        (self.repo / "README").write_text("base\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "chore: base")
        git(self.repo, "push", "-q", "origin", "HEAD:main")
        git(self.repo, "remote", "set-head", "origin", "main")
        upsert_repo(self.db, str(self.repo), remote=str(origin), managed=1)

    def next_lead(self):
        """The id a lead drop reserves for its new lead: the next build id (round 10)."""
        return self.db.execute("SELECT MAX(id) + 1 FROM build").fetchone()[0]

    def drop(self, run, item):
        """Drop `item`; the kept bundle's new worktree, named by the lead the drop reserves (round 13)."""
        lead = self.next_lead()
        DROP.drop_item(self.db, build, item, who="operator")
        return Path(run["work_path"]).parent / f"repo-build-{lead}"

    def unmade(self, run):
        """No new worktree or branch is left for the lead a drop would reserve."""
        self.assertFalse((Path(run["work_path"]).parent / f"repo-build-{self.next_lead()}").exists())
        self.assertEqual(git(self.repo, "branch", "--list", f"build/sd-{self.next_lead()}"), "")

    def commit(self, work, name, text, message):
        (Path(work) / name).write_text(text)
        git(work, "add", "-A")
        git(work, "commit", "-q", "-m", message)

    def bundle(self, cite_second=True, asks=False, release=True, who="operator"):
        """Three items built on one branch, ended blocked: the lead's commit, the second's, a review fix citing the
        lead, the third's. (items, build ids, run). `cite_second` False: the second's commit is an
        uncited edit of the lead's file instead. `asks`: the run ends with a question of its own, on the lead.
        `who` queues it."""
        items = [self.item(repo=str(self.repo)) for _ in range(3)]
        build.queue(self.db, items, who=who)
        run = self.claim()
        work = Path(run["work_path"])
        git(self.repo, "worktree", "add", "-q", "-b", run["branch"], str(work), "origin/main")
        self.commit(work, "a.txt", "lead\n", f"feat: lead\n\nCloses: sd:{items[0]}")
        if cite_second:
            self.commit(work, "b.txt", "second\n", f"feat: second\n\nCloses: sd:{items[1]}")
        else:
            self.commit(work, "a.txt", "second\n", "fix: second")
        self.commit(work, "a.txt", "lead fixed\n", f"fix: review round\n\nLane review fix, repo sd:{items[0]}")
        self.commit(work, "c.txt", "third\n", f"feat: third\n\nCloses: sd:{items[2]}")
        build.write(self.db, run["id"], step="building", supervisor_pid=4242, supervisor_pgid=4242, supervisor_start=START)
        build.end(self.db, run["id"], "blocked", "3 review rounds left blockers: a.txt:1 lead",
                  question=f"Build run {run['id']} cannot rule on: x\nOption: A (Recommended)\nOption: B" if asks else None)
        if release:
            self.release()
        ids = [member["id"] for member in build.run(self.db, run["id"])["members"]]
        return items, ids, run

    def release(self):
        """The reap reads the supervisor gone and releases the ended run."""
        build.reap(self.db, probe=Probe(alive=False, group=False), kill=Kill(self.db))

    def delivers(self, item, name="1.txt", text="1\n"):
        """origin/main lands `item`'s work in a squash whose trailer delivers it, as `sd-ship` writes one."""
        self.main_moves(name, text)
        other = self.root / "other"
        git(other, "commit", "-q", "--amend", "-m", f"feat: landed (#1)\n\nDelivers: sd:{item}")
        git(other, "push", "-q", "-f", "origin", "HEAD:main")
        git(self.repo, "fetch", "-q", "origin")

    def main_moves(self, name, text):
        """origin/main gains a commit on `name`, made in a second clone."""
        other = self.root / "other"
        if not other.exists():
            subprocess.run(["git", "clone", "-q", str(self.root / "origin.git"), str(other)], check=True,
                           capture_output=True)
        git(other, "pull", "-q", "origin", "main")
        (other / name).write_text(text)
        git(other, "add", "-f", "-A")
        git(other, "commit", "-q", "-m", f"chore: main moves {name}")
        git(other, "push", "-q", "origin", "HEAD:main")
        git(self.repo, "fetch", "-q", "origin")

    def move(self, item):
        """`item` moves to another managed repository."""
        other = self.root / "other"
        upsert_repo(self.db, str(other), remote="https://example.test/other.git", managed=1)
        self.db.execute("UPDATE item SET repo = ? WHERE id = ?", (str(other), item))
        return other

    def files(self, work):
        return sorted(git(work, "ls-files", "--deduplicate").split())

    def closes(self, work):
        return git(work, "log", "--format=%B", "origin/main..HEAD")

class Drop(Repo):
    def test_dropping_a_member_keeps_the_others_commits_alone_and_builds_it_alone(self):
        items, (lead, second, third), run = self.bundle()
        work = Path(run["work_path"])
        old = git(work, "rev-parse", "HEAD")
        lead_id = self.next_lead()
        queued = DROP.drop_item(self.db, build, items[1], who="operator")
        new = work.parent / f"repo-build-{lead_id}"
        self.assertEqual(self.files(new), ["README", "a.txt", "c.txt"])
        self.assertEqual((new / "a.txt").read_text(), "lead fixed\n")
        self.assertNotIn(f"Closes: sd:{items[1]}", self.closes(new))
        self.assertEqual(git(new, "rev-list", "--count", "origin/main..HEAD"), "3")
        self.assertEqual(git(work, "rev-parse", "HEAD"), old, "the old branch keeps the dropped item's work")
        self.assertEqual([entry["item"] for entry in queued], [items[0], items[2], items[1]])
        self.assertEqual(queued[0]["id"], lead_id)
        self.assertFalse({entry["id"] for entry in queued} & {lead, second, third})
        self.assertEqual({runner.queue_state(self.db, ident)["status"] for ident in (lead, second, third)},
                         {"cancelled"})
        again = self.claim()
        self.assertEqual([member["item"] for member in build.run(self.db, again["id"])["members"]],
                         [items[0], items[2]])
        self.assertEqual((Path(again["work_path"]), again["branch"]), (new, f"build/sd-{lead_id}"))

    def test_dropping_the_lead_makes_a_kept_item_the_lead_on_a_fresh_branch(self):
        items, (lead, second, third), run = self.bundle()
        work = Path(run["work_path"])
        old = git(work, "rev-parse", "HEAD")
        lead_id = self.next_lead()
        DROP.drop_item(self.db, build, items[0], who="operator")
        self.assertEqual(git(work, "rev-parse", "HEAD"), old, "the old branch keeps the dropped item's work")
        again = self.claim()
        self.assertEqual([member["item"] for member in build.run(self.db, again["id"])["members"]], items[1:])
        self.assertEqual(again["build"], lead_id)
        new = Path(again["work_path"])
        self.assertEqual((new, again["branch"]), (work.parent / f"repo-build-{lead_id}", f"build/sd-{lead_id}"))
        self.assertEqual(git(new, "branch", "--show-current"), again["branch"])
        self.assertEqual(self.files(new), ["README", "b.txt", "c.txt"])
        self.assertNotIn(f"sd:{items[0]}", self.closes(new))
        self.assertEqual(runner.queue_state(self.db, lead)["status"], "cancelled")
        fresh = self.db.execute("SELECT status FROM build WHERE item = ? ORDER BY id DESC LIMIT 1",
                                (items[0],)).fetchone()
        self.assertEqual(fresh["status"], "queued")

    def test_an_uncited_commit_of_both_sides_refuses_and_writes_nothing(self):
        items, ids, run = self.bundle()
        work = Path(run["work_path"])
        (work / "b.txt").write_text("both\n")
        self.commit(work, "a.txt", "both\n", "fix: touches both")
        old = git(work, "rev-parse", "HEAD")
        with self.assertRaisesRegex(DROP.DropRefused, "cites no item"):
            DROP.drop_item(self.db, build, items[1], who="operator")
        self.assertEqual(git(work, "rev-parse", "HEAD"), old)
        self.assertEqual(self.statuses(items), ["blocked"] * 3)
        self.assertEqual({runner.queue_state(self.db, ident)["status"] for ident in ids}, {"blocked"})

    def test_a_refused_write_puts_the_branch_back(self):
        items, ids, run = self.bundle()
        work = Path(run["work_path"])
        old = git(work, "rev-parse", "HEAD")
        for item in (items[1], items[0]):
            with self.subTest(item=item), \
                    patch_family(build, "drop_writes", side_effect=build.BuildRefused("Drop refused: changed")), \
                    self.assertRaisesRegex(build.BuildRefused, "changed"):
                DROP.drop_item(self.db, build, item, who="operator")
            self.assertEqual((git(work, "rev-parse", "HEAD"), git(work, "branch", "--show-current")),
                             (old, run["branch"]))
            self.unmade(run)

    def test_a_drop_refuses_to_keep_a_member_marked_design(self):
        """Review round 2 of build/sd-2922 (sd:12044): a drop queued a kept member marked design since as code,
        past its design run. It refuses before the split and writes nothing."""
        items, ids, run = self.bundle()
        workflow.edit_item(self.db, items[1], {"work_kind": "design"}, who="operator")
        old = git(Path(run["work_path"]), "rev-parse", "HEAD")
        with self.assertRaisesRegex(DROP.DropRefused, f"Drop refused: sd:{items[1]} is a design item"):
            DROP.drop_item(self.db, build, items[2], who="operator")
        self.assertEqual(git(Path(run["work_path"]), "rev-parse", "HEAD"), old)
        self.unmade(run)
        self.assertEqual({runner.queue_state(self.db, ident)["status"] for ident in ids}, {"blocked"})
        # The shared writer refuses too, whoever calls it (Retry leaves such a member out before it).
        members = [{"id": ids[1], "item": items[1]}]
        with self.assertRaisesRegex(build.BuildRefused, f"Drop refused: sd:{items[1]} is a design item"):
            build._queue_members(self.db, members, {}, lead=ids[0], who="operator", finding="", parked="",
                                 how="a drop", verb="Drop")

    def test_a_drop_refuses_a_running_bundle(self):
        items = [self.item(repo=str(self.repo)) for _ in range(2)]
        build.queue(self.db, items, who="operator")
        self.claim()
        with self.assertRaisesRegex(DROP.DropRefused, "Drop refused: the run still holds its lease"):
            DROP.drop_item(self.db, build, items[1], who="operator")


class DropReview(Repo):
    """Review round 1 of pack sd:9709, class pass. Git state: a merge's resolution, ignored files, rollback order.
    Requeue: a kept item's newer build, and the dropped item bundled with fresh rows."""

    def test_a_merge_with_a_hand_resolution_refuses(self):
        items, ids, run = self.bundle()
        work = Path(run["work_path"])
        self.commit(work, "README", "branch side\n", f"fix: second readme\n\nCloses: sd:{items[1]}")
        self.main_moves("README", "main side\n")
        subprocess.run(["git", "-C", str(work), "merge", "-q", "origin/main"], capture_output=True)
        (work / "README").write_text("resolved by hand\n")
        git(work, "add", "README")
        git(work, "commit", "-q", "--no-edit")
        old = git(work, "rev-parse", "HEAD")
        with self.assertRaisesRegex(DROP.DropRefused, "merge .* resolves"):
            DROP.drop_item(self.db, build, items[1], who="operator")
        self.assertEqual(git(work, "rev-parse", "HEAD"), old)

    def test_a_clean_merge_of_main_still_drops(self):
        items, ids, run = self.bundle()
        work = Path(run["work_path"])
        self.main_moves("d.txt", "main\n")
        git(work, "merge", "-q", "--no-edit", "origin/main")
        self.assertEqual(self.files(self.drop(run, items[1])), ["README", "a.txt", "c.txt", "d.txt"])

    def test_a_kept_item_with_a_newer_build_refuses(self):
        items, ids, run = self.bundle()
        newer = create_build(self.db, role="author", status="blocked", item=items[2])
        # A newer build that ran: one that never ran owns nothing (`_current`, sd:9788).
        self.db.execute("UPDATE build SET scope = ?, run_count = 1 WHERE id = ?", (build.SCOPE, newer))
        work = Path(run["work_path"])
        old = git(work, "rev-parse", "HEAD")
        with self.assertRaisesRegex(DROP.DropRefused, f"sd:{items[2]} has a newer build, build {newer}"):
            DROP.drop_item(self.db, build, items[1], who="operator")
        self.assertEqual(git(work, "rev-parse", "HEAD"), old)

    def test_the_dropped_item_builds_alone_beside_fresh_rows(self):
        items, ids, run = self.bundle()
        DROP.drop_item(self.db, build, items[1], who="operator")
        other = self.item(repo=str(self.repo))
        build.queue(self.db, [other], who="operator")
        bundles = []
        while (claimed := self.claim()) is not None:
            bundles.append([member["item"] for member in build.run(self.db, claimed["id"])["members"]])
            build.write(self.db, claimed["id"], supervisor_pid=4242, supervisor_pgid=4242, supervisor_start=START)
            build.end(self.db, claimed["id"], "blocked", "fixture")
            build.reap(self.db, probe=Probe(alive=False, group=False), kill=Kill(self.db))
        self.assertIn([items[1]], bundles)
        self.assertEqual(sorted(sum(bundles, [])), sorted([*items, other]))


class DropRound2(Repo):
    """Review round 2 of pack sd:9709, class pass. Paths read as NUL-delimited lists keep every byte; a split no
    commit proves refuses; the lead must be one Retry would take; any interrupt after a ref moved rolls back."""


    def test_a_done_lead_refuses_a_member_drop(self):
        items, ids, run = self.bundle()
        self.db.execute("UPDATE item SET status = 'done' WHERE id = ?", (items[0],))
        with self.assertRaisesRegex(DROP.DropRefused, f"its lead sd:{items[0]} is done"):
            DROP.drop_item(self.db, build, items[1], who="operator")

    def test_a_dropped_item_no_commit_cites_refuses_an_uncited_commit(self):
        items, ids, run = self.bundle(cite_second=False)
        work = Path(run["work_path"])
        old = git(work, "rev-parse", "HEAD")
        with self.assertRaisesRegex(DROP.DropRefused, "cites no item"):
            DROP.drop_item(self.db, build, items[1], who="operator")
        self.assertEqual(git(work, "rev-parse", "HEAD"), old)

    def interrupted(self, when):
        """`_git` that raises `when(argv, check)`'s exception, or runs the real git."""
        real = DROP._git

        def fake(*argv, cwd, check=True):
            fault = when(argv, check)
            if fault:
                raise fault
            return real(*argv, cwd=cwd, check=check)
        return mock.patch.object(DROP, "_git", side_effect=fake)

    def test_ctrl_c_during_cherry_pick_puts_the_branch_back(self):
        items, ids, run = self.bundle()
        work = Path(run["work_path"])
        old = git(work, "rev-parse", "HEAD")
        def when(argv, check):
            return KeyboardInterrupt() if argv[0] == "cherry-pick" and "--abort" not in argv else None
        with self.interrupted(when), self.assertRaises(KeyboardInterrupt):
            DROP.drop_item(self.db, build, items[1], who="operator")
        self.assertEqual((git(work, "rev-parse", "HEAD"), git(work, "branch", "--show-current")), (old, run["branch"]))
        self.unmade(run)

    def test_a_failed_head_read_after_the_picks_puts_the_branch_back(self):
        items, ids, run = self.bundle()
        work = Path(run["work_path"])
        old = git(work, "rev-parse", "HEAD")
        picked = []

        def when(argv, check):
            picked.extend(["x"] if argv[0] == "cherry-pick" else [])
            return DROP.DropRefused("read failed") if picked and argv == ("rev-parse", "HEAD") and check else None
        with self.interrupted(when), self.assertRaisesRegex(DROP.DropRefused, "read failed"):
            DROP.drop_item(self.db, build, items[1], who="operator")
        self.assertEqual(git(work, "rev-parse", "HEAD"), old)
        self.unmade(run)


class DropRound3(Repo):
    """Review round 3 of pack sd:9709, class pass. The drop read stored bundle state raw, not through the readers the
    build uses: the repo key as a disk path (`paths.expand`, as `Supervisor`), and the branch's commits without the
    bundle's exclusions (`_in_group`, as `left`)."""

    def home_is_root(self):
        """HOME is the test root, so the repo is stored as the `~/repo` key, as on a real machine."""
        env = mock.patch.dict("os.environ", {"HOME": str(self.root)})
        env.start()
        self.addCleanup(env.stop)
        self.db.execute("UPDATE repo SET path = '~/repo' WHERE path = ?", (str(self.repo),))

    def test_a_home_key_repo_drops_a_member(self):
        self.home_is_root()
        items, ids, run = self.bundle()
        self.assertTrue(self.db.execute("SELECT repo FROM runner_run WHERE id = ?",
                                        (run["id"],)).fetchone()["repo"].startswith("~/"))
        self.assertEqual(self.files(self.drop(run, items[1])), ["README", "a.txt", "c.txt"])

    def test_a_home_key_repo_drops_the_lead(self):
        self.home_is_root()
        items, (lead, second, third), run = self.bundle()
        lead_id = self.next_lead()
        DROP.drop_item(self.db, build, items[0], who="operator")
        self.assertEqual(self.files(Path(run["work_path"]).parent / f"repo-build-{lead_id}"),
                         ["README", "b.txt", "c.txt"])

    def test_a_member_left_out_earlier_stays_off_the_kept_branch(self):
        items, (lead, second, third), run = self.bundle()
        build.retry(self.db, lead, who="operator", only=[items[0], items[2]])
        again = self.claim()
        self.assertEqual(again["branch"], run["branch"])
        build.write(self.db, again["id"], supervisor_pid=4242, supervisor_pgid=4242, supervisor_start=START)
        build.end(self.db, again["id"], "blocked", "blockers")
        build.reap(self.db, probe=Probe(alive=False, group=False), kill=Kill(self.db))
        DROP.drop_item(self.db, build, items[0], who="operator")
        new = self.claim()
        self.assertEqual([member["item"] for member in build.run(self.db, new["id"])["members"]], [items[2]])
        self.assertEqual(self.files(Path(new["work_path"])), ["README", "c.txt"])
        self.assertNotIn(f"sd:{items[1]}", self.closes(Path(new["work_path"])))


class DropStranded(Repo):
    """Pack sd:10167: items sat in_progress on an old branch for days after a drop. Each member the drop leaves
    off the kept branch ends ready, its old branch cleared, so the next build takes it on its own branch."""

    def branch_and_status(self, item):
        row = self.db.execute("SELECT branch, status FROM item WHERE id = ?", (item,)).fetchone()
        return row["branch"], row["status"]

    def test_the_dropped_item_reads_no_old_branch(self):
        items, _ids, run = self.bundle()
        self.assertEqual(self.branch_and_status(items[1])[0], run["branch"])
        DROP.drop_item(self.db, build, items[1], who="operator")
        self.assertEqual(self.branch_and_status(items[1]), (None, "ready"))

    def test_a_member_left_out_in_progress_ends_ready_off_the_old_branch(self):
        items, (lead, second, third), run = self.bundle()
        build.retry(self.db, lead, who="operator", only=[items[0], items[2]])
        again = self.claim()
        build.write(self.db, again["id"], supervisor_pid=4242, supervisor_pgid=4242, supervisor_start=START)
        build.end(self.db, again["id"], "blocked", "blockers")
        build.reap(self.db, probe=Probe(alive=False, group=False), kill=Kill(self.db))
        self.db.execute("UPDATE item SET status = 'in_progress', branch = ? WHERE id = ?", (run["branch"], items[1]))
        DROP.drop_item(self.db, build, items[0], who="operator")
        self.assertEqual(self.branch_and_status(items[1]), (None, "ready"))


    def test_a_member_a_live_teammate_holds_keeps_its_state(self):
        """Lane review of build/sd-1654 (build.py:1104): a member left out of a Retry that a teammate then took
        (an `in_session` build), its branch field still the old one. The drop set it ready and cleared its
        branch under the live teammate. Another owner's item is that owner's: the drop leaves it as it is."""
        items, (lead, second, third), run = self.bundle()
        build.retry(self.db, lead, who="operator", only=[items[0], items[2]])
        again = self.claim()
        build.write(self.db, again["id"], supervisor_pid=4242, supervisor_pgid=4242, supervisor_start=START)
        build.end(self.db, again["id"], "blocked", "blockers")
        build.reap(self.db, probe=Probe(alive=False, group=False), kill=Kill(self.db))
        self.db.execute("UPDATE item SET status = 'in_progress', branch = ? WHERE id = ?", (run["branch"], items[1]))
        self.db.execute("INSERT INTO build (item, role, status) VALUES (?, 'author', 'in_session')", (items[1],))
        self.db.commit()
        DROP.drop_item(self.db, build, items[0], who="operator")
        self.assertEqual(self.branch_and_status(items[1]), (run["branch"], "in_progress"))

    def test_a_member_a_newer_build_owns_keeps_its_state(self):
        """Class pass of the case above: a newer build of the left-out member is queued. That build owns the
        item, so the drop neither moves its status nor clears its branch."""
        items, (lead, second, third), run = self.bundle()
        build.retry(self.db, lead, who="operator", only=[items[0], items[2]])
        again = self.claim()
        build.write(self.db, again["id"], supervisor_pid=4242, supervisor_pgid=4242, supervisor_start=START)
        build.end(self.db, again["id"], "blocked", "blockers")
        build.reap(self.db, probe=Probe(alive=False, group=False), kill=Kill(self.db))
        build.queue(self.db, [items[1]], who="operator")
        self.db.execute("UPDATE item SET status = 'in_progress', branch = ? WHERE id = ?", (run["branch"], items[1]))
        self.db.commit()
        DROP.drop_item(self.db, build, items[0], who="operator")
        self.assertEqual(self.branch_and_status(items[1]), (run["branch"], "in_progress"))

class DropRound5(Repo):
    """Review round 5 of pack sd:9709, class pass: a git exit code read as an answer. Only `rev-parse -q --verify`
    exit 1 says a ref is unset; any other failure refuses unwritten."""

    def failing(self, *prefix, code=128):
        real = DROP._git

        def fake(*argv, cwd, check=True):
            if argv[:len(prefix)] == prefix:
                return subprocess.CompletedProcess(["git", *argv], code, "", "fatal: example failure")
            return real(*argv, cwd=cwd, check=check)
        return mock.patch.object(DROP, "_git", side_effect=fake)

    def assert_unwritten(self, items, run, old):
        work = Path(run["work_path"])
        self.assertEqual((git(work, "rev-parse", "HEAD"), git(work, "branch", "--show-current")),
                         (old, run["branch"]))
        self.unmade(run)
        self.assertEqual(self.statuses(items), ["blocked"] * 3)

    def test_a_failed_rev_parse_refuses_the_drop(self):
        items, ids, run = self.bundle()
        old = git(Path(run["work_path"]), "rev-parse", "HEAD")
        for item in (items[1], items[0]):
            with self.subTest(item=item), self.failing("rev-parse", "-q", "--verify"), \
                    self.assertRaisesRegex(DROP.DropRefused, "rev-parse"):
                DROP.drop_item(self.db, build, item, who="operator")
            self.assert_unwritten(items, run, old)


class DropRound6(Repo):
    """Review round 6 of pack sd:9709: paths cannot say whose an uncited commit is. A follow-up of the dropped
    item that edits only a file a kept commit touched would ship with the kept items, and the branch check took it,
    since the follow-up supplied its own allowed path. Every uncited commit now refuses the drop."""

    def test_an_uncited_follow_up_of_the_dropped_item_on_a_kept_file_refuses(self):
        items, ids, run = self.bundle()
        work = Path(run["work_path"])
        self.commit(work, "a.txt", "second's follow-up\n", "fix: second follow-up")
        old = git(work, "rev-parse", "HEAD")
        with self.assertRaisesRegex(DROP.DropRefused, "cites no item"):
            DROP.drop_item(self.db, build, items[1], who="operator")
        self.assertEqual((git(work, "rev-parse", "HEAD"), git(work, "branch", "--show-current")),
                         (old, run["branch"]))
        self.unmade(run)
        self.assertEqual(self.statuses(items), ["blocked"] * 3)


class DropRound7(Repo):
    """Review round 7 of pack sd:9709: a drop after a subset Retry whose next run never read the branch, and an
    interrupt after the drop's writes committed."""

    def test_a_member_drop_after_an_unread_subset_retry_leaves_the_bundle_unheld(self):
        items, (lead, second, third), run = self.bundle()
        build.retry(self.db, lead, who="operator", only=[items[0], items[2]])
        again = self.claim()
        build.write(self.db, again["id"], supervisor_pid=4242, supervisor_pgid=4242, supervisor_start=START)
        build.end(self.db, again["id"], "cancelled", "operator cancelled")
        build.reap(self.db, probe=Probe(alive=False, group=False), kill=Kill(self.db))
        self.assertEqual(build.split(self.db, lead), "unread")
        lead_id = self.next_lead()
        new = self.drop(run, items[2])
        # The kept bundle is a new lead on a new branch no subset Retry touched: its next run holds nothing.
        self.assertEqual(build.split(self.db, lead_id), "")
        self.assertEqual(self.files(new), ["README", "a.txt"])

    def test_an_interrupt_after_the_writes_committed_keeps_the_split(self):
        items, ids, run = self.bundle()
        work = Path(run["work_path"]).parent / f"repo-build-{self.next_lead()}"
        real = build.drop_writes

        def committed_then_interrupted(*args, **kwargs):
            real(*args, **kwargs)
            raise KeyboardInterrupt

        with patch_family(build, "drop_writes", side_effect=committed_then_interrupted), \
                self.assertRaises(KeyboardInterrupt):
            DROP.drop_item(self.db, build, items[1], who="operator")
        self.assertEqual(self.files(work), ["README", "a.txt", "c.txt"])
        self.assertNotIn(f"sd:{items[1]}", self.closes(work))


class DropRound8(Repo):
    """Review round 8 of pack sd:9709: the drop set aside only the dropped item and members marked `ALONE`. A
    member moved back to planning (its build cancelled, `UNBUILT`) fell outside both, so its cited commits
    reached the kept branch, and the next merge would close it in planning. Every item the bundle built that is
    not kept, and not done, is now set aside, as Retry reads who leaves from the run's membership."""

    def test_a_member_moved_to_planning_stays_off_the_kept_branch(self):
        items, ids, run = self.bundle()
        writes.transition(self.db, items[2], "planning", who="operator", unpark=True)
        work = self.drop(run, items[1])
        self.assertEqual(self.files(work), ["README", "a.txt"])
        self.assertNotIn(f"sd:{items[2]}", self.closes(work))


class DropUnderAHandPark(Repo):
    """Review of build/sd-3003: the drop sets aside a member that left the bundle; under a park by hand it read
    `parked`, kept the status the build held and cleared the branch, so Unpark returned a blocked item no build
    owns. It moves to ready under the park."""

    def test_a_member_set_aside_under_a_hand_park_is_ready_under_it(self):
        items, ids, run = self.bundle()
        aside = items[2]
        self.db.execute("UPDATE build SET status = 'cancelled', result = ? WHERE item = ?",
                        (f"{build.ALONE}operator: {build.LEFT_OUT}{run['id']}", aside))
        self.db.execute("UPDATE item SET status = 'parked', fields = json_set(COALESCE(fields, '{}'), '$.park', "
                        "json_object('from', 'blocked', 'at', '2026-12-04T00:00:00+00:00', 'hand', "
                        "'Parked by operator')) WHERE id = ?", (aside,))
        self.drop(run, items[1])
        row = self.db.execute("SELECT status, json_extract(fields, '$.park.from'), "
                              "json_extract(fields, '$.park.hand') FROM item WHERE id = ?", (aside,)).fetchone()
        self.assertEqual(tuple(row), ("parked", "ready", "Parked by operator"))


class DropRound9(Repo):
    """Review round 9 of pack sd:9709: a cherry-picked revert still names the original sha, so on the new branch
    the lane no longer pairs it with the replayed commit, whose `Closes:` then closes an item the revert undid.
    The drop refuses a range that holds a revert."""

    def test_a_kept_revert_refuses_the_drop(self):
        items, ids, run = self.bundle()
        work = Path(run["work_path"])
        lead = git(work, "log", "--format=%H", "-1", "--grep", f"Closes: sd:{items[0]}")
        git(work, "rm", "-q", "a.txt")
        git(work, "commit", "-q", "-m",
            f"Revert \"feat: lead\"\n\nThis reverts commit {lead}.\n\nLane review fix, repo sd:{items[2]}")
        head = git(work, "rev-parse", "HEAD")
        with self.assertRaisesRegex(DROP.DropRefused, "reverts"):
            DROP.drop_item(self.db, build, items[1], who="operator")
        self.assertEqual(git(work, "rev-parse", "HEAD"), head)
        self.assertEqual(self.statuses(items), ["blocked"] * 3)


    def test_a_kept_list_form_revert_refuses_the_drop(self):
        """pack sd:9666 review, round 9: a hand-written revert that lists the sha it undid was replayed with
        that sha stale, so the replayed commit's `Closes:` closed the item the revert undid."""
        items, ids, run = self.bundle()
        work = Path(run["work_path"])
        lead = git(work, "log", "--format=%H", "-1", "--grep", f"Closes: sd:{items[0]}")
        git(work, "rm", "-q", "a.txt")
        git(work, "commit", "-q", "-m", f"revert: drop the lead\n\nReverted commits:\n\n- `{lead[:9]}` lead\n\n"
            f"Lane review fix, repo sd:{items[2]}")
        head = git(work, "rev-parse", "HEAD")
        with self.assertRaisesRegex(DROP.DropRefused, "reverts"):
            DROP.drop_item(self.db, build, items[1], who="operator")
        self.assertEqual(git(work, "rev-parse", "HEAD"), head)
        self.assertEqual(self.statuses(items), ["blocked"] * 3)

class DropRound10(Repo):
    """Review round 10 of pack sd:9709: a lead drop reparented the kept members, so the ended run lost them and the
    sweeper could remove its worktree while their items stayed open; and the writes rechecked only the lead's
    revision, so a kept member moved to planning during the split was queued again."""

    def test_a_lead_drop_keeps_the_ended_run_membership(self):
        items, ids, run = self.bundle()
        before = [member["item"] for member in build.run(self.db, run["id"])["members"]]
        DROP.drop_item(self.db, build, items[0], who="operator")
        self.assertEqual([member["item"] for member in build.run(self.db, run["id"])["members"]], before)
        new = self.claim()
        self.assertEqual([member["item"] for member in build.run(self.db, new["id"])["members"]], items[1:])
        self.assertEqual(self.files(Path(new["work_path"])), ["README", "b.txt", "c.txt"])

    def test_a_kept_member_moved_during_the_split_refuses_the_writes(self):
        items, ids, run = self.bundle()
        work = Path(run["work_path"])
        old = git(work, "rev-parse", "HEAD")
        real = DROP.split_branch

        def moved(plan, done):
            real(plan, done)
            # Planning cancels its build; back to ready passes the press's own item check.
            writes.transition(self.db, items[2], "planning", who="operator", unpark=True)
            writes.transition(self.db, items[2], "ready", who="operator", unpark=True)
            return done

        with mock.patch.object(DROP, "split_branch", side_effect=moved), \
                self.assertRaisesRegex(build.BuildRefused, "changed since the drop read it"):
            DROP.drop_item(self.db, build, items[1], who="operator")
        self.assertEqual(git(work, "rev-parse", "HEAD"), old)
        self.assertEqual(self.db.execute("SELECT status FROM build WHERE id = ?", (ids[2],)).fetchone()[0],
                         "cancelled")


class DropRound11(Repo):
    """Review round 11 of pack sd:9709: a COMMIT that fails and leaves its transaction open, and Ctrl-C between
    the split and the writes."""

    def unsplit(self, items, run, old):
        work = Path(run["work_path"])
        self.assertEqual((git(work, "rev-parse", "HEAD"), git(work, "branch", "--show-current")),
                         (old, run["branch"]))
        self.unmade(run)
        self.assertEqual(self.statuses(items), ["blocked"] * 3)

    def test_a_failed_commit_left_open_undoes_the_split(self):
        items, ids, run = self.bundle()
        old = git(Path(run["work_path"]), "rev-parse", "HEAD")

        def commit_fails(connection, plan, **_):
            # The writes ran, then COMMIT failed outside the helper's rollback: the transaction stays open.
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("UPDATE build SET status = 'cancelled', result = ? WHERE id = ?",
                               (f"{build.ALONE}operator: {build.DROPPED}{plan['run']}", plan["build"]))
            raise sqlite3.OperationalError("database is locked")

        with patch_family(build, "drop_writes", side_effect=commit_fails), \
                self.assertRaises(sqlite3.OperationalError):
            DROP.drop_item(self.db, build, items[1], who="operator")
        self.assertFalse(self.db.in_transaction)
        self.unsplit(items, run, old)

    def test_an_interrupt_between_the_split_and_the_writes_undoes_the_split(self):
        items, ids, run = self.bundle()
        old = git(Path(run["work_path"]), "rev-parse", "HEAD")
        real = DROP.split_branch

        def split_then_interrupted(*args, **kwargs):
            real(*args, **kwargs)
            raise KeyboardInterrupt

        with mock.patch.object(DROP, "split_branch", side_effect=split_then_interrupted), \
                self.assertRaises(KeyboardInterrupt):
            DROP.drop_item(self.db, build, items[1], who="operator")
        self.unsplit(items, run, old)


class DropRound12(Repo):
    """Review round 12 of pack sd:9709, class pass: an identity checked by its stored spelling, not by what the
    system resolves it to. A host compared as the repo's current lane, where the worktree is on the machine that
    ran the run (a lead drop, a member drop, and the machine that runs the drop)."""

    def on_satellite(self, run, lane):
        """This machine is satellite `sat-a`, which ran `run`; the repo's lane is now `lane`."""
        self.db.execute("UPDATE runner_run SET owner = 'fixture@sat-a' WHERE id = ?", (run["id"],))
        self.db.execute("UPDATE repo SET lane_host = ? WHERE path = ?", (lane, str(self.repo)))
        for host in ("sat-a", "sat-b"):
            record_state(self.db, "heartbeat", key=f"build-dispatch@{host}", body={})
        return patch_family_multiple(build, lane_hosts=mock.Mock(return_value=frozenset({"sat-a"})),
                                   hub_host=mock.Mock(return_value="hub"))

    def moved_lane_refuses(self, index):
        items, ids, run = self.bundle()
        old = git(Path(run["work_path"]), "rev-parse", "HEAD")
        with self.on_satellite(run, "sat-b"), self.assertRaisesRegex(DROP.DropRefused, "sat-a"):
            DROP.drop_item(self.db, build, items[index], who="operator")
        self.assertEqual(git(Path(run["work_path"]), "rev-parse", "HEAD"), old)
        self.assertEqual(self.statuses(items), ["blocked"] * 3)

    def test_a_lead_drop_refuses_when_the_lane_moved_off_the_host_that_ran_it(self):
        self.moved_lane_refuses(0)

    def test_a_member_drop_refuses_when_the_lane_moved_off_the_host_that_ran_it(self):
        self.moved_lane_refuses(1)

    def test_a_drop_on_the_host_that_ran_it_still_drops(self):
        items, ids, run = self.bundle()
        with self.on_satellite(run, "sat-a"):
            new = self.drop(run, items[1])
        self.assertEqual(self.files(new), ["README", "a.txt", "c.txt"])

    def test_a_drop_refuses_on_a_machine_that_did_not_run_it(self):
        items, ids, run = self.bundle()
        self.db.execute("UPDATE runner_run SET owner = 'fixture@sat-a' WHERE id = ?", (run["id"],))
        self.db.execute("UPDATE repo SET lane_host = 'sat-a' WHERE path = ?", (str(self.repo),))
        record_state(self.db, "heartbeat", key="build-dispatch@sat-a", body={})
        with self.assertRaisesRegex(DROP.DropRefused, "drop it on sat-a"):
            DROP.drop_item(self.db, build, items[1], who="operator")
        self.assertEqual(self.statuses(items), ["blocked"] * 3)


class DropRound13(Repo):
    """Review round 13 of pack sd:9709: an in-place member drop left the dropped commit's ignored files in the
    worktree the kept bundle resumes: a generated file its ignore rule hid turned untracked there, for the next
    builder to use or stage. A member drop now builds the kept items on a new branch and worktree, as a lead drop
    does; the old worktree keeps the dropped item's work and files."""

    def test_a_member_drop_leaves_the_dropped_items_ignored_files_behind(self):
        items, ids, run = self.bundle()
        work = Path(run["work_path"])
        self.commit(work, ".gitignore", "gen.cfg\n", f"chore: ignore gen.cfg\n\nCloses: sd:{items[1]}")
        (work / "gen.cfg").write_text("generated\n")
        lead_id = self.next_lead()
        DROP.drop_item(self.db, build, items[1], who="operator")
        again = self.claim()
        new = Path(again["work_path"])
        self.assertEqual([member["item"] for member in build.run(self.db, again["id"])["members"]],
                         [items[0], items[2]])
        self.assertEqual((new, again["branch"]), (work.parent / f"repo-build-{lead_id}", f"build/sd-{lead_id}"))
        self.assertFalse((new / "gen.cfg").exists())
        self.assertEqual(git(new, "status", "--porcelain", "--ignored", "--untracked-files=all"), "")
        self.assertEqual(self.files(new), ["README", "a.txt", "c.txt"])
        self.assertEqual((work / "gen.cfg").read_text(), "generated\n", "the old worktree keeps the dropped work")


class DropRound14(Repo):
    """Review round 14 of pack sd:9709: the new lead's id was predicted (`MAX(id) + 1`), not reserved, so a build
    queued during the split took it, and the refused writes' undo removed that build's branch and worktree; the
    old branch's dropped lead read as still in the bundle (`left`); and the kept bundle's first brief lost the
    drop's finding, written before the new lead's first run."""

    def test_a_build_queued_during_the_split_does_not_take_the_new_lead(self):
        items, ids, run = self.bundle()
        other = self.item(repo=str(self.repo))
        real, taken = DROP.split_branch, list[int]()

        def queued_meanwhile(plan, done):
            taken.extend(row["id"] for row in build.queue(self.db, [other], who="operator"))
            return real(plan, done)

        with mock.patch.object(DROP, "split_branch", side_effect=queued_meanwhile):
            queued = DROP.drop_item(self.db, build, items[1], who="operator")
        self.assertNotIn(taken[0], [entry["id"] for entry in queued[:2]])
        new = Path(run["work_path"]).parent / f"repo-build-{queued[0]['id']}"
        self.assertEqual(self.files(new), ["README", "a.txt", "c.txt"])

    def test_a_refused_drop_releases_its_reserved_lead(self):
        items, ids, run = self.bundle()
        before = self.db.execute("SELECT COUNT(*) FROM build").fetchone()[0]
        with patch_family(build, "drop_writes", side_effect=build.BuildRefused("Drop refused: changed")), \
                self.assertRaises(build.BuildRefused):
            DROP.drop_item(self.db, build, items[1], who="operator")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM build").fetchone()[0], before)

    def test_the_old_branch_leaves_the_dropped_lead_out(self):
        items, ids, run = self.bundle()
        DROP.drop_item(self.db, build, items[0], who="operator")
        self.assertEqual(build.left(self.db, run["branch"], items), set(items))

    def test_the_kept_bundles_first_brief_carries_the_drop_finding(self):
        items, ids, run = self.bundle()
        DROP.drop_item(self.db, build, items[1], who="operator")
        again = self.claim()
        # The claim opens the new lead's first run a while after the drop: at test speed both share one second.
        self.db.execute("UPDATE runner_run SET created_at = '2999-01-01T00:00:00+00:00' WHERE id = ?", (again["id"],))
        # The brief carries the body lint argv (sd:11664) and reads the build's base (sd:14564): the fake tools
        # name a lint and a git.
        supervisor = build_run.Supervisor(self.db, again["id"], tools=mock.Mock(lint=["sd-docs-lint"], git=["git"]),
                                          log_root=self.root / "logs", cited=mock.Mock(), environ={})
        findings = supervisor.brief()["findings"]
        self.assertIn("already holds the commits of an earlier run", findings)
        self.assertIn(f"sd:{items[1]} left this bundle", findings)


class DropRound15(Repo):
    """Review round 15 of pack sd:9709: a commit citing only an item outside the bundle read as the kept items'
    and would close that item at merge; and the kept bundle's split work is on the new lead's branch alone, so a
    claim after that lead left the queue started a member on its own fresh branch."""

    def test_a_commit_citing_only_an_item_outside_the_bundle_refuses(self):
        items, ids, run = self.bundle()
        stranger = self.item(repo=str(self.repo))
        work = Path(run["work_path"])
        self.commit(work, "d.txt", "other\n", f"fix: other\n\nCloses: sd:{stranger}")
        old = git(work, "rev-parse", "HEAD")
        with self.assertRaisesRegex(DROP.DropRefused, f"sd:{stranger}"):
            DROP.drop_item(self.db, build, items[1], who="operator")
        self.assertEqual(git(work, "rev-parse", "HEAD"), old)
        self.assertEqual(self.statuses(items), ["blocked"] * 3)

    def test_a_kept_member_whose_lead_left_the_queue_does_not_start_alone(self):
        items, ids, run = self.bundle()
        queued = DROP.drop_item(self.db, build, items[2], who="operator")
        writes.transition(self.db, items[0], "planning", who="operator", unpark=True)
        for _ in range(4):  # the first claim refuses the planning lead and ends empty; the next ones go on
            claimed = self.claim()
            if claimed is None:
                continue
            self.assertNotIn(items[1], [member["item"] for member in build.run(self.db, claimed["id"])["members"]])
            build.write(self.db, claimed["id"], supervisor_pid=4242, supervisor_pgid=4242, supervisor_start=START)
            build.end(self.db, claimed["id"], "blocked", "fixture")
            build.reap(self.db, probe=Probe(alive=False, group=False), kill=Kill(self.db))
        member = self.db.execute("SELECT status, result FROM build WHERE id = ?", (queued[1]["id"],)).fetchone()
        self.assertEqual(member["status"], "blocked")
        self.assertIn(f"build/sd-{queued[0]['id']}", member["result"])


class DropRound16(Repo):
    """Review round 16 of pack sd:9709: a Retry after the kept bundle's first run moved `queued_at` past the
    drop's finding, so the next brief lost it; and a lane moved after the drop sent the new lead, which has no run
    of its own, to a host that holds none of its work."""

    def test_a_retry_after_the_first_run_keeps_the_drop_finding(self):
        items, ids, run = self.bundle()
        lead = DROP.drop_item(self.db, build, items[1], who="operator")[0]["id"]
        # The drop's notes are older than the first claim, as on a real machine.
        self.db.execute("UPDATE note SET timestamp = '2000-01-01T00:00:00+00:00' WHERE item IN (?, ?)",
                        (items[0], items[2]))
        first = self.claim()
        build.write(self.db, first["id"], supervisor_pid=4242, supervisor_pgid=4242, supervisor_start=START)
        build.end(self.db, first["id"], "blocked", "fixture")
        build.reap(self.db, probe=Probe(alive=False, group=False), kill=Kill(self.db))
        build.retry(self.db, lead, who="operator")
        # The dropped item's own build was queued at the drop. A Retry a second later ranks behind it, as on a
        # loaded gate (sd:10743), so pin that order rather than leave it to the clock, and let that build end first.
        self.db.execute("UPDATE build SET queued_at = '2000-01-01T00:00:00+00:00' WHERE item = ? AND status = 'queued'",
                        (items[1],))
        alone = self.claim()
        self.assertEqual([member["item"] for member in build.run(self.db, alone["id"])["members"]], [items[1]])
        build.write(self.db, alone["id"], supervisor_pid=4242, supervisor_pgid=4242, supervisor_start=START)
        build.end(self.db, alone["id"], "blocked", "fixture")
        build.reap(self.db, probe=Probe(alive=False, group=False), kill=Kill(self.db))
        again = self.claim()
        self.assertEqual(again["build"], lead)
        # The brief carries the body lint argv (sd:11664) and reads the build's base (sd:14564): the fake tools
        # name a lint and a git.
        supervisor = build_run.Supervisor(self.db, again["id"], tools=mock.Mock(lint=["sd-docs-lint"], git=["git"]),
                                          log_root=self.root / "logs", cited=mock.Mock(), environ={})
        self.assertIn(f"sd:{items[1]} left this bundle", supervisor.brief()["findings"])

    def test_a_lane_moved_after_the_drop_does_not_claim_the_kept_bundle_elsewhere(self):
        items, ids, run = self.bundle()
        self.db.execute("UPDATE runner_run SET owner = 'fixture@sat-a' WHERE id = ?", (run["id"],))
        self.db.execute("UPDATE repo SET lane_host = 'sat-a' WHERE path = ?", (str(self.repo),))
        for host in ("sat-a", "sat-b"):
            record_state(self.db, "heartbeat", key=f"build-dispatch@{host}", body={})
        with patch_family_multiple(build, lane_hosts=mock.Mock(return_value=frozenset({"sat-a"})),
                                 hub_host=mock.Mock(return_value="hub")):
            lead = DROP.drop_item(self.db, build, items[1], who="operator")[0]["id"]
        self.db.execute("UPDATE repo SET lane_host = 'sat-b' WHERE path = ?", (str(self.repo),))
        with patch_family(build, "hub_host", return_value="hub"):
            for _ in range(3):
                claimed = self.claim(hosts=frozenset({"sat-b"}))
                if claimed is not None:
                    self.assertNotEqual(claimed["build"], lead)
        row = self.db.execute("SELECT status, result FROM build WHERE id = ?", (lead,)).fetchone()
        self.assertEqual(row["status"], "blocked")
        self.assertIn("sat-a", row["result"])


class DropRound17(Repo):
    """Review round 17 of pack sd:9709, class pass: the new lead's host was kept in `result`, which every writer of
    a queued row's outcome overwrites before the lead's first run: a claim's refusal (`_refuse`), the quiet
    dispatcher's recovery (`_requeue_beat_blocked`, which clears it) and a requeue. The drop's queue note holds it
    now, which no writer changes."""

    def on_sat_a(self, items, run):
        self.db.execute("UPDATE runner_run SET owner = 'fixture@sat-a' WHERE id = ?", (run["id"],))
        self.db.execute("UPDATE repo SET lane_host = 'sat-a' WHERE path = ?", (str(self.repo),))
        for host in ("sat-a", "sat-b"):
            record_state(self.db, "heartbeat", key=f"build-dispatch@{host}", body={})
        with patch_family_multiple(build, lane_hosts=mock.Mock(return_value=frozenset({"sat-a"})),
                                 hub_host=mock.Mock(return_value="hub")):
            return DROP.drop_item(self.db, build, items[1], who="operator")[0]["id"]

    def test_each_result_writer_keeps_the_kept_host(self):
        writers = {"refused then recovered": "UPDATE build SET status = 'queued', result = NULL WHERE id = ?",
                   "a claim's refusal": "UPDATE build SET result = 'item 1 refused; not built' WHERE id = ?",
                   "a requeue": "UPDATE build SET result = 'requeued by operator' WHERE id = ?"}
        for name, sql in writers.items():
            with self.subTest(name):
                self.setUp()
                items, ids, run = self.bundle()
                lead = self.on_sat_a(items, run)
                self.db.execute(sql, (lead,))
                self.db.execute("UPDATE repo SET lane_host = 'sat-b' WHERE path = ?", (str(self.repo),))
                with patch_family(build, "hub_host", return_value="hub"):
                    claimed = [self.claim(hosts=frozenset({"sat-b"})) for _ in range(3)]
                self.assertNotIn(lead, [one["build"] for one in claimed if one])


class DropRound18(Repo):
    """Review round 18 of pack sd:9709: a rollback whose git cleanup failed still released the reserved id, which
    SQLite reuses, so a later build would take the stranded worktree by its branch name; and the host guard ended
    at the new lead's first claim, though a run that never started left the work where it was."""

    def test_a_failed_cleanup_keeps_the_reserved_id(self):
        items, ids, run = self.bundle()
        lead = self.next_lead()
        real = DROP._git

        def stuck(*argv, cwd, check=True):
            if argv[:2] in (("worktree", "remove"), ("branch", "-D")):
                return subprocess.CompletedProcess(["git", *argv], 1, "", "error: example failure")
            return real(*argv, cwd=cwd, check=check)

        with patch_family(build, "drop_writes", side_effect=build.BuildRefused("Drop refused: changed")), \
                mock.patch.object(DROP, "_git", side_effect=stuck), \
                self.assertRaisesRegex(DROP.DropRefused, f"repo-build-{lead}"):
            DROP.drop_item(self.db, build, items[1], who="operator")
        self.assertIsNotNone(self.db.execute("SELECT 1 FROM build WHERE id = ?", (lead,)).fetchone())
        self.assertNotEqual(self.next_lead(), lead)

    def test_a_retry_after_a_claim_still_builds_only_where_the_work_is(self):
        items, ids, run = self.bundle()
        self.db.execute("UPDATE runner_run SET owner = 'fixture@sat-a' WHERE id = ?", (run["id"],))
        self.db.execute("UPDATE repo SET lane_host = 'sat-a' WHERE path = ?", (str(self.repo),))
        for host in ("sat-a", "sat-b"):
            record_state(self.db, "heartbeat", key=f"build-dispatch@{host}", body={})
        with patch_family_multiple(build, lane_hosts=mock.Mock(return_value=frozenset({"sat-a"})),
                                 hub_host=mock.Mock(return_value="hub")):
            lead = DROP.drop_item(self.db, build, items[1], who="operator")[0]["id"]
            first = self.claim(hosts=frozenset({"sat-a"}))
            self.assertEqual(first["build"], lead)
            # The run ends before its supervisor ever starts: nothing was built.
            build.end(self.db, first["id"], "blocked", "supervisor did not start")
            build.reap(self.db, probe=Probe(alive=False, group=False), kill=Kill(self.db))
            build.retry(self.db, lead, who="operator")
        self.db.execute("UPDATE repo SET lane_host = 'sat-b' WHERE path = ?", (str(self.repo),))
        with patch_family(build, "hub_host", return_value="hub"):
            claimed = [self.claim(hosts=frozenset({"sat-b"})) for _ in range(3)]
        self.assertNotIn(lead, [one["build"] for one in claimed if one])


class DropRound19(Repo):
    """Review round 19 of pack sd:9709: a kept member moved to another repository passed the lead check, as its
    lead was still queued, and then led a fresh build there without the prepared commits."""

    def test_a_kept_member_moved_to_another_repository_does_not_lead_there(self):
        items, ids, run = self.bundle()
        queued = DROP.drop_item(self.db, build, items[2], who="operator")
        other = self.root / "other"
        upsert_repo(self.db, str(other), remote="https://example.test/other.git", managed=1)
        # The member, moved while it waits, sorts first so the claim picks its new repository.
        self.db.execute("UPDATE item SET repo = ?, priority = 0 WHERE id = ?", (str(other), items[1]))
        claimed = self.claim()
        # Since round 21 the kept lead holds too, so the dropped item's own build may start; the member does not.
        self.assertNotEqual((claimed or {}).get("build"), queued[1]["id"], claimed)
        member = self.db.execute("SELECT status, result FROM build WHERE id = ?", (queued[1]["id"],)).fetchone()
        # Since round 20 it leaves the bundle, as it no longer shares its lead's repository.
        self.assertEqual(member["status"], "cancelled")
        self.assertTrue(member["result"].startswith(runner.ALONE), member["result"])


class DropRound20(Repo):
    """Review round 20 of pack sd:9709, a class pass: the claim read a bundle row's repository from its item as it
    reads now, though the bundle's work sits on a branch in the repository of the run that made it. Each row of a
    bundle that has work (a retry, a drop's kept bundle) is checked against that repository."""

    def test_a_kept_lead_moved_to_another_repository_is_not_built_there(self):
        items, ids, run = self.bundle()
        queued = DROP.drop_item(self.db, build, items[2], who="operator")
        self.move(items[0])
        claimed = self.claim()  # the dropped item's own fresh build may start; the kept bundle does not
        self.assertNotEqual((claimed or {}).get("build"), queued[0]["id"])
        lead = self.db.execute("SELECT status, result FROM build WHERE id = ?", (queued[0]["id"],)).fetchone()
        self.assertEqual(lead["status"], "blocked")
        self.assertIn(str(self.repo), lead["result"])

    def test_a_retried_lead_moved_to_another_repository_is_not_built_there(self):
        items, ids, run = self.bundle()
        build.retry(self.db, ids[0], who="operator")
        self.move(items[0])
        self.assertIsNone(self.claim())
        lead = self.db.execute("SELECT status, result FROM build WHERE id = ?", (ids[0],)).fetchone()
        self.assertEqual(lead["status"], "blocked")
        self.assertIn(str(self.repo), lead["result"])

    def test_a_kept_member_moved_to_another_repository_leaves_the_bundle(self):
        items, ids, run = self.bundle()
        queued = DROP.drop_item(self.db, build, items[2], who="operator")
        self.move(items[1])
        claimed = [self.claim() for _ in range(3)]
        member = self.db.execute("SELECT status, result FROM build WHERE id = ?", (queued[1]["id"],)).fetchone()
        self.assertEqual(member["status"], "cancelled")
        self.assertTrue(member["result"].startswith(runner.ALONE), member["result"])
        # Its commits stay on the kept branch: since round 21 the kept lead does not build with them.
        self.assertNotIn(queued[0]["id"], [one["build"] for one in claimed if one])


class DropRound21(Repo):
    """Review round 21 of pack sd:9709, a class pass: a member that leaves a bundle with work between its queue and
    its claim (moved, cancelled, refused at a claim) leaves its commits on the lead's branch. The lead must not
    build with them; a done member's may stay, as the merge closes nothing open."""

    def kept(self):
        """A drop of the third item: (items, the kept bundle's queued rows, lead first)."""
        items, ids, run = self.bundle()
        queued = DROP.drop_item(self.db, build, items[2], who="operator")
        return items, queued[:2]

    def claims(self):
        return [one["build"] for one in (self.claim() for _ in range(3)) if one]

    def blocked_naming(self, lead, item):
        row = self.db.execute("SELECT status, result FROM build WHERE id = ?", (lead,)).fetchone()
        self.assertEqual(row["status"], "blocked", row["result"])
        self.assertIn(f"sd:{item} left the bundle", row["result"])

    def test_a_kept_member_cancelled_while_queued_holds_the_lead(self):
        items, (lead, member) = self.kept()
        current = runner.queue_state(self.db, member["id"])
        runner.request_cancel(self.db, member["id"], expected_revision=current["revision"], who="operator")
        self.assertNotIn(lead["id"], self.claims())
        self.blocked_naming(lead["id"], items[1])

    def test_a_kept_member_moved_to_planning_holds_the_lead(self):
        items, (lead, member) = self.kept()
        self.db.execute("UPDATE item SET status = 'planning' WHERE id = ?", (items[1],))
        self.assertNotIn(lead["id"], self.claims())
        self.blocked_naming(lead["id"], items[1])

    def test_a_kept_member_moved_away_holds_the_lead_and_build_takes_it_fresh(self):
        items, (lead, member) = self.kept()
        self.move(items[1])
        self.assertNotIn(lead["id"], self.claims())
        self.blocked_naming(lead["id"], items[1])
        fresh = build.queue_again(self.db, [items[0]], who="operator")
        self.assertNotEqual(fresh[0]["id"], lead["id"], "Build takes the kept item fresh, on a new branch")

    def test_a_kept_member_whose_repository_is_cleared_holds_the_lead(self):
        """Round 22: the claim reads only rows with a repository, so a kept member whose item lost its repository
        stayed queued, out of sight of the stray check, and the lead shipped its commits."""
        items, (lead, member) = self.kept()
        self.db.execute("UPDATE item SET repo = NULL WHERE id = ?", (items[1],))
        self.assertNotIn(lead["id"], self.claims())
        self.blocked_naming(lead["id"], items[1])
        row = self.db.execute("SELECT status, result FROM build WHERE id = ?", (member["id"],)).fetchone()
        self.assertEqual(row["status"], "blocked", "no claim would take it queued with no repository")
        self.assertIn("no repository", row["result"])

    def test_a_kept_member_moved_to_another_hosts_repository_holds_the_lead(self):
        """Round 23: the claim drops a row whose lane runs on another host before it checks moves, so a member moved
        to a repository a live satellite serves stayed queued, out of sight, and the lead shipped its commits."""
        items, (lead, member) = self.kept()
        other = self.move(items[1])
        self.db.execute("UPDATE repo SET lane_host = 'sat-b' WHERE path = ?", (str(other),))
        with patch_family(build, "dispatcher_gone", return_value=None), \
                patch_family(build, "dispatcher_stuck", return_value=None):
            self.assertNotIn(lead["id"], self.claims())
        self.blocked_naming(lead["id"], items[1])
        row = self.db.execute("SELECT status, result FROM build WHERE id = ?", (member["id"],)).fetchone()
        # sd:10319: the kept lead routes to the hub that holds its work, as a lead that ran there does, so the
        # hub's claim reads the move and the member leaves the bundle (`ALONE`), as it would from such a lead.
        self.assertEqual(row["status"], "cancelled", row["result"])
        self.assertIn(build.ALONE, row["result"])
        self.assertIn(str(other), row["result"])

    def test_a_kept_member_done_lets_the_lead_build(self):
        items, (lead, member) = self.kept()
        self.db.execute("UPDATE item SET status = 'done' WHERE id = ?", (items[1],))
        self.assertIn(lead["id"], self.claims())

    def test_a_retried_member_moved_away_is_left_out_for_the_split_check(self):
        items, ids, run = self.bundle()
        build.retry(self.db, ids[0], who="operator")
        self.move(items[1])
        claimed = self.claim()
        self.assertEqual(claimed["build"], ids[0])
        self.assertEqual(build.left_out(self.db, ids[0]), [(items[1], 1)])
        self.assertEqual(build.split(self.db, ids[0]), "unread", "the run's first step reads the branch")

    def test_a_retried_member_cancelled_on_its_own_is_left_out_for_the_split_check(self):
        """The sd:9222 lone cancel: the lead builds without it, and its next run reads the branch for its work."""
        items, ids, run = self.bundle()
        build.retry(self.db, ids[0], who="operator")
        state = operations.build_state(self.db, ids[1])
        operations.cancel_build(self.db, ids[1], expected_revision=state["revision"], who="operator")
        self.assertEqual(self.claim()["build"], ids[0])
        self.assertEqual(build.left_out(self.db, ids[0]), [(items[1], 1)])
        self.assertEqual(build.split(self.db, ids[0]), "unread")

    def test_a_retried_member_cancelled_while_queued_holds_the_lead(self):
        items, ids, run = self.bundle()
        build.retry(self.db, ids[0], who="operator")
        current = runner.queue_state(self.db, ids[1])
        runner.request_cancel(self.db, ids[1], expected_revision=current["revision"], who="operator")
        self.assertNotIn(ids[0], self.claims())
        self.blocked_naming(ids[0], items[1])


class DropRound24(Repo):
    """Review round 24 of pack sd:9709: the drop read the old run's repository and route, never each kept item's
    as it reads now; and its rollback pruned every linked worktree of the repository, not its own."""

    def test_a_kept_item_moved_to_another_repository_refuses_the_drop(self):
        items, ids, run = self.bundle()
        self.move(items[1])
        with self.assertRaisesRegex(DROP.DropRefused, f"sd:{items[1]} moved to"):
            DROP.drop_item(self.db, build, items[2], who="operator")
        self.unmade(run)
        self.assertEqual(runner.queue_state(self.db, ids[0])["status"], "blocked", "nothing was written")

    def test_a_failed_drop_leaves_another_worktrees_registration_alone(self):
        items, ids, run = self.bundle()
        other = self.root / "elsewhere"
        git(self.repo, "worktree", "add", "-q", "-b", "elsewhere", str(other), "origin/main")
        admin = Path(git(other, "rev-parse", "--absolute-git-dir"))
        other.rename(self.root / "unmounted")  # its volume went away; git reads it as prunable
        with patch_family(build, "drop_writes", side_effect=build.BuildRefused("Drop refused: changed")), \
                self.assertRaisesRegex(build.BuildRefused, "changed"):
            DROP.drop_item(self.db, build, items[1], who="operator")
        self.unmade(run)
        self.assertTrue(admin.is_dir(), "the other worktree's metadata and index stay")


class DecoyGitEnvironment(Repo):
    """Rounds 25 and 26: a git hook exports `GIT_DIR` and `GIT_WORK_TREE`. The fixture clears them in `setUp`; the
    drop, started under them, must still reach the fixture repository, never the one they name."""

    def test_a_drop_under_a_hooks_git_environment_leaves_that_repository_alone(self):
        items, ids, run = self.bundle()
        clean = {"PATH": os.environ["PATH"], **GIT_ISOLATION}
        decoy = Path(tempfile.mkdtemp(prefix="decoy-"))
        self.addCleanup(shutil.rmtree, decoy, True)
        subprocess.run(["git", "init", "-q", "-b", "main", str(decoy)], check=True, env=clean)
        hook = {"GIT_DIR": str(decoy / ".git"), "GIT_WORK_TREE": str(decoy), "GIT_INDEX_FILE": str(decoy / "idx")}
        lead = self.next_lead()
        with mock.patch.dict("os.environ", hook):
            DROP.drop_item(self.db, build, items[1], who="operator")
        new = Path(run["work_path"]).parent / f"repo-build-{lead}"
        self.assertEqual(self.files(new), ["README", "a.txt", "c.txt"], "the drop split the fixture's branch")
        refs = subprocess.run(["git", "-C", str(decoy), "for-each-ref"], capture_output=True, text=True, env=clean)
        self.assertEqual((refs.returncode, refs.stdout), (0, ""), "no commit, branch or remote reached it")
        self.assertEqual(sorted(os.listdir(decoy)), [".git"])


class GitLocation(Repo):
    """Round 26: `paths.GIT_LOCAL` holds every variable git itself reads as repository-local."""

    def test_it_covers_gits_own_list(self):
        listed = set(git(self.repo, "rev-parse", "--local-env-vars").split())
        self.assertTrue(listed)
        self.assertEqual(listed - paths.GIT_LOCAL, set())


class GitPolicy(Repo):
    """The gate's git policy: every drop git call has a bound, and a git that outlasts it refuses the drop
    unwritten, its undo still running every step."""

    def test_a_git_that_outlasts_its_bound_refuses_unwritten(self):
        items, ids, run = self.bundle()
        old = git(Path(run["work_path"]), "rev-parse", "HEAD")
        real = subprocess.run

        def slow(argv, *args, **kwargs):
            if argv[:1] == ["git"] and "cherry-pick" in argv and "--abort" not in argv:
                raise subprocess.TimeoutExpired(argv, DROP.GIT_SECONDS)
            return real(argv, *args, **kwargs)
        with mock.patch.object(DROP.subprocess, "run", side_effect=slow) as run_git, \
                self.assertRaisesRegex(DROP.DropRefused, "cherry-pick"):
            DROP.drop_item(self.db, build, items[1], who="operator")
        self.assertTrue(all(call.kwargs.get("timeout") == DROP.GIT_SECONDS for call in run_git.call_args_list))
        self.assertEqual(git(Path(run["work_path"]), "rev-parse", "HEAD"), old)
        self.unmade(run)


class Advisories(Repo):
    """pack sd:9863: the review advisories on bundle drop (pack sd:9709)."""

    def end(self, run, detail="fixture"):
        build.write(self.db, run["id"], step="building", supervisor_pid=4242, supervisor_pgid=4242, supervisor_start=START)
        build.end(self.db, run["id"], "blocked", detail)
        build.reap(self.db, probe=Probe(alive=False, group=False), kill=Kill(self.db))

    def test_a_held_split_still_drops(self):
        """Drop checks every commit's citation itself, so a held split's earlier work stays aside."""
        items, (lead, second, third), run = self.bundle()
        build.retry(self.db, lead, who="operator", only=[items[0], items[2]])
        self.end(self.claim(), f"{build.SPLIT}fixture")
        self.assertEqual(build.split(self.db, lead), "held")
        new = self.drop(run, items[2])
        self.assertEqual(self.files(new), ["README", "a.txt"])
        self.assertNotIn(f"sd:{items[1]}", self.closes(new))

    def test_a_done_member_a_held_retry_left_out_stays_off_the_kept_branch(self):
        """Build review: a member a subset Retry left out is aside, done or not; reopened before enqueue, its
        replayed `Closes:` would close it again."""
        items, (lead, second, third), run = self.bundle()
        build.retry(self.db, lead, who="operator", only=[items[0], items[2]])
        self.end(self.claim(), f"{build.SPLIT}fixture")
        self.db.execute("UPDATE item SET status = 'done' WHERE id = ?", (items[1],))
        self.delivers(items[1], "b.txt", "second\n")
        new = self.drop(run, items[2])
        self.assertEqual(self.files(new), ["README", "a.txt", "b.txt"])
        self.assertNotIn(f"sd:{items[1]}", self.closes(new))

    def four(self):
        """Four items built on one branch, one commit each, ended blocked: (items, run)."""
        config = self.root / "config" / "sd-ai-command-pack" / "config.json"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text('{"config": {"sd": {"bundle_max": "4"}}}')
        items = [self.item(repo=str(self.repo)) for _ in range(4)]
        build.queue(self.db, items, who="operator")
        run = self.claim()
        work = Path(run["work_path"])
        git(self.repo, "worktree", "add", "-q", "-b", run["branch"], str(work), "origin/main")
        for index, item in enumerate(items):
            self.commit(work, f"{index}.txt", f"{index}\n", f"feat: {index}\n\nCloses: sd:{item}")
        self.end(run)
        return items, run

    def test_a_done_member_of_a_held_retry_stays_off_the_kept_branch(self):
        """Build review round 6: Retry A, B and C of four, the split holds, B is done, drop C. Carried onto the
        kept branch, B's `Closes:` would close B again if it reopened before enqueue."""
        items, run = self.four()
        lead = build.run(self.db, run["id"])["members"][0]["id"]
        build.retry(self.db, lead, who="operator", only=items[:3])
        self.end(self.claim(), f"{build.SPLIT}fixture")
        self.assertEqual(build.split(self.db, lead), "held")
        self.db.execute("UPDATE item SET status = 'done' WHERE id = ?", (items[1],))
        self.delivers(items[1])
        new = self.drop(run, items[2])
        self.assertEqual(self.files(new), ["0.txt", "1.txt", "README"])
        self.assertNotIn(f"sd:{items[1]}", self.closes(new))

    def test_a_done_member_stays_off_the_kept_branch(self):
        """Class pass, build review round 6: every done member's commits stay aside, held split or not."""
        items, run = self.four()
        self.db.execute("UPDATE item SET status = 'done' WHERE id = ?", (items[1],))
        self.delivers(items[1])
        new = self.drop(run, items[3])
        self.assertEqual(self.files(new), ["0.txt", "1.txt", "2.txt", "README"])
        self.assertNotIn(f"sd:{items[1]}", self.closes(new))

    def test_a_done_member_main_never_delivered_refuses_the_drop(self):
        """sd:10021: B marked done by hand, its work only on the bundle branch, then drop D. B's commits stayed
        aside, so a kept commit that needs B's file replayed cleanly onto a branch without it. The drop refuses."""
        items, run = self.four()
        work = Path(run["work_path"])
        old = git(work, "rev-parse", "HEAD")
        self.db.execute("UPDATE item SET status = 'done' WHERE id = ?", (items[1],))
        with self.assertRaisesRegex(DROP.DropRefused, f"work of sd:{items[1]}, which is done but which"):
            DROP.drop_item(self.db, build, items[3], who="operator")
        self.assertEqual(git(work, "rev-parse", "HEAD"), old)
        self.unmade(run)

    def test_a_done_member_cited_only_in_prose_on_main_still_refuses(self):
        """A main commit that names B outside its trailer block delivers nothing."""
        items, run = self.four()
        self.db.execute("UPDATE item SET status = 'done' WHERE id = ?", (items[1],))
        self.main_moves("x.txt", "x\n")
        other = self.root / "other"
        git(other, "commit", "-q", "--amend", "-m", f"feat: x\n\nCloses: sd:{items[1]} is next\n\nRefs: x")
        git(other, "push", "-q", "-f", "origin", "HEAD:main")
        with self.assertRaisesRegex(DROP.DropRefused, f"work of sd:{items[1]}"):
            DROP.drop_item(self.db, build, items[3], who="operator")

    def test_a_done_member_whose_main_delivery_is_held_at_merge_still_refuses(self):
        """Review of sd:10021: a squash whose `Reviewed-base:` is not its parent is held at merge, so the merge
        guard (`sd_lib._closed_by`) reads it as delivering nothing; the drop read it as delivered."""
        items, run = self.four()
        self.db.execute("UPDATE item SET status = 'done' WHERE id = ?", (items[1],))
        self.main_moves("x.txt", "x\n")
        other = self.root / "other"
        git(other, "commit", "-q", "--amend", "-m",
            f"feat: x\n\nDelivers: sd:{items[1]}\nReviewed-base: {'0' * 40}")
        git(other, "push", "-q", "-f", "origin", "HEAD:main")
        with self.assertRaisesRegex(DROP.DropRefused, f"work of sd:{items[1]}"):
            DROP.drop_item(self.db, build, items[3], who="operator")

    def test_dropping_a_done_lead_queues_the_kept_items_and_leaves_it_done(self):
        items, (lead, second, third), run = self.bundle()
        self.db.execute("UPDATE item SET status = 'done' WHERE id = ?", (items[0],))
        lead_id = self.next_lead()
        self.delivers(items[0], "a.txt", "lead fixed\n")
        queued = DROP.drop_item(self.db, build, items[0], who="operator")
        self.assertEqual([entry["item"] for entry in queued], items[1:])
        self.assertEqual(queued[0]["id"], lead_id)
        self.assertEqual(self.db.execute("SELECT status FROM item WHERE id = ?", (items[0],)).fetchone()[0], "done")
        latest = self.db.execute("SELECT id, status FROM build WHERE item = ? AND scope = ? ORDER BY id DESC "
                                 "LIMIT 1", (items[0], build.SCOPE)).fetchone()
        self.assertEqual((latest["id"], latest["status"]), (lead, "cancelled"))

    def test_dropping_a_lead_marked_done_by_its_transition_queues_the_kept_items(self):
        """Lead review: the done transition cancels the lead's blocked build (`cancel_unwanted_blocked`)
        and leaves its members blocked; the drop read members by the lead's status and found none to keep."""
        items, (lead, second, third), run = self.bundle()
        writes.transition(self.db, items[0], "done", who="operator", reason="landed by hand")
        self.assertEqual(self.db.execute("SELECT status FROM build WHERE id = ?", (lead,)).fetchone()[0],
                         "cancelled")
        self.delivers(items[0], "a.txt", "lead fixed\n")
        queued = DROP.drop_item(self.db, build, items[0], who="operator")
        self.assertEqual([entry["item"] for entry in queued], items[1:])
        self.assertEqual(self.db.execute("SELECT status FROM item WHERE id = ?", (items[0],)).fetchone()[0], "done")

    def test_a_member_gone_to_planning_stays_out_when_the_done_lead_drops(self):
        """Its transition cancels the member's blocked row too, the status the done lead's row now has."""
        items, ids, run = self.bundle()
        writes.transition(self.db, items[2], "planning", who="operator", unpark=True, reason="not now")
        writes.transition(self.db, items[0], "done", who="operator", reason="landed by hand")
        self.delivers(items[0], "a.txt", "lead fixed\n")
        queued = DROP.drop_item(self.db, build, items[0], who="operator")
        self.assertEqual([entry["item"] for entry in queued], [items[1]])

    def test_a_member_cancelled_by_planning_and_back_to_ready_stays_out_when_the_done_lead_drops(self):
        """Lead review: its old row stays cancelled after planning and back to ready, unqueued. The done lead's
        cancelled row must not admit it: the drop would replay its commits and queue it with the kept."""
        items, ids, run = self.bundle()
        writes.transition(self.db, items[2], "planning", who="operator", unpark=True, reason="not now")
        writes.transition(self.db, items[2], "ready", who="operator", unpark=True, reason="back")
        writes.transition(self.db, items[0], "done", who="operator", reason="landed by hand")
        lead = self.next_lead()
        self.delivers(items[0], "a.txt", "lead fixed\n")
        queued = DROP.drop_item(self.db, build, items[0], who="operator")
        self.assertEqual([entry["item"] for entry in queued], [items[1]])
        new = Path(run["work_path"]).parent / f"repo-build-{lead}"
        self.assertEqual(self.files(new), ["README", "a.txt", "b.txt"])

    def test_a_done_lead_with_only_a_member_back_from_planning_refuses(self):
        """No blocked member is left to keep: the old cancelled row is not one, so nothing replays."""
        items, ids, run = self.bundle()
        for item in items[1:]:
            writes.transition(self.db, item, "planning", who="operator", unpark=True, reason="not now")
            writes.transition(self.db, item, "ready", who="operator", unpark=True, reason="back")
        writes.transition(self.db, items[0], "done", who="operator", reason="landed by hand")
        with self.assertRaisesRegex(DROP.DropRefused, "only open item"):
            DROP.drop_item(self.db, build, items[0], who="operator")
        self.unmade(run)

    def test_main_moving_a_kept_file_still_drops(self):
        """The new branch starts at the bundle's fork, so each kept commit applies; the lane merges main."""
        items, ids, run = self.bundle()
        self.main_moves("a.txt", "main\n")
        new = self.drop(run, items[1])
        self.assertEqual(self.files(new), ["README", "a.txt", "c.txt"])
        self.assertEqual((new / "a.txt").read_text(), "lead fixed\n")
        self.assertEqual(git(new, "rev-list", "--count", "HEAD..origin/main"), "1", "main is the lane's to merge")

    def test_a_kept_edit_of_a_helper_main_already_landed_still_drops(self):
        """Lane review: the dropped commit adds a helper a kept commit edits, and main landed the same helper.
        Replayed onto main the kept edit applies; onto the fork the helper is missing, so main goes first."""
        items = [self.item(repo=str(self.repo)) for _ in range(2)]
        build.queue(self.db, items, who="operator")
        run = self.claim()
        work = Path(run["work_path"])
        git(self.repo, "worktree", "add", "-q", "-b", run["branch"], str(work), "origin/main")
        self.commit(work, "h.txt", "helper\n", f"feat: helper\n\nCloses: sd:{items[0]}")
        self.commit(work, "h.txt", "helper v2\n", f"feat: edit helper\n\nCloses: sd:{items[1]}")
        self.end(run)
        self.main_moves("h.txt", "helper\n")
        new = self.drop(run, items[0])
        self.assertEqual((new / "h.txt").read_text(), "helper v2\n")
        self.assertEqual(git(new, "rev-list", "--count", "HEAD..origin/main"), "0", "replayed onto main")
        self.assertNotIn(f"sd:{items[0]}", self.closes(new))

    def test_a_kept_edit_of_a_file_main_renamed_still_drops(self):
        """Lane review (note #71874): main renames a.txt to b.txt, a kept commit edits a.txt. The replay lands
        the edit on b.txt, so the path check reads the rename, not the kept commit's old path."""
        body = "".join(f"line {n}\n" for n in range(20))
        self.main_moves("a.txt", body)
        git(self.repo, "pull", "-q", "origin", "main")
        items = [self.item(repo=str(self.repo)) for _ in range(2)]
        build.queue(self.db, items, who="operator")
        run = self.claim()
        work = Path(run["work_path"])
        git(self.repo, "worktree", "add", "-q", "-b", run["branch"], str(work), "origin/main")
        self.commit(work, "d.txt", "dropped\n", f"feat: dropped\n\nCloses: sd:{items[0]}")
        self.commit(work, "a.txt", body + "kept\n", f"feat: kept\n\nCloses: sd:{items[1]}")
        self.end(run)
        other = self.root / "other"
        git(other, "mv", "a.txt", "b.txt")
        git(other, "commit", "-q", "-m", "chore: rename a.txt")
        git(other, "push", "-q", "origin", "HEAD:main")
        new = self.drop(run, items[0])
        self.assertEqual(self.files(new), ["README", "b.txt"])
        self.assertEqual((new / "b.txt").read_text(), body + "kept\n")
        self.assertEqual(git(new, "rev-list", "--count", "HEAD..origin/main"), "0", "replayed onto main")

    def test_a_kept_edit_of_a_dropped_file_main_landed_renamed_still_drops(self):
        """sd:10020: the dropped commit adds a.txt, a kept commit edits it, main lands the same file as b.txt.
        The replay lands the edit on b.txt; the fork never had a.txt, so the check reads renames from the
        kept commit's parent."""
        body = "".join(f"line {n}\n" for n in range(20))
        items = [self.item(repo=str(self.repo)) for _ in range(2)]
        build.queue(self.db, items, who="operator")
        run = self.claim()
        work = Path(run["work_path"])
        git(self.repo, "worktree", "add", "-q", "-b", run["branch"], str(work), "origin/main")
        self.commit(work, "a.txt", body, f"feat: dropped\n\nCloses: sd:{items[0]}")
        self.commit(work, "a.txt", body + "kept\n", f"feat: kept\n\nCloses: sd:{items[1]}")
        self.end(run)
        self.main_moves("b.txt", body)
        new = self.drop(run, items[0])
        self.assertEqual(self.files(new), ["README", "b.txt"])
        self.assertEqual((new / "b.txt").read_text(), body + "kept\n")
        self.assertEqual(git(new, "rev-list", "--count", "HEAD..origin/main"), "0", "replayed onto main")


class GitConfigScope(unittest.TestCase):
    """pack sd:9863: command-scope config may redirect a child's remote (`url.*.insteadOf`), so it is stripped; only
    the auto-maintenance keys the suite sets ride on, renumbered."""

    def test_git_env_keeps_only_the_maintenance_config(self):
        given = {"GIT_DIR": "/elsewhere/.git", "GIT_CONFIG_COUNT": "3",
                 "GIT_CONFIG_KEY_0": "url.file:///example.test/x.git.insteadOf", "GIT_CONFIG_VALUE_0": "origin",
                 "GIT_CONFIG_KEY_1": "maintenance.auto", "GIT_CONFIG_VALUE_1": "false",
                 "GIT_CONFIG_KEY_2": "gc.auto", "GIT_CONFIG_VALUE_2": "0",
                 "GIT_CONFIG_PARAMETERS": "'url.file:///example.test/y.git.insteadof'='origin'", "PATH": "/bin"}
        self.assertEqual(paths.git_env(given), {
            "PATH": "/bin", "GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": "maintenance.auto",
            "GIT_CONFIG_VALUE_0": "false", "GIT_CONFIG_KEY_1": "gc.auto", "GIT_CONFIG_VALUE_1": "0"})

    def test_git_env_without_maintenance_config_sets_none(self):
        given = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "url.a.insteadOf", "GIT_CONFIG_VALUE_0": "b",
                 "PATH": "/bin"}
        self.assertEqual(paths.git_env(given), {"PATH": "/bin"})

    def test_a_bad_count_keeps_nothing(self):
        for count in ("x", "-1", "9" * 30):
            with self.subTest(count=count):
                self.assertEqual(paths.git_env({"GIT_CONFIG_COUNT": count, "GIT_CONFIG_KEY_0": "gc.auto",
                                                "GIT_CONFIG_VALUE_0": "0"}), {})


class DropWait(Repo):
    """Review of build/sd-1306: a drop's kept lead counts a run it never had. Its lead set to wait on its kept
    member before dispatch, the claim held both, parked (`parked=[1, 2], detached=[]`); Retry refused, as it never
    ran, and a Build of the member started a fresh branch, leaving the kept commits on the split one."""

    def test_a_kept_lead_that_waits_on_its_member_resumes_the_split_branch(self):
        import json

        items, _, run = self.bundle()
        new = self.drop(run, items[1])
        lead, member = (self.db.execute("SELECT id FROM build WHERE item = ? ORDER BY id DESC LIMIT 1",
                                        (item,)).fetchone()["id"] for item in (items[0], items[2]))
        self.db.execute("UPDATE item SET fields = ? WHERE id = ?",
                        (json.dumps({"blocked_by": [items[2]]}), items[0]))
        self.assertIsNone(self.claim(), "the lead waits")
        # The member it waits on leaves the bundle, unparked, as after a run (`_needed`); the lead holds, parked.
        self.assertTrue(runner.queue_state(self.db, member)["result"].startswith(build.ALONE))
        self.assertNotEqual(self.db.execute("SELECT status FROM item WHERE id = ?", (items[2],)).fetchone()[0], "parked")
        self.assertEqual(runner.queue_state(self.db, lead)["status"], "blocked")
        # Once the member is done, a Build of the lead is its Retry: the claim resumes the split branch. The Retry
        # lands a second after the drop, as it did under a loaded gate (sd:11471).
        self.db.execute("UPDATE item SET status = 'done' WHERE id = ?", (items[2],))
        tick = (datetime.fromisoformat(build.clock()) + timedelta(seconds=1)).isoformat(timespec="seconds")
        with patch_family(build, "clock", return_value=tick), \
                mock.patch.object(runner, "now", return_value=tick):
            queued = build.queue_again(self.db, [items[0]], who="operator")
        self.assertEqual([entry["id"] for entry in queued], [lead])
        # The dropped item's solo row, queued at the drop, is older and claims first by queue time; the claim
        # under test is the lead's, so it ranks first (sd:11471).
        self.db.execute("UPDATE item SET priority = 2 WHERE id = ?", (items[0],))
        again = self.claim()
        self.assertEqual((Path(again["work_path"]), again["branch"]), (new, f"build/sd-{lead}"))

    def test_a_kept_lead_marks_the_member_it_detaches_left_out(self):
        """Review of build/sd-1306: a kept lead has no run, so the claim detached the member it waits on with no
        LEFT_OUT marker. Marked done by hand, Retry resumed the split branch, and the split guard read no left
        member, so the lead could ship the member's kept commits. The marker names the kept run, read as run 0."""
        import json

        items, _, run = self.bundle()
        self.drop(run, items[1])
        lead = self.db.execute("SELECT id FROM build WHERE item = ? ORDER BY id DESC LIMIT 1",
                               (items[0],)).fetchone()["id"]
        self.db.execute("UPDATE item SET fields = ? WHERE id = ?",
                        (json.dumps({"blocked_by": [items[2]]}), items[0]))
        self.assertIsNone(self.claim(), "the lead waits")
        self.assertEqual(build.left_out(self.db, lead), [(items[2], 0)], "the split guard reads the member")
        self.db.execute("UPDATE item SET status = 'done' WHERE id = ?", (items[2],))
        build.queue_again(self.db, [items[0]], who="operator")
        self.assertEqual(build.split(self.db, lead), "unread", "the lead's first run checks its branch")

    def test_a_dropped_item_that_waits_is_held_as_a_fresh_build(self):
        """Review of build/sd-1306: the drop's solo row for the dropped item counts a run it never had. A
        prerequisite reopened before its claim parked it as a retry; pickup skipped it and Retry refused,
        as it never ran. It holds as a fresh build does: blocked, unparked, picked once the wait ends."""
        import json

        items, _, run = self.bundle()
        self.drop(run, items[1])
        alone = self.db.execute("SELECT id FROM build WHERE item = ? ORDER BY id DESC LIMIT 1",
                                (items[1],)).fetchone()["id"]
        first = self.item(repo=str(self.repo))
        self.db.execute("UPDATE item SET priority = 2, fields = ? WHERE id = ?",
                        (json.dumps({"blocked_by": [first]}), items[1]))
        self.assertIsNone(self.claim(), "the dropped item waits")
        self.assertEqual(runner.queue_state(self.db, alone)["status"], "blocked")
        self.assertNotEqual(self.db.execute("SELECT status FROM item WHERE id = ?", (items[1],)).fetchone()[0], "parked",
                          "a fresh build that waits is not parked")
        self.db.execute("UPDATE item SET status = 'done' WHERE id = ?", (first,))
        self.assertIn(items[1], [row["id"] for row in build.eligible(self.db)], "pickup takes it")

    def test_a_kept_leads_retry_reads_the_lane_on_its_split_branch(self):
        """Review of build/sd-2363 (sd:11050): a kept lead that never ran resumes its split branch, but Retry read
        the lane on the ended run's old branch. A pending entry there blocked a free split branch, and one on the
        split branch did not refuse."""
        import json

        items, _, run = self.bundle()
        self.drop(run, items[1])
        lead, member = (self.db.execute("SELECT id FROM build WHERE item = ? ORDER BY id DESC LIMIT 1",
                                        (item,)).fetchone()["id"] for item in (items[0], items[2]))
        self.db.execute("UPDATE item SET fields = ? WHERE id = ?",
                        (json.dumps({"blocked_by": [items[2]]}), items[0]))
        self.assertIsNone(self.claim(), "the lead waits")
        self.db.execute("UPDATE item SET status = 'done' WHERE id = ?", (items[2],))
        old = self.db.execute("SELECT branch FROM runner_run WHERE id = ?", (run["id"],)).fetchone()["branch"]

        def store(branch, status):
            with self.db:
                self.db.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                                ("lane:v1:example/repo:e1", build.clock(),
                                 json.dumps({"id": "e1", "branch": branch, "status": status})))

        store(f"build/sd-{lead}", "pending")
        with self.assertRaisesRegex(build.BuildRefused, f"lane holds branch build/sd-{lead} "):
            build.queue_again(self.db, [items[0]], who="operator")
        store(old, "pending")
        self.assertNotEqual(old, f"build/sd-{lead}")
        self.assertEqual([entry["id"] for entry in build.queue_again(self.db, [items[0]], who="operator")], [lead])

    def test_a_retry_of_a_kept_lead_marks_the_member_it_leaves_out(self):
        """Review of build/sd-1306: kept lead A and member B, B set to wait on A before the split branch's first
        claim. Retry queued A alone and never marked B left out, as the lead had no run to read members from:
        the split guard had no marker and A's run would ship B's commits."""
        import json

        items, _, run = self.bundle()
        self.drop(run, items[2])
        lead, member = (self.db.execute("SELECT id FROM build WHERE item = ? ORDER BY id DESC LIMIT 1",
                                        (item,)).fetchone()["id"] for item in (items[0], items[1]))
        self.db.execute("UPDATE item SET fields = ? WHERE id = ?",
                        (json.dumps({"blocked_by": [items[0]]}), items[1]))
        self.assertIsNone(self.claim(), "B waits on A")
        # A second after the drop, as under a loaded gate (sd:11471).
        tick = (datetime.fromisoformat(build.clock()) + timedelta(seconds=1)).isoformat(timespec="seconds")
        with patch_family(build, "clock", return_value=tick), \
                mock.patch.object(runner, "now", return_value=tick):
            queued = build.queue_again(self.db, [items[0]], who="operator")
        self.assertEqual([entry["id"] for entry in queued], [lead])
        self.assertEqual(build.left_out(self.db, lead), [(items[1], 0)], "B is left out of A's next run")
        self.assertIn(build.LEFT_OUT, runner.queue_state(self.db, member)["result"])
        # The dropped item's older solo row would claim first by queue time; this claim is A's.
        self.db.execute("UPDATE item SET priority = 2 WHERE id = ?", (items[0],))
        self.assertEqual(self.claim()["build"], lead)
        self.assertEqual(build.split(self.db, lead), "unread", "A's first run reads its branch for B's work")


class DropLaneMove(Repo):
    """Pack sd:9964: a drop's kept lead has no run of its own, so beat recovery read it as ran nowhere. Its lane
    moved to another satellite whose beat went quiet; once that beat came back, that satellite queued the lead,
    its claim refused it for the kept host and replaced the beat result, and moving the lane back recovered
    nothing. Recovery reads the kept host as the lead's worktree host."""

    def test_recovery_leaves_a_drops_kept_lead_to_the_host_holding_its_work(self):
        items, ids, run = self.bundle()
        self.db.execute("UPDATE runner_run SET owner = 'fixture@sat-a' WHERE id = ?", (run["id"],))
        self.db.execute("UPDATE repo SET lane_host = 'sat-a' WHERE path = ?", (str(self.repo),))
        for host in ("sat-a", "sat-b"):
            record_state(self.db, "heartbeat", key=f"build-dispatch@{host}", body={})
        def on(host):
            return patch_family_multiple(build, lane_hosts=mock.Mock(return_value=frozenset({host})),
                                       hub_host=mock.Mock(return_value="hub"))
        with on("sat-a"):
            lead = DROP.drop_item(self.db, build, items[1], who="operator")[0]["id"]
        self.db.execute("UPDATE repo SET lane_host = 'sat-b' WHERE path = ?", (str(self.repo),))
        stamp = (datetime.fromisoformat(build.clock()) - timedelta(seconds=build.STALE_SECONDS + 1)).isoformat()
        record_state(self.db, "heartbeat", key="build-dispatch@sat-b", timestamp=stamp, body={})
        self.assertIsNone(self.claim(hosts=frozenset({None, "hub"})))
        result = "SELECT status || ': ' || result FROM build WHERE id = ?"
        self.assertIn("blocked: item", self.count(result, lead))
        record_state(self.db, "heartbeat", key="build-dispatch@sat-b", body={})
        with on("sat-b"):
            claimed = [self.claim(hosts=frozenset({"sat-b"})) for _ in range(3)]
        self.assertNotIn(lead, [one["build"] for one in claimed if one])
        self.assertIn("lane runs on sat-b", self.count(result, lead), "the beat block stands")
        self.db.execute("UPDATE repo SET lane_host = 'sat-a' WHERE path = ?", (str(self.repo),))
        with on("sat-a"):
            build._requeue_beat_blocked(self.db, frozenset({"sat-a"}))
        self.assertEqual(self.count("SELECT status FROM build WHERE id = ?", lead), "queued",
                         "the host holding the work recovers it")


class DropDesign(Repo):
    """Review of sd:10096: a design ships with code, never alone. A dropped design built alone, and a kept
    bundle of designs only, each reached a delivery that refuses a design-only branch."""

    def designs(self, *items):
        for item in items:
            self.db.execute("UPDATE item SET fields = json_set(COALESCE(fields, '{}'), '$.work_kind', "
                            "'design') WHERE id = ?", (item,))

    def test_dropping_a_design_refuses_and_writes_nothing(self):
        items, ids, run = self.bundle()
        self.designs(items[1])
        with self.assertRaisesRegex(DROP.DropRefused, f"sd:{items[1]} is a design"):
            DROP.drop_item(self.db, build, items[1], who="operator")
        self.unmade(run)

    def test_a_drop_that_keeps_only_designs_refuses_and_writes_nothing(self):
        items, ids, run = self.bundle()
        self.designs(items[1], items[2])
        with self.assertRaisesRegex(DROP.DropRefused, "keeps only design"):
            DROP.drop_item(self.db, build, items[0], who="operator")
        self.unmade(run)

    def test_a_done_design_lead_drops_and_the_kept_code_queues(self):
        """Class pass of sd:10096: a done design has shipped, so nothing builds it alone. The drop of a done
        lead is the one way to salvage the kept commits, and the design guard refused it."""
        items, ids, run = self.bundle()
        self.designs(items[0])
        writes.transition(self.db, items[0], "done", who="operator", reason="landed by hand")
        self.delivers(items[0], "a.txt", "lead fixed\n")
        queued = DROP.drop_item(self.db, build, items[0], who="operator")
        self.assertEqual([entry["item"] for entry in queued], items[1:])

    def test_a_done_design_lead_main_never_delivered_refuses_the_drop(self):
        """Review of sd:10096: the design lead marked done before its commit reached main. Its commit went
        aside unchecked, and the kept code queued without the design it needs. The drop refuses."""
        items, ids, run = self.bundle()
        self.designs(items[0])
        writes.transition(self.db, items[0], "done", who="operator", reason="landed by hand")
        with self.assertRaisesRegex(DROP.DropRefused, f"work of sd:{items[0]}, which is done but which"):
            DROP.drop_item(self.db, build, items[0], who="operator")
        self.unmade(run)


class DropHubFallback(Repo):
    """sd:10319: the hub built a satellite lane's bundle under the overload fallback. The satellite refused the
    drop (the run is the hub's) and so did the hub (the kept lead would route to the satellite's lane, where none
    of the work is): neither host could drop. The hub drops it, and the kept bundle builds on the hub again, as
    a Retry of that bundle does (`_route`)."""

    def test_the_hub_drops_a_bundle_it_built_for_a_satellite_and_builds_the_kept_lead(self):
        items, ids, run = self.bundle()
        self.assertEqual(run["owner"], "fixture", "the hub's run")
        self.db.execute("UPDATE repo SET lane_host = 'sat-a' WHERE path = ?", (str(self.repo),))
        record_state(self.db, "heartbeat", key="build-dispatch@sat-a", body={})
        lead = self.next_lead()
        new = self.drop(run, items[1])
        self.assertEqual(self.files(new), ["README", "a.txt", "c.txt"])
        self.assertIsNone(build._route(self.db, "sat-a", lead), "routed to the hub, which holds the kept work")
        self.assertEqual(self.claim()["build"], lead, "the hub builds the kept bundle")

    def test_a_fix_up_carrying_its_items_closes_trailer_goes_with_that_item(self):
        """sd:10319: a builder's review fix-ups carried no trailer, and the drop refused 'commit ... cites no item'.
        The brief now asks each fix-up to carry its item's `Closes:` trailer again, which says whose it is."""
        items, ids, run = self.bundle()
        work = Path(run["work_path"])
        self.commit(work, "b.txt", "second fixed\n", f"fix: second follow-up\n\nCloses: sd:{items[1]}")
        self.commit(work, "c.txt", "third fixed\n", f"fix: third follow-up\n\nCloses: sd:{items[2]}")
        new = self.drop(run, items[1])
        self.assertEqual(self.files(new), ["README", "a.txt", "c.txt"])
        self.assertEqual((Path(new) / "c.txt").read_text(), "third fixed\n")
        self.assertNotIn(f"sd:{items[1]}", self.closes(new))

    def test_a_refs_line_says_nothing_about_whose_a_commit_is(self):
        """Review of sd:10319: `Refs:` names a related item, not the owner. The dropped item's follow-up that
        refers to a kept item read as the kept item's and was replayed onto the kept branch; it refuses."""
        items, ids, run = self.bundle()
        work = Path(run["work_path"])
        self.commit(work, "d.txt", "second's follow-up\n", f"fix: second follow-up\n\nRefs: sd:{items[2]}")
        old = git(work, "rev-parse", "HEAD")
        with self.assertRaisesRegex(DROP.DropRefused, "cites no item"):
            DROP.drop_item(self.db, build, items[1], who="operator")
        self.assertEqual(git(work, "rev-parse", "HEAD"), old)
        self.unmade(run)
        self.assertEqual(self.statuses(items), ["blocked"] * 3)


class LaneFailedRepo(Repo):
    """A three-item bundle whose lane entry ended: the fixture of the lane-failed drop cases."""

    def lane_failed_bundle(self, status="failed", *, cited=3, asked=False, named=False):
        """Three items built on one branch, enqueued, its lane entry ended `status`. `cited`: how many of them a
        commit cites; `asked`: the third asks a question first, so the enqueue blocks it; `named`: the entry
        names the lead and closes the others, as `sd-ship` writes one."""
        items = [self.item(repo=str(self.repo)) for _ in range(3)]
        build.queue(self.db, items, who="operator")
        run = self.claim()
        work = Path(run["work_path"])
        git(self.repo, "worktree", "add", "-q", "-b", run["branch"], str(work), "origin/main")
        for item, name in list(zip(items, ("a.txt", "b.txt", "c.txt"), strict=True))[:cited]:
            self.commit(work, name, f"{name}\n", f"feat: {name}\n\nCloses: sd:{item}")
        if asked:
            add_note(self.db, items[2], "question", "Which?\nOption: A (Recommended)\nOption: B")
        self.assertTrue(build.enqueued(self.db, run["id"], None if cited == 3 else items[:cited]))
        self.entry(run["branch"], status, *((items[0], items[1:]) if named else ()))
        read = dict(self.db.execute("SELECT * FROM runner_run WHERE id = ?", (run["id"],)).fetchone())
        self.assertTrue(build.lane_failed(self.db, read, "lane entry e1 failed: gate failed"))
        return items, run

    def entry(self, branch, status, item=0, closes=()):
        body = {"id": "e1", "item": item, "closes": list(closes), "status": status, "branch": branch}
        with self.db:
            self.db.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                            ("lane:v1:example/repo:e1", build.clock(), json.dumps(body)))

    def cancelled_bundle(self):
        items = [self.item(repo=str(self.repo)) for _ in range(3)]
        build.queue(self.db, items, who="operator")
        run = self.claim()
        work = Path(run["work_path"])
        git(self.repo, "worktree", "add", "-q", "-b", run["branch"], str(work), "origin/main")
        for item, name in zip(items, ("a.txt", "b.txt", "c.txt"), strict=True):
            self.commit(work, name, f"{name}\n", f"feat: {name}\n\nCloses: sd:{item}")
        build.write(self.db, run["id"], step="building", supervisor_pid=4242, supervisor_pgid=4242, supervisor_start=START)
        build.end(self.db, run["id"], "cancelled", "operator cancelled")
        build.reap(self.db, probe=Probe(alive=False, group=False), kill=Kill(self.db))
        return items, run

    def newest(self):
        return json.loads(self.db.execute("SELECT body FROM state WHERE key = 'lane:v1:example/repo:e1' "
                                          "ORDER BY id DESC LIMIT 1").fetchone()[0])


class DropLaneFailed(LaneFailedRepo):
    """sd:12294: a bundle whose lane entry failed ends with its lead build `done`, and the drop refused it as
    "the bundle ended done", so a lead could not split a bundle after a lane round. It drops now, and hands the
    failed entry back, as Fix does, so a lane Retry of it cannot merge the dropped item's work."""

    def test_a_member_drops_out_of_a_lane_failed_bundle_and_hands_the_entry_back(self):
        items, run = self.lane_failed_bundle()
        new = self.drop(run, items[1])
        self.assertEqual(self.files(new), ["README", "a.txt", "c.txt"])
        self.assertNotIn(f"sd:{items[1]}", self.closes(new))
        self.assertEqual(self.statuses(items), ["ready"] * 3)
        entry = self.newest()
        self.assertEqual(entry["status"], "cancelled")
        self.assertIn("handed back to its builder by Drop", entry["reason"])

    def test_a_lane_failed_bundle_whose_entry_runs_again_refuses(self):
        items, run = self.lane_failed_bundle()
        self.entry(run["branch"], "pending")
        with self.assertRaisesRegex(DROP.DropRefused, "pending"):
            DROP.drop_item(self.db, build, items[1], who="operator")
        self.unmade(run)
        self.assertEqual(self.statuses(items), ["in_progress"] * 3)

    def test_the_lead_drops_out_of_a_lane_failed_bundle(self):
        items, run = self.lane_failed_bundle()
        new = self.drop(run, items[0])
        self.assertEqual(self.files(new), ["README", "b.txt", "c.txt"])
        self.assertEqual(self.statuses(items), ["ready"] * 3)
        self.assertEqual(self.newest()["status"], "cancelled")


class DropMemberReads(LaneFailedRepo):
    """Class pass of pack sd:12143 (lane review of build/sd-3059): how Drop reads a bundle's members. Each read
    takes an item's status under its park (`_under_parks`, sd:11275), a lane-failed bundle keeps the members Fix
    sends back (`_send_back_candidates`), a done lead's own close does not hide its entry, and a member set aside
    keeps its question's hold."""

    def hand_park(self, item, status):
        self.db.execute("UPDATE item SET status = 'parked', fields = json_set(COALESCE(fields, '{}'), '$.park', "
                        "json_object('from', ?, 'at', '2026-12-04T00:00:00+00:00', 'hand', "
                        "'Parked by operator')) WHERE id = ?", (status, item))

    def park_from(self, item):
        return tuple(self.db.execute("SELECT status, json_extract(fields, '$.park.from') FROM item WHERE id = ?",
                                     (item,)).fetchone())

    def test_a_member_parked_from_planning_stays_out_of_a_cancelled_bundle_drop(self):
        """build.py:1323: the read took `parked` for a status that wants a build, kept the member, and the
        queue refused the drop on its park."""
        items, run = self.cancelled_bundle()
        writes.transition(self.db, items[2], "planning", who="operator", unpark=True, reason="not now")
        self.hand_park(items[2], "planning")
        new = self.drop(run, items[1])
        self.assertEqual(self.files(new), ["README", "a.txt"])
        self.assertNotIn(f"sd:{items[2]}", self.closes(new))
        self.assertEqual(self.park_from(items[2]), ("parked", "planning"))

    def test_a_member_parked_from_planning_stays_out_of_a_lane_failed_drop(self):
        items, run = self.lane_failed_bundle()
        writes.transition(self.db, items[2], "planning", who="operator", unpark=True, reason="not now")
        self.hand_park(items[2], "planning")
        new = self.drop(run, items[1])
        self.assertEqual(self.files(new), ["README", "a.txt"])
        self.assertEqual(self.park_from(items[2]), ("parked", "planning"))

    def test_a_member_back_from_planning_stays_out_of_a_lane_failed_drop(self):
        """build.py:1276: a lane-failed bundle's rows stay `done` when a member goes to planning and back, so the
        drop kept it and replayed its old commits. It keeps only what Fix would send back: in_progress members."""
        items, run = self.lane_failed_bundle()
        writes.transition(self.db, items[2], "planning", who="operator", unpark=True, reason="not now")
        writes.transition(self.db, items[2], "ready", who="operator", unpark=True, reason="back")
        new = self.drop(run, items[1])
        self.assertEqual(self.files(new), ["README", "a.txt"])
        self.assertNotIn(f"sd:{items[2]}", self.closes(new))
        self.assertEqual(self.statuses(items[2:]), ["ready"])

    def test_a_done_lead_drops_out_of_a_lane_failed_bundle_its_close_cancelled(self):
        """build.py:1261: closing the lead cancels its failed entry (`cancel_done_lane`), and Drop read only a
        failed or skipped one; a cancelled entry a lane Retry may still take is handed back too."""
        items, run = self.lane_failed_bundle(named=True)
        writes.transition(self.db, items[0], "done", who="operator", reason="landed by hand")
        self.assertEqual(self.newest()["status"], "cancelled")
        self.delivers(items[0], "a.txt", "a.txt\n")
        lead = self.next_lead()
        queued = DROP.drop_item(self.db, build, items[0], who="operator")
        self.assertEqual([entry["item"] for entry in queued], items[1:])
        new = Path(run["work_path"]).parent / f"repo-build-{lead}"
        self.assertEqual(self.files(new), ["README", "a.txt", "b.txt", "c.txt"])
        self.assertNotIn(f"sd:{items[0]}", self.closes(new))
        self.assertIn("handed back to its builder by Drop", self.newest()["reason"])

    def test_a_handed_back_entry_still_refuses_the_drop(self):
        items, run = self.lane_failed_bundle()
        entry = self.newest()
        entry.update(status="cancelled", handed_back={"run": run["id"], "by": "operator", "at": build.clock()})
        with self.db:
            self.db.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                            ("lane:v1:example/repo:e1", build.clock(), json.dumps(entry)))
        with self.assertRaisesRegex(DROP.DropRefused, "handed back"):
            DROP.drop_item(self.db, build, items[1], who="operator")
        self.unmade(run)

    def test_a_member_whose_question_waits_stays_parked_when_the_drop_sets_it_aside(self):
        """build.py:1424: the enqueue blocked the third member on its open question, and the drop set it aside
        ready and unparked, so auto-pickup built it before the operator answered. It parks, as Retry parks it."""
        items, run = self.lane_failed_bundle(cited=2, asked=True)
        self.assertEqual(self.statuses(items[2:]), ["blocked"])
        self.drop(run, items[1])
        self.assertEqual(self.park_from(items[2]), ("parked", "ready"))

    def test_a_drop_refuses_while_the_runs_question_waits_on_the_lead(self):
        """sd:13852 lane review: the run's question sits on the lead alone, and the drop read it for the members
        set aside only: it queued the dropped member and the kept ones before the operator answered. It refuses
        before the split, whichever item is dropped, and writes nothing; once answered, one Retry on the lead
        moves the whole bundle."""
        for at in (0, 1):
            with self.subTest(dropped=at):
                self.setUp()
                items, ids, run = self.bundle(asks=True)
                before = self.rows()
                with self.assertRaisesRegex(DROP.DropRefused, f"Drop refused: its lead sd:{items[0]} waits on question"):
                    DROP.drop_item(self.db, build, items[at], who="operator")
                self.assertEqual(self.rows(), before)
                self.unmade(run)
                asked = self.db.execute("SELECT id FROM note WHERE kind = 'question'").fetchone()[0]
                add_note(self.db, items[0], "decision", f"Ruling on note #{asked}: A")
                self.assertEqual([row["item"] for row in build.retry(self.db, ids[0], who="operator")["queued"]], items)

    def test_a_drop_carries_the_bundles_ruling_to_each_side(self):
        """Blocker 1 of the round-cap ruling #138947 on sd:13852: the run's question sat on the lead, and its
        answer with it. A drop queues the kept items under a new build, whose window opens after the answer, and
        the carried path left out a run's own lead: the kept lead's brief lost the ruling, and the dropped
        member alone read it. Each item of the bundle that was asked carries it, whichever item is dropped."""
        for at in (0, 1):
            with self.subTest(dropped=at):
                self.setUp()
                items, ids, run = self.bundle(asks=True)
                asked = self.db.execute("SELECT id FROM note WHERE kind = 'question'").fetchone()[0]
                answer = add_note(self.db, items[0], "decision", f"Ruling on note #{asked}: A - fix a.txt")
                queued = DROP.drop_item(self.db, build, items[at], who="operator")
                self.assertEqual(queued[-1]["item"], items[at])
                for entry in queued:
                    bundle = queued[-1 if entry["item"] == items[at] else 0]["id"]
                    self.assertEqual([note["id"] for note in build.carried_rulings(self.db, entry["item"], bundle)],
                                     [answer], f"sd:{entry['item']} under build {bundle}")
                again = self.claim()
                self.assertEqual(again["build"], queued[0]["id"])
                supervisor = build_run.Supervisor(self.db, again["id"], tools=mock.Mock(lint=["sd-docs-lint"], git=["git"]),
                                                  log_root=self.root / "logs", cited=mock.Mock(), environ={})
                findings = supervisor.brief()["findings"]
                self.assertEqual(findings.count(f"- sd:{items[0]}, carried ruling #{answer}: Ruling on note "
                                                f"#{asked}: A - fix a.txt"), 1, findings)

    def test_a_drop_of_a_done_lead_waits_on_the_runs_question_too(self):
        """sd:13852 class pass: a done lead drops out and queues nothing of its own, so no check of the dropped
        item stopped the kept members."""
        items, _, _ = self.bundle(asks=True)
        writes.transition(self.db, items[0], "done", who="operator", reason="landed by hand", unpark=True)
        with self.assertRaisesRegex(build.BuildRefused, f"its lead sd:{items[0]} waits on question note"):
            build.drop_plan(self.db, items[0])

    def test_a_drop_refuses_in_a_lane_failed_bundle_while_the_runs_question_waits(self):
        items, run = self.lane_failed_bundle(cited=2)
        add_note(self.db, items[0], "question", f"Build run {run['id']} cannot rule on: x\nOption: A (Recommended)\nOption: B")
        before = self.rows()
        with self.assertRaisesRegex(DROP.DropRefused, "waits on question note"):
            DROP.drop_item(self.db, build, items[1], who="operator")
        self.assertEqual(self.rows(), before)

    def rows(self):
        """Every item's status and park and every build row, to show a refusal wrote nothing."""
        return [[tuple(row) for row in self.db.execute(read)] for read in (
            "SELECT id, status, fields FROM item ORDER BY id", "SELECT id, item, status, result FROM build ORDER BY id")]

    def test_a_member_set_aside_is_not_parked_by_a_lead_question_that_is_not_the_runs(self):
        """sd:13852 review round 2: the drop read every question on the lead as the run's. The lead's own
        question, another run's, or one whose body only starts like this run's id, parks no member set aside."""
        for body in ("Which store?", "Build run other-run cannot rule on: x", "Build run {run}0 cannot rule on: x"):
            with self.subTest(body):
                self.setUp()
                items, run = self.lane_failed_bundle(cited=2)
                asked = add_note(self.db, items[0], "question",
                                 body.format(run=run["id"]) + "\nOption: A (Recommended)\nOption: B")
                # Asked before the claim: one since would set the lead itself aside (sd:13170).
                self.db.execute("UPDATE note SET timestamp = '2000-01-01T00:00:00+00:00' WHERE id = ?", (asked,))
                self.drop(run, items[1])
                self.assertEqual(self.park_from(items[2]), ("ready", None))

    def test_a_blocked_member_set_aside_leaves_no_blocked_build_row(self):
        """sd:12977: the drop set the blocked member aside (ready, branch cleared) and left its blocked build
        row, so a stale blocked build showed in today.builds. Its row is cancelled out of the bundle."""
        items, run = self.lane_failed_bundle(cited=2, asked=True)
        self.assertIn(items[2], [row["item"] for row in today.builds(self.db) if row["status"] == "blocked"])
        self.drop(run, items[1])
        self.assertEqual([row["item"] for row in today.builds(self.db)
                          if row["item"] == items[2] and row["status"] == "blocked"], [])
        self.assertEqual(self.db.execute("SELECT status FROM build WHERE item = ? AND parent = ?",
                                         (items[2], run["build"])).fetchone()[0], "cancelled")

    def queued(self, item):
        return self.db.execute("SELECT COUNT(*) FROM build WHERE item = ? AND status = 'queued'",
                               (item,)).fetchone()[0]

    def test_a_kept_member_whose_question_waits_is_set_aside_parked(self):
        """sd:13170: a member asked a question while its bundle waited on Fix stayed in_progress, so the drop
        kept it and queued it under the new lead, past its open question. It is set aside parked, as Retry."""
        items, run = self.lane_failed_bundle()
        add_note(self.db, items[2], "question", "Which?\nOption: A (Recommended)\nOption: B")
        new = self.drop(run, items[1])
        self.assertEqual(self.files(new), ["README", "a.txt"])
        self.assertNotIn(f"sd:{items[2]}", self.closes(new))
        self.assertEqual(self.park_from(items[2]), ("parked", "ready"))
        self.assertEqual(self.queued(items[2]), 0)

    def test_a_lead_whose_question_waits_is_set_aside_and_builds_fresh_once_answered(self):
        """sd:13170, the lead too: set aside on its own question, it parks, and once answered its Build is a
        fresh build alone, not a Retry of the old branch that holds the kept items' commits."""
        items, run = self.lane_failed_bundle()
        asked = add_note(self.db, items[0], "question", "Which?\nOption: A (Recommended)\nOption: B")
        new = self.drop(run, items[1])
        self.assertEqual(self.files(new), ["README", "c.txt"])
        self.assertEqual(self.park_from(items[0]), ("parked", "ready"))
        add_note(self.db, items[0], "decision", f"Ruling on note #{asked}: A")
        writes.transition(self.db, items[0], "ready", who="operator", unpark=True, reason="answered")
        queued = build.queue_again(self.db, [items[0]], who="operator")
        self.assertEqual([entry["item"] for entry in queued], [items[0]])
        self.assertGreater(queued[0]["id"], run["build"])
        self.assertIsNone(self.db.execute("SELECT parent FROM build WHERE id = ?", (queued[0]["id"],)).fetchone()[0])

    def test_a_lead_set_aside_on_its_question_in_a_cancelled_bundle_builds_fresh(self):
        """sd:13170 class pass: the lead of a cancelled bundle, set aside on its question, builds fresh once
        answered, not as a Retry of the old branch that holds the kept items' commits."""
        items, run = self.cancelled_bundle()
        asked = add_note(self.db, items[0], "question", "Which?\nOption: A (Recommended)\nOption: B")
        new = self.drop(run, items[1])
        self.assertEqual(self.files(new), ["README", "c.txt"])
        self.assertEqual(self.park_from(items[0]), ("parked", "ready"))
        add_note(self.db, items[0], "decision", f"Ruling on note #{asked}: A")
        writes.transition(self.db, items[0], "ready", who="operator", unpark=True, reason="answered")
        queued = build.queue_again(self.db, [items[0]], who="operator")
        self.assertEqual([entry["item"] for entry in queued], [items[0]])
        self.assertGreater(queued[0]["id"], run["build"])

    def test_a_member_set_aside_on_its_question_parks_whatever_its_branch_field(self):
        """Ruling #128377 on sd:13170: the set-aside loop took only an item still on the bundle's branch, so a
        member whose branch field the operator cleared stayed blocked in the old bundle, never parked. Each is
        taken by id; its run's block lifts, so the answer and Build take it alone (blocker of ruling #135522)."""
        items, run = self.lane_failed_bundle(cited=2, asked=True)
        with self.db:
            self.db.execute("UPDATE item SET branch = NULL WHERE id = ?", (items[2],))
        self.drop(run, items[1])
        self.assertEqual(self.park_from(items[2]), ("parked", "ready"))
        self.assertTrue(self.db.execute("SELECT result FROM build WHERE item = ? AND parent = ?",
                                        (items[2], run["build"])).fetchone()[0].startswith(build.ALONE))
        asked = self.db.execute("SELECT id FROM note WHERE item = ? AND kind = 'question'", (items[2],)).fetchone()[0]
        add_note(self.db, items[2], "decision", f"Ruling on note #{asked}: A")
        writes.transition(self.db, items[2], "ready", who="operator", unpark=True, reason="answered")
        self.assertEqual([entry["item"] for entry in build.queue_again(self.db, [items[2]], who="operator")],
                         [items[2]])

    def test_a_member_blocked_by_hand_off_the_bundle_branch_stays_blocked(self):
        """Blocker of ruling #135522 on sd:13170: taken by id, a member the operator blocked by hand, its branch
        field cleared, must not move to ready, open to auto-pickup: only its run's block lifts."""
        items, run = self.lane_failed_bundle()
        writes.transition(self.db, items[2], "blocked", who="operator", reason="waits on a vendor")
        with self.db:
            self.db.execute("UPDATE item SET branch = NULL WHERE id = ?", (items[2],))
        new = self.drop(run, items[1])
        self.assertEqual(self.files(new), ["README", "a.txt"])
        self.assertEqual(self.park_from(items[2]), ("blocked", None))

    def off_branch_lead_waits(self, *moves):
        """A blocked bundle whose lead, moved by hand through `moves`, waits on a question off the branch, then a drop."""
        items, _, run = self.bundle()
        for status in moves:
            writes.transition(self.db, items[0], status, who="operator", reason="waits on a vendor")
        asked = add_note(self.db, items[0], "question", "Which?\nOption: A (Recommended)\nOption: B")
        with self.db:
            self.db.execute("UPDATE item SET branch = NULL WHERE id = ?", (items[0],))
        self.assertEqual(self.files(self.drop(run, items[1])), ["README", "c.txt"])
        return items[0], asked

    def test_a_lead_its_run_blocked_off_the_bundle_branch_parks_on_its_question(self):
        """sd:15479: the drop cancelled the lead's build row before it read whether that build caused the block, so
        a lead off the branch read as blocked by hand and stayed blocked, its own build cancelled."""
        lead, asked = self.off_branch_lead_waits()
        self.assertEqual(self.park_from(lead), ("parked", "ready"))
        add_note(self.db, lead, "decision", f"Ruling on note #{asked}: A")
        writes.transition(self.db, lead, "ready", who="operator", unpark=True, reason="answered")
        self.assertEqual([entry["item"] for entry in build.queue_again(self.db, [lead], who="operator")], [lead])

    def test_a_lead_blocked_by_hand_off_the_bundle_branch_stays_blocked(self):
        """sd:15479: a block the operator wrote after the run's is theirs, and the drop leaves it."""
        lead, _ = self.off_branch_lead_waits("ready", "blocked")
        self.assertEqual(self.park_from(lead), ("blocked", None))

    def test_a_dropped_item_whose_question_waits_parks_and_does_not_queue(self):
        """sd:13170: the dropped item queued alone past its own open question. It parks with the question's note,
        and the kept items still split off."""
        items, run = self.lane_failed_bundle()
        add_note(self.db, items[1], "question", "Which?\nOption: A (Recommended)\nOption: B")
        new = self.drop(run, items[1])
        self.assertEqual(self.files(new), ["README", "a.txt", "c.txt"])
        self.assertEqual(self.park_from(items[1]), ("parked", "ready"))
        self.assertEqual(self.queued(items[1]), 0)

    def test_dropping_an_item_a_teammate_holds_refuses_though_its_question_waits(self):
        """sd:13170: a dropped item parked on its question skips the queue that refused a held item, so a
        teammate's item (an `in_session` build) would move and park under them. The drop refuses first."""
        items, run = self.lane_failed_bundle()
        add_note(self.db, items[1], "question", "Which?\nOption: A (Recommended)\nOption: B")
        with self.db:
            self.db.execute("INSERT INTO build (item, role, status) VALUES (?, 'author', 'in_session')", (items[1],))
        with self.assertRaisesRegex(DROP.DropRefused, "in_session build"):
            DROP.drop_item(self.db, build, items[1], who="operator")
        self.unmade(run)
        self.assertEqual(self.statuses(items), ["in_progress"] * 3)

    def test_a_kept_member_under_a_run_park_queues_again(self):
        """The kept members' move to ready read the raw status: one under a build's own park read `parked`,
        stayed in_progress once the queue lifted the park, and the queue refused the drop."""
        items, run = self.lane_failed_bundle()
        with self.db:
            self.assertTrue(build.park(self.db, items[2], ("in_progress",), build.clock()))
        new = self.drop(run, items[1])
        self.assertEqual(self.files(new), ["README", "a.txt", "c.txt"])
        self.assertEqual(self.statuses([items[0], items[2]]), ["ready", "ready"])


class DropHeldElsewhere(LaneFailedRepo):
    """Lead review of build/sd-3059 at 767d1d54, class "Drop acts on a member another branch or entry holds":
    the lane-failed read kept the lead whatever it did since, and the set-aside loop reset a member a hand
    split's own lane entry holds. The lead takes the members' test, and Drop leaves a held member alone."""

    def hand_split(self, item, status="pending"):
        body = {"id": "e2", "item": item, "closes": [], "status": status, "branch": "hand/sd-split"}
        with self.db:
            self.db.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                            ("lane:v1:example/repo:e2", build.clock(), json.dumps(body)))

    def state(self, item):
        return tuple(self.db.execute("SELECT status, branch FROM item WHERE id = ?", (item,)).fetchone())

    def test_a_lead_back_at_ready_stays_off_the_kept_branch(self):
        items, run = self.lane_failed_bundle()
        writes.transition(self.db, items[0], "ready", who="operator", unpark=True, reason="took it out")
        new = self.drop(run, items[1])
        self.assertEqual(self.files(new), ["README", "c.txt"])
        self.assertNotIn(f"sd:{items[0]}", self.closes(new))

    def test_a_lead_a_hand_split_entry_holds_stays_off_the_kept_branch_and_as_it_is(self):
        items, run = self.lane_failed_bundle()
        self.hand_split(items[0])
        held = self.state(items[0])
        new = self.drop(run, items[1])
        self.assertEqual(self.files(new), ["README", "c.txt"])
        self.assertNotIn(f"sd:{items[0]}", self.closes(new))
        self.assertEqual(self.state(items[0]), held)
        self.assertEqual(held[0], "in_progress")

    def test_a_member_a_hand_split_entry_holds_keeps_its_state(self):
        items, run = self.lane_failed_bundle()
        self.hand_split(items[2], "failed")
        held = self.state(items[2])
        new = self.drop(run, items[1])
        self.assertEqual(self.files(new), ["README", "a.txt"])
        self.assertEqual(self.state(items[2]), held)

    def works_by_hand(self, item):
        """The operator works `item` on a branch of its own; the status and branch the drop must leave."""
        if self.state(item)[0] != "in_progress":
            writes.transition(self.db, item, "in_progress", who="operator", reason="taken by hand")
        with self.db:
            self.db.execute("UPDATE item SET branch = 'hand/work' WHERE id = ?", (item,))
        return "in_progress", "hand/work"

    def test_a_member_set_aside_in_progress_on_another_branch_keeps_its_state(self):
        """sd:15480: off the branch only a block by hand was left alone, so work in progress there went to ready,
        open to auto-pickup. Its blocked build row still leaves the bundle (sd:12977)."""
        items, run = self.lane_failed_bundle(cited=2, asked=True)
        held = self.works_by_hand(items[2])
        self.drop(run, items[1])
        self.assertEqual(self.state(items[2]), held)
        self.assertEqual(self.db.execute("SELECT status FROM build WHERE item = ? AND parent = ?",
                                         (items[2], run["build"])).fetchone()[0], "cancelled")

    def test_a_member_in_progress_on_another_branch_keeps_a_runs_park(self):
        """sd:15480: the drop lifted a run's park to read the status under it, and parked the item from ready."""
        items, run = self.lane_failed_bundle(cited=2, asked=True)
        self.works_by_hand(items[2])
        with self.db:
            self.assertTrue(build.park(self.db, items[2], ("in_progress",), build.clock()))
        self.drop(run, items[1])
        self.assertEqual(self.state(items[2]), ("parked", "hand/work"))
        self.assertEqual(self.db.execute("SELECT json_extract(fields, '$.park.from') FROM item WHERE id = ?",
                                         (items[2],)).fetchone()[0], "in_progress")

    def test_a_kept_item_in_progress_on_another_branch_is_set_aside_as_it_is(self):
        """sd:15480 class pass: kept, a lane-failed bundle's member or lead went to ready and its old commits were
        replayed under the new lead, beside the work on its own branch."""
        for index, files in ((0, ["README", "c.txt"]), (2, ["README", "a.txt"])):
            with self.subTest(index=index):
                self.setUp()
                items, run = self.lane_failed_bundle()
                held = self.works_by_hand(items[index])
                self.assertEqual(self.files(self.drop(run, items[1])), files)
                self.assertEqual(self.state(items[index]), held)

    def test_dropping_an_item_in_progress_on_another_branch_refuses(self):
        """sd:15480 class pass: dropped, it went to ready and queued alone beside the work on its own branch."""
        items, run = self.lane_failed_bundle()
        held = self.works_by_hand(items[1])
        with self.assertRaisesRegex(DROP.DropRefused, "in progress on hand/work"):
            DROP.drop_item(self.db, build, items[1], who="operator")
        self.unmade(run)
        self.assertEqual(self.state(items[1]), held)

    def test_dropping_an_item_a_hand_split_entry_holds_refuses(self):
        items, run = self.lane_failed_bundle()
        self.hand_split(items[1])
        with self.assertRaisesRegex(DROP.DropRefused, "lane entry on another branch holds"):
            DROP.drop_item(self.db, build, items[1], who="operator")
        self.unmade(run)
        self.assertEqual(self.statuses(items), ["in_progress"] * 3)

    def test_a_blocked_bundle_member_a_lane_entry_elsewhere_holds_is_not_kept(self):
        items, ids, run = self.bundle()
        self.hand_split(items[2])
        held = self.state(items[2])
        new = self.drop(run, items[1])
        self.assertEqual(self.files(new), ["README", "a.txt"])
        self.assertEqual(self.state(items[2]), held)


class DropDeadBundle(LaneFailedRepo):
    """sd:13934: a drop that takes the lead out, or moves it under a new one, ends the old bundle. A member it left
    without `ALONE` (done and reopened since, or held by a lane entry elsewhere) read as that bundle's, so once
    the lead had no newer build its Build was a Retry of the old branch, and Drop and Retry took the dead bundle."""

    def dead(self):
        """(items, run): a cancelled bundle whose done lead dropped and reopened with a question, so no newer build
        of it stands; the second item kept, the third held by a lane entry elsewhere, cancelled since."""
        items, run = self.cancelled_bundle()
        # Its cancelled run left the second blocked, which is what a done lead's drop keeps.
        self.db.execute("UPDATE build SET status = 'blocked' WHERE item = ?", (items[1],))
        writes.transition(self.db, items[0], "done", who="operator", reason="landed by hand")
        self.delivers(items[0], "a.txt", "a.txt\n")
        self.entry_of(items[2], "failed")
        DROP.drop_item(self.db, build, items[0], who="operator")
        self.entry_of(items[2], "cancelled")
        for item in (items[0], items[2]):
            writes.transition(self.db, item, "ready", who="operator", unpark=True, reason="reopened")
        add_note(self.db, items[0], "question", "Which?\nOption: A (Recommended)\nOption: B")
        result = self.db.execute("SELECT result FROM build WHERE id = ?", (self.row(run, items[2]),)).fetchone()[0]
        self.assertFalse((result or "").startswith(build.ALONE), "the drop left its row as it was")
        return items, run

    def entry_of(self, item, status):
        body = {"id": "e2", "item": item, "closes": [], "status": status, "branch": "hand/sd-split"}
        with self.db:
            self.db.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                            ("lane:v1:example/repo:e2", build.clock(), json.dumps(body)))

    def row(self, run, item):
        return self.db.execute("SELECT id FROM build WHERE item = ? AND (id = ? OR parent = ?)",
                               (item, run["build"], run["build"])).fetchone()[0]

    def builds_fresh(self, run, item):
        queued = build.queue_again(self.db, [item], who="operator")
        self.assertEqual([entry["item"] for entry in queued], [item])
        self.assertGreater(queued[0]["id"], self.row(run, item), "a new build, not the old bundle's row")
        self.assertIsNone(self.db.execute("SELECT parent FROM build WHERE id = ?", (queued[0]["id"],)).fetchone()[0])
        return queued[0]["id"]

    def test_a_member_held_elsewhere_builds_fresh(self):
        items, run = self.dead()
        self.builds_fresh(run, items[2])

    def test_a_member_done_and_reopened_builds_fresh(self):
        items, ids, run = self.bundle()
        for item, name, text in ((items[2], "c.txt", "third\n"), (items[0], "a.txt", "lead fixed\n")):
            writes.transition(self.db, item, "done", who="operator", reason="landed by hand")
            self.delivers(item, name, text)
        DROP.drop_item(self.db, build, items[0], who="operator")
        for item in (items[0], items[2]):
            writes.transition(self.db, item, "ready", who="operator", unpark=True, reason="reopened")
        self.builds_fresh(run, items[2])

    def test_a_press_cancelled_before_it_ran_does_not_bring_the_dead_bundle_back(self):
        items, run = self.dead()
        pressed = self.builds_fresh(run, items[2])
        operations.cancel_build(self.db, pressed, who="operator",
                                expected_revision=operations.build_state(self.db, pressed)["revision"])
        self.assertFalse(build._retry_takes(self.db, run["build"], "cancelled"))
        self.assertGreater(self.builds_fresh(run, items[2]), pressed)

    def test_the_reopened_lead_builds_fresh(self):
        items, run = self.dead()
        self.db.execute("DELETE FROM note WHERE item = ? AND kind = 'question'", (items[0],))
        self.builds_fresh(run, items[0])

    def test_drop_and_retry_refuse_the_dead_bundle_and_write_nothing(self):
        items, run = self.dead()
        before = list(self.db.iterdump())
        for act in (lambda: build.drop_plan(self.db, items[2]),
                    lambda: build.retry(self.db, run["build"], who="operator")):
            with self.assertRaisesRegex(build.BuildRefused, "its lead left it in a bundle drop; Build its items"):
                act()
        self.assertEqual(list(self.db.iterdump()), before)

    def test_a_skipped_leads_bundle_still_retries(self):
        """A lead its run skipped reads `ALONE` too, and its bundle stands: only a drop's mark ends one."""
        items, run = self.cancelled_bundle()
        self.db.execute("UPDATE build SET result = ? WHERE id = ?",
                        (f"{build.SKIPPED_ALONE}{run['id']}: no commit; the builder: sd:1 dropped from build run", run["build"]))
        self.assertTrue(build.retry_state(self.db, {"id": run["id"], "build": run["build"]})["allowed"])


class RoundCapSplit(Repo):
    """sd:15113: at the round cap, the members the cap does not name leave the bundle in one drop and each
    builds alone; the capped ones stay on a new lead, and the run's own question is resolved with the drop."""

    def cap_question(self, run, lead):
        return add_note(self.db, lead, "question", (
            f"Build run {run['id']}: past the cap of 3 blocking review rounds per item (sd:{lead} 4), so no fix "
            "round runs. Rule every blocker below:\n1. a.txt:1 a blocker\n"
            "Option: Fix each blocker in the next build (Recommended)\nOption: Reject each blocker and deliver"))

    def split(self, run, items, capped, asked=None):
        """The split `FixSteps.capped_end` leaves for the dispatch tick, then the tick's split; the runs split."""
        asked = asked or self.db.execute("SELECT MAX(id) FROM note WHERE item = ? AND kind = 'question'",
                                         (items[0],)).fetchone()[0]
        # Always recorded: that an all-capped bundle leaves none is `capped_end`'s own decision, which
        # `test_build_run`'s `test_all_capped_drops_nothing` runs (sd:15367).
        record_state(self.db, "checkpoint", key=f"{build_run_dispatch.CAP_SPLIT}{run['id']}",
                     body={"question": asked, "items": [item for item in items if item not in capped]})
        return build_run_dispatch.split_capped(self.db, build.lane_hosts(self.db))

    def open_splits(self):
        return self.db.execute("SELECT COUNT(*) FROM state WHERE kind = 'checkpoint' AND key LIKE "
                               "'build-cap-split:%' AND resolved_at IS NULL").fetchone()[0]

    def test_a_held_run_splits_only_once_the_reap_releases_it(self):
        """The blocker on build/sd-4589: the supervisor split its own run, whose lease it still held, so every
        drop refused. The tick waits for the release, then splits once."""
        items, ids, run = self.bundle(release=False)
        asked = self.cap_question(run, items[0])
        self.assertEqual(self.split(run, items, [items[0]], asked), [])
        self.assertEqual(self.open_splits(), 1, "a held run keeps its split for a later tick")
        self.assertFalse(self.resolved(asked))
        self.release()
        self.assertEqual(build_run_dispatch.split_capped(self.db, build.lane_hosts(self.db)), [run["id"]])
        self.assertTrue(self.resolved(asked))
        self.assertEqual(self.latest(items[1])["status"], "queued")
        self.assertEqual(build_run_dispatch.split_capped(self.db, build.lane_hosts(self.db)), [], "once")
        self.assertEqual(self.open_splits(), 0)

    def latest(self, item):
        return self.db.execute("SELECT id, status, parent FROM build WHERE item = ? ORDER BY id DESC LIMIT 1",
                               (item,)).fetchone()

    def resolved(self, note):
        return self.db.execute("SELECT resolved_at FROM note WHERE id = ?", (note,)).fetchone()[0] is not None

    def test_a_set_drop_takes_two_members_out_in_one_split(self):
        items, ids, run = self.bundle()
        lead_id = self.next_lead()
        queued = DROP.drop_item(self.db, build, items[1], also=(items[2],), who="operator")
        new = Path(run["work_path"]).parent / f"repo-build-{lead_id}"
        self.assertEqual(self.files(new), ["README", "a.txt"])
        self.assertEqual([entry["item"] for entry in queued], [items[0], items[1], items[2]])
        self.assertEqual(queued[0]["id"], lead_id)
        for item in items[1:]:
            row = self.latest(item)
            self.assertEqual((row["status"], row["parent"]), ("queued", None), "each builds alone")
            [left] = [body for (body,) in self.db.execute(
                "SELECT body FROM note WHERE item = ? AND body LIKE 'Bundle drop: sd:%'", (item,))]
            self.assertIn(f"Bundle drop: sd:{item} left build {ids[0]}", left)
        self.assertEqual({runner.queue_state(self.db, ident)["status"] for ident in ids}, {"cancelled"})

    def test_a_capped_run_drops_its_uncapped_members(self):
        items, ids, run = self.bundle()
        asked = self.cap_question(run, items[0])
        lead_id = self.next_lead()
        self.assertEqual(self.split(run, items, [items[0]]), [run["id"]])
        self.assertTrue(self.resolved(asked), "the drop resolves the run's own question")
        new = Path(run["work_path"]).parent / f"repo-build-{lead_id}"
        self.assertEqual(self.files(new), ["README", "a.txt"])
        self.assertEqual(self.latest(items[0])["id"], lead_id)
        for item in items[1:]:
            self.assertEqual(self.latest(item)["status"], "queued")
        notes = [body for (body,) in self.db.execute("SELECT body FROM note WHERE item = ?", (items[0],))]
        self.assertTrue(any(body.startswith(f"Round-cap split: question note #{asked} resolved") for body in notes))
        self.assertFalse(any(build.picked(self.db, self.latest(item)["id"]) for item in items), "pressed by hand")

    def test_a_design_question_that_does_not_read_splits_nothing(self):
        """sd:16342: the record's `design` is read back from a row; one of another shape leaves the cap question."""
        for design in (["text"], {"2": 7}, "text"):
            with self.subTest(design=design):
                self.setUp()
                items, ids, run = self.bundle()
                asked = self.cap_question(run, items[0])
                record_state(self.db, "checkpoint", key=f"{build_run_dispatch.CAP_SPLIT}{run['id']}",
                             body={"question": asked, "items": [items[1]], "design": design})
                self.assertEqual(build_run_dispatch.split_capped(self.db, build.lane_hosts(self.db)), [])
                self.assertFalse(self.resolved(asked))

    def picked_split(self):
        """An auto-pickup bundle, on since before it, split at the round cap by the tick, its lead capped:
        (items, the new builds by item)."""
        build.set_pickup(self.db, True, who="operator", reason="fixture")
        items, ids, run = self.bundle(who=build.PICKUP)
        self.cap_question(run, items[0])
        self.assertIsNone(build.stop_on_blocks(self.db), "one blocked bundle stops nothing")
        self.assertEqual(self.split(run, items, [items[0]]), [run["id"]])
        return items, {item: self.latest(item)["id"] for item in items}

    def test_a_cap_split_between_two_blocked_auto_pickup_bundles_still_stops_it(self):
        """sd:15139, lane review of build/sd-4600: the split cancels the first bundle's blocked rows, so when a
        second auto-pickup bundle blocked, the stop rule read it as the first and auto-pickup stayed on."""
        items, new = self.picked_split()
        second = self.claim()  # the second auto-pickup bundle: one the split queued, claimed and ended blocked
        self.assertIn(second["build"], new.values())
        build.end(self.db, second["id"], "blocked", "1 review round left blockers: a.txt:1 lead")
        self.assertIn("ended blocked in a row", build.stop_on_blocks(self.db) or "")
        self.assertFalse(build.pickup_state(self.db)["on"])

    def test_each_build_of_an_auto_pickup_split_merges_into_the_health_check(self):
        """sd:15140, lane review of build/sd-4600: the new lead and each member built alone were queued in the
        split's name, so `picked` read them as pressed and their merges skipped the health check."""
        items, new = self.picked_split()
        steps = []
        for _ in items:
            bundle = self.claim()
            build.write(self.db, bundle["id"], step="enqueuing")
            build.enqueued(self.db, bundle["id"])
            self.assertTrue(build.merged(self.db, build.run(self.db, bundle["id"])))
            steps.append((bundle["build"], build.run(self.db, bundle["id"])["step"]))
        self.assertEqual(sorted(steps), sorted((ident, "checking") for ident in new.values()))

    def test_an_uncapped_lead_builds_alone_and_a_capped_member_leads(self):
        items, ids, run = self.bundle()
        asked = self.cap_question(run, items[0])
        lead_id = self.next_lead()
        self.split(run, items, [items[1]])
        self.assertTrue(self.resolved(asked))
        self.assertEqual(self.latest(items[1])["id"], lead_id)
        self.assertEqual(self.files(Path(run["work_path"]).parent / f"repo-build-{lead_id}"), ["README", "b.txt"])
        for item in (items[0], items[2]):
            self.assertEqual(self.latest(item)["status"], "queued", "the open question holds no dropped item")

    def test_the_split_passes_over_only_its_own_question(self):
        items, ids, run = self.bundle(asks=True)
        asked = self.cap_question(run, items[0])
        self.assertEqual(self.split(run, items, [items[0]], asked), [])
        self.assertEqual(self.open_splits(), 0, "one try: a refused split is not tried again")
        self.assertFalse(self.resolved(asked), "the question stands for the whole bundle")
        self.assertEqual({runner.queue_state(self.db, ident)["status"] for ident in ids}, {"blocked"})
        self.unmade(run)
        [said] = [body for (body,) in self.db.execute(
            "SELECT body FROM note WHERE item = ? AND body LIKE '%round-cap split%refused%'", (items[0],))]
        self.assertIn(f"Question note #{asked} holds the whole bundle", said)
        # Named directly, a note that is no round-cap question of this run passes nothing.
        other = add_note(self.db, items[0], "question", "a question by hand\nOption: A (Recommended)\nOption: B")
        with self.assertRaisesRegex(DROP.DropRefused, f"note #{other} is no open round-cap question"):
            DROP.drop_item(self.db, build, items[1], asked=other, who="operator")

    def test_an_answer_before_the_writes_refuses_the_split(self):
        items, ids, run = self.bundle()
        asked = self.cap_question(run, items[0])
        real = DROP.split_branch

        def answered(plan, done):
            add_note(self.db, items[0], "decision", f"Ruling on note #{asked}: 1: fix - an input")
            return real(plan, done)

        with mock.patch.object(DROP, "split_branch", answered):
            self.split(run, items, [items[0]], asked)
        self.assertEqual({runner.queue_state(self.db, ident)["status"] for ident in ids}, {"blocked"})
        self.assertEqual(self.statuses(items), ["blocked"] * 3)
        self.unmade(run)

    def test_a_member_with_an_open_question_is_not_split_off(self):
        """The lane blocker on build/sd-4589, and the review's of build/sd-4600: at the cap, a member whose own
        question waits on the operator neither builds alone nor rides the new lead, whose fresh claim would read
        questions from its own start and deliver the member unanswered. It waits aside, parked, as Retry parks
        one; its commit stays on the old branch."""
        items, ids, run = self.bundle()
        asked = self.cap_question(run, items[0])
        own = add_note(self.db, items[1], "question", "which shape?\nOption: A (Recommended)\nOption: B")
        lead_id = self.next_lead()
        self.assertEqual(self.split(run, items, [items[0]], asked), [run["id"]])
        self.assertFalse(self.resolved(own))
        self.assertEqual(self.latest(items[1])["id"], ids[1], "no new build takes it: not alone, not on the lead")
        self.assertEqual(self.db.execute("SELECT status FROM item WHERE id = ?", (items[1],)).fetchone()[0], "parked")
        self.assertEqual(self.files(Path(run["work_path"]).parent / f"repo-build-{lead_id}"), ["README", "a.txt"])
        self.assertEqual(self.latest(items[2])["status"], "queued")
        self.assertIsNone(self.latest(items[2])["parent"], "the other member builds alone")
