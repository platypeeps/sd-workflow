"""`sd-review --gate-check`: prepare's check is the local gate's, and its receipt serves the merge (sd:2041).

Also the gate's bound: with no `--timeout`, the repository gate gets
`sd_lib.GATE_CHECK_SECONDS`, the merge gate's own, not the reviewers' 1800.
"""

from __future__ import annotations

import contextlib
import importlib
import io
import json
import pathlib
import subprocess
import sys
from unittest import mock

from tests.test_sd_review import FakeRunner, ReviewFixture, namespace, sd_review


def git(root: pathlib.Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=str(root), check=True, capture_output=True, text=True).stdout.strip()


class GateBound(ReviewFixture):
    def test_the_gate_bound_covers_the_slowest_measured_check_twice(self):
        """sd:12683: a repository's make check took 2536 s idle, and its lane gate timed out at 3600 s twice."""
        self.assertGreaterEqual(sd_review.sd_lib.GATE_CHECK_SECONDS, 2 * 2536)

    def test_the_machine_setting_sets_the_gate_bound(self):
        """sd:12683: the operator raises a slow repository's gate with `sd config set`, no pack change; a
        malformed value reads the default."""
        import tempfile

        lib = sd_review.sd_lib
        with tempfile.TemporaryDirectory() as folder:
            config = pathlib.Path(folder) / "config.json"
            environ = {"SD_CONFIG": str(config)}
            config.write_text(json.dumps({"config": {"sd": {"gate_check_seconds": "8400"}}}))
            with mock.patch.object(lib, "machine_config_path", return_value=config):
                self.assertEqual(lib.gate_check_seconds(environ), 8400)
                self.assertEqual(sd_review.gate_seconds(namespace(timeout=None)), 8400)
                config.write_text(json.dumps({"config": {"sd": {"gate_check_seconds": "99999"}}}))
                self.assertEqual(lib.gate_check_seconds(environ), lib.GATE_CHECK_MAX)
                config.write_text(json.dumps({"config": {"sd": {"gate_check_seconds": "soon"}}}))
                self.assertEqual(lib.gate_check_seconds(environ), lib.GATE_CHECK_SECONDS)

    def test_without_a_timeout_the_gate_gets_the_local_gates_bound(self) -> None:
        self.assertEqual(sd_review.gate_seconds(namespace(timeout=None)), sd_review.sd_lib.gate_check_seconds())
        self.assertEqual(sd_review.phase_seconds(namespace(timeout=None)), sd_review.DEFAULT_TIMEOUT_SECONDS)

    def test_an_explicit_timeout_still_bounds_both(self) -> None:
        """sd:1475: `--timeout` is the one limit every phase is planned with when the operator gives it."""
        args = namespace(timeout=90)
        self.assertEqual((sd_review.gate_seconds(args), sd_review.phase_seconds(args)), (90, 90))

    def test_the_timing_plan_carries_the_gates_bound_and_the_watchdog_counts_it(self) -> None:
        root = self.make_repo()
        (root / "src.py").write_text("x = 1\n", encoding="utf-8")
        report = sd_review.review(root, namespace(explain=True, timeout=None), FakeRunner(), self.environment(),
                                   self.chatgpt_home())
        timing = report["timing"]
        self.assertEqual((timing["check_seconds"], timing["phase_seconds"]),
                         (sd_review.sd_lib.gate_check_seconds(), sd_review.DEFAULT_TIMEOUT_SECONDS))
        # sd:2611: the gate-slot wait is its own phase, so a queued gate is not cut at the check's bound.
        self.assertEqual(timing["slot_seconds"], sd_review.sd_lib.GATE_SLOT_SECONDS)
        self.assertEqual(timing["execution_seconds"], timing["setup_seconds"] + timing["slot_seconds"]
                         + timing["check_seconds"] + timing["phase_seconds"] * len(timing["candidates"]))

    def test_only_prepares_remote_ci_flag_skips_the_gate(self) -> None:
        """Lane review of sd:13214: `--challenge` alone skipped the gate under a declared GitHub CI, so a
        standalone pre-push challenge pass on an unpushed head passed with make check failing. Only sd-ship
        prepare's `--remote-ci` asks for the skip; `--challenge` keeps the review stance alone."""
        root = self.make_repo()
        (root / "src.py").write_text("x = 1\n", encoding="utf-8")
        failing = {"sd-check": sd_review.Completed(1, '{"checks": []}', "")}
        with mock.patch.object(sd_review.sd_lib, "remote_ci", return_value="github") as asked:
            report = sd_review.review(root, namespace(challenge=True), FakeRunner(failing), self.environment(),
                                      self.chatgpt_home())
            self.assertEqual((report["status"], report["check"]["status"]), ("gate_failed", "fail"))
            with contextlib.redirect_stderr(io.StringIO()):
                report = sd_review.review(root, namespace(challenge=True, remote_ci=True), FakeRunner(failing),
                                          self.environment(), self.chatgpt_home())
            self.assertEqual((report["check"]["status"], report["check"].get("skipped")), ("skipped", "github"))
            asked.assert_called_once_with(root, None)  # its --database, here none: never the environment's

    def test_remote_ci_runs_the_gate_on_every_read_it_cannot_stand_behind(self) -> None:
        """sd:13214 failure table: `remote_ci` answers a provider only for a row it read. A database that does
        not open, no row, and a declaration that does not read all answer None, so the gate runs."""
        lib = sd_review.sd_lib
        connection = mock.MagicMock()
        cases = [({"side_effect": RuntimeError("closed")}, None, None),
                 ({"return_value": connection}, {"return_value": None}, None),
                 ({"return_value": connection}, {"side_effect": RuntimeError("unread column")}, None),
                 ({"return_value": connection}, {"return_value": {"policy": {"ci": {"provider": "local"}}}}, None),
                 ({"return_value": connection}, {"return_value": {"policy": {"ci": {"provider": "jenkins"}}}}, "jenkins"),
                 ({"return_value": connection}, {"return_value": {"policy": {"ci": {"provider": "github"}}}}, "github"),
                 # sd:13474: the skip is an opt-in; a row with no ci runs the gate.
                 ({"return_value": connection}, {"return_value": {}}, None)]
        for opened, declared, expected in cases:
            with self.subTest(opened=opened, declared=declared), \
                    mock.patch("sd_db.database.connect", **opened) as connect, \
                    mock.patch.object(lib, "registered_base", return_value="/example.test/repo"), \
                    mock.patch("sd_db.repos.declarations", **(declared or {"return_value": None})):
                self.assertEqual(lib.remote_ci("/example.test/repo", "/example.test/selected.sqlite3"), expected)
                self.assertEqual(connect.call_args.args[0], "/example.test/selected.sqlite3")

    def test_the_default_check_is_handed_the_gates_bound(self) -> None:
        root = self.make_repo()
        (root / "src.py").write_text("x = 1\n", encoding="utf-8")
        runner = FakeRunner({"sd-check": sd_review.Completed(1, '{"checks": []}', "")})
        report = sd_review.review(root, namespace(timeout=None), runner, self.environment(), self.chatgpt_home())
        self.assertEqual(report["status"], "gate_failed")
        [call] = [call for call in runner.calls if any("sd-check" in word for word in call["argv"])]
        self.assertEqual(call["argv"][call["argv"].index("--timeout") + 1], str(sd_review.sd_lib.gate_check_seconds()))
        # sd:2611: it queues on its own bound, and the runner's limit adds that bound to the check's.
        self.assertEqual(call["argv"][call["argv"].index("--slot-timeout") + 1], str(sd_review.sd_lib.GATE_SLOT_SECONDS))
        self.assertEqual(call["timeout"], sd_review.sd_lib.gate_check_seconds() + sd_review.sd_lib.GATE_SLOT_SECONDS)


    def test_a_slot_bound_reaches_the_plan_and_the_check(self) -> None:
        """pack sd:7412: the lane gives prepare its run budget as the slot wait's bound; plan and check both use it."""
        root = self.make_repo()
        (root / "src.py").write_text("x = 1\n", encoding="utf-8")
        report = sd_review.review(root, namespace(explain=True, timeout=None, slot_timeout=600), FakeRunner(),
                                  self.environment(), self.chatgpt_home())
        self.assertEqual(report["timing"]["slot_seconds"], 600)
        runner = FakeRunner({"sd-check": sd_review.Completed(1, '{"checks": []}', "")})
        sd_review.review(root, namespace(timeout=None, slot_timeout=600), runner, self.environment(), self.chatgpt_home())
        [call] = [call for call in runner.calls if any("sd-check" in word for word in call["argv"])]
        self.assertEqual(call["argv"][call["argv"].index("--slot-timeout") + 1], "600")
        self.assertEqual(call["timeout"], sd_review.sd_lib.gate_check_seconds() + 600)

    def test_the_parser_takes_a_slot_bound_up_to_the_gates_own(self) -> None:
        cap = sd_review.sd_lib.GATE_SLOT_SECONDS
        self.assertEqual(sd_review.build_parser().parse_args(["--slot-timeout", "600"]).slot_timeout, 600)
        self.assertIsNone(sd_review.build_parser().parse_args([]).slot_timeout)
        for bad in ("0", str(cap + 1)):
            with self.subTest(bad=bad), self.assertRaises(SystemExit), \
                    contextlib.redirect_stderr(io.StringIO()):
                sd_review.build_parser().parse_args(["--slot-timeout", bad])

    def test_a_gate_check_whose_slot_wait_ran_out_says_so(self) -> None:
        """pack sd:7412: sd-ship reads this mark to refuse with `gate_slot_wait`, which the lane puts back."""
        gate_run = importlib.import_module("sd_gate_run")
        ran_out = {"status": "failure", "exit_code": 1, "head": "a" * 40, "stderr": "",
                   "report": {"checks": [], "gate_slot": {"timed_out": True}}}
        with mock.patch.object(gate_run, "check_in_worktree", return_value=ran_out) as gate:
            report = sd_review.run_gate_check(pathlib.Path("."), sd_review.subprocess_runner, {}, 120, "main",
                                              namespace(database=None, slot_timeout=600), "a" * 40)
        self.assertEqual((gate.call_args.kwargs["slot_timeout"], report["status"], report.get("slot_ran_out")),
                         (600, "fail", True))
        with mock.patch.object(gate_run, "check_in_worktree", return_value={**ran_out, "report": {"checks": []}}):
            report = sd_review.run_gate_check(pathlib.Path("."), sd_review.subprocess_runner, {}, 120, "main",
                                              namespace(database=None), "a" * 40)
        self.assertNotIn("slot_ran_out", report)


