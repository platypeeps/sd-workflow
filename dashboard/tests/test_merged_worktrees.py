"""Merged worktrees (sd:5105): the Branches reading lists the worktrees the lane merged, and `wt:merged` removes them.

What this slice promises: only a lane entry the lane merged ties a worktree to a merge; a fresh worktree at
origin/HEAD is not one. A tree with uncommitted, untracked or non-build ignored files, a process working in it, a
branch that moved here or on origin, or a process probe that gave no answer stays, and the answer says why. The write
reads the trees again and refuses a revision that differs (409). It moves the remote branch, the checkout, the local
branch and the tree in that order, so a stop between any two steps leaves the tree in the next read, and a second run
finishes it.

Every test runs real git against fixture repositories under a temporary folder, with a local bare repository as
origin and a stub `lsof` first on PATH. No test touches a real checkout, a real remote or the lane.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from sd_dashboard import health_collectors, health_screen
from sd_dashboard.health_collectors import Walk
from sd_db import repos, sessions, workflow
from sd_db.ship import this_host
from support import ScreenCase
from test_health_cleanup import Isolated, git


class Merged(Isolated, ScreenCase):
    def setUp(self):
        super().setUp()
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        self.cwds = self.root / "cwds"
        self.cwds.write_text("/\n")
        lsof = bin_dir / "lsof"
        lsof.write_text(f'#!/bin/sh\n[ -f "{self.root}/lsof-fails" ] && exit 2\n'
                        f'while read -r cwd; do printf "p1\\nn%s\\n" "$cwd"; done < "{self.cwds}"\n')
        lsof.chmod(0o755)
        os.environ["PATH"] = f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"
        self.origin = self.root / "origin.git"
        git("init", "-q", "--bare", "-b", "main", str(self.origin))
        seed = self.root / "seed"
        git("init", "-q", "-b", "main", str(seed))
        (seed / ".gitignore").write_text("target/\n.env\nout/\n")
        git("-C", str(seed), "add", ".gitignore")
        git("-C", str(seed), "commit", "-q", "-m", "first")
        git("-C", str(seed), "push", "-q", str(self.origin), "main")
        self.alpha = self.root / "repos" / "alpha"
        git("clone", "-q", str(self.origin), str(self.alpha))
        self.repo(str(self.alpha))
        self.entries = 0

    def tree(self, name: str, *, push: bool = True, status: str = "merged", key: str = "head") -> Path:
        """A worktree on feat/<name> with one commit, pushed, and a lane entry that names its head."""
        tree = self.root / f"wt-{name}"
        git("-C", str(self.alpha), "worktree", "add", "-q", "-b", f"feat/{name}", str(tree), "origin/main")
        git("-C", str(tree), "commit", "-q", "--allow-empty", "-m", name)
        if push:
            git("-C", str(tree), "push", "-q", "origin", f"feat/{name}")
        self.entries += 1
        body = {"id": f"e{self.entries}", "item": 5105, "worktree": str(tree), "branch": f"feat/{name}",
                "status": status, "expected_head": "0" * 40, key: git("-C", str(tree), "rev-parse", "HEAD"),
                "repository": "example/alpha"}
        self.connection.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                                (f"lane:v1:example/alpha:{body['id']}", "2026-10-18T20:00:00Z", json.dumps(body)))
        self.connection.commit()
        return tree

    def row(self) -> dict | None:
        rows = health_screen._branch_rows(health_collectors.branch_scan(
            self.connection, repo_paths=[str(self.alpha)], heads=health_collectors.merged_heads(self.connection)))
        return next((row for row in rows if row["id"] == "wt:merged"), None)

    def kept(self) -> dict:
        return {Path(x["name"]).name: x["why"] for x in self.row()["kept"]}

    def gone(self, tree: Path, branch: str) -> None:
        self.assertFalse(tree.exists())
        self.assertEqual(git("-C", str(self.alpha), "branch", "--list", branch), "")
        self.assertEqual(git("ls-remote", str(self.origin), f"refs/heads/{branch}"), "")
        self.assertNotIn(str(tree), git("-C", str(self.alpha), "worktree", "list"))


class TheReading(Merged):
    def test_only_a_tree_the_lane_merged_is_listed_and_a_fresh_one_at_origin_is_not(self):
        one = self.tree("one")
        git("-C", str(self.alpha), "worktree", "add", "-q", "-b", "fresh", str(self.root / "wt-fresh"), "origin/main")
        # The entry names wt-one: another tree at the same head is not evidence of its own merge.
        git("-C", str(self.alpha), "worktree", "add", "-q", "--detach", str(self.root / "wt-copy"), "feat/one")
        self.tree("open", status="running")
        row = self.row()
        self.assertEqual((row["removable"], row["kept"], row["state"]), ([str(one)], [], "caution"))
        self.assertEqual(row["list"], [f"{one} · sd:5105 · feat/one"])
        self.assertIn(f"worktree remove {one} && git -C {self.alpha} update-ref -d refs/heads/feat/one", row["cli"])

    def test_an_older_entry_with_only_its_expected_head_still_names_the_merge(self):
        one = self.tree("one", key="expected_head")
        self.assertEqual(self.row()["removable"], [str(one)])

    def test_a_tree_with_work_or_a_process_in_it_stays_and_says_why(self):
        self.tree("untracked").joinpath("notes.txt").write_text("mine")
        self.tree("secret").joinpath(".env").write_text("TOKEN=change-me")
        busy = self.tree("busy")
        built = self.tree("built")
        (built / "target").mkdir()
        (built / "target" / "out").write_text("x")
        self.cwds.write_text(f"/\n{busy}/sub\n")
        self.assertEqual(self.kept(), {"wt-untracked": "it has uncommitted or untracked files",
                                       "wt-secret": "it holds ignored files that are not build output: .env",
                                       "wt-busy": f"a process works in {busy}/sub"})
        self.assertEqual(self.row()["removable"], [str(built)])

    def test_a_check_virtualenv_is_build_output(self):
        """sd:14555: a repository's check virtualenv, ignored by its own `*` file, kept a merged tree."""
        checked = self.tree("checked")
        (checked / ".venv-check" / "bin").mkdir(parents=True)
        (checked / ".venv-check" / ".gitignore").write_text("*\n")
        (checked / ".venv-check" / "bin" / "python").write_text("x")
        self.assertEqual((self.kept(), (self.row() or {}).get("removable")), ({}, [str(checked)]))

    def test_a_file_named_like_the_check_virtualenv_is_data(self):
        """sd:14555 review: `.venv-check` is build output only as a folder; an ignored file of that name may
        be the operator's only copy, so it keeps the tree."""
        common = Path(git("-C", str(self.alpha), "rev-parse", "--path-format=absolute", "--git-common-dir"))
        (common / "info").mkdir(exist_ok=True)
        (common / "info" / "exclude").write_text(".venv-check\n")
        root = self.tree("rootfile")
        (root / ".venv-check").write_text("notes")
        self.assertEqual(self.kept(), {"wt-rootfile": "it holds ignored files that are not build output: .venv-check"})

    def test_a_tree_a_live_session_holds_reads_as_kept_not_removable(self):
        """pack sd:6683: the read keeps a held tree, so Remove merged is not offered for a tree it would refuse."""
        held = self.tree("held")
        sessions.beat(self.connection, "session-a", machine=this_host(), cwd=None,
                      found=sessions.worktrees([str(held)]))
        row = self.row()
        self.assertEqual((row["removable"], row["state"]), ([], "queued"))
        self.assertIn("a live session holds it: session-", self.kept()["wt-held"])

    def test_a_process_probe_that_gave_no_answer_keeps_every_tree(self):
        self.tree("one")
        (self.root / "lsof-fails").write_text("")
        row = self.row()
        self.assertEqual((row["removable"], row["state"]), ([], "queued"))
        self.assertEqual(self.kept(), {"wt-one": "not known whether a process works in it: lsof gave no answer"})

    def test_two_reads_within_the_minute_run_one_lsof(self):
        """sd:11427. Each macOS lsof walks every process; a Health read ran one per page view."""
        self.tree("one")
        log = self.root / "lsof-runs"
        lsof = self.root / "bin" / "lsof"
        lsof.write_text(lsof.read_text().replace("#!/bin/sh\n", f'#!/bin/sh\necho run >> "{log}"\n', 1))
        self.row()
        self.row()
        self.assertEqual(log.read_text().count("run"), 1)

    def test_a_repository_whose_worktree_list_failed_is_named_not_read_as_having_none(self):
        """sd:5120: `git worktree list` failing is an unknown answer, not an empty list."""
        one = self.tree("one")
        broken = self.root / "repos" / "broken"
        broken.mkdir()
        self.repo(str(broken))
        scan = health_collectors.branch_scan(
            self.connection, repo_paths=[str(self.alpha), str(broken)], heads=health_collectors.merged_heads(self.connection))
        rows = {row["id"]: row for row in health_screen._branch_rows(scan)}
        self.assertEqual(rows["wt:merged"]["removable"], [str(one)])
        self.assertEqual((rows["wt:unread"]["state"], rows["wt:unread"]["list"]), ("unknown", [str(broken)]))
        self.assertIn("merged worktrees were not listed", rows["wt:unread"]["detail"])
        self.assertEqual(scan["worktrees"]["revision"], health_collectors.worktrees_revision(scan["worktrees"]["trees"]))

    def test_a_registered_repository_not_cloned_on_this_machine_is_not_a_git_error(self):
        """A repository registered for another machine has no folder here: nothing to read, nothing failed."""
        absent = str(self.root / "repos" / "elsewhere")
        self.repo(absent)
        scan = health_collectors.branch_scan(
            self.connection, repo_paths=[str(self.alpha), absent], heads=health_collectors.merged_heads(self.connection))
        self.assertEqual((scan["unread"], scan["worktrees"]["unread"], scan["repos"]), ([], [], 1))


