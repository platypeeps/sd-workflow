"""pack sd:9570: an item that waits on others is built once they are done.

`edit_item` records `fields.blocked_by`; `build._item`, the check every
build path runs, refuses the item while one it names is not done. Nothing
runs on a done. Design: docs/work/archive/2026-11/2026-11-19-auto-unblock/design.md.
"""

import ast
import json
import subprocess
from pathlib import Path

from sd_db import build
from sd_db.testing.family import members
from sd_db.workflow import WorkflowError, change_status, edit_item, item_state
from sd_db.writes import add_note, set_item_fields, upsert_repo

from .test_build import IDLE, A, Case

NOW = "2026-11-20T20:00:00+00:00"


class DependencyCase(Case):
    def wait(self, item, *on):
        return edit_item(self.db, item, {"blocked_by": list(on)}, who="operator")

    def fields(self, item):
        return json.loads(item_state(self.db, item)["item"]["fields"] or "null")

    def serial(self, count, **options):
        from sd_db import runner
        items = [self.item() for _ in range(count)]
        for index, item in enumerate(items):
            self.db.execute("UPDATE item SET branch = ? WHERE id = ?", (f"work/{index}", item))
        return items, [row["id"] for row in runner.enqueue(self.db, items, who="operator", **options)]

    def lone(self, branch, **options):
        from sd_db import runner
        item = self.item()
        self.db.execute("UPDATE item SET branch = ? WHERE id = ?", (branch, item))
        return item, runner.enqueue(self.db, [item], who="operator", **options)[0]["id"]


class TheRecord(DependencyCase):
    def test_a_dependency_is_recorded_sorted_with_a_note_and_kept_beside_other_fields(self):
        first, second = self.item(status="planning"), self.item(status="planning")
        item = self.item(fields={"area": "home"})
        state = self.wait(item, second, first, second)
        self.assertEqual(self.fields(item), {"area": "home", "blocked_by": [first, second]})
        self.assertEqual(state["notes"][-1]["body"], f"Waits on sd:{first}, sd:{second}; set by operator")
        self.assertEqual(self.wait(item, first, second)["revision"], state["revision"], "the same set writes nothing")
        cleared = edit_item(self.db, item, {"blocked_by": None}, who="operator")
        self.assertEqual(self.fields(item), {"area": "home"})
        self.assertEqual(cleared["notes"][-1]["body"], "Waits on nothing; cleared by operator")

    def test_a_refused_dependency_writes_nothing(self):
        other, done, item = self.item(status="planning"), self.item(status="done"), self.item(status="planning")
        self.wait(other, item)
        before = item_state(self.db, item)["revision"]
        cases = {
            "itself": ([item], f"item {item} cannot wait on itself"),
            "missing": ([999999], "no item 999999"),
            "cycle": ([other], f"sd:{other} already waits on sd:{item}"),
            "not an id": (["sd:5"], "blocked_by must be a list of item ids"),
            "bool": ([True], "blocked_by must be a list of item ids"),
            "too large": ([2**63], "blocked_by must be a list of item ids"),
        }
        for name, (on, message) in cases.items():
            with self.subTest(name), self.assertRaisesRegex(WorkflowError, message):
                edit_item(self.db, item, {"blocked_by": on}, who="operator")
        self.assertEqual(item_state(self.db, item)["revision"], before)
        with self.assertRaisesRegex(WorkflowError, f"item {done} is done; a done item waits on nothing"):
            self.wait(done, other)

    def test_a_done_items_stale_set_makes_no_cycle(self):
        """pack sd:9591: a done item that still names X holds nothing, so X may wait on it."""
        later, item = self.item(status="planning"), self.item(status="planning")
        self.wait(later, item)
        change_status(self.db, later, "done", who="operator")
        self.wait(item, later)
        self.assertEqual(self.fields(item), {"blocked_by": [later]})


class TheReopen(DependencyCase):
    def test_a_reopen_that_would_close_a_cycle_drops_the_reopened_items_stale_entry(self):
        """Class pass: the edit refuses a cycle among open items, and a reopen reached one around it. A waits on B,
        A done, B waits on A, A reopened: A's stale entry goes, with a note, so B builds after A."""
        first, second = self.item(), self.item()
        self.wait(first, second)
        change_status(self.db, first, "done", who="operator")
        self.wait(second, first)
        change_status(self.db, first, "ready", who="operator")
        self.assertEqual(self.fields(first), None)
        self.assertIn(f"Waits on nothing: sd:{second} waits on it", item_state(self.db, first)["notes"][-1]["body"])
        self.assertEqual(build.waiting_on(self.db, item_state(self.db, first)["item"]), "")
        self.assertEqual(build.waiting_on(self.db, item_state(self.db, second)["item"]), f"waits on sd:{first}")

    def test_a_reopen_keeps_an_entry_that_closes_no_cycle(self):
        first, second, third = self.item(), self.item(), self.item(status="planning")
        self.wait(first, second, third)
        change_status(self.db, first, "done", who="operator")
        self.wait(second, first)
        change_status(self.db, first, "planning", who="operator")
        self.assertEqual(self.fields(first), {"blocked_by": [third]})