class GateRepo(ReviewFixture):
    """A branch one commit ahead of `origin/main`, whose check counts its runs."""

    def repo(self) -> tuple[pathlib.Path, pathlib.Path]:
        from sd_db import initialise

        root = self.make_repo()
        counter = self.tmp / "runs"
        self.local_block(root, f"check: sh -c 'echo run >> {counter}'")
        git(root, "add", "-A")  # the block is tracked, or globally ignored and copied in as untracked
        git(root, "commit", "-q", "--allow-empty", "-m", "check")
        git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
        git(root, "checkout", "-q", "-b", "topic")
        (root / "src.py").write_text("x = 1\n", encoding="utf-8")
        git(root, "add", "src.py")
        git(root, "commit", "-q", "-m", "change")
        database = self.tmp / "sd.db"
        initialise(database)
        return root, database

    def gate(self, root: pathlib.Path, database: pathlib.Path) -> dict:
        return sd_review.run_gate_check(root, sd_review.subprocess_runner, self.environment(), 120, "main",
                                        namespace(database=database))


class GateSlotBound(GateRepo):
    def test_the_gate_check_queues_on_the_slot_bound_apart_from_its_check(self) -> None:
        """sd:2611: prepare's gate passes `--slot-timeout`, and the child's limit grows by the same bound."""
        root, database = self.repo()
        runner = FakeRunner({"sd-check": sd_review.Completed(1, '{"checks": []}', "")})
        sd_review.run_gate_check(root, runner, self.environment(), 120, "main", namespace(database=database))
        [call] = [call for call in runner.calls if any("sd-check" in word for word in call["argv"])]
        slot = sd_review.sd_lib.GATE_SLOT_SECONDS
        self.assertEqual(call["argv"][call["argv"].index("--slot-timeout") + 1], str(slot))
        self.assertGreaterEqual(call["timeout"], 120 + slot)