class BuildOutput(Merged):
    """sd:15861: what counts as build output a merged tree may lose. Any path part named `target`, `node_modules` or
    `.venv` did, a file's own name too, so `git worktree remove` deleted notes kept under such a name."""

    def setUp(self):
        super().setUp()
        # Two manifests, and a tracked file in each folder a test writes under: git then lists the ignored folder
        # itself, `notes/target/`, where it lists an untracked parent whole, `notes/`.
        tracked = ("crates/one/Cargo.toml", "web/package.json", "notes/index.md", "data/index.md", "exports/index.md", "docs/index.md")
        for name in tracked:
            (self.alpha / name).parent.mkdir(parents=True)
            (self.alpha / name).write_text("")
        git("-C", str(self.alpha), "add", *tracked)
        git("-C", str(self.alpha), "commit", "-q", "-m", "manifests")
        git("-C", str(self.alpha), "push", "-q", "origin", "main")
        common = Path(git("-C", str(self.alpha), "rev-parse", "--path-format=absolute", "--git-common-dir"))
        (common / "info").mkdir(exist_ok=True)
        (common / "info" / "exclude").write_text("target\nnode_modules\n.venv\n__pycache__\n*.egg-info\n.DS_Store\n")

    def holding(self, name: str, *files: str) -> Path:
        tree = self.tree(name)
        for file in files:
            (tree / file).parent.mkdir(parents=True, exist_ok=True)
            (tree / file).write_text("the only copy\n")
        return tree

    def test_a_folder_named_like_build_output_below_the_top_is_data(self):
        why = "it holds ignored files that are not build output: "
        self.holding("plan", "notes/target/plan.md")
        self.holding("data", "data/target/2026.csv")
        self.holding("keys", "exports/.venv/keys.json")
        self.holding("modules", "docs/node_modules/list.txt")
        self.assertEqual(self.kept(), {"wt-plan": why + "notes/target/", "wt-data": why + "data/target/",
                                       "wt-keys": why + "exports/.venv/", "wt-modules": why + "docs/node_modules/"})
        self.assertEqual(self.row()["removable"], [])

    def test_a_file_named_like_build_output_or_a_cache_is_data(self):
        why = "it holds ignored files that are not build output: "
        for name in ("target", "node_modules", ".venv", "__pycache__", "notes.egg-info"):
            self.holding(name.strip("._").replace(".", "-").replace("_", "-"), name)
        self.assertEqual(self.kept(), {"wt-target": why + "target", "wt-node-modules": why + "node_modules", "wt-venv": why + ".venv",
                                       "wt-pycache": why + "__pycache__", "wt-notes-egg-info": why + "notes.egg-info"})

    def test_build_output_at_the_top_or_beside_its_manifest_goes_with_the_tree(self):
        top = self.holding("top", "target/debug/out", "node_modules/left/index.js", ".venv/bin/python")
        beside = self.holding("beside", "crates/one/target/debug/out", "web/node_modules/left/index.js")
        caches = self.holding("caches", "web/__pycache__/a.pyc", "web/one.egg-info/PKG-INFO", "web/.DS_Store")
        self.assertEqual((self.kept(), sorted(self.row()["removable"])), ({}, sorted(map(str, (top, beside, caches)))))

    def test_the_rule_by_path(self):
        """The rule alone, on the names `git status` prints: a folder ends in `/`. `work` holds the manifests."""
        work = self.tree("rule")
        rows = {"target/": True, "target/debug/out": True, "node_modules/": True, ".venv/bin/python": True,
                "crates/one/target/": True, "crates/one/target/debug/out": True, "web/node_modules/left/index.js": True,
                "web/target/": False,                                       # no Cargo.toml in web/
                "crates/one/node_modules/": False,                          # no package.json in crates/one/
                "crates/one/.venv/": False,                                 # below the top, and no manifest names it
                "notes/target/plan.md": False, "data/target/": False, "exports/.venv/keys.json": False,
                "target": False, "notes/node_modules": False, ".venv": False,
                "__pycache__/": True, "deep/er/.ruff_cache/x": True, ".venv-check/bin/python": True, "__pycache__": False,
                ".venv-check": False, "one.egg-info/": True, "one.egg-info": False,
                ".DS_Store": True, "notes/.DS_Store": True, ".env": False, "out/": False}
        self.assertEqual({name: health_collectors._disposable(name, work) for name in rows}, rows)
        # Without the tree, no manifest is read: only the top counts.
        self.assertEqual([health_collectors._disposable(name) for name in ("target/", "crates/one/target/")], [True, False])