class TheOtherStarts(DependencyCase):
    """Class pass: every path that starts work on an item reads what it waits on, as the Build press does."""

    def test_a_teammate_start_refuses_an_item_that_waits(self):
        from sd_db import teammate
        first, item = self.item(status="planning"), self.item(status="in_progress")
        self.wait(item, first)
        with self.assertRaisesRegex(teammate.TeammateRefused, f"item {item} waits on sd:{first}"):
            teammate.start(self.db, [item], worktree="/w/x", branch="feat/x", budget_minutes=30, owner="lead")
        self.assertEqual(self.count("SELECT COUNT(*) FROM build"), 0)

    def test_a_runner_enqueue_refuses_an_author_run_of_an_item_that_waits(self):
        from sd_db import runner
        first, item = self.item(status="planning"), self.item()
        self.db.execute("UPDATE item SET branch = 'work/x' WHERE id = ?", (item,))
        self.wait(item, first)
        with self.assertRaisesRegex(runner.RunnerRefused, f"item {item} waits on sd:{first}"):
            runner.enqueue(self.db, [item], who="operator")
        self.assertEqual(self.count("SELECT COUNT(*) FROM build"), 0)

    def test_a_runner_claim_holds_an_author_run_whose_dependency_reopened(self):
        """Round 5: the enqueue read the set, and a reopen before the claim started the run anyway."""
        from sd_db import runner
        first, item = self.item(status="done"), self.item()
        self.db.execute("UPDATE item SET branch = 'work/x' WHERE id = ?", (item,))
        self.wait(item, first)
        queued = runner.enqueue(self.db, [item], who="operator")[0]["id"]
        change_status(self.db, first, "ready", who="operator")
        roots = {"work_root": Path("/w/work"), "retention_root": Path("/w/retained")}
        self.assertIsNone(runner.claim(self.db, queued, owner="fixture", **roots), "a reopen holds the run")
        self.assertEqual(runner.queue_state(self.db, queued)["status"], "queued")
        change_status(self.db, first, "done", who="operator")
        started = runner.claim(self.db, queued, owner="fixture", **roots)
        self.assertEqual(started and started["status"], "running", "a done dependency lets it start")

    def test_a_teammate_start_and_an_author_run_read_a_park_by_hand(self):
        """Review round 3 of sd:11231: these starts read what an item waits on, and not its hand park."""
        from sd_db import runner, teammate
        item, queued_item = self.item(status="in_progress"), self.item()
        self.db.execute("UPDATE item SET branch = 'work/x' WHERE id = ?", (queued_item,))
        queued = runner.enqueue(self.db, [queued_item], who="operator")[0]["id"]
        for parked in (item, queued_item):
            edit_item(self.db, parked, {"parked": True}, who="operator", park_reason="hold")
        with self.assertRaisesRegex(teammate.TeammateRefused, f"item {item} is parked: Parked by operator: hold"):
            teammate.start(self.db, [item], worktree="/w/x", branch="feat/x", budget_minutes=30, owner="lead")
        roots = {"work_root": Path("/w/work"), "retention_root": Path("/w/retained")}
        self.assertIsNone(runner.claim(self.db, queued, owner="fixture", **roots), "a park holds the run")
        self.assertEqual(runner.queue_state(self.db, queued)["status"], "queued")
        other = self.item()
        self.db.execute("UPDATE item SET branch = 'work/y' WHERE id = ?", (other,))
        edit_item(self.db, other, {"parked": True}, who="operator")
        with self.assertRaisesRegex(runner.RunnerRefused, f"item {other} is parked: Parked by operator"):
            runner.enqueue(self.db, [other], who="operator")
        edit_item(self.db, queued_item, {"parked": False}, who="operator")
        started = runner.claim(self.db, queued, owner="fixture", **roots)
        self.assertEqual(started and started["status"], "running", "Unpark lets it start")

    def test_a_serial_run_that_waits_on_one_behind_it_yields_its_place(self):
        """Lane review: A queued before B, then A set to wait on B; A held for B, B held behind A."""
        from sd_db import runner
        (first, second), (ahead, behind) = self.serial(2)
        self.wait(first, second)
        roots = {"work_root": Path("/w/work"), "retention_root": Path("/w/retained")}
        self.assertIsNone(runner.claim(self.db, ahead, owner="fixture", **roots), "A waits on B")
        started = runner.claim(self.db, behind, owner="fixture", **roots)
        self.assertEqual(started and started["status"], "running", "A yields its place to B")

    def test_a_run_yields_to_one_two_places_behind_it(self):
        """Class pass: A waits on C with B between them. C, the one A needs, passes A and B; B plays no
        part in the wait, so it keeps its place behind A (the queue graph, third lane blocker)."""
        from sd_db import runner
        (first, _, third), (ahead, middle, last) = self.serial(3)
        self.wait(first, third)
        roots = {"work_root": Path("/w/work"), "retention_root": Path("/w/retained")}
        self.assertIsNone(runner.claim(self.db, middle, owner="fixture", **roots), "B waits for A")
        self.assertIsNone(runner.claim(self.db, ahead, owner="fixture", **roots), "A waits on C")
        started = runner.claim(self.db, last, owner="fixture", **roots)
        self.assertEqual(started and started["status"], "running", "C passes A and B")

    def test_a_run_yields_to_one_its_dependency_waits_on(self):
        """Review: A, B, C queued; A waits on C, B waits on A. B waits on C through A, so B yields too."""
        from sd_db import runner
        (first, second, third), (ahead, middle, last) = self.serial(3)
        self.wait(first, third)
        self.wait(second, first)
        roots = {"work_root": Path("/w/work"), "retention_root": Path("/w/retained")}
        self.assertIsNone(runner.claim(self.db, ahead, owner="fixture", **roots))
        self.assertIsNone(runner.claim(self.db, middle, owner="fixture", **roots))
        started = runner.claim(self.db, last, owner="fixture", **roots)
        self.assertEqual(started and started["status"], "running", "C passes A and B")

    def test_a_run_that_plays_no_part_in_the_wait_stays_behind(self):
        """Review: B after A, A waits on a later C queued apart; B does not unblock A, so B waits for A."""
        from sd_db import runner
        (first, _), (_, behind) = self.serial(2)
        third, later = self.lone("work/c")
        self.wait(first, third)
        roots = {"work_root": Path("/w/work"), "retention_root": Path("/w/retained")}
        self.assertIsNone(runner.claim(self.db, behind, owner="fixture", **roots), "B waits for A's merge")
        started = runner.claim(self.db, later, owner="fixture", **roots)
        self.assertEqual(started and started["status"], "running", "C, the one A waits on, runs")

    def test_an_unrelated_parallel_run_stays_behind_a_waiting_serial_run(self):
        """Review: the broad check let any parallel run pass A; only the one A waits on may."""
        from sd_db import runner
        (first,), _ = self.serial(1)
        _, parallel = self.lone("work/p", parallel=True)
        third, _ = self.lone("work/c")
        self.wait(first, third)
        roots = {"work_root": Path("/w/work"), "retention_root": Path("/w/retained")}
        self.assertIsNone(runner.claim(self.db, parallel, owner="fixture", **roots))

    def test_a_parallel_prerequisite_passes_the_serial_batch_behind_its_dependent(self):
        """Review: A, B one serial batch, C parallel apart, A waits on C. B waits for A's merge, and the
        repository rule held C behind B; C, the one A needs, runs first."""
        from sd_db import runner
        (first, _), (ahead, behind) = self.serial(2)
        third, parallel = self.lone("work/c", parallel=True)
        self.wait(first, third)
        roots = {"work_root": Path("/w/work"), "retention_root": Path("/w/retained")}
        self.assertIsNone(runner.claim(self.db, ahead, owner="fixture", **roots))
        self.assertIsNone(runner.claim(self.db, behind, owner="fixture", **roots))
        started = runner.claim(self.db, parallel, owner="fixture", **roots)
        self.assertEqual(started and started["status"], "running", "C runs first")

    def test_a_serial_run_that_waits_outside_the_queue_holds_no_parallel_run(self):
        """Review of build/sd-1306: a serial run waits on an open item with no queued run. The graph saw no
        wait, so the run stood as a barrier: it could not start, and every parallel run in its repository
        waited behind it."""
        from sd_db import runner
        (first,), _ = self.serial(1)
        _, parallel = self.lone("work/p", parallel=True)
        self.wait(first, self.item(status="planning"))
        roots = {"work_root": Path("/w/work"), "retention_root": Path("/w/retained")}
        started = runner.claim(self.db, parallel, owner="fixture", **roots)
        self.assertEqual(started and started["status"], "running", "the parallel run starts")

    def test_a_serial_run_whose_wait_cannot_be_read_holds_no_parallel_run(self):
        """Review of build/sd-1306: a dependency gone since the enqueue, or fields that cannot be read, hold
        the serial run at its claim; the graph skipped both and made the run a barrier for parallel runs."""
        from sd_db import runner
        for broken in ("gone", "unreadable"):
            with self.subTest(broken=broken):
                (first,), (serial,) = self.serial(1)
                _, parallel = self.lone(f"work/p-{broken}", parallel=True)
                if broken == "gone":
                    self.wait(first, other := self.item(status="planning"))
                    self.db.execute("DELETE FROM note WHERE item = ?", (other,))
                    self.db.execute("DELETE FROM item WHERE id = ?", (other,))
                else:
                    self.db.execute("UPDATE item SET fields = ? WHERE id = ?", ('{"blocked_by": "x"}', first))
                roots = {"work_root": Path("/w/work"), "retention_root": Path("/w/retained")}
                self.assertIsNone(runner.claim(self.db, serial, owner="fixture", **roots), "the serial run waits")
                started = runner.claim(self.db, parallel, owner="fixture", **roots)
                self.assertEqual(started and started["status"], "running", "the parallel run starts")
                self.db.execute("UPDATE runner_lease SET released_at = ?", (NOW,))
                self.db.execute("UPDATE build SET status = 'cancelled'")

    def test_a_run_that_waits_outside_the_queue_keeps_its_place(self):
        """A waits on an item with no queued run: nothing behind it can unblock it, so the order holds."""
        from sd_db import runner
        (first, _), (_, behind) = self.serial(2)
        self.wait(first, self.item(status="planning"))
        roots = {"work_root": Path("/w/work"), "retention_root": Path("/w/retained")}
        self.assertIsNone(runner.claim(self.db, behind, owner="fixture", **roots))

    def test_a_parallel_run_passes_an_earlier_serial_run_that_waits_on_it(self):
        """Class pass: a parallel author run waits for every eligible earlier serial run in its repository."""
        from sd_db import runner
        (first,), _ = self.serial(1)
        second = self.item()
        self.db.execute("UPDATE item SET branch = 'work/p' WHERE id = ?", (second,))
        parallel = runner.enqueue(self.db, [second], who="operator", parallel=True)[0]["id"]
        self.wait(first, second)
        roots = {"work_root": Path("/w/work"), "retention_root": Path("/w/retained")}
        started = runner.claim(self.db, parallel, owner="fixture", **roots)
        self.assertEqual(started and started["status"], "running", "the held serial run does not hold it")