class RecipeBinding(GateRepo):
    def test_the_test_recipe_binds_the_gate_receipt(self) -> None:
        """Review of build 317: a changed policy `test` recipe (sd:6882) moves the tree binding."""
        from unittest import mock

        import sd_gate_receipts

        root, _database = self.repo()
        head = git(root, "rev-parse", "HEAD")
        parts = []
        for recipe in ({"setup": "true"}, {"setup": "exit 1"}, {"setup": "exit 1", "env": ["SD_RECIPE_TOKEN"]}):
            with mock.patch.object(sd_gate_receipts.sd_lib, "repo_declaration",
                                   side_effect=lambda tree, kind, recipe=recipe: {"test": recipe} if kind == "policy" else None):
                parts.append(sd_gate_receipts.tree_binding(root, head, "inputs", "main"))
        self.assertNotIn(None, parts)
        self.assertEqual(len({json.dumps(part, sort_keys=True) for part in parts}), 3, parts)


class GateCheck(GateRepo):
    def test_a_second_prepare_at_the_head_reuses_the_first_ones_pass(self) -> None:
        """sd:1912: one passing check per head. A second prepare at the same head
        and binding reads the first one's receipt instead of running again."""
        root, database = self.repo()
        first, second = self.gate(root, database), self.gate(root, database)
        self.assertEqual((first["status"], first["source"]), ("pass", "gate"), json.dumps(first)[:2000])
        self.assertEqual((second["status"], second["source"]), ("pass", "gate-receipt"))
        self.assertEqual(len((self.tmp / "runs").read_text().splitlines()), 1)

    def test_the_merge_gate_reads_prepares_receipt(self) -> None:
        import sd_gate_run

        root, database = self.repo()
        self.gate(root, database)
        with_env = dict(self.environment())
        from unittest import mock

        with mock.patch.dict("os.environ", with_env, clear=True):
            merged = sd_gate_run.check_in_worktree(root, git(root, "rev-parse", "HEAD"),
                                                   base=sd_gate_run.base_ref("main"), database=database)
        self.assertIn("reused", merged)
        self.assertEqual(len((self.tmp / "runs").read_text().splitlines()), 1)

    def test_a_gate_that_cannot_make_its_worktree_fails_the_gate(self) -> None:
        """A `git worktree` fault is a failed gate with its reason, not a crash and never a pass."""
        from unittest import mock

        import sd_gate_run

        root, database = self.repo()
        with mock.patch.object(sd_gate_run, "gate_git", side_effect=sd_gate_run.GateError("worktree refused")):
            gate = self.gate(root, database)
        self.assertEqual((gate["status"], gate["detail"]), ("fail", "worktree refused"))
        self.assertFalse((self.tmp / "runs").exists())

    def stale_satellite(self, moved_after: int = 0):
        """`connect` on a satellite the hub refuses: any write session, and a read that asks for the build
        check, meets `BuildMismatch` as `sd_db.hub.Hub.open` raises it, the follow hook first. The first
        `moved_after` strict reads pass: the hub moved builds after them. Returns the stand-in and its calls."""
        import sd_gate_run
        from sd_db import hub, remote

        library = sd_gate_run.sd_lib.import_sd_db().module
        real, asked = library.connect, []

        def stale(path=None, *, write=True, check_build=False, **rest):
            asked.append((write, check_build))
            strict = [call for call in asked if call == (False, True)]
            if write is not False or (check_build and len(strict) > moved_after):
                mismatch = remote.BuildMismatch("build", "a" * 16, "b" * 16, hub_build="b" * 16)
                if hub.on_mismatch is not None:
                    hub.on_mismatch(mismatch)
                raise mismatch
            return real(path, write=False, **rest)

        return mock.patch.object(library, "connect", stale), asked

    def builder_check(self, root: pathlib.Path, database: pathlib.Path, follow) -> tuple[int, str]:
        """`sd gate check` in this process, its follow armed with `follow` as `bin/sd` arms it: `(exit, stdout)`."""
        import argparse

        import sd_main_gate
        from sd_db import hub

        lib = sd_main_gate.sd_lib
        self.addCleanup(setattr, lib, "on_mismatch", lib.on_mismatch)
        self.addCleanup(setattr, hub, "on_mismatch", hub.on_mismatch)
        lib.on_mismatch = follow
        said = io.StringIO()
        with mock.patch.dict("os.environ", dict(self.environment()), clear=True), contextlib.chdir(root), \
                contextlib.redirect_stdout(said), contextlib.redirect_stderr(io.StringIO()):
            return sd_main_gate.gate_check(argparse.Namespace(base="main", database=database)), said.getvalue()

    def test_a_named_database_answers_for_the_gate_checks_recipe(self) -> None:
        """Advisory 2026-12-21: `sd gate check --database` kept its receipt there and read the row from the machine's."""
        from sd_db import connect
        from sd_db.repos import set_declaration
        from sd_db.writes import upsert_repo

        root, database = self.repo()
        with contextlib.closing(connect(database)) as connection:
            upsert_repo(connection, str(root), managed=1)
            set_declaration(connection, str(root), "policy", {"test": {"setup": f"echo copy >> {self.tmp / 'runs'}"}})
        code, said = self.builder_check(root, database, None)
        self.assertEqual(code, 0, said[:2000])
        self.assertEqual((self.tmp / "runs").read_text().split(), ["copy", "run"])

    def test_a_stale_build_satellite_is_refused_before_any_check_runs(self) -> None:
        """Lane review at 767e5afaa (ruling #138208): a satellite one build behind reads on the relaxed
        handshake (sd:13608), so `sd gate check` ran its checks and met the refusal only at its receipt
        write, where the follow replayed the whole gate and the worktree was never removed. The strict
        build check now runs first: the refusal comes before any check or worktree.

        Ruling #138725: the refusal that stands is `sd`'s own, one line and exit 1. It escaped the verb as
        the library's `BuildMismatch`, a traceback where the structured answer goes."""
        import sd_main_base

        root, database = self.repo()
        followed: list = []
        stale, asked = self.stale_satellite()
        with stale, self.assertRaises(sd_main_base.Refusal) as refused:
            self.builder_check(root, database, followed.append)
        self.assertIn("no check ran: BuildMismatch: sd_db build mismatch", str(refused.exception))
        self.assertEqual(len(followed), 1, "the follow is asked once, at the strict read")
        self.assertFalse((self.tmp / "runs").exists(), "no check ran on a build the hub refuses")
        self.assertEqual(asked, [(False, True)], "the strict read is the first open, and the last")
        self.assertEqual(len(git(root, "worktree", "list").splitlines()), 1, "no gate worktree is left")

    def test_a_hub_that_moves_builds_while_the_checks_run_starts_no_follow(self) -> None:
        """Ruling #138208's class, a write after work starts triggers a follow replay: the strict read
        passed, the hub moved builds during the checks, and the receipt write met the refusal with the
        follow still armed. A read-only session does not stop a follow (review of build/sd-3780), so it
        ran the whole gate again. Past the strict read the follow is off: the pass stands, without a receipt."""
        root, database = self.repo()
        followed: list = []
        stale, asked = self.stale_satellite(moved_after=1)
        with stale:
            code, said = self.builder_check(root, database, followed.append)
        result = json.loads(said)
        self.assertEqual((code, result["status"]), (0, "success"), said[:2000])
        self.assertEqual(followed, [], "a refusal after the checks started is kept, not followed")
        self.assertIn("sd_db build mismatch", result["receipt_error"])
        self.assertEqual(len((self.tmp / "runs").read_text().splitlines()), 1)
        self.assertIn((True, False), asked, "the receipt write was tried")

    def test_a_stale_build_satellites_review_gate_still_reports(self) -> None:
        """Ruling #138725: the strict build check sat in the gate every caller shares, so `sd-review
        --gate-check` met `BuildMismatch` where it catches the gate's own error, and printed a traceback
        for its JSON report. sd-review arms no follow, so no write of its gate replays it: it asks no
        build check, and its gate runs and reports as it does on main, the receipt write refused."""
        root, database = self.repo()
        stale, asked = self.stale_satellite()
        with stale:
            gate = self.gate(root, database)
        self.assertEqual((gate["status"], gate["source"]), ("pass", "gate"), json.dumps(gate)[:2000])
        self.assertNotIn((False, True), asked, "only `sd gate check` asks for the build check")
        self.assertEqual(len((self.tmp / "runs").read_text().splitlines()), 1)

    def test_a_gate_that_records_nothing_asks_no_build_check(self) -> None:
        """The merge gate (`record=False`) writes no row, so a relaxed read serves it (sd:13608)."""
        import sd_gate_run

        root, database = self.repo()
        self.gate(root, database)
        library = sd_gate_run.sd_lib.import_sd_db().module
        real, asked = library.connect, []

        def spy(path=None, **options):
            asked.append(options.get("check_build", False))
            return real(path, **options)

        with mock.patch.dict("os.environ", dict(self.environment()), clear=True), \
                mock.patch.object(library, "connect", spy):
            sd_gate_run.check_in_worktree(root, git(root, "rev-parse", "HEAD"), base=sd_gate_run.base_ref("main"),
                                          database=database, record=False)
        self.assertNotIn(True, asked)

    def test_gate_check_needs_branch_scope(self) -> None:
        root, _ = self.repo()
        completed = subprocess.run([sys.executable, str(pathlib.Path(sd_review._BIN) / "sd-review"), "--gate-check", "main"],
                                   cwd=root, capture_output=True, text=True, env=self.environment())
        self.assertEqual(completed.returncode, sd_review.EXIT_USAGE, completed.stderr)
        self.assertIn("--gate-check checks the committed head", completed.stderr)

    def test_precheck_only_needs_a_committed_head_gate(self) -> None:
        """A builder's precheck-only gate (sd:11147) checks a committed head and never the lane's gate."""
        root, _ = self.repo()
        for extra in (["--scope", "worktree"], ["--scope", "branch", "--gate-check", "main"]):
            with self.subTest(extra=extra):
                completed = subprocess.run([sys.executable, str(pathlib.Path(sd_review._BIN) / "sd-review"),
                                            "--precheck-only", *extra], cwd=root, capture_output=True, text=True,
                                           env=self.environment())
                self.assertEqual(completed.returncode, sd_review.EXIT_USAGE, completed.stderr)
                self.assertIn("--precheck-only", completed.stderr)

    def test_the_gate_check_takes_a_machine_wide_gate_slot(self) -> None:
        """sd:1996's cap reaches prepare's gate: the child `sd-check` takes a slot from the shared directory."""
        import sd_gate_run

        root, database = self.repo()
        slots = self.tmp / "slots"
        env = self.environment(SD_GATE_SLOTS="1", SD_GATE_SLOTS_DIR=str(slots), SD_GATE_LOAD_MAX="0",
                               SD_GATE_SETTLE_SECONDS="0")
        gate = sd_gate_run.check_in_worktree(root, git(root, "rev-parse", "HEAD"), base=sd_gate_run.base_ref("main"),
                                             database=database, environ=env)
        taken = gate["report"]["gate_slot"]
        self.assertEqual((taken["slots"], taken["source"]), (1, "SD_GATE_SLOTS"))
        self.assertEqual(pathlib.Path(taken["path"]).parent, slots)