class Generated(Merged):
    """sd:15821: Health and `sd builds prune` read the repository's `generated` declaration, as the lane does."""

    def test_a_declared_folder_goes_with_its_tree_and_an_undeclared_one_keeps_it(self):
        common = Path(git("-C", str(self.alpha), "rev-parse", "--path-format=absolute", "--git-common-dir"))
        (common / "info").mkdir(exist_ok=True)
        (common / "info" / "exclude").write_text(".gate/\n")
        gate, mixed = self.tree("gate"), self.tree("mixed")
        for tree in (gate, mixed):
            (tree / ".gate" / "bin").mkdir(parents=True)
            (tree / ".gate" / "bin" / "stub").write_text("stub")
            git("init", "-q", str(tree / ".gate" / "pack"))
        (mixed / "out").mkdir()
        (mixed / "out" / "notes.md").write_text("the only copy")
        why = "it holds ignored files that are not build output: "
        self.assertEqual(self.kept(), {"wt-gate": why + ".gate/", "wt-mixed": why + ".gate/"})
        repos.set_declaration(self.connection, str(self.alpha), "generated", {"paths": [".gate/", "out/*"]})
        row = self.row() or {}
        self.assertEqual((self.kept(), row["removable"]), ({"wt-mixed": why + "out/"}, [str(gate)]))
        self.assertEqual(self.write(row["id"], row["revision"])["done"], ["origin/feat/gate", str(gate)])
        self.gone(gate, "feat/gate")
        self.assertEqual((mixed / "out" / "notes.md").read_text(), "the only copy")

    def test_a_declaration_taken_back_after_the_read_refuses_the_write(self):
        """The write reads the declaration again: a tree offered under an older one stays."""
        gate = self.tree("gate")
        (gate / "out").mkdir()
        (gate / "out" / "x").write_text("x")
        repos.set_declaration(self.connection, str(self.alpha), "generated", {"paths": ["out/"]})
        row = self.row() or {}
        self.assertEqual(row["removable"], [str(gate)])
        repos.set_declaration(self.connection, str(self.alpha), "generated", None)
        with self.assertRaises(workflow.StaleItem):
            self.write(row["id"], row["revision"])
        self.assertTrue((gate / "out" / "x").exists())