class TheQueueGraph(DependencyCase):
    """A property test over random batches and waits: every queue drains (third lane blocker)."""

    def drain(self):
        """Claim every queued run that may start and finish it, merged, until none is left or none starts;
        return the runs still queued."""
        from sd_db import runner

        roots = {"work_root": Path("/w/work"), "retention_root": Path("/w/retained")}
        while queued := [row["id"] for row in runner.queued(self.db)]:
            started = [ident for ident in queued if runner.claim(self.db, ident, owner="fixture", **roots)]
            if not started:
                return queued
            for ident in started:
                self.finish(ident)
        return []

    def finish(self, ident):
        """End the claimed run `ident` done, its item merged and done."""
        item = self.db.execute("SELECT item FROM build WHERE id = ?", (ident,)).fetchone()[0]
        self.db.execute("UPDATE build SET status = 'done' WHERE id = ?", (ident,))
        self.db.execute("UPDATE runner_lease SET released_at = ? WHERE run IN "
                        "(SELECT id FROM runner_run WHERE build = ?)", (NOW, ident))
        self.db.execute("INSERT INTO build (item, role, status, phase, lane) "
                        "VALUES (?, 'merge', 'done', 'merged', 'serial')", (item,))
        self.db.execute("UPDATE item SET status = 'done' WHERE id = ?", (item,))

    def test_a_prerequisite_merged_out_of_order_releases_nothing_behind_its_dependent(self):
        """Review of build/sd-1306: A, B, C serial; A waits on B and an open item. B passed A and merged;
        the walk stopped at B, so C started before A."""
        from sd_db import runner

        (first, second, _), (_, middle, last) = self.serial(3)
        self.wait(first, second, self.item(status="planning"))
        roots = {"work_root": Path("/w/work"), "retention_root": Path("/w/retained")}
        self.assertTrue(runner.claim(self.db, middle, owner="fixture", **roots), "B passes A")
        self.finish(middle)
        self.assertIsNone(runner.claim(self.db, last, owner="fixture", **roots), "C stays behind A")

    def test_a_wait_cycle_across_a_serial_batch_and_a_parallel_run_drains(self):
        """Third lane blocker: A, B, C serial, D parallel; A waits on C, B on D. Each pairwise yield held."""
        (first, second, third), _ = self.serial(3)
        fourth, _ = self.lone("work/d", parallel=True)
        self.wait(first, third)
        self.wait(second, fourth)
        self.assertEqual(self.drain(), [], "every queued run ran")

    def reviewer_after(self, author):
        """A reviewer run of a fresh item, queued with an explicit `after=author`: (item, run)."""
        return self.lone(f"work/r-{author}", role="reviewer", after=author)

    def test_a_wait_never_drops_an_explicit_after_edge(self):
        """Lane review 7379bf9a: reviewer B queued after=A, then author A set to wait on B's item. The cycle
        breaker dropped B's after=A, so B ran before A's delivery. The wait is refused, naming both."""
        from sd_db import runner

        first, author = self.lone("work/a")
        second, reviewer = self.reviewer_after(author)
        with self.assertRaisesRegex(WorkflowError, f"sd:{second}.*after.*sd:{first}"):
            self.wait(first, second)
        self.assertEqual(self.fields(first), None, "a refused wait writes nothing")
        roots = {"work_root": Path("/w/work"), "retention_root": Path("/w/retained")}
        self.assertIsNone(runner.claim(self.db, reviewer, owner="fixture", **roots), "B waits for A")

    def test_an_explicit_after_that_closes_a_wait_cycle_is_refused_at_enqueue(self):
        """Class pass: A waits on an item with no run yet; a reviewer run of that item queued after=A."""
        from sd_db import runner

        first, author = self.lone("work/a")
        second = self.item()
        self.db.execute("UPDATE item SET branch = 'work/r' WHERE id = ?", (second,))
        self.wait(first, second)
        with self.assertRaisesRegex(runner.RunnerRefused, f"sd:{second}.*after.*sd:{first}"):
            runner.enqueue(self.db, [second], who="operator", role="reviewer", after=author)
        self.assertEqual(self.count("SELECT COUNT(*) FROM build WHERE item = ?", second), 0)

    def test_a_reopen_that_closes_a_cycle_through_an_explicit_after_blocks_the_later_run(self):
        """Class pass: the wait is set while its item is done, so no edge; a reopen closes the cycle. The
        claim ends the run queued after, naming both items, and the queue drains."""
        from sd_db import runner

        first, author = self.lone("work/a")
        second, reviewer = self.reviewer_after(author)
        self.db.execute("UPDATE item SET status = 'done' WHERE id = ?", (second,))
        self.wait(first, second)
        self.db.execute("UPDATE item SET status = 'ready' WHERE id = ?", (second,))
        roots = {"work_root": Path("/w/work"), "retention_root": Path("/w/retained")}
        self.assertIsNone(runner.claim(self.db, reviewer, owner="fixture", **roots), "B never passes A")
        state = runner.queue_state(self.db, reviewer)
        self.assertEqual(state["status"], "blocked")
        self.assertRegex(state["result"], f"sd:{second}.*after.*sd:{first}")

    def test_a_saved_same_role_after_is_never_dropped(self):
        """Review of build/sd-1306: before this branch, `enqueue` took an explicit `after=A` naming a run
        of the same role. Such a saved row is no batch order: A's wait on B's item is refused, naming
        both, and a claim of B holds it behind A, never `({1: {2}, 2: set()}, [])`."""
        from sd_db import runner

        first, author = self.lone("work/a")
        second, later = self.lone("work/b")
        # A row saved before `enqueue` refused it: B after A, queued apart, so no batch order.
        self.db.execute("UPDATE build SET after = ? WHERE id = ?", (author, later))
        with self.assertRaisesRegex(WorkflowError, f"sd:{second}.*after.*sd:{first}"):
            self.wait(first, second)
        # The wait set while B's item was done, then a reopen: the claim ends B blocked, naming both.
        self.db.execute("UPDATE item SET status = 'done' WHERE id = ?", (second,))
        self.wait(first, second)
        self.db.execute("UPDATE item SET status = 'ready' WHERE id = ?", (second,))
        roots = {"work_root": Path("/w/work"), "retention_root": Path("/w/retained")}
        self.assertIsNone(runner.claim(self.db, later, owner="fixture", **roots), "B never passes A")
        state = runner.queue_state(self.db, later)
        self.assertEqual(state["status"], "blocked")
        self.assertRegex(state["result"], f"sd:{second}.*after.*sd:{first}")

    def test_a_batch_marks_its_runs_and_a_lone_run_its_own(self):
        """`enqueue` writes one `batch` per call, its first run's id: the mark `_graph` reads batch order by."""
        _, ids = self.serial(3)
        _, lone = self.lone("work/z")
        marks = [self.db.execute("SELECT batch FROM build WHERE id = ?", (ident,)).fetchone()[0]
                 for ident in (*ids, lone)]
        self.assertEqual(marks, [ids[0]] * 3 + [lone])

    def test_a_merged_prerequisite_is_the_end_of_the_chain(self):
        """Review of build/sd-1306: A and B in one batch, A waits on B, so B passes A and merges. A job
        queued explicitly after B waits on B alone: A still queued holds it no longer, and A ending blocked
        does not block it (`predecessor 1 ended blocked`)."""
        from sd_db import runner

        roots = {"work_root": Path("/w/work"), "retention_root": Path("/w/retained")}
        for ends in (None, "blocked"):
            with self.subTest(ends=ends):
                if ends:
                    self.setUp()
                (first, second), (author, passer) = self.serial(2)
                self.wait(first, second)
                _, job = self.reviewer_after(passer)
                self.assertTrue(runner.claim(self.db, passer, owner="fixture", **roots), "B passes A")
                self.finish(passer)
                if ends:
                    self.db.execute("UPDATE build SET status = ? WHERE id = ?", (ends, author))
                self.assertTrue(runner.claim(self.db, job, owner="fixture", **roots), "the job's B merged")
                self.assertEqual(runner.queue_state(self.db, job)["status"], "running")

    def test_an_explicit_after_names_a_run_of_another_role(self):
        """Within one role, `after` is batch order, which a waiting run may pass; an explicit prerequisite
        of the same role would read as one, so it is refused: queue the runs in one batch."""
        from sd_db import runner

        _, author = self.lone("work/a")
        with self.assertRaisesRegex(runner.RunnerRefused, "one batch"):
            self.lone("work/b", after=author)


    def test_every_queue_drains(self):
        import random

        from sd_db import runner

        for seed in range(400):
            with self.subTest(seed=seed):
                if seed:
                    self.setUp()  # a fresh store per seed; each one's cleanups run at the end
                rng = random.Random(seed)
                items, branch = [], 0
                for _ in range(rng.randint(1, 4)):
                    batch = [self.item() for _ in range(rng.randint(1, 3))]
                    for item in batch:
                        branch += 1
                        self.db.execute("UPDATE item SET branch = ? WHERE id = ?", (f"work/{branch}", item))
                    runner.enqueue(self.db, batch, who="operator", parallel=rng.random() < 0.4)
                    items += batch
                # Waits follow a random order of the items, so none closes an item cycle.
                order = rng.sample(items, len(items))
                for index, item in enumerate(order):
                    later = order[index + 1:]
                    named = [other for other in later if rng.random() < 0.3]
                    if named:
                        self.wait(item, *named)
                self.assertEqual(self.drain(), [], f"seed {seed}: the queue stalled")

    def test_every_queue_drains_and_keeps_each_explicit_prerequisite(self):
        """Lane review 7379bf9a: random author batches, reviewer batches queued after= a random author run,
        then random waits; a wait the queue cannot keep is refused. Every queue drains, and no run starts
        before the run it is queued after is merged."""
        import random

        from sd_db import runner

        roots = {"work_root": Path("/w/work"), "retention_root": Path("/w/retained")}
        for seed in range(300):
            with self.subTest(seed=seed):
                if seed:
                    self.setUp()
                rng = random.Random(seed)
                items: list[int] = []
                authors: list[int] = []
                branch = 0

                def batch(rng=rng, items=items, **options):
                    nonlocal branch
                    made = [self.item() for _ in range(rng.randint(1, 3))]
                    for item in made:
                        branch += 1
                        self.db.execute("UPDATE item SET branch = ? WHERE id = ?", (f"work/{branch}", item))
                    items.extend(made)
                    return [row["id"] for row in runner.enqueue(self.db, made, who="operator", **options)]

                for _ in range(rng.randint(1, 3)):
                    authors += batch(parallel=rng.random() < 0.4)
                for _ in range(rng.randint(1, 2)):
                    batch(role="reviewer", after=rng.choice(authors))
                order = rng.sample(items, len(items))
                for index, item in enumerate(order):
                    named = [other for other in order[index + 1:] if rng.random() < 0.3]
                    if named:
                        try:
                            self.wait(item, *named)
                        except WorkflowError as error:
                            self.assertIn("is queued after", str(error))
                while queued := [row["id"] for row in runner.queued(self.db)]:
                    started = [ident for ident in queued if runner.claim(self.db, ident, owner="fixture", **roots)]
                    self.assertTrue(started, f"seed {seed}: the queue stalled")
                    for ident in started:
                        run = runner.queue_state(self.db, ident)
                        # Only an explicit prerequisite holds; batch order within a role may yield.
                        ahead = run["after"] and runner.queue_state(self.db, run["after"])
                        if ahead and ahead["role"] != run["role"]:
                            self.assertTrue(runner._merged(self.db, ahead),
                                            f"seed {seed}: {ident} started before {ahead['id']} merged")
                        self.finish(ident)