class BranchReviewCheck(ReviewFixture):
    """sd:2077: a branch review checks the committed head in a clean worktree, never the live checkout.

    `sd-ship review` ran `sd-check` in the operator's checkout; an edit to the
    check script mid-run killed it with half a word as a command, and the tree
    it judged was no longer the head under review.
    """

    def repo(self) -> pathlib.Path:
        root = self.make_repo()
        self.trace = self.tmp / "ran"
        self.local_block(root, "check: sh check.sh")
        (root / "check.sh").write_text(f"echo committed >> {self.trace}\n", encoding="utf-8")
        git(root, "add", "-A")
        git(root, "commit", "-q", "-m", "check")
        git(root, "checkout", "-q", "-b", "topic")
        (root / "src.py").write_text("x = 1\n", encoding="utf-8")
        git(root, "add", "src.py")
        git(root, "commit", "-q", "-m", "change\n\nAuthored-with: human")
        # The operator keeps editing while the review runs.
        (root / "check.sh").write_text(f"echo live >> {self.trace}\nexit 1\n", encoding="utf-8")
        return root

    def runner(self) -> FakeRunner:
        return FakeRunner({"sd-check": lambda argv, env, cwd, limit: sd_review.subprocess_runner(argv, env, cwd, limit)})

    def test_a_branch_review_checks_the_committed_head_not_the_live_checkout(self) -> None:
        root = self.repo()
        for scope in ("branch", "pr"):
            with self.subTest(scope=scope):
                self.trace.unlink(missing_ok=True)
                runner = self.runner()
                report = sd_review.review(root, namespace(scope=scope, challenge=True), runner, self.environment(),
                                          self.chatgpt_home())  # sd-ship's pass
                self.assertEqual(self.trace.read_text().split(), ["committed"], json.dumps(report.get("check"))[:2000])
                self.assertEqual((report["check"]["status"], report["check"]["head"]),
                                 ("pass", git(root, "rev-parse", "HEAD")))
                [call] = [call for call in runner.calls if any("sd-check" in word for word in call["argv"])]
                self.assertNotEqual(call["cwd"], root)
                self.assertIn("exit 1", (root / "check.sh").read_text(), "the operator's edit is left alone")

    def test_a_precheck_only_review_runs_the_precheck_and_no_check(self) -> None:
        """sd:11147: a builder's review gate runs `sd-check --only precheck`; the lane runs the suites."""
        root = self.repo()
        self.trace.unlink(missing_ok=True)
        runner = self.runner()
        report = sd_review.review(root, namespace(scope="branch", precheck_only=True), runner, self.environment(),
                                  self.chatgpt_home())
        [call] = [call for call in runner.calls if any("sd-check" in word for word in call["argv"])]
        self.assertEqual(call["argv"][call["argv"].index("--only") + 1], "precheck", call["argv"])
        self.assertFalse(self.trace.exists(), "the repository's check ran")
        self.assertEqual(report["check"]["status"], "pass", json.dumps(report.get("check"))[:2000])

    def test_a_failed_precheck_names_its_audit_and_docs_lint_lines(self) -> None:
        """sd:13853: a builder's gate_failed blocker keeps the audit finding (stdout) and docs-lint's FAIL line."""
        root = self.make_repo("prechecked")
        (root / "Makefile").write_text(
            "test:\n\ttrue\n"
            "precheck:\n"
            "\t@echo '>> Issue: [B602:subprocess_popen_with_shell_equals_true] shell=True seen'\n"
            "\t@printf '%s\\n' '   Location: bin/example.py:3:4' 'filler' 'filler' 'filler' 'filler' 'filler'"
            " 'filler' 'filler' 'filler' 'filler' 'filler' 'filler' 'filler' 'filler' 'filler' 'filler' 'filler'"
            " 'filler' 'filler' 'filler' 'filler' 'filler' 'filler' 'filler' 'filler' 'filler' 'filler' 'filler'"
            " 'filler' 'filler' 'filler' 'filler' 'filler' 'filler' 'filler' 'filler' 'filler' 'filler' 'filler'"
            " 'filler' 'filler' 'filler' 'filler' 'filler' 'filler' 'filler' 'filler' 'filler' 'filler' 'filler'"
            " 'filler' 'filler' 'filler' 'filler' 'filler' 'filler' 'filler' 'filler' 'filler' 'filler' 'filler'"
            " 'filler' 'filler' 'filler' 'filler' 'filler' 'filler' 'filler' 'filler' 'filler' 'filler' 'filler'"
            " 'filler' 'filler' 'filler' 'filler' 'filler' 'filler' 'filler' 'filler' 'filler' 'filler' 'filler'\n"
            "\t@echo 'FAIL docs/example.md: a dead link' >&2\n"
            "\t@exit 1\n", encoding="utf-8")
        git(root, "add", "-A")
        git(root, "commit", "-q", "-m", "gate")
        git(root, "checkout", "-q", "-b", "topic")
        (root / "src.py").write_text("x = 1\n", encoding="utf-8")
        git(root, "add", "src.py")
        git(root, "commit", "-q", "-m", "change\n\nAuthored-with: human")
        report = sd_review.review(root, namespace(scope="branch", precheck_only=True), self.runner(),
                                  self.environment(), self.chatgpt_home())
        check = report["check"]
        self.assertEqual(check["status"], "fail", json.dumps(check)[:2000])
        [row] = [row for row in check["checks"] if row.get("status") == "fail"]
        self.assertEqual(row["name"], "precheck")
        self.assertIsInstance(row["exit_code"], int)
        self.assertIn(">> Issue: [B602", row["failure"])
        self.assertIn("FAIL docs/example.md: a dead link", row["failure"])
        [line] = sd_review.gate_failed_checks(check)
        self.assertIn("failed check: precheck", line)

    def test_a_plain_branch_review_runs_no_check(self) -> None:
        """sd:11422: a lead's `sd-review --scope branch` runs no sd-check; the lane's gate is the one full run."""
        root = self.repo()
        self.trace.unlink(missing_ok=True)
        runner = self.runner()
        report = sd_review.review(root, namespace(scope="branch"), runner, self.environment(), self.chatgpt_home())
        self.assertFalse([call for call in runner.calls if any("sd-check" in word for word in call["argv"])])
        self.assertFalse(self.trace.exists(), "the repository's check ran")
        self.assertEqual(report["check"]["status"], sd_review.NOT_RUN_CHECK)
        self.assertIn("lane", report["check"]["reason"])
        self.assertEqual(report["status"], "clean")

    def test_a_plain_branch_reviews_timing_budgets_no_gate(self) -> None:
        """sd:11530: the plan of a review that runs no gate holds no gate or slot wait; a --challenge one's does."""
        root = self.repo()
        plain = sd_review.review(root, namespace(scope="branch"), self.runner(), self.environment(),
                                 self.chatgpt_home())["timing"]
        self.assertEqual((plain["check_seconds"], plain["slot_seconds"]), (0, 0), plain)
        self.assertEqual(plain["execution_seconds"],
                         plain["setup_seconds"] + plain["phase_seconds"] * len(plain["candidates"]))
        challenged = sd_review.review(root, namespace(scope="branch", challenge=True), self.runner(),
                                      self.environment(), self.chatgpt_home())["timing"]
        self.assertEqual((challenged["check_seconds"], challenged["slot_seconds"]),
                         (sd_review.gate_seconds(namespace(challenge=True)), sd_review.sd_lib.GATE_SLOT_SECONDS))
        self.assertGreater(challenged["check_seconds"], 0)

    def test_a_branch_review_that_asks_for_a_check_runs_one(self) -> None:
        """sd:11422: only a plain review of HEAD, the one a lead pass records, skips; a `--reuse-check` miss runs the check."""
        root = self.repo()
        for asked in ({"reuse_check": True}, {"challenge": True}, {"lens": "research-brief"}, {"provider": "codex"}, {"draft": True}):
            with self.subTest(**asked):
                self.trace.unlink(missing_ok=True)
                runner = self.runner()
                report = sd_review.review(root, namespace(scope="branch", **asked), runner, self.environment(),
                                          self.chatgpt_home())
                self.assertTrue(self.trace.exists(), json.dumps(report.get("check"))[:2000])
                self.assertEqual(self.trace.read_text().split(), ["committed"])
                self.assertEqual(report["check"]["status"], "pass")

    def test_a_worktree_review_still_checks_the_live_checkout(self) -> None:
        """The uncommitted change is a worktree review's subject, so its check runs where it is."""
        root = self.repo()
        runner = self.runner()
        report = sd_review.review(root, namespace(scope="worktree"), runner, self.environment(), self.chatgpt_home())
        self.assertEqual((report["status"], self.trace.read_text().split()), ("gate_failed", ["live"]))