class TheWrite(Merged):
    def test_remove_takes_the_tree_its_branch_origins_branch_and_its_build_output(self):
        one = self.tree("one")
        (one / "target").mkdir()
        row = self.row()
        self.assertEqual(self.write(row["id"], row["revision"]),
                         {"ok": True, "row": "wt:merged", "done": ["origin/feat/one", str(one)], "refused": []})
        self.gone(one, "feat/one")
        self.assertIsNone(self.row())

    def test_a_read_only_folder_in_build_output_leaves_no_half_removed_tree(self):
        """sd:11506: `git worktree remove` deleted the tracked files, then stopped at a read-only folder in
        `target/` and dropped its entry: a half tree stayed. Remove finishes what git began."""
        one = self.tree("one")
        (one / "kept.txt").write_text("tracked\n")
        git("-C", str(one), "add", "kept.txt")
        git("-C", str(one), "commit", "-q", "-m", "tracked")
        git("-C", str(one), "push", "-q", "origin", "feat/one")
        self.connection.execute("UPDATE state SET body = json_set(body, '$.head', ?) WHERE key LIKE 'lane:v1:%'",
                                (git("-C", str(one), "rev-parse", "HEAD"),))
        self.connection.commit()
        locked = one / "target" / "debug" / "locked"
        locked.mkdir(parents=True)
        (locked / "build.o").write_text("object\n")
        locked.chmod(0o555)

        def writable() -> None:  # the tree is gone on a pass; a failure leaves it removable
            if locked.exists():
                locked.chmod(0o755)
        self.addCleanup(writable)
        row = self.row()
        assert row is not None
        self.assertEqual(self.write(row["id"], row["revision"])["done"], ["origin/feat/one", str(one)])
        self.gone(one, "feat/one")

    def test_a_file_rewritten_at_one_size_and_time_is_compared_again(self):
        """sd:11318 review: `filecmp.cmp` keeps each answer keyed by size and mtime, so a tree file rewritten
        with other bytes at the same size and time still read as the checkout's copy, and Remove deleted the
        only copy. Every comparison reads both files' bytes."""
        lone = self.tree("lone")
        (self.alpha / ".env").write_text("SAME=1\n")
        (lone / ".env").write_text("SAME=1\n")
        self.assertTrue(health_collectors._in_checkout(str(lone), str(self.alpha), ".env"))
        stat = (lone / ".env").stat()
        (lone / ".env").write_text("MINE=1\n")
        os.utime(lone / ".env", ns=(stat.st_atime_ns, stat.st_mtime_ns))
        self.assertFalse(health_collectors._in_checkout(str(lone), str(self.alpha), ".env"))

    def test_a_locked_tree_stays_with_both_its_branches(self):
        """sd:11318 review: a locked worktree passed every check, so Remove deleted origin's branch and the
        local one, then `git worktree remove` refused the lock: the tree stayed with its branches gone. A lock,
        at the read or added after it, keeps the tree and both branches."""
        one, two = self.tree("one"), self.tree("two")
        git("-C", str(self.alpha), "worktree", "lock", "--reason", "in use", str(one))
        self.assertEqual(self.kept(), {"wt-one": "git worktree list shows it locked"})
        row = self.row()
        assert row is not None
        real, seen = health_collectors.merged_tree_kept, []

        def then_locked(walk, tree, cwds):
            # The write's own read sees two unlocked; the lock lands before the check just ahead of its steps.
            seen.append(tree["path"])
            if seen.count(str(two)) == 2:
                git("-C", str(self.alpha), "worktree", "lock", str(two))
            return real(walk, tree, cwds)

        with patch.object(health_collectors, "merged_tree_kept", then_locked), \
                self.assertRaisesRegex(ValueError, r"Nothing was removed: .*wt-two \(git worktree list shows it locked\)"):
            self.write(row["id"], row["revision"])
        for tree, branch in ((one, "feat/one"), (two, "feat/two")):
            self.assertTrue(tree.is_dir())
            self.assertNotEqual(git("-C", str(self.alpha), "branch", "--list", branch), "")
            self.assertNotEqual(git("ls-remote", str(self.origin), f"refs/heads/{branch}"), "")

    def test_an_ignored_file_the_main_checkout_holds_the_same_goes_with_the_tree(self):
        """sd:11318: a merged tree kept only for an ignored copy of a file the main checkout holds byte for byte
        (a docs/dashboard page, say) is removed; a unique ignored file, or a commit past the merge, keeps it."""
        (self.alpha / ".env").write_text("SAME=1\n")
        (self.alpha / "out" / "page").mkdir(parents=True)
        (self.alpha / "out" / "page" / "index.html").write_text("<p>same</p>")
        same = self.tree("same")
        (same / ".env").write_text("SAME=1\n")
        (same / "out" / "page").mkdir(parents=True)
        (same / "out" / "page" / "index.html").write_text("<p>same</p>")
        unique = self.tree("unique")
        (unique / ".env").write_text("OTHER=1\n")
        folder = self.tree("folder")
        (folder / "out").mkdir()
        (folder / "out" / "only-here.html").write_text("<p>mine</p>")
        moved = self.tree("moved")
        git("-C", str(moved), "commit", "-q", "--allow-empty", "-m", "past the merge")
        self.assertEqual(self.kept(), {"wt-unique": "it holds ignored files that are not build output: .env",
                                       "wt-folder": "it holds ignored files that are not build output: out/"})
        row = self.row()
        self.assertEqual(row["removable"], [str(same)])
        answer = self.write(row["id"], row["revision"])
        self.assertEqual(answer["done"], ["origin/feat/same", str(same)])
        self.gone(same, "feat/same")
        for kept in (unique, folder, moved):
            self.assertTrue(kept.is_dir(), kept)
        self.assertEqual((self.alpha / ".env").read_text(), "SAME=1\n", "the checkout's copy stays")

    def test_a_worktree_registered_as_its_own_repository_never_compares_with_itself(self):
        """sd:11318 review: a registered key that is a linked worktree lists itself; its only copy of an ignored
        file compared with itself read as a duplicate. The primary checkout is the one compared, never the tree."""
        lone = self.tree("lone")
        (lone / ".env").write_text("ONLY=here\n")
        heads = health_collectors.merged_heads(self.connection)
        scan = health_collectors.branch_scan(self.connection, repo_paths=[str(lone)], heads=heads)
        trees = {Path(tree["path"]).name: tree for tree in scan["worktrees"]["trees"]}
        self.assertEqual(trees["wt-lone"]["kept"], "it holds ignored files that are not build output: .env")
        self.assertEqual(Path(trees["wt-lone"]["main"]).resolve(), self.alpha.resolve())
        self.assertFalse(health_collectors._in_checkout(str(lone), str(lone), ".env"), "a folder is no copy of itself")

    def test_a_symlink_or_a_second_name_of_one_file_is_never_a_copy(self):
        """sd:11318 review round 2, the class: the two operands are one file under two names. Each way to alias
        them keeps the tree: the primary checkout's folder linked to the tree's, its file linked to the tree's,
        the tree's folder or file linked to the checkout's, a hard link, a linked folder inside, the root itself."""
        def linked_checkout_folder(tree):
            (tree / "out").mkdir()
            (tree / "out" / "report.html").write_text("<p>only here</p>")
            (self.alpha / "out").symlink_to(tree / "out")

        def linked_checkout_file(tree):
            (tree / ".env").write_text("ONLY=here\n")
            (self.alpha / ".env").symlink_to(tree / ".env")

        def linked_tree_folder(tree):
            (self.alpha / "out").mkdir()
            (self.alpha / "out" / "report.html").write_text("<p>theirs</p>")
            (tree / "out").symlink_to(self.alpha / "out")

        def hard_link(tree):
            (tree / ".env").write_text("ONE=inode\n")
            os.link(tree / ".env", self.alpha / ".env")

        def linked_folder_inside(tree):
            for root in (tree, self.alpha):
                (root / "out").mkdir()
                (root / "out" / "same.html").write_text("<p>same</p>")
            (self.root / "elsewhere").mkdir(exist_ok=True)
            (self.root / "elsewhere" / "mine.html").write_text("<p>not compared</p>")
            (tree / "out" / "more").symlink_to(self.root / "elsewhere")
            (self.alpha / "out" / "more").mkdir()

        cases = {"cfolder": (linked_checkout_folder, "out/"), "cfile": (linked_checkout_file, ".env"),
                 "tfolder": (linked_tree_folder, "out"), "hard": (hard_link, ".env"),
                 "inside": (linked_folder_inside, "out/")}
        for name, (alias, entry) in cases.items():
            with self.subTest(alias=name):
                tree = self.tree(name)
                alias(tree)
                # git reads a link named `out` as a file `out/` does not ignore: untracked, kept before any compare.
                self.assertEqual(self.kept().get(f"wt-{name}"), "it has uncommitted or untracked files"
                                 if name == "tfolder" else f"it holds ignored files that are not build output: {entry}")
                self.assertFalse(health_collectors._in_checkout(str(tree), str(self.alpha), entry))
                for path in (self.alpha / "out", self.alpha / ".env", tree / "out", tree / ".env"):
                    if path.is_symlink() or path.is_file():
                        path.unlink()
                    elif path.is_dir():
                        __import__("shutil").rmtree(path)
        tree = self.tree("root")
        (tree / ".env").write_text("ONLY=here\n")
        (self.root / "alias").symlink_to(tree)
        self.assertFalse(health_collectors._in_checkout(str(tree), str(self.root / "alias"), ".env"))
        self.assertFalse(health_collectors._in_checkout(str(tree), str(self.alpha), "/etc/hosts"))
        self.assertFalse(health_collectors._in_checkout(str(tree), str(self.alpha), "../alpha/.gitignore"))

    def test_a_tree_a_live_session_holds_stays(self):
        """pack sd:6024: a session on this machine that holds the tree keeps it, its branch and origin's."""
        one, held = self.tree("one"), self.tree("held")
        row = self.row()
        sessions.beat(self.connection, "session-a", machine=this_host(), cwd=None,
                      found=sessions.worktrees([str(held)]))
        # pack sd:6683: the hold moves the row, so the page's revision is stale and nothing goes.
        with self.assertRaises(workflow.StaleItem):
            self.write(row["id"], row["revision"])
        self.assertTrue(one.is_dir())
        row = self.row()
        answer = self.write(row["id"], row["revision"])
        self.assertEqual(answer["done"], ["origin/feat/one", str(one)])
        self.assertEqual([entry["name"] for entry in answer["refused"]], [str(held)])
        self.assertIn("a live session holds it", answer["refused"][0]["why"])
        self.assertTrue(held.is_dir())
        self.assertNotEqual(git("ls-remote", str(self.origin), "refs/heads/feat/held"), "")

    def test_a_read_only_mention_past_two_hours_keeps_nothing_and_a_newer_one_or_a_write_does(self):
        """sd:14984: a passing mention by another live session kept a merged, clean tree for a day."""
        trees = {name: self.tree(name) for name in ("old", "new", "wrote")}
        for name, hours, mark in (("old", 2.1, {"mention": True}), ("new", 1.9, {"mention": True}), ("wrote", 23, {})):
            at = (datetime.now(UTC) - timedelta(hours=hours)).isoformat(timespec="seconds")
            sessions.beat(self.connection, f"session-{name}", machine=this_host(), cwd=None, now=at,
                          found=[{**entry, **mark} for entry in sessions.worktrees([str(trees[name])])])
        row = self.row()
        assert row is not None
        answer = self.write(row["id"], row["revision"])
        self.assertEqual(answer["done"], ["origin/feat/old", str(trees["old"])])
        self.assertEqual(sorted(entry["name"] for entry in answer["refused"]), sorted([str(trees["new"]), str(trees["wrote"])]))
        self.assertEqual([tree.is_dir() for tree in trees.values()], [False, True, True])

    def test_the_pruning_sessions_own_hold_keeps_nothing(self):
        """sd:14659: a session read a merged tree by path, then ran `sd builds prune`; its own hold kept the tree.
        Excluded, it holds nothing; another live session's hold still keeps its tree."""
        mine, theirs = self.tree("mine"), self.tree("theirs")
        sessions.beat(self.connection, "session-own", machine=this_host(), cwd=None,
                      found=sessions.worktrees([str(mine), str(theirs)]))
        sessions.beat(self.connection, "session-other", machine=this_host(), cwd=None,
                      found=sessions.worktrees([str(theirs)]))
        own = ("session-own",)
        found = health_collectors.merged_worktrees(Walk(30, "test"), [str(self.alpha)],
                                                   health_collectors.merged_heads(self.connection, exclude=own))
        from sd_dashboard import health_cleanup
        answer = health_cleanup.remove_merged_worktrees(self.connection, found["revision"], [str(self.alpha)],
                                                        exclude=own)
        self.assertEqual(answer["done"], ["origin/feat/mine", str(mine)])
        self.assertEqual([entry["name"] for entry in answer["refused"]], [str(theirs)])
        self.assertIn("session-", answer["refused"][0]["why"])
        self.assertNotIn("session-own", answer["refused"][0]["why"])
        self.assertTrue(theirs.is_dir())

    def test_a_revision_from_another_row_or_a_tree_moved_since_the_read_is_stale(self):
        one = self.tree("one")
        row = self.row()
        with self.assertRaises(workflow.StaleItem):
            self.write("wt:merged", health_collectors.branches_revision(str(self.alpha), []))
        git("-C", str(one), "commit", "-q", "--allow-empty", "-m", "since the read")
        with self.assertRaises(workflow.StaleItem):
            self.write(row["id"], row["revision"])
        self.assertTrue(one.is_dir())

    def test_origins_branch_moved_past_the_merge_keeps_the_tree_and_both_branches(self):
        one = self.tree("one")
        other = self.root / "other"
        git("clone", "-q", "-b", "feat/one", str(self.origin), str(other))
        git("-C", str(other), "commit", "-q", "--allow-empty", "-m", "more")
        git("-C", str(other), "push", "-q", "origin", "feat/one")
        row = self.row()
        with self.assertRaisesRegex(ValueError, r"origin/feat/one is at [0-9a-f]{12}, not the merged head"):
            self.write(row["id"], row["revision"])
        self.assertTrue(one.is_dir())
        self.assertNotEqual(git("-C", str(self.alpha), "branch", "--list", "feat/one"), "")

    def test_a_file_written_after_the_read_is_kept_by_the_check_before_the_steps(self):
        one, two = self.tree("one"), self.tree("two")
        row = self.row()
        real, seen = health_collectors.merged_tree_kept, []

        def then_written(walk, tree, cwds):
            # The write's own read sees two clean; the file lands before the check just ahead of its steps.
            seen.append(tree["path"])
            if seen.count(str(two)) == 2:
                (two / "late.txt").write_text("late")
            return real(walk, tree, cwds)

        with patch.object(health_collectors, "merged_tree_kept", then_written):
            answer = self.write(row["id"], row["revision"])
        self.assertEqual(answer["done"], ["origin/feat/one", str(one)])
        self.assertEqual(answer["refused"], [{"name": str(two), "why": "it has uncommitted or untracked files"}])
        self.assertTrue((two / "late.txt").exists())
        self.assertEqual(git("ls-remote", str(self.origin), "refs/heads/feat/two").split()[1], "refs/heads/feat/two")

    def test_a_refusal_after_origins_branch_went_names_that_step_and_is_not_a_400(self):
        one = self.tree("one")
        row = self.row()
        real = Walk.git

        def late(walk, path, *args):
            if args[:2] == ("worktree", "remove"):
                (one / "late.txt").write_text("late")
            return real(walk, path, *args)

        with patch.object(Walk, "git", late):
            answer = self.write(row["id"], row["revision"])
        self.assertEqual(answer["done"], ["origin/feat/one"])
        self.assertEqual([x["name"] for x in answer["refused"]], [str(one)])
        self.assertRegex(answer["refused"][0]["why"], r"^fatal: .*untracked")
        self.assertTrue((one / "late.txt").exists())
        self.assertEqual(self.kept(), {"wt-one": "it has uncommitted or untracked files"})

    def test_a_stop_between_any_two_steps_is_unknown_and_the_next_run_finishes(self):
        for step in (("checkout", "-q"), ("update-ref", "-d"), ("worktree", "remove")):
            with self.subTest(step=step):
                name = f"{step[0]}-stop"
                one = self.tree(name)
                row = self.row()
                real = Walk.git

                def stopped(walk, path, *args, step=step, real=real):
                    return None if args[:2] == step else real(walk, path, *args)

                with patch.object(Walk, "git", stopped):
                    status, answer = self.write(row["id"], row["revision"])
                self.assertEqual((status, answer["outcome"], answer["done"]), (502, "unknown", [f"origin/feat/{name}"]))
                self.assertTrue(one.is_dir())
                # The remote delete landed before the stop; the tree is still read as merged and can go.
                self.assertEqual(git("ls-remote", str(self.origin), f"refs/heads/feat/{name}"), "")
                again = self.row()
                self.assertEqual(again["removable"], [str(one)])
                # origin's branch is gone already, so the second run deletes only what is left.
                self.assertEqual(self.write(again["id"], again["revision"])["done"], [str(one)])
                self.gone(one, f"feat/{name}")


class TheRequest(ScreenCase):
    def test_wt_merged_has_a_cleanup(self):
        from sd_dashboard import health_cleanup

        self.assertTrue(callable(health_cleanup.request({"row": "wt:merged", "revision": "0" * 64})))