class TheBuild(DependencyCase):
    def test_an_item_without_the_key_builds_as_before(self):
        item = self.item()
        self.assertEqual(build.waiting_on(self.db, item_state(self.db, item)["item"]), "")
        self.assertEqual([row["item"] for row in build.queue(self.db, [item], who="operator")], [item])

    def test_a_press_refuses_while_a_dependency_is_open(self):
        first, second, item = self.item(status="planning"), self.item(status="done"), self.item()
        self.wait(item, first, second)
        with self.assertRaisesRegex(build.BuildRefused, f"item {item} waits on sd:{first}$"):
            build.queue(self.db, [item], who="operator")
        self.assertEqual(self.count("SELECT COUNT(*) FROM build"), 0)

    def test_unreadable_fields_refuse_the_build(self):
        item = self.item()
        for fields, why in (("{not json", "its fields cannot be read"),
                            (json.dumps({"blocked_by": "sd:5"}), "blocked_by is not a list of item ids")):
            self.db.execute("UPDATE item SET fields = ? WHERE id = ?", (fields, item))
            with self.subTest(fields), self.assertRaisesRegex(build.BuildRefused, why):
                build.queue(self.db, [item], who="operator")

    def test_a_missing_dependency_refuses_and_names_it(self):
        item = self.item()
        set_item_fields(self.db, item, fields=json.dumps({"blocked_by": [424242]}))
        with self.assertRaisesRegex(build.BuildRefused, "waits on sd:424242, which no longer exists"):
            build.queue(self.db, [item], who="operator")
        # pack sd:9862: the flag that clears it is --clear-blocked-by; --blocked-by sets a new set.
        with self.assertRaisesRegex(build.BuildRefused, rf"sd task edit {item} --clear-blocked-by$"):
            build.queue(self.db, [item], who="operator")

    def test_a_removed_done_dependency_still_refuses_and_names_it(self):
        """sd:15023: a done move moves the id into `cleared_waits`; removing that done item then left nothing
        that held, where a gone `blocked_by` entry holds. The gone cleared wait holds the same way."""
        done, item = self.item(status="planning"), self.item()
        self.wait(item, done)
        change_status(self.db, done, "done", who="operator")
        self.assertEqual(self.fields(item), {"cleared_waits": [done]})
        set_item_fields(self.db, item, fields=json.dumps({"cleared_waits": [424242]}))  # as removal.py leaves it
        with self.assertRaisesRegex(build.BuildRefused,
                                    rf"waits on sd:424242, which no longer exists; .* {item} --clear-blocked-by$"):
            build.queue(self.db, [item], who="operator")
        edit_item(self.db, item, {"blocked_by": []}, who="operator")
        self.assertEqual(build.waiting_on(self.db, item_state(self.db, item)["item"]), "")

    def test_the_fix_for_a_removed_done_dependency_keeps_the_other_done_ones(self):
        """Review of build/sd-4673: the fix named only `blocked_by`, so it was `--clear-blocked-by`, which drops
        every cleared wait: a done item reopened later no longer held the waiter."""
        gone, done, item = self.item(status="planning"), self.item(status="planning"), self.item()
        self.wait(item, gone, done)
        for each in (gone, done):
            change_status(self.db, each, "done", who="operator")
        self.db.execute("UPDATE item SET fields = ? WHERE id = ?", (json.dumps({"cleared_waits": [done, 424242]}), item))
        self.db.commit()
        with self.assertRaisesRegex(build.BuildRefused, rf"sd:424242, .* {item} --blocked-by {done}$"):
            build.queue(self.db, [item], who="operator")
        edit_item(self.db, item, {"blocked_by": [done]}, who="operator")
        self.assertEqual(build.waiting_on(self.db, item_state(self.db, item)["item"]), "")
        change_status(self.db, done, "planning", who="operator")
        self.assertIn(f"waits on sd:{done}", build.waiting_on(self.db, item_state(self.db, item)["item"]))

    def test_the_fix_for_a_missing_dependency_keeps_the_live_ones(self):
        """Pack sd:10691: `--clear-blocked-by` drops every dependency, live ones too, so the item could build
        before them. With live ones left the fix names exactly them, as `--blocked-by` replaces the set."""
        live, done, item = self.item(status="planning"), self.item(status="done"), self.item()
        set_item_fields(self.db, item, fields=json.dumps({"blocked_by": [live, 424242, done]}))
        with self.assertRaises(build.BuildRefused) as refused:
            build.queue(self.db, [item], who="operator")
        self.assertIn("waits on sd:424242, which no longer exists", str(refused.exception))
        self.assertTrue(str(refused.exception).endswith(
            f"sd task edit {item} --blocked-by {live} --blocked-by {done}"), str(refused.exception))
        self.assertNotIn("--clear-blocked-by", str(refused.exception))

    def test_a_done_dependency_lets_the_next_tick_pick_the_item(self):
        first, item = self.item(status="planning"), self.item()
        self.wait(item, first)
        build.set_pickup(self.db, True, who="operator", reason="fixture", now=NOW)
        available = build.room(self.db, **IDLE)
        self.assertEqual(build.pickup(self.db, available, now=NOW), [], "a waiting item is not picked")
        change_status(self.db, first, "done", who="operator")
        self.assertEqual(item_state(self.db, item)["item"]["status"], "ready", "the done wrote nothing on it")
        self.assertEqual(build.pickup(self.db, available, now=NOW), [item])
        self.assertEqual(build.pickup(self.db, available, now=NOW), [], "picked once")

    def served(self):
        """A second repository whose checkout sits, detached, one commit behind the merge that delivered its done
        item: `(git, item, merge)`, `git` running in that checkout."""
        home = self.root / "serving"
        home.mkdir()

        def git(*args):
            return subprocess.run(["git", "-C", str(home), "-c", "user.name=operator", "-c",
                                   "user.email=operator@example.test", "-c", "commit.gpgsign=false",
                                   "-c", "core.hooksPath=/dev/null", *args],
                                  check=True, capture_output=True, text=True).stdout.strip()
        git("init", "-q", "-b", "main")
        git("commit", "-q", "--allow-empty", "-m", "first")
        git("commit", "-q", "--allow-empty", "-m", "the merge")
        merge = git("rev-parse", "HEAD")
        git("checkout", "-q", "--detach", "HEAD~1")
        upsert_repo(self.db, str(home), remote="/fixture/serving", managed=1)
        first = self.item(repo=str(home), status="in_progress")
        return git, first, merge

    def test_a_build_waits_until_the_serving_checkout_holds_the_merge_it_waits_on(self):
        """sd:16344: a build started on its dependency's `done`, while the checkout that serves the other
        repository did not hold the merge yet, and used the old code. A P1 waits too: no priority passes it."""
        git, first, merge = self.served()
        item, urgent, free = self.item(priority=1), self.item(fields={"urgent": True}), self.item(repo="/fixture/b")
        for each in (item, urgent):
            self.wait(each, first)
        change_status(self.db, first, "done", who="operator", reason=f"delivered at {merge} on main")
        build.set_pickup(self.db, True, who="operator", reason="fixture", now=NOW)
        self.assertEqual(build.pickup(self.db, build.room(self.db, **IDLE), now=NOW), [free],
                         "an item that would wait stays ready")
        self.assertEqual(self.claim()["repo"], "/fixture/b")
        build.queue(self.db, [item, urgent], who="operator")
        self.assertIsNone(self.claim(), "the checkout does not hold the merge")
        self.assertIsNone(self.claim())
        said = [note["body"] for note in item_state(self.db, item)["notes"] if note["body"].startswith("Build waits")]
        self.assertEqual(said, [f"Build waits for commit {merge} of sd:{first}: the checkout of "
                                f"{self.root / 'serving'} does not hold it yet; it starts once that checkout "
                                f"does (sd:16344)"], "one note, not one a tick")
        git("checkout", "-q", "--detach", merge)
        self.assertEqual(self.claim()["repo"], A)

    def served_design(self):
        """`served`, its item done, and a ready written design that waits on it: `(git, first, merge, design)`."""
        git, first, merge = self.served()
        design = self.item(fields={"work_kind": "design"})
        [ran] = build.queue(self.db, [design], who="operator")
        self.db.execute("UPDATE build SET status = 'done' WHERE id = ?", (ran["id"],))
        add_note(self.db, design, "comment", "Design:\n\nProblem: x", session="draft:fixture")
        self.db.execute("UPDATE item SET status = 'ready' WHERE id = ?", (design,))
        self.wait(design, first)
        change_status(self.db, first, "done", who="operator", reason=f"delivered at {merge} on main")
        return git, first, merge, design

    def test_a_written_design_waits_for_the_checkout_and_holds_the_code_that_needs_it(self):
        """Review of build/sd-5245: a ride is no row the hold read, so a written design joined a code bundle
        before the checkout held the merge it waits on. Held, it also holds the code that waits on it: queued,
        not blocked. Code apart from it builds."""
        git, first, merge, design = self.served_design()
        needs, free = self.item(), self.item()
        build.queue(self.db, [design], who="operator")
        self.wait(needs, design)
        build.queue(self.db, [needs, free], who="operator")
        bundle = self.claim()
        self.assertEqual([member["item"] for member in bundle["members"]], [free])
        for item in (design, needs):
            self.assertEqual(self.count("SELECT COUNT(*) FROM note WHERE item = ? AND body LIKE ?", item,
                                        f"Build waits for commit {merge} of sd:{first}: %"), 1)
        build.end(self.db, bundle["id"], "cancelled", "fixture")
        self.db.execute("UPDATE runner_run SET released_at = ? WHERE id = ?", (NOW, bundle["id"]))
        self.db.execute("UPDATE runner_lease SET released_at = ? WHERE run = ?", (NOW, bundle["id"]))
        self.assertIsNone(self.claim(), "both stay queued")
        git("checkout", "-q", "--detach", merge)
        self.assertEqual(sorted(member["item"] for member in self.claim()["members"]), sorted([design, needs]))

    def test_auto_pickup_leaves_a_written_design_ready_until_the_checkout_holds_its_merge(self):
        """Review of build/sd-5245: queued, the claim would only hold it, as the code it holds."""
        git, _, merge, design = self.served_design()
        free = self.item()
        build.set_pickup(self.db, True, who="operator", reason="fixture", now=NOW)
        self.assertEqual(build.pickup(self.db, build.room(self.db, **IDLE), now=NOW), [free])
        self.db.execute("UPDATE build SET status = 'cancelled' WHERE status = 'queued'")
        git("checkout", "-q", "--detach", merge)
        self.assertEqual(sorted(build.pickup(self.db, build.room(self.db, **IDLE), now=NOW)), [design, free])

    def test_what_no_serving_checkout_holds_back(self):
        """No recorded commit, one repository, or no checkout on this machine: a hold on any would never end. A
        commit the checkout has not fetched holds, as one it is behind."""
        git, first, merge = self.served()
        item = self.item()
        self.wait(item, first)
        row = [{"id": 0, "item": item, "repo": A, "fields": None}]
        change_status(self.db, first, "done", who="operator", reason="done by hand")
        self.assertEqual(build.lane_holds(self.db, row), {}, "no commit to wait for")
        for commit, held in ((merge, [0]), ("f" * 40, [0]), (git("rev-parse", "HEAD"), [])):
            change_status(self.db, first, "in_progress", who="operator")
            change_status(self.db, first, "done", who="operator", reason=f"delivered at {commit} on main")
            self.assertEqual(list(build.lane_holds(self.db, row)), held, commit)
        change_status(self.db, first, "in_progress", who="operator")
        change_status(self.db, first, "done", who="operator", reason=f"delivered at {merge} on main")
        self.db.execute("UPDATE item SET repo = ? WHERE id = ?", (A, first))
        self.assertEqual(build.lane_holds(self.db, row), {}, "its own repository: the build branches from main")
        self.db.execute("UPDATE item SET repo = '/fixture/b' WHERE id = ?", (first,))
        self.assertEqual(build.lane_holds(self.db, row), {}, "no checkout here serves it")

    def test_a_reopened_dependency_holds_a_queued_build(self):
        first, item = self.item(status="done"), self.item()
        self.wait(item, first)
        queued = build.queue(self.db, [item], who="operator")[0]["id"]
        change_status(self.db, first, "ready", who="operator")
        self.assertIsNone(self.claim(), "the start reads the set again")
        row = self.db.execute("SELECT status, result FROM build WHERE id = ?", (queued,)).fetchone()
        self.assertEqual((row["status"], row["result"]), ("blocked", f"item {item} waits on sd:{first}; not built"))
        self.assertEqual(item_state(self.db, item)["item"]["status"], "ready")

    def test_dependency_waits_at_the_claim_leave_auto_pickup_on(self):
        """Review: a shared prerequisite reopened after pickup queued two dependents; the claim refused
        both before any builder started, and the next tick read two blocked builds and turned pickup off."""
        shared, one, two = self.item(status="done"), self.item(), self.item()
        self.wait(one, shared)
        self.wait(two, shared)
        build.set_pickup(self.db, True, who="operator", reason="fixture", now="2026-01-01T00:00:00+00:00")
        build.queue(self.db, [one], who=build.PICKUP)
        build.queue(self.db, [two], who=build.PICKUP)
        change_status(self.db, shared, "ready", who="operator")
        self.assertIsNone(self.claim())
        self.assertEqual(self.count("SELECT COUNT(*) FROM build WHERE status = 'blocked'"), 2)
        self.assertIsNone(build.stop_on_blocks(self.db), "a refusal at the claim is no build failure")
        self.assertTrue(build.pickup_state(self.db)["on"])

    def blocked_bundle(self, *items):
        """A bundle of `items` claimed, ended blocked and released: one Retry takes back to its branch."""
        build.queue(self.db, list(items), who="operator")
        run = self.claim()
        build.write(self.db, run["id"], step="building")
        build.end(self.db, run["id"], "blocked", "the builder stopped")
        self.db.execute("UPDATE runner_run SET released_at = ? WHERE id = ?", (NOW, run["id"]))
        self.db.execute("UPDATE runner_lease SET released_at = ? WHERE run = ?", (NOW, run["id"]))
        return run

    def test_a_reopened_dependency_of_a_retried_lead_holds_the_whole_bundle(self):
        """Review of build/sd-1306: blocking only the lead let the next claim promote a member to a new branch and
        worktree. The whole retried bundle ends blocked, so the next Retry resumes the original branch."""
        first, lead, member = self.item(status="done"), self.item(), self.item()
        run = self.blocked_bundle(lead, member)
        self.wait(lead, first)
        build.retry(self.db, run["build"], who="operator")
        change_status(self.db, first, "ready", who="operator")
        before = self.count("SELECT COALESCE(MAX(id), 0) FROM note")
        self.assertIsNone(self.claim())
        self.assertIsNone(self.claim(), "no member leads a new branch")
        self.assertEqual(self.count("SELECT COUNT(*) FROM build WHERE status = 'blocked'"), 2)
        # pack sd:9862: one blocked note per row; the waiting lead was refused twice and noted twice.
        notes = self.db.execute("SELECT item, COUNT(*) AS n FROM note WHERE id > ? AND body LIKE "
                                "'Build % blocked:%' GROUP BY item", (before,)).fetchall()
        self.assertEqual(sorted(row["n"] for row in notes), [1, 1])
        change_status(self.db, first, "done", who="operator")
        build.retry(self.db, run["build"], who="operator")
        self.assertEqual(self.claim()["branch"], run["branch"])

    def test_a_member_its_held_lead_waits_on_builds_on_its_own(self):
        """Review of build/sd-1306: a retried bundle whose lead came to wait on its own member parked both, a
        Build of the member retried the same bundle, and a subset Retry needs the lead. The member the lead
        waits on leaves the bundle at the hold, so a Build takes it fresh on its own branch."""
        lead, member = self.item(), self.item()
        run = self.blocked_bundle(lead, member)
        build.retry(self.db, run["build"], who="operator")
        self.wait(lead, member)
        self.assertIsNone(self.claim())
        self.assertNotEqual(item_state(self.db, member)["item"]["status"], "parked", "the prerequisite stays free")
        self.assertEqual(item_state(self.db, lead)["item"]["status"], "parked", "the lead stays held")
        build.queue_again(self.db, [member], who="operator")
        started = self.claim()
        self.assertEqual([m["item"] for m in started["members"]], [member])
        self.assertNotEqual(started["branch"], run["branch"])

    def test_a_prerequisite_with_its_own_prerequisite_leaves_the_held_bundle(self):
        """Review of build/sd-1306: A waits on B, B on C. The claim blocked B as a waiting row before it
        took B out, and the removal touched only queued rows, so B stayed in the bundle and its Build
        retried the whole bundle."""
        lead, member, third = self.item(), self.item(), self.item(status="planning")
        run = self.blocked_bundle(lead, member)
        build.retry(self.db, run["build"], who="operator")
        self.wait(member, third)
        self.wait(lead, member)
        self.assertIsNone(self.claim())
        change_status(self.db, third, "done", who="operator")
        build.queue_again(self.db, [member], who="operator")
        started = self.claim()
        self.assertEqual(started and [m["item"] for m in started["members"]], [member])
        self.assertNotEqual(started["branch"], run["branch"])

    def lead_waits_on_its_member(self, pressed):
        """Review of build/sd-1306: the lead of an ended bundle waits on its member. A Build of either item
        retried the whole bundle and refused on the lead. The member leaves and builds on its own branch."""
        lead, member = self.item(), self.item()
        run = self.blocked_bundle(lead, member)
        self.wait(lead, member)
        build.queue_again(self.db, [member if pressed == "member" else lead], who="operator")
        started = self.claim()
        self.assertEqual(started and [m["item"] for m in started["members"]], [member])
        self.assertNotEqual(started["branch"], run["branch"])
        self.assertEqual(item_state(self.db, lead)["item"]["status"], "blocked", "the lead stays")

    def test_a_failed_bundle_whose_lead_waits_on_its_member_builds_the_member_pressed(self):
        self.lead_waits_on_its_member("member")

    def test_a_failed_bundle_whose_lead_waits_on_its_member_builds_it_on_the_leads_press(self):
        self.lead_waits_on_its_member("lead")

    def test_a_failed_bundle_whose_lead_waits_through_a_chain_builds_the_runnable_member(self):
        """Review of build/sd-1306: lead waits on B, B on C, all one ended bundle. Retry freed B and C and
        queued both; the queue refused B, which waits, and rolled back both. C builds; B stays free."""
        lead, second, third = self.item(), self.item(), self.item()
        run = self.blocked_bundle(lead, second, third)
        self.wait(second, third)
        self.wait(lead, second)
        build.queue_again(self.db, [third], who="operator")
        started = self.claim()
        self.assertEqual(started and [m["item"] for m in started["members"]], [third])
        self.assertNotEqual(started["branch"], run["branch"])
        self.assertNotEqual(item_state(self.db, second)["item"]["status"], "parked", "B builds once C is done")

    def asked_bundle(self, question):
        """A bundle of a lead and a member, ended blocked and released, the lead waiting on the member; `question`
        builds the run's ending question from the run, or None for none: (lead, member, run)."""
        lead, member = self.item(), self.item()
        build.queue(self.db, [lead, member], who="operator")
        run = self.claim()
        build.write(self.db, run["id"], step="building")
        build.end(self.db, run["id"], "blocked", "the ruling round left 1 blocker(s) to the operator: a.py:2",
                  question=question(run) if question else None)
        self.db.execute("UPDATE runner_run SET released_at = ? WHERE id = ?", (NOW, run["id"]))
        self.db.execute("UPDATE runner_lease SET released_at = ? WHERE run = ?", (NOW, run["id"]))
        self.wait(lead, member)
        return lead, member, run

    RULE = "cannot rule on: a.py:2\nOption: Fix it (Recommended)\nOption: No"

    def in_bundle(self, member, run):
        return self.db.execute("SELECT status FROM build WHERE item = ? AND parent = ?",
                               (member, run["build"])).fetchone()[0]

    def queued(self, member):
        return self.db.execute("SELECT COUNT(*) FROM build WHERE item = ? AND status = 'queued'",
                               (member,)).fetchone()[0]

    def test_the_runs_question_on_the_lead_refuses_the_retry_before_any_member_moves(self):
        """sd:13852 lead review: the run's question sits on the lead alone, and Retry's `ahead` path read only
        the members' own questions, so it queued the member fresh before the operator answered the lead's.
        Round 2: holding the member as asked detached it, parked. The run's question refuses the whole Retry
        before a write: the member stays in its bundle, as it was, by Retry and by a Build of either item."""
        presses = {"retry": lambda lead, member, run: build.retry(self.db, run["build"], who="operator"),
                   "build member": lambda lead, member, run: build.queue_again(self.db, [member], who="operator"),
                   "build lead": lambda lead, member, run: build.queue_again(self.db, [lead], who="operator")}
        for name, press in presses.items():
            with self.subTest(name):
                self.setUp()
                lead, member, run = self.asked_bundle(lambda run: f"Build run {run['id']} {self.RULE}")
                before = (self.in_bundle(member, run), item_state(self.db, member)["item"]["status"],
                          self.fields(member))
                with self.assertRaisesRegex(build.BuildRefused, f"its lead sd:{lead} waits on question note #"):
                    press(lead, member, run)
                self.assertEqual((self.in_bundle(member, run), item_state(self.db, member)["item"]["status"],
                                  self.fields(member)), before)
                self.assertEqual(self.queued(member), 0, "queued before the answer")

    def test_the_runs_question_never_detaches_a_prerequisite_parked_by_hand(self):
        """sd:13852 review round 2: with the run's question on the lead read as each member's, Retry took a
        member parked by hand out of its bundle (`_leave`), past the hold `_free` refuses on (sd:11402)."""
        lead, member, run = self.asked_bundle(lambda run: f"Build run {run['id']} {self.RULE}")
        edit_item(self.db, member, {"parked": True}, who="operator", park_reason="hold")
        with self.assertRaisesRegex(build.BuildRefused, f"its lead sd:{lead} waits on question note #"):
            build.retry(self.db, run["build"], who="operator")
        self.assertEqual(self.in_bundle(member, run), "blocked")
        self.assertIn("hold", self.fields(member)["park"].get("hand") or "", self.fields(member))

    def test_a_question_on_the_lead_that_is_not_the_runs_holds_no_member(self):
        """sd:13852 review round 2: every question on the lead read as run-wide. One the lead's builder or the
        operator asked is the lead item's: the member the lead waits on builds on its own, as before. So does
        one of another run, and one whose body only starts like this run's id."""
        from sd_db.writes import add_note
        bodies = {"the lead's own": lambda run: "Which store?",
                  "another run's": lambda run: "Build run other-run cannot rule on: x",
                  "a longer id": lambda run: f"Build run {run['id']}0 cannot rule on: x"}
        for name, body in bodies.items():
            for pressed in ("retry", "build member"):
                with self.subTest(name, pressed=pressed):
                    self.setUp()
                    lead, member, run = self.asked_bundle(None)
                    add_note(self.db, lead, "question", body(run) + "\nOption: A (Recommended)\nOption: B")
                    if pressed == "retry":
                        build.retry(self.db, run["build"], who="operator")
                    else:
                        build.queue_again(self.db, [member], who="operator")
                    self.assertEqual(self.queued(member), 1, "held by a question that is not the run's")
                    self.assertFalse(self.fields(member) and self.fields(member).get("park"))

    def test_a_member_parked_by_hand_after_the_run_stays_in_its_bundle(self):
        """sd:11402: the lead waits on its member, which the operator parked once the run ended. Retry and a
        Build of the lead cancelled the member out of the bundle (`_free`) and queued nothing; Unpark did not
        bring it back. A member a park holds stays in its bundle, and Retry names the park."""
        lead, member = self.item(), self.item()
        run = self.blocked_bundle(lead, member)
        self.wait(lead, member)
        edit_item(self.db, member, {"parked": True}, who="operator",
                  park_reason="hold")
        owned = "SELECT status FROM build WHERE item = ? AND parent = ?"
        with self.assertRaisesRegex(build.BuildRefused, f"sd:{member} .*is parked: Parked by operator: hold"):
            build.retry(self.db, run["build"], who="operator")
        self.assertEqual(self.count(owned, member, run["build"]), "blocked")
        with self.assertRaises(build.BuildRefused):
            build.queue_again(self.db, [lead], who="operator")
        self.assertEqual(self.count(owned, member, run["build"]), "blocked")
        edit_item(self.db, member, {"parked": False}, who="operator")
        build.retry(self.db, run["build"], who="operator")
        started = self.claim()
        self.assertEqual(started and [m["item"] for m in started["members"]], [member])

    def test_a_member_held_by_its_opening_date_names_no_unpark(self):
        """sd:11910: the refusal told the operator to unpark a member its opening date holds, which Unpark does not
        clear. It names the date and leaves the unpark advice to a park by hand, whose reason carries it."""
        from datetime import datetime, timedelta  # noqa: PLC0415
        tomorrow = (datetime.now().astimezone().date() + timedelta(days=1)).isoformat()
        lead, member = self.item(), self.item()
        run = self.blocked_bundle(lead, member)
        self.wait(lead, member)
        self.db.execute("UPDATE item SET due = ?, recurrence = 'FREQ=WEEKLY' WHERE id = ?", (tomorrow, member))
        with self.assertRaises(build.BuildRefused) as refused:
            build.retry(self.db, run["build"], who="operator")
        self.assertIn(f"sd:{member} (waits on {tomorrow})", str(refused.exception))
        self.assertNotIn("unpark", str(refused.exception).lower())

    def test_a_paused_member_with_a_pending_question_stays_in_its_bundle(self):
        """Review of build/sd-3757, the sd:11402 class: the Retry's ahead path reads every pending question
        (sd:13626), so a member with an old one went to the parked leave, which skipped `_free`'s pause
        check: a member parked by hand, or held by its opening date, was cancelled out of its bundle. Each
        pause refuses the Retry before any write, whichever way the member would leave."""
        from datetime import datetime, timedelta  # noqa: PLC0415
        tomorrow = (datetime.now().astimezone().date() + timedelta(days=1)).isoformat()
        for pause in ("hand", "date"):
            with self.subTest(pause=pause):
                lead, member = self.item(), self.item()
                run = self.blocked_bundle(lead, member)
                self.wait(lead, member)
                self.db.execute("UPDATE note SET timestamp = '2026-01-01T00:00:00+00:00' WHERE id = ?", (
                    add_note(self.db, member, "question", "Which?\nOption: A (Recommended)\nOption: B"),))
                if pause == "hand":
                    edit_item(self.db, member, {"parked": True}, who="operator", park_reason="hold")
                    why = f"sd:{member} .*is parked: Parked by operator: hold"
                else:
                    self.db.execute("UPDATE item SET due = ?, recurrence = 'FREQ=WEEKLY' WHERE id = ?",
                                    (tomorrow, member))
                    why = f"sd:{member} .waits on {tomorrow}."
                with self.assertRaisesRegex(build.BuildRefused, why):
                    build.retry(self.db, run["build"], who="operator")
                self.assertEqual(self.count("SELECT status FROM build WHERE item = ? AND parent = ?",
                                            member, run["build"]), "blocked")

    def test_a_retry_with_a_finding_refuses_to_build_the_members_its_lead_waits_on(self):
        """Review of build/sd-1306: a Retry with a finding freed the member the lead waits on, queued it
        fresh, reported success and dropped the finding. A fresh build has no builder to send it to."""
        lead, member = self.item(), self.item()
        run = self.blocked_bundle(lead, member)
        self.wait(lead, member)
        with self.assertRaisesRegex(build.BuildRefused, "finding"):
            build.retry(self.db, run["build"], who="operator", finding="pin the clock")
        self.assertEqual(self.count("SELECT COUNT(*) FROM build WHERE status = 'queued'"), 0)

    def test_a_failed_bundle_whose_member_waits_on_its_lead_retries_the_lead(self):
        """Review of build/sd-1306: the member waits on the lead. A Build of the lead retried both and
        refused on the member. The member leaves the Retry, and the lead resumes its branch."""
        lead, member = self.item(), self.item()
        run = self.blocked_bundle(lead, member)
        self.wait(member, lead)
        build.queue_again(self.db, [lead], who="operator")
        started = self.claim()
        self.assertEqual(started and [m["item"] for m in started["members"]], [lead])
        self.assertEqual(started["branch"], run["branch"])

    def test_auto_pickup_does_not_split_a_held_retried_bundle(self):
        """Review of build/sd-1306: the held bundle's items stayed ready and unparked, so the next pickup built the
        free member on a new branch. The hold parks them; Retry unparks them onto the original branch."""
        first, lead, member = self.item(status="done"), self.item(), self.item()
        run = self.blocked_bundle(lead, member)
        self.wait(lead, first)
        build.retry(self.db, run["build"], who="operator")
        change_status(self.db, first, "planning", who="operator")
        self.assertIsNone(self.claim())
        build.set_pickup(self.db, True, who="operator", reason="fixture", now=NOW)
        self.assertEqual(build.pickup(self.db, build.room(self.db, **IDLE), now=NOW), [], "no member built alone")
        self.assertEqual(self.count("SELECT COUNT(*) FROM build"), 2)
        change_status(self.db, first, "done", who="operator")
        build.retry(self.db, run["build"], who="operator")
        self.assertEqual([m["item"] for m in self.claim()["members"]], [lead, member])

    def test_every_queue_path_runs_item(self):
        """Failure table row 5: each function in `build` that writes a build or starts one reads the set,
        through `_item` or `paused` (which reads `waiting_on`, the date and a hand park, sd:11231). A new path that
        does neither fails here. Every module of the split family counts (pack sd:11310)."""
        writers = []
        for module in members(build):
            source = Path(str(module.__file__)).read_text()
            for node in ast.walk(ast.parse(source)):
                if isinstance(node, ast.FunctionDef):
                    text = ast.get_source_segment(source, node) or ""
                    if "create_build(" in text or "SET status = 'running'" in text:
                        writers.append(node.name)
                        with self.subTest(node.name):
                            self.assertTrue("_item(connection" in text or "paused(connection" in text)
        self.assertEqual(sorted(writers), ["claim", "queue_row"])