class BuilderFixture(GateRepo):
    """`GateRepo` plus a builder's `sd gate check` and a count of the check's runs."""

    def environment(self, **extra: str) -> dict[str, str]:
        """The fixture's environment as a Python child holds it.

        The interpreter adds variables at start (`LC_CTYPE` by locale
        coercion; `__CF_USER_TEXT_ENCODING` on macOS), and the gate binds the
        environment whole. Both sides here start from what a child holds, as a
        builder's `sd gate check` and a lead's `sd-ship prepare` both do.
        """
        shown = subprocess.run([sys.executable, "-c", "import json, os; print(json.dumps(dict(os.environ)))"],
                               env=super().environment(**extra), capture_output=True, text=True, check=True)
        return json.loads(shown.stdout)

    def builder(self, root: pathlib.Path, database: pathlib.Path, **extra: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(pathlib.Path(sd_review._BIN) / "sd"), "gate", "check",
                               "--base", "main", "--database", str(database)],
                              cwd=root, capture_output=True, text=True, env=self.environment(**extra), timeout=600)

    def runs(self) -> int:
        counter = self.tmp / "runs"
        return len(counter.read_text().splitlines()) if counter.exists() else 0


class BuilderReceipt(BuilderFixture):
    """`sd gate check` (sd:1912): a builder's passing gate at a head is the one prepare's gate reuses.

    A plain `make check` leaves nothing a gate can trust; this verb runs the
    gate's own check, in a clean worktree at HEAD, and records its receipt.
    """

    def test_prepare_reuses_the_builders_pass_at_the_same_head(self) -> None:
        root, database = self.repo()
        done = self.builder(root, database)
        self.assertEqual(done.returncode, 0, done.stderr)
        built = json.loads(done.stdout)
        self.assertEqual((built["status"], built["head"]), ("success", git(root, "rev-parse", "HEAD")))
        self.assertIn("receipt_revision", built)
        gate = self.gate(root, database)
        self.assertEqual((gate["status"], gate["source"]), ("pass", "gate-receipt"), json.dumps(gate)[:2000])
        self.assertEqual(self.runs(), 1)

    def test_a_builders_full_check_says_why(self) -> None:
        """sd:2863: a scope that fell back to the full check said nothing of why.

        sd:11467: it said `full check`, though a check (the pack's tests)
        may still narrow itself to the changed paths, so it names the scope.
        """
        root, database = self.repo()
        done = self.builder(root, database)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("sd gate check: check scope not narrowed: no check_scope declaration", done.stderr)
        self.assertNotIn("full check", done.stderr)

    def test_a_builders_gate_queues_for_a_slot_on_its_own_bound(self) -> None:
        """sd:2607: `sd gate check` waits in the machine pool for hours, and its check still gets the whole bound."""
        root, database = self.repo()
        done = self.builder(root, database)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout)["report"]["gate_slot"]["bound_seconds"], importlib.import_module("sd_lib").GATE_SLOT_SECONDS)

    def test_a_builder_in_another_agent_session_is_reused(self) -> None:
        """sd:1912, D1: a builder's session and the lead's differ in the agent
        harness's own variables; the gate drops those, so the pass binds equal."""
        root, database = self.repo()
        done = self.builder(root, database, CLAUDE_CODE_SESSION_ID="builder", HERDR_PANE_ID="p1", SHLVL="2",
                            PWD=str(root), TERM_SESSION_ID="t1")
        self.assertEqual(done.returncode, 0, done.stderr)
        gate = sd_review.run_gate_check(root, sd_review.subprocess_runner,
                                        self.environment(CLAUDE_CODE_SESSION_ID="lead", CLAUDE_EFFORT="low"),
                                        120, "main", namespace(database=database))
        self.assertEqual(gate["source"], "gate-receipt", json.dumps(gate)[:2000])
        self.assertEqual(self.runs(), 1)

    def test_a_merge_of_main_is_a_new_head_and_runs_again(self) -> None:
        root, database = self.repo()
        self.assertEqual(self.builder(root, database).returncode, 0)
        git(root, "checkout", "-q", "main")
        (root / "other.py").write_text("y = 2\n", encoding="utf-8")
        git(root, "add", "other.py")
        git(root, "commit", "-q", "-m", "main moved")
        git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
        git(root, "checkout", "-q", "topic")
        git(root, "merge", "-q", "--no-edit", "main")
        gate = self.gate(root, database)
        self.assertEqual((gate["status"], gate["source"]), ("pass", "gate"))
        self.assertEqual(self.runs(), 2)

    def test_a_failed_builder_run_leaves_nothing_to_reuse(self) -> None:
        root, database = self.repo()
        flag = self.tmp / "fail"
        self.local_block(root, f"check: sh -c 'echo run >> {self.tmp / 'runs'}; test ! -e {flag}'")
        git(root, "add", "-A")
        git(root, "commit", "-q", "--allow-empty", "-m", "check can fail")
        flag.write_text("", encoding="utf-8")
        done = self.builder(root, database)
        self.assertEqual((done.returncode, json.loads(done.stdout)["status"]), (1, "failure"))
        flag.unlink()
        gate = self.gate(root, database)
        self.assertEqual((gate["status"], gate["source"]), ("pass", "gate"))
        self.assertEqual(self.runs(), 2)

    def test_a_run_that_did_not_finish_leaves_nothing_to_reuse(self) -> None:
        """A timed-out check is partial: `sd-check` reports no pass, and nothing is recorded."""
        import sd_gate_run

        root, database = self.repo()
        head = git(root, "rev-parse", "HEAD")
        partial = sd_gate_run.check_in_worktree(root, head, base=sd_gate_run.base_ref("main"), database=database,
                                                environ=self.environment(),
                                                run=lambda argv, env, cwd, limit: (None, "sd-check timed out", ""))
        self.assertEqual(partial["status"], "failure")
        self.assertNotIn("receipt_revision", partial)
        gate = self.gate(root, database)
        self.assertEqual((gate["status"], gate["source"]), ("pass", "gate"))

    def test_a_builder_run_under_another_environment_is_not_reused(self) -> None:
        """The binding holds the gate child's whole environment, so a shell that
        differs in a variable that may choose what runs gets its own check."""
        root, database = self.repo()
        done = self.builder(root, database, MAKEFLAGS="-k")
        self.assertEqual(done.returncode, 0, done.stderr)
        gate = self.gate(root, database)
        self.assertEqual(gate["source"], "gate")
        self.assertEqual(gate["reuse_miss"], {"reason": "binding", "fields": ["environment_sha256"]})  # sd:2772
        self.assertEqual(self.runs(), 2)

    def test_a_builder_whose_cd_added_a_path_entry_to_no_folder_is_reused(self) -> None:
        """sd:2772. fnm's `cd` hook prepends a per-shell link, here to no installation, so
        `cd <checkout> && sd gate check` bound another environment than `sd-review -C <checkout>`."""
        root, database = self.repo()
        shell = self.tmp / "fnm_multishells" / "3315_1791163917161"
        shell.parent.mkdir()
        shell.symlink_to(self.tmp / "no-installation")
        path = str(shell / "bin") + ":" + self.environment()["PATH"]
        done = self.builder(root, database, PATH=path)
        self.assertEqual(done.returncode, 0, done.stderr)
        gate = self.gate(root, database)
        self.assertEqual(gate["source"], "gate-receipt", json.dumps(gate)[:2000])
        self.assertEqual(self.runs(), 1)


class TreeReceipt(BuilderFixture):
    """The `gate_reuse` declaration (sd:1912, sd:5109): a check that reads no commit history is keyed by its tree.

    Two heads with one tree -- an empty commit, a message-only amend --
    differ only in commit metadata. A repository that declares its check reads
    none of it reuses the first head's pass at the second; one that does not
    declare keeps the head key, since a commit-message lint can pass at one
    head and fail at the other.
    """

    def declared(self) -> tuple[pathlib.Path, pathlib.Path]:
        """The repository and the store its row is in, the machine's: a builder's `--database` reads its row there."""
        import sd_db

        root, _ = self.repo()
        self.declare(root, "gate_reuse", {"schema_version": 1, "key": "tree",
                                          "reason": "the check reads no commit message, range or tag"})
        git(root, "commit", "-q", "--allow-empty", "-m", "declare tree reuse")
        return root, sd_db.default_path(self.registry_home)

    def test_a_declared_tree_reuses_the_pass_at_a_new_head_with_the_same_tree(self) -> None:
        root, database = self.declared()
        self.assertEqual(self.builder(root, database).returncode, 0)
        git(root, "commit", "-q", "--allow-empty", "-m", "attribute\n\nAuthored-with: claude/anthropic")
        gate = self.gate(root, database)
        self.assertEqual((gate["status"], gate["source"]), ("pass", "gate-receipt"), json.dumps(gate)[:2000])
        self.assertEqual(self.runs(), 1)

    def test_the_merge_gate_reads_a_tree_receipt_at_a_new_head(self) -> None:
        import sd_gate_run

        root, database = self.declared()
        built = git(root, "rev-parse", "HEAD")
        self.assertEqual(self.builder(root, database).returncode, 0)
        git(root, "commit", "-q", "--amend", "--allow-empty", "-m", "declare tree reuse, reworded")
        merged = sd_gate_run.check_in_worktree(root, git(root, "rev-parse", "HEAD"), base=sd_gate_run.base_ref("main"),
                                               database=database, environ=self.environment(), record=False)
        self.assertEqual((merged["status"], merged["head"]), ("success", git(root, "rev-parse", "HEAD")))
        self.assertEqual(merged["reused"]["head"], built)  # the head that passed, which the binding no longer names
        self.assertEqual(self.runs(), 1)

    def test_without_the_declaration_a_new_head_with_the_same_tree_runs_again(self) -> None:
        root, database = self.repo()
        self.assertEqual(self.builder(root, database).returncode, 0)
        git(root, "commit", "-q", "--allow-empty", "-m", "attribute")
        gate = self.gate(root, database)
        self.assertEqual((gate["status"], gate["source"]), ("pass", "gate"))
        self.assertEqual(self.runs(), 2)

    def test_a_declared_tree_that_changed_runs_again(self) -> None:
        root, database = self.declared()
        self.assertEqual(self.builder(root, database).returncode, 0)
        (root / "src.py").write_text("x = 2\n", encoding="utf-8")
        git(root, "commit", "-q", "-am", "one byte")
        gate = self.gate(root, database)
        self.assertEqual((gate["status"], gate["source"]), ("pass", "gate"))
        self.assertEqual(self.runs(), 2)

    def test_a_declaration_that_names_another_key_keeps_the_head_key(self) -> None:
        root, database = self.declared()
        self.declare(root, "gate_reuse", {"schema_version": 1, "key": "content", "reason": "x"})
        git(root, "commit", "-q", "--allow-empty", "-m", "unknown key")
        self.assertEqual(self.builder(root, database).returncode, 0)
        git(root, "commit", "-q", "--allow-empty", "-m", "attribute")
        gate = self.gate(root, database)
        self.assertEqual(gate["source"], "gate")
        self.assertEqual(self.runs(), 2)

    def main_moved(self, root: pathlib.Path, *, path: str | None = None) -> None:
        """Commit on main (`path` from the topic, else nothing), merge it into the topic, and check the topic's tree held."""
        tree = git(root, "rev-parse", "HEAD^{tree}")
        git(root, "checkout", "-q", "main")
        if path:
            git(root, "checkout", "topic", "--", path)
        git(root, "commit", "-q", "--allow-empty", "-m", "main moved")
        git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
        git(root, "checkout", "-q", "topic")
        git(root, "merge", "-q", "--no-edit", "main")
        self.assertEqual(git(root, "rev-parse", "HEAD^{tree}"), tree)

    def test_a_declared_tree_at_a_new_merge_base_with_the_same_tree_reuses(self) -> None:
        """sd:2586, ruled: the merge base is bound by its tree. `sd-ship lane run` gates the next item on a
        predicted landing, and the real squash merge is another commit with the same tree."""
        root, database = self.declared()
        self.assertEqual(self.builder(root, database).returncode, 0)
        self.main_moved(root)
        gate = self.gate(root, database)
        self.assertEqual((gate["status"], gate["source"]), ("pass", "gate-receipt"), json.dumps(gate)[:2000])
        self.assertEqual(self.runs(), 1)

    def test_a_declared_tree_at_a_merge_base_with_another_tree_runs_again(self) -> None:
        """The merge base's tree is bound: main takes the topic's own change, so the topic's tree holds and the base's moves."""
        root, database = self.declared()
        self.assertEqual(self.builder(root, database).returncode, 0)
        self.main_moved(root, path="src.py")
        gate = self.gate(root, database)
        self.assertEqual((gate["status"], gate["source"]), ("pass", "gate"))
        self.assertEqual(self.runs(), 2)

    def test_the_lanes_speculative_pass_serves_the_prepare_after_the_landing(self) -> None:
        """sd:2586, end to end: the lane gates the topic on a predicted landing of the entry ahead; the real
        landing is another commit, and the topic's prepare after it reuses that pass instead of running."""
        self.assert_speculative_pass_serves_the_prepare(ahead_count=1)

    def test_a_pass_two_ahead_serves_the_prepare_after_both_landings(self) -> None:
        """pack sd:7412, end to end: the topic is gated on two predicted landings, chained; after the two real
        squash merges, its prepare's catch-up makes the gated tree and reuses that pass."""
        self.assert_speculative_pass_serves_the_prepare(ahead_count=2)

    def assert_speculative_pass_serves_the_prepare(self, ahead_count: int) -> None:
        import sd_gate_run
        import sd_lane

        root, database = self.declared()
        origin = self.tmp / "origin.git"
        git(self.tmp, "init", "-q", "--bare", "-b", "main", str(origin))
        git(root, "remote", "add", "origin", str(origin))
        git(root, "push", "-q", "origin", "main")
        git(root, "remote", "set-head", "origin", "main")
        entries = []
        for item in range(1, ahead_count + 1):
            ahead = self.tmp / f"ahead-{item}"
            git(root, "worktree", "add", "-q", "-b", f"ahead-{item}", str(ahead), "main")
            (ahead / f"ahead_{item}.py").write_text(f"z = {item}\n", encoding="utf-8")
            git(ahead, "add", f"ahead_{item}.py")
            git(ahead, "commit", "-q", "-m", f"ahead {item}")
            entries.append({"item": item, "worktree": str(ahead), "expected_head": git(ahead, "rev-parse", "HEAD")})
        moved = self.tmp / "main"
        git(root, "worktree", "add", "-q", str(moved), "main")
        (moved / "other.py").write_text("y = 2\n", encoding="utf-8")
        git(moved, "add", "other.py")
        git(moved, "commit", "-q", "-m", "main moved")
        git(moved, "push", "-q", "origin", "main")
        plan = sd_lane.predict(entries, {"item": 9, "worktree": str(root), "expected_head": git(root, "rev-parse", "HEAD")})
        speculative = sd_gate_run.check_in_worktree(root, plan["head"], base=plan["base"], database=database,
                                                    environ=self.environment())
        self.assertIn("receipt_revision", speculative, json.dumps(speculative)[:2000])
        for entry in entries:  # each entry ahead's catch-up, then its squash
            ahead = pathlib.Path(entry["worktree"])
            git(ahead, "fetch", "-q", "origin")
            git(ahead, "merge", "-q", "--no-ff", "--no-edit", "origin/main")
            landed = git(root, "commit-tree", git(ahead, "rev-parse", "HEAD^{tree}"), "-p", "origin/main", "-m",
                         f"ahead (#{entry['item']})")
            git(root, "push", "-q", "origin", f"{landed}:refs/heads/main")
            git(root, "fetch", "-q", "origin")
        git(root, "merge", "-q", "--no-ff", "--no-edit", "origin/main")  # prepare's catch-up
        self.assertNotEqual(git(root, "rev-parse", "HEAD"), plan["head"])
        gate = self.gate(root, database)
        self.assertEqual((gate["status"], gate["source"]), ("pass", "gate-receipt"), json.dumps(gate)[:2000])
        self.assertEqual(self.runs(), 1)

    def test_a_declared_tree_with_no_base_keeps_the_head_key(self) -> None:
        import sd_gate_run

        root, database = self.declared()
        for _ in range(2):
            ran = sd_gate_run.check_in_worktree(root, git(root, "rev-parse", "HEAD"), database=database,
                                                environ=self.environment())
            self.assertEqual((ran["status"], "reused" in ran), ("success", False))
            git(root, "commit", "-q", "--allow-empty", "-m", "attribute")
        self.assertEqual(self.runs(), 2)

    def later(self, seconds: int):
        """The receipt module's clock, `seconds` after now: the window counts from the run that passed."""
        import time
        from unittest import mock

        import sd_gate_receipts

        return mock.patch.object(sd_gate_receipts.time, "time", return_value=time.time() + seconds)

    def test_a_tree_receipt_stands_for_six_hours(self) -> None:
        """Ruling D2' (sd:1912): a tree-keyed receipt counts for 6 h; at 5 h it reuses, at 7 h it runs."""
        import sd_gate_receipts

        root, database = self.declared()
        self.assertEqual(self.builder(root, database).returncode, 0)
        git(root, "commit", "-q", "--allow-empty", "-m", "attribute")
        with self.later(5 * 3600):
            self.assertEqual(self.gate(root, database)["source"], "gate-receipt")
        with self.later(7 * 3600):
            self.assertEqual(self.gate(root, database)["source"], "gate")
        self.assertEqual(self.runs(), 2)
        self.assertEqual(sd_gate_receipts.TREE_REUSE_WINDOW_SECONDS, 6 * 3600)

    def test_a_head_receipt_still_stands_for_thirty_minutes(self) -> None:
        """The head key keeps D2's 30 minutes: 31 minutes after the pass, the check runs."""
        root, database = self.repo()
        self.assertEqual(self.builder(root, database).returncode, 0)
        with self.later(31 * 60):
            self.assertEqual(self.gate(root, database)["source"], "gate")
        self.assertEqual(self.runs(), 2)

