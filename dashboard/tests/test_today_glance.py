"""Today at a glance: the spend line (sd:6031), the builder runs (sd:6003) and the day's digest (sd:6002).

Each is a part of `now_screen.document`, read on `/api/now` with the rest of Today, and drawn by `today.js`. A part whose
read failed is its reason, never a zero or an empty list.
"""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from sd_dashboard import now_screen
from sd_db import reads
from sd_db.testing.family import patch_family
from support import NOW, ScreenCase
from test_now_screen import JobsBackend, fleet_document
from test_today_needs import blocked, lane, queue
from test_v2_today_reader import ReaderCase

CLOCK = datetime.fromisoformat(NOW.replace("Z", "+00:00"))


def ago(**delta) -> str:
    return (CLOCK - timedelta(**delta)).isoformat(timespec="seconds")


class TodayCase(ScreenCase):
    def today(self, jobs=(), **seams):
        return now_screen.document(self.connection, now=NOW, jobs=JobsBackend(self.tmp.name, jobs=jobs),
                                   fleet=fleet_document, **seams)

    def cost(self, usd, at, source="run", **columns):
        self.connection.execute(
            "INSERT INTO cost (timestamp, usd, source, build, pass, window_minutes, used_percent)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)", (at, usd, source, columns.get("build"), columns.get("pass_"),
                                              columns.get("window_minutes"), columns.get("used_percent")))
        self.connection.commit()


class TheSpend(TodayCase):
    def test_spend_is_the_last_24_hours_and_seven_daily_windows_of_spent_cost(self):
        self.cost(1.5, ago(hours=1))
        self.cost(0.25, ago(hours=23).replace("+00:00", "Z"), source="bound")
        self.cost(2.0, ago(hours=36))
        self.cost(9.0, ago(hours=1), source="reserved")  # held, not spent
        self.cost(4.0, ago(days=8))  # before the week
        self.cost(None, ago(hours=2), source="meter", window_minutes=300, used_percent=40.0)
        spend = self.today()["spend"]
        self.assertEqual(spend, {"day": 1.75, "week": 3.75, "days": [0.0, 0.0, 0.0, 0.0, 0.0, 2.0, 1.75], "error": ""})

    def test_a_cost_read_that_failed_is_its_reason_never_zero(self):
        with mock.patch.object(reads, "spent_since", side_effect=sqlite3.OperationalError("database is locked")):
            self.assertEqual(self.today()["spend"], {"error": "database is locked"})


class TheSpendLine(ReaderCase):
    def test_the_spend_line_shows_the_day_the_week_and_a_bar_per_day(self):
        self.doc["spend"] = {"day": 1.75, "week": 3.75, "days": [0, 0, 0, 0, 0, 2.0, 1.75], "error": ""}
        out = self.run_page("R.spend = ELS.spend.html;")
        spend = out["R"]["spend"]
        self.assertIn("24h <b>$1.75</b> · 7 days <b>$3.75</b>", spend)
        self.assertIn('aria-label="Spent per day, oldest first: $0.00, $0.00, $0.00, $0.00, $0.00, $2.00, $1.75"', spend)
        self.assertEqual(spend.count("<rect "), 7)
        self.assertIn('href="/metrics"', spend)
        off = self.run_page("R.spend = ELS.spend.html;", before="window.SHELL_PAGES = { Today: '/today' };\n")["R"]["spend"]
        self.assertIn("24h <b>$1.75</b>", off)
        self.assertNotIn("Metrics", off, "sd:16362: Metrics is off, so nothing links it")

    def test_a_spend_read_that_failed_says_so(self):
        self.doc["spend"] = {"error": "database is locked"}
        out = self.run_page("R.spend = ELS.spend.html;")
        self.assertIn("Spend not read: database is locked", out["R"]["spend"])
        self.assertNotIn("$0.00", out["R"]["spend"])


class TheBuilders(TodayCase):
    """sd:6003: each open build run (`sd_db.build`) with its items, stage, start, ETA from past runs and cost so far."""

    def setUp(self):
        super().setUp()
        self.repo_path = self.repo("/repos/pack")

    def run_row(self, ident, *, titles=("Build me",), created, step="building", beat=None, outcome=None, released=None):
        lead = None
        for title in titles:
            item = self.item(title, kind="task", repo=self.repo_path)
            build = self.build(item, status="running", parent=lead)
            self.connection.execute("UPDATE build SET scope = 'build' WHERE id = ?", (build,))
            lead = lead or build
        self.connection.execute(
            "INSERT INTO runner_run (id, build, run, repo, branch, owner, work_path, retained_path, created_at,"
            " updated_at, step, heartbeat_at, model, outcome, released_at)"
            " VALUES (?, ?, 1, ?, 'build/sd-1', 'fixture', '/wt', '/wt', ?, ?, ?, ?, 'opus', ?, ?)",
            (ident, lead, self.repo_path, created, created, step, beat, outcome, released))
        self.connection.commit()

    def done(self, ident, minutes):
        self.run_row(ident, created=ago(days=1, minutes=minutes), step="cleaning", outcome="done", released=ago(days=1))

    def test_an_open_run_shows_its_items_stage_start_eta_and_cost(self):
        for n, minutes in enumerate((40, 50, 60)):
            self.done(f"past{n}", minutes)
        self.run_row("live", titles=("Port the page", "Fix the link"), created=ago(minutes=30), step="reviewing",
                     beat=ago(seconds=20))
        self.cost(0.42, ago(minutes=5), pass_="live")
        self.cost(3.0, ago(minutes=5), pass_="past0")
        found = self.today()["builders"]
        self.assertEqual(found["error"], "")
        [row] = found["rows"]
        self.assertEqual([it["title"] for it in row["items"]], ["Port the page", "Fix the link"])
        self.assertEqual((row["run"], row["repo"], row["stage"], row["step"], row["state"]),
                         ("live", "pack", "review", "reviewing", "running"))
        self.assertEqual((row["started"], row["elapsed"]), ("2026-09-06T11:30:00Z", "30m"))
        self.assertEqual((row["eta"], row["eta_why"]), ("2026-09-06T12:20:00Z", "median of the last 3 done runs"))
        self.assertEqual(row["usd"], 0.42)

    def test_each_item_names_its_build_for_show_build(self):
        # sd:6714: a live item's Details shows its builder; Show build names the member's build.
        self.run_row("live", titles=("Port the page", "Fix the link"), created=ago(minutes=5), beat=ago(seconds=5))
        [row] = self.today()["builders"]["rows"]
        members = self.connection.execute("SELECT id, item FROM build WHERE scope = 'build' ORDER BY id").fetchall()
        self.assertEqual([(it["item"], it["build"]) for it in row["items"]], [(m["item"], m["id"]) for m in members])

    def test_with_fewer_than_three_past_runs_the_eta_says_why_it_is_not_known(self):
        self.done("past0", 40)
        self.run_row("live", created=ago(minutes=5), beat=ago(seconds=5))
        [row] = self.today()["builders"]["rows"]
        self.assertEqual((row["stage"], row["eta"], row["eta_why"]), ("building", None, "1 done run so far; an ETA needs 3"))

    def test_state_comes_from_the_run_row_never_a_quiet_stream(self):
        self.run_row("quiet", created=ago(minutes=40), step="building", beat=ago(minutes=10))
        self.run_row("lane", created=ago(minutes=40), step="enqueued", beat=ago(minutes=10))
        self.run_row("held", created=ago(minutes=40), step="fixing", beat=ago(seconds=5), outcome="blocked")
        rows = {row["run"]: row for row in self.today()["builders"]["rows"]}
        self.assertEqual({run: (row["stage"], row["state"]) for run, row in rows.items()},
                         {"quiet": ("building", "stalled"), "lane": ("lane", "running"), "held": ("building", "blocked")})
        self.assertEqual(rows["quiet"]["quiet"], 600)

    def test_a_beat_stamped_far_ahead_reads_stalled_and_a_small_lead_running(self):
        """sd:7986: a satellite clock far ahead gave a negative quiet that read running; `build._lead_age` rules."""
        self.run_row("ahead", created=ago(minutes=40), beat=ago(seconds=-601))
        self.run_row("skew", created=ago(minutes=40), beat=ago(seconds=-60))
        rows = {row["run"]: row for row in self.today()["builders"]["rows"]}
        self.assertEqual({run: (row["state"], row["quiet"]) for run, row in rows.items()},
                         {"ahead": ("stalled", None), "skew": ("running", 0)})

    def test_a_teammate_run_shows_its_items_worktree_and_budget_as_its_eta(self):
        """pack sd:7221: a lead's in-session builder is a builder row too; its ETA is its start plus the budget."""
        from sd_db import teammate

        first = self.item("Port the page", kind="task", repo=self.repo_path, status="in_progress")
        second = self.item("Fix the link", kind="task", repo=self.repo_path, status="in_progress")
        run = teammate.start(self.connection, [first, second], worktree="/w/pack-7221", branch="feat/x",
                             budget_minutes=60, owner="lead")
        self.connection.execute("UPDATE runner_run SET created_at = ?, heartbeat_at = ? WHERE id = ?",
                                (ago(minutes=30), ago(minutes=12), run["id"]))
        self.connection.commit()
        [row] = self.today()["builders"]["rows"]
        self.assertEqual((row["run"], row["teammate"], row["repo"], [it["item"] for it in row["items"]], row["stage"],
                          row["state"], row["worktree"], row["branch"]),
                         (run["id"], True, "pack", [first, second], "building", "running", "/w/pack-7221", "feat/x"))
        self.assertEqual((row["started"], row["eta"], row["eta_why"], row["quiet"]),
                         ("2026-09-06T11:30:00Z", "2026-09-06T12:30:00Z", "its lead's 60 min budget", 720))
        self.connection.execute("UPDATE runner_run SET created_at = ? WHERE id = ?", (ago(minutes=61), run["id"]))
        self.connection.commit()
        self.assertEqual(self.today()["builders"]["rows"][0]["state"], "stalled")
        self.connection.execute("UPDATE runner_run SET created_at = ?, heartbeat_at = ? WHERE id = ?",
                                (ago(minutes=91), ago(minutes=91), run["id"]))
        self.connection.commit()
        row = self.today()["builders"]["rows"][0]
        self.assertEqual(row["state"], "stalled")
        self.assertIn("overdue: no beat for 91 min", row["eta_why"])

    def test_a_build_read_that_failed_is_its_reason_never_no_builders(self):
        from sd_db import build

        with patch_family(build, "open_runs", side_effect=sqlite3.OperationalError("no such column: step")):
            self.assertEqual(self.today()["builders"], {"rows": [], "error": "no such column: step"})


class TheRunsOfTheDay(TodayCase):
    """sd:16445: each builder run that ended since a day before the read, a bundle as its lead's one run, for the day ring."""

    def setUp(self):
        super().setUp()
        self.repo_path = self.repo("/repos/pack")

    def run_of(self, *statuses, scope="build", started="2026-09-06T09:00:00Z", ended="2026-09-06T11:00:00Z"):
        """A bundle, one build a status, the lead first: its build ids and its items."""
        builds: list[int] = []
        items: list[int] = []
        for status in statuses:
            items.append(self.item("Build me", kind="task", repo=self.repo_path))
            builds.append(self.build(items[-1], status=status, parent=builds[0] if builds else None))
            self.connection.execute("UPDATE build SET scope = ?, started = ?, ended = ? WHERE id = ?",
                                    (scope, started, None if status == "running" else ended, builds[-1]))
        if started:
            self.ran(builds[0], started, None if statuses[0] == "running" else ended, outcome=statuses[0])
        self.connection.commit()
        return builds, items

    def ran(self, lead, created, released, *, outcome="done", step="cleaning", beat=None, start_step="claimed"):
        """The next run of a bundle's lead, its id `r<build>-<number>`; each build of the bundle was in it."""
        number = self.connection.execute("SELECT count(*) + 1 FROM runner_run WHERE build = ?", (lead,)).fetchone()[0]
        self.connection.execute(
            "INSERT INTO runner_run (id, build, run, repo, branch, owner, work_path, retained_path, created_at, updated_at,"
            " step, start_step, heartbeat_at, outcome, released_at) VALUES (?, ?, ?, ?, 'build/sd-1', 'fixture', '/wt', '/wt', ?, ?, ?, ?, ?, ?, ?)",
            (f"r{lead}-{number}", lead, number, self.repo_path, created, created, step, start_step, beat, outcome if released else None, released))
        self.connection.execute("UPDATE build SET run_count = ? WHERE id = ? OR parent = ?", (number, lead, lead))
        self.connection.commit()

    def claim(self, lead, status, started=None, ended=None):
        """What a requeue and its next claim leave on the build row: the earlier start and end are gone from it."""
        self.connection.execute("UPDATE build SET status = ?, started = ?, ended = ? WHERE id = ?", (status, started, ended, lead))
        self.connection.commit()

    def spans(self):
        """Each run as its id, its kind and its start and end hour."""
        found = self.today()["runs_day"]
        self.assertEqual(found["error"], "")
        return [(row.get("run"), row["kind"], row["started"][11:16], row["ended"][11:16]) for row in found["rows"]]

    def landed(self, item, at):
        note = self.note(item, "Code delivery https://github.com/example/pack/pull/7 at 0123456789abcdef", kind="comment")
        self.connection.execute("UPDATE note SET timestamp = ? WHERE id = ?", (at, note))
        self.connection.commit()

    def kinds(self):
        found = self.today()["runs_day"]
        self.assertEqual(found["error"], "")
        return {row["build"]: (row["kind"], row["items"]) for row in found["rows"]}

    def test_an_ended_run_carries_its_start_its_end_and_how_it_ended(self):
        [landed], [item] = self.run_of("done")
        self.landed(item, ago(minutes=30))
        [again], [older] = self.run_of("done")
        self.landed(older, ago(hours=5))  # an earlier build of the item landed, not this one
        ended = {status: self.run_of(status) for status in ("failed", "blocked", "cancelled")}
        self.run_of("running")
        self.assertEqual(self.kinds(), {landed: ("landed", [item]), again: ("ended", [older]),
                                        **{build: (status, items) for status, ([build], items) in ended.items()}})
        row = self.today()["runs_day"]["rows"][0]
        self.assertEqual((row["repo"], row["teammate"], row["started"], row["ended"]),
                         ("pack", False, "2026-09-06T09:00:00Z", "2026-09-06T11:00:00Z"))

    def test_a_bundle_is_its_leads_one_run(self):
        [lead, *_], [first, second, left] = self.run_of("done", "done", "cancelled")
        self.landed(second, ago(minutes=30))
        self.run_of("running", "cancelled")  # a member left; its run goes on, and Today's builders hold it
        self.assertEqual(self.kinds(), {lead: ("landed", [first, second])}, f"sd:{left} left the bundle")

    def test_a_run_that_skipped_its_lead_is_what_it_delivered(self):
        """Review of sd:16445: no commit cited the lead, so its build ended cancelled or blocked beside a delivered member."""
        [cancelled, _], [_, first] = self.run_of("cancelled", "done")
        [blocked, _], [_, second] = self.run_of("blocked", "done")
        self.landed(second, ago(minutes=30))
        self.assertEqual(self.kinds(), {cancelled: ("ended", [first]), blocked: ("landed", [second])})

    def test_a_requeued_build_keeps_its_earlier_run(self):
        """Review of sd:16445: a requeue clears the build's start and end, and the next claim writes its own."""
        [lead], [item] = self.run_of("blocked", started="2026-09-06T06:00:00Z", ended="2026-09-06T07:00:00Z")
        first = (f"r{lead}-1", "blocked", "06:00", "07:00")
        self.claim(lead, "queued")
        self.assertEqual(self.spans(), [first], "queued again")
        self.claim(lead, "running", "2026-09-06T08:00:00Z")
        self.ran(lead, "2026-09-06T08:00:00Z", None)
        self.assertEqual(self.spans(), [first], "running again")
        self.assertEqual([row["run"] for row in self.today()["builders"]["rows"]], [f"r{lead}-2"])
        self.claim(lead, "done", "2026-09-06T08:00:00Z", "2026-09-06T09:00:00Z")
        self.landed(item, ago(minutes=30))
        self.assertEqual(self.spans(), [first, (f"r{lead}-2", "landed", "08:00", "09:00")], "the merge is the second run's")

    def test_a_drop_leaves_the_run_as_it_ended(self):
        """sd:16469: Drop cancels each build of an ended bundle at its own time; the run blocked hours before it."""
        from sd_db import build

        for status, outcome, step, kind in (("blocked", "blocked", "reviewing", "blocked"), ("done", "lane_failed", "enqueued", "ended")):
            with self.subTest(outcome=outcome):
                [lead, _], items = self.run_of(status, status, started="2026-09-06T06:00:00Z", ended="2026-09-06T07:00:00Z")
                self.connection.execute("UPDATE runner_run SET outcome = ?, step = ?, detail = 'why' WHERE build = ?", (outcome, step, lead))
                self.connection.commit()
                ran = (f"r{lead}-1", kind, "06:00", "07:00")
                self.assertEqual(self.spans()[-1], ran)
                self.connection.execute("UPDATE build SET status = 'cancelled', ended = '2026-09-06T11:00:00Z', result = ? "
                                        "WHERE id = ? OR parent = ?", (f"{build.ALONE}operator: {build.DROPPED}r{lead}-1", lead, lead))
                self.connection.commit()
                self.assertEqual(self.spans()[-1], ran, "after the Drop")
                self.assertEqual(self.kinds()[lead], (kind, items))

    def test_a_run_cancelled_as_it_ran_stays_cancelled(self):
        """The run's own cancel writes its detail on the build, whatever outcome the run had by then."""
        [lead], [item] = self.run_of("cancelled")
        self.connection.execute("UPDATE runner_run SET outcome = 'interrupted', detail = 'cancelled by operator'")
        self.connection.execute("UPDATE build SET result = 'cancelled by operator'")
        self.connection.commit()
        self.assertEqual(self.kinds(), {lead: ("cancelled", [item])})

    def test_an_earlier_run_lands_only_what_it_delivered(self):
        """Review of sd:16445: a member the run skipped landed from a build of its own, inside the run's time."""
        [lead, _], [_, skipped] = self.run_of("done", "cancelled", started="2026-09-06T06:00:00Z", ended="2026-09-06T07:00:00Z")
        self.connection.execute("UPDATE runner_run SET outcome = 'lane_failed', step = 'enqueued' WHERE build = ?", (lead,))
        self.claim(lead, "queued")
        self.landed(skipped, ago(hours=5))
        first = (f"r{lead}-1", "ended", "06:00", "07:00")
        self.assertEqual(self.spans(), [first], "the lane failed it, and the bundle waits")
        self.claim(lead, "done", "2026-09-06T08:00:00Z", "2026-09-06T09:00:00Z")
        self.ran(lead, "2026-09-06T08:00:00Z", "2026-09-06T10:00:00Z")
        self.assertEqual(self.spans(), [first, (f"r{lead}-2", "ended", "08:00", "09:00")], "built again")
        # A run that skipped its lead and landed the member: the lead builds again, and the landing stays the run's.
        [again, kept], [_, delivered] = self.run_of("cancelled", "done", started="2026-09-06T06:00:00Z", ended="2026-09-06T07:00:00Z")
        self.connection.execute("UPDATE runner_run SET outcome = 'done' WHERE build = ?", (again,))
        self.connection.execute("UPDATE build SET result = ? WHERE id = ?", (f"build run r{again}-1 enqueued in the lane", kept))
        self.claim(again, "queued")
        self.landed(delivered, ago(hours=5))
        self.assertEqual(self.spans()[2:], [(f"r{again}-1", "landed", "06:00", "07:00")])

    def again(self, item, started, ended):
        """A later build of `item`, with its one run; None as `ended` leaves it running."""
        later = self.build(item, status="done" if ended else "running")
        self.connection.execute("UPDATE build SET scope = 'build', started = ?, ended = ? WHERE id = ?", (started, ended, later))
        self.ran(later, started, ended)
        return later

    def test_a_later_builds_merge_is_not_an_earlier_builds(self):
        """Review of sd:16445: an earlier build of the item ended, a later build of it merged, and both read landed."""
        early = {"started": "2026-09-06T06:00:00Z", "ended": "2026-09-06T07:00:00Z"}
        [first], [item] = self.run_of("done", **early)
        later = self.again(item, "2026-09-06T08:00:00Z", "2026-09-06T09:00:00Z")
        self.landed(item, "2026-09-06T09:30:00Z")
        # The later build is still open at its merge: it is no row yet, and the merge is its own all the same.
        [waits], [open_item] = self.run_of("done", **early)
        self.again(open_item, "2026-09-06T08:00:00Z", None)
        self.landed(open_item, "2026-09-06T09:30:00Z")
        # A merge before the later build started stays the earlier build's.
        [own], [kept] = self.run_of("done", **early)
        self.landed(kept, "2026-09-06T07:30:00Z")
        after = self.again(kept, "2026-09-06T08:00:00Z", "2026-09-06T09:00:00Z")
        self.assertEqual(self.kinds(), {first: ("ended", [item]), later: ("landed", [item]), waits: ("ended", [open_item]),
                                        own: ("landed", [kept]), after: ("ended", [kept])})

    def test_an_earlier_run_says_how_it_ended(self):
        [lead], _ = self.run_of("done", started="2026-09-06T01:00:00Z", ended="2026-09-06T09:00:00Z")
        self.connection.execute("DELETE FROM runner_run")
        # The lane failed it at 03:00; its builder's last beat was at 02:00.
        self.ran(lead, "2026-09-06T01:00:00Z", "2026-09-06T03:00:00Z", outcome="lane_failed", step="enqueued", beat="2026-09-06T02:00:00Z")
        self.ran(lead, "2026-09-06T04:00:00Z", "2026-09-06T05:00:00Z", outcome="interrupted", step="building")
        self.ran(lead, "2026-09-06T06:00:00Z", "2026-09-06T07:00:00Z", outcome="cancelled", step="building")
        self.claim(lead, "done", "2026-09-06T08:00:00Z", "2026-09-06T09:00:00Z")
        # Lost at a lane step, then resumed there: one builder run, and the open run is the one Today's builders hold.
        self.ran(lead, "2026-09-06T08:00:00Z", "2026-09-06T10:00:00Z", outcome="interrupted", step="checking")
        self.ran(lead, "2026-09-06T10:00:00Z", None, start_step="checking")
        self.assertEqual(self.spans(), [(f"r{lead}-1", "ended", "01:00", "02:00"), (f"r{lead}-2", "failed", "04:00", "05:00"),
                                        (f"r{lead}-3", "cancelled", "06:00", "07:00"), (f"r{lead}-5", "ended", "08:00", "09:00")])

    def test_only_builder_runs_of_the_last_day_are_listed(self):
        [mate], items = self.run_of("done", scope="teammate")
        self.run_of("done", scope="draft")
        self.run_of("done", started=ago(hours=30), ended=ago(hours=26))
        self.run_of("cancelled", started=None)  # cancelled in the queue: it never ran
        [late], more = self.run_of("done", started=ago(hours=30), ended=ago(hours=2))
        self.assertEqual(self.kinds(), {mate: ("ended", items), late: ("ended", more)})
        self.assertEqual([row["teammate"] for row in self.today()["runs_day"]["rows"]], [True, False])

    def test_a_read_that_failed_is_its_reason_never_no_run(self):
        with mock.patch("sd_db.activity_reads.recent_runs", side_effect=sqlite3.OperationalError("database is locked")):
            self.assertEqual(self.today()["runs_day"], {"rows": [], "error": "database is locked"})
        self.run_of("done", started="yesterday")
        self.assertIn("'yesterday'", self.today()["runs_day"]["error"], "a start that cannot be read is no run that never started")


BUILDER = {"run": "live", "repo": "pack", "items": [{"item": 7, "title": "Port the page"}], "step": "reviewing",
           "stage": "review", "model": "opus", "started": "2026-09-06T11:30:00Z", "elapsed": "30m",
           "eta": "2026-09-06T12:20:00Z", "eta_why": "median of the last 3 done runs", "state": "running", "quiet": 20,
           "usd": 0.42}


class TheQueues(TodayCase):
    def test_the_queues_are_sd_todays_ready_build_and_lane_rows(self):
        """Pack sd:6946: one Queues panel, read as `sd today` reads it."""
        from sd_db import create_item

        ready = create_item(self.connection, kind="task", title="Build me next", status="ready", priority=1)
        rows = self.today()["queues"]["rows"]
        self.assertIn(("ready", ready, "P1"), [(row["queue"], row["id"], row["detail"]) for row in rows])

    def test_the_queues_carry_what_sd_next_suggests_in_its_order(self):
        """Pack sd:7314: the Queue view's Suggested rows are `sd_db.today.suggested`: ready, planned, unscheduled."""
        from sd_db import create_item

        loose = create_item(self.connection, kind="task", title="Loose", priority=2)
        dated = create_item(self.connection, kind="task", title="Dated", due="2026-09-20")
        ready = create_item(self.connection, kind="task", title="Build me next", status="ready", priority=1)
        found = self.today()["queues"]["suggested"]
        self.assertEqual([(row["id"], row["why"]) for row in found if row["id"] in (loose, dated, ready)],
                         [(ready, "ready"), (dated, "planned"), (loose, "unscheduled")])

    def test_a_queues_read_that_failed_is_its_reason_never_empty(self):
        from sd_db import today

        with mock.patch.object(today, "queues", side_effect=sqlite3.OperationalError("database is locked")):
            self.assertEqual(self.today()["queues"], {"rows": [], "suggested": [], "error": "database is locked", "suggested_error": ""})
        # sd:15996: one failure of the two reads was the error of both, and the Running lamp said the lane was not read.
        with mock.patch.object(today, "suggested", side_effect=sqlite3.OperationalError("database is locked")):
            found = self.today()["queues"]
        self.assertEqual((found["error"], found["suggested"], found["suggested_error"]), ("", [], "database is locked"))


QUEUED = [{"queue": "ready", "id": 7, "repo": "~/repos/pack", "title": "Port the page", "status": "ready",
           "detail": "P1", "since": "2026-09-06T11:00:00Z"},
          {"queue": "build", "id": 8, "repo": "~/repos/system", "title": "Fix the job", "status": "blocked",
           "detail": "3 review rounds left blockers", "since": "2026-09-06T10:00:00Z"},
          {"queue": "lane", "id": 9, "repo": "~/repos/pack", "title": "Land it", "status": "pending",
           "detail": "-", "since": "2026-09-06T11:30:00Z", "place": 2}]


class RowDetails(ReaderCase):
    """sd:6714: a plain click on a Queue view row (a live item, a build run) or a day-track mark draws its Details, as a
    Needs you row's does; the item link still opens a new tab on a modifier click. Pack sd:7234 folded In motion into Queue."""

    SESSION = {"item": 7, "title": "Port the page", "status": "in_progress", "kind": "lane", "session": "Lane queue",
               "started": "2026-09-06T11:30:00Z", "elapsed": "30m", "seconds": 1800, "via": "lane entry", "verified": True,
               "revision": "rev7", "item_kind": "task", "lane": "pack: next, position 2"}

    def setUp(self):
        super().setUp()
        self.doc["active"] = {"rows": [self.SESSION], "sources": {}, "error": ""}
        self.doc["builders"] = {"rows": [{**BUILDER, "items": [{"item": 7, "title": "Port the page", "build": 41}]}], "error": ""}
        self.doc["track"] = {"since": "2026-09-05T12:00:00Z", "until": NOW, "landed": [{"at": "2026-09-06T10:00:00Z", "id": "item:5", "item": 5, "what": "sd:5 Ship it"}],
                             "jobs": [{"at": "2026-09-06T09:00:00Z", "id": "job:gone:3", "what": "gone failed"}], "briefs": [],
                             "live": [{"at": "2026-09-06T11:30:00Z", "id": "session:7:0", "item": 7, "what": "sd:7 Lane queue"}],
                             "key": {"landed": 1, "landing": 0, "due_week": 0, "blocked": 0}}

    CLICK = ("ELS['%s'].listeners.click[0]({ prevented: false, preventDefault() { this.prevented = true; R.prevented = true; },"
             " target: { closest: s => s === '%s' ? { dataset: { id: '%s' } } : s === 'a' ? %s : null } });")

    def click(self, table, sel, ident, link="null"):
        return self.CLICK % (table, sel, ident, link)

    def test_a_live_row_shows_the_item_its_sessions_lane_and_builder(self):
        out = self.run_page(self.click("queue", "tr[data-id]", "live:7", "{ href: '/tasks?row=7' }")
                            + " R.details = ELS.details.html; R.row = location.search;"
                            " R.cmds = REG.filter(c => c.on === 'live item').map(c => [c.id, C.offWhy(c, C.get('live:7'))]);")
        details = out["R"]["details"]
        self.assertTrue(out["R"]["prevented"], "a plain click on the item link selects instead of leaving the page")
        self.assertEqual(out["R"]["row"], "?row=live%3A7")
        for text in ("Port the page", "Lane queue", "lane entry", "30m", "pack: next, position 2", "<b>review</b>", "#41"):
            self.assertIn(text, details)
        self.assertEqual(dict(out["R"]["cmds"]), {"today.live.open": "", "today.live.build": "", "live item.fix": ""})

    def test_a_modifier_click_on_the_item_link_leaves_it_to_the_browser(self):
        click = self.click("queue", "tr[data-id]", "live:7", "{ href: '/tasks?row=7' }").replace("prevented: false,", "metaKey: true,")
        out = self.run_page("R.before = ELS.details.html;" + click + " R.after = ELS.details.html;")
        self.assertNotIn("prevented", out["R"])
        self.assertEqual(out["R"]["before"], out["R"]["after"])

    def test_a_builder_row_and_each_day_track_mark_show_their_details(self):
        out = self.run_page(self.click("queue", "tr[data-id]", "run:live") + " R.builder = ELS.details.html;"
                            + self.click("track-rows", "tr[data-id]", "landed:5") + " R.landed = ELS.details.html;"
                            + self.click("track-plot", "[data-id]", "job:gone:3") + " R.gone = ELS.details.html;"
                            + self.click("track-plot", "[data-id]", "live:7") + " R.live = ELS.details.html;"
                            + self.click("track-rows", "tr[data-id]", "job:nightly-sync:7") + " R.job = ELS.details.html; R.sel = selected();")
        self.assertIn("Port the page", out["R"]["builder"])
        self.assertIn("median of the last 3 done runs", out["R"]["builder"])
        self.assertIn("sd:5 Ship it", out["R"]["landed"])
        self.assertIn("no longer on Needs you", out["R"]["gone"])
        self.assertIn("pack: next, position 2", out["R"]["live"])
        self.assertIn("nightly-sync failed with exit 7", out["R"]["job"])
        self.assertEqual(out["R"]["sel"], ["job:nightly-sync:7"])

    def test_a_teammate_row_shows_its_worktree_in_its_details(self):
        self.doc["builders"]["rows"].append({**BUILDER, "run": "team", "teammate": True, "worktree": "/w/pack-7221",
                                             "eta_why": "its lead's 60 min budget"})
        out = self.run_page(self.click("queue", "tr[data-id]", "run:team") + " R.details = ELS.details.html;")
        for text in ("Teammate run · running", "<dt>Worktree</dt><dd>/w/pack-7221</dd>", "its lead&#39;s 60 min budget"):
            self.assertIn(text, out["R"]["details"])

    def test_the_address_keeps_a_live_selection(self):
        out = self.run_page("R.details = ELS.details.html; R.row = location.search;", search="?row=live%3A7")
        self.assertIn("pack: next, position 2", out["R"]["details"])
        self.assertEqual(out["R"]["row"], "?row=live%3A7")

    def test_the_timeline_popups_show_the_display_zone(self):
        """sd:11406: a mark's popup and Details said UTC; they show the zone display.timezone names."""
        self.doc["zone"] = {"name": "Pacific/Honolulu", "error": ""}
        out = self.run_page("refresh(); await flush(); R.plot = ELS['track-plot'].html;"
                            + self.click("track-plot", "[data-id]", "job:gone:3") + " R.gone = ELS.details.html;")
        self.assertIn("<title>00:00 HST · sd:5 Ship it</title>", out["R"]["plot"])
        self.assertNotIn("UTC", out["R"]["plot"])
        self.assertIn("23:00 HST", out["R"]["gone"])

    def test_the_axis_ticks_use_the_display_zone(self):
        """sd:11509: the popups took display.timezone but the axis kept the
        browser's zone, so 00:00 on the axis was not 00:00 in the popups."""
        # A half-hour zone, so no browser zone a test machine runs in shares its ticks:
        # 18:30 UTC is midnight in Kolkata, and the 00:00 tick sits on this mark.
        self.doc["zone"] = {"name": "Asia/Kolkata", "error": ""}
        self.doc["track"]["landed"] = [{"at": "2026-09-05T18:30:00Z", "id": "item:5", "item": 5, "what": "sd:5 Ship it"}]
        for search, label in (("", "00:00"), ("?range=7d", "Sun 6")):
            out = self.run_page("refresh(); await flush(); R.plot = ELS['track-plot'].html;", search=search)
            plot = out["R"]["plot"]
            at = re.search(r'<line class="land" x1="([0-9.]+)"', plot).group(1)
            self.assertIn(f'<text class="axis" x="{at}" y=', plot, search)
            self.assertRegex(plot, rf'<text class="axis" x="{re.escape(at)}"[^>]*>{label}</text>', search)

class DisplayZone(TodayCase):
    """sd:11406: the document's `zone` is the setting row's zone, checked; a row that names none is an error."""

    def test_unset_is_the_browser_zone_and_a_bad_row_says_why(self):
        from sd_db import writes

        self.assertEqual(self.today()["zone"], {"name": None, "error": ""})
        writes.set_setting(self.connection, "display.timezone", "Pacific/Honolulu")
        self.assertEqual(self.today()["zone"], {"name": "Pacific/Honolulu", "error": ""})
        writes.set_setting(self.connection, "display.timezone", "Mars/Olympus", before="Pacific/Honolulu")
        self.assertEqual(self.today()["zone"]["name"], None)
        self.assertIn("names no time zone", self.today()["zone"]["error"])


SHA = "a" * 40


class LiveFacts(TodayCase):
    """sd:6714: each live session row carries what its Details and Fix need: the item's revision and kind, and its
    place in a lane."""

    def test_a_session_row_carries_its_items_revision_kind_and_lane_place(self):
        moving, idle = self.item("Port the page", kind="task"), self.item("Read the docs")
        rows = [{"item": moving, "title": "Port the page", "status": "in_progress", "kind": "lane", "session": "Lane queue",
                 "started": NOW, "elapsed": "5m", "seconds": 300, "via": "lane entry", "verified": True},
                {"item": idle, "title": "Read the docs", "status": "in_progress", "kind": "worktree", "session": "wt",
                 "started": NOW, "elapsed": "5m", "seconds": 300, "via": "-C /wt", "verified": True}]
        nxt = {"item": moving, "title": "Port the page", "state": "next", "position": 2, "held": False}
        with mock.patch("sd_dashboard.active_sessions.document", return_value={"rows": rows, "sources": {}, "error": ""}):
            found = self.today(lanes=queue(lane("pack", rows=[nxt])))["active"]["rows"]
        self.assertEqual([(r["item"], r["item_kind"], r["lane"]) for r in found],
                         [(moving, "task", "pack: next, position 2"), (idle, "task", "")])
        self.assertEqual([r["revision"] for r in found], [reads.revisions(self.connection, [moving])[moving],
                                                         reads.revisions(self.connection, [idle])[idle]])


class TheDigest(TodayCase):
    """sd:6002: Since yesterday, the overnight card (grill Q32): merged per repo, failed with why and fix, questions."""

    def merged(self, title, repo, pr):
        item = self.item(title, kind="task", repo=self.repo(f"/repos/{repo}"))
        self.note(item, f"Code delivery https://example.test/{repo}/pull/{pr} at {SHA}", kind="comment")
        return item

    def test_the_digest_groups_merges_by_repo_and_lists_failures_and_questions(self):
        one = self.merged("Port the page", "pack", 12)
        two = self.merged("Fix the link", "pack", 13)
        three = self.merged("Pin the gate", "system", 7)
        asks = self.item("Pick a colour", repo=self.repo("/repos/pack"))
        self.note(asks, "Which colour?\nOption: red\nOption: blue", kind="question")
        digest = self.today(jobs=[("backup", "failed", 1, None)], lanes=queue(lane(rows=[blocked(5)])))["digest"]
        self.assertEqual(digest["error"], "")
        self.assertEqual(digest["merged"], [{"repo": "pack", "n": 2, "titles": ["Fix the link", "Port the page"]},
                                            {"repo": "system", "n": 1, "titles": ["Pin the gate"]}])
        self.assertEqual(digest["more"], 0)
        self.assertEqual([(pr["item"], pr["repo"], pr["pr"]) for pr in digest["prs"]],
                         [(three, "system", 7), (two, "pack", 13), (one, "pack", 12)])
        self.assertEqual([(row["what"], row["fix"]) for row in digest["failed"]],
                         [("backup failed with exit 1", "Retry it from Today, or run: launchctl kickstart fixture/backup"),
                          ("system sd:5 blocked at prepare", "Retry it in Needs you or on Queue")])
        self.assertTrue(all(row["why"] for row in digest["failed"]))
        self.assertEqual(digest["failed"][1]["why"], "lane: sd-check: a suite failed")
        self.assertEqual(digest["questions"], 1)

    def test_more_repos_than_the_card_holds_are_counted(self):
        for n in range(7):
            self.merged(f"Item {n}", f"repo{n}", n + 1)
        digest = self.today()["digest"]
        self.assertEqual((len(digest["merged"]), digest["more"], len(digest["prs"])), (5, 2, 7))

    def test_a_read_that_failed_is_its_reason_never_a_quiet_night(self):
        from sd_db import today

        with mock.patch.object(today, "decisions", side_effect=sqlite3.OperationalError("database is locked")):
            self.assertEqual(self.today()["digest"], {"error": "database is locked"})


    def test_a_job_or_lane_read_that_failed_makes_the_failures_unknown(self):
        """sd:6259: a failed job or lane read listed no failures, and the card said a quiet night."""
        self.assertEqual(self.today(lanes=queue())["digest"]["unknown"], "")

        def down(connection, now):
            raise OSError("lane store unreadable")

        with mock.patch.object(now_screen, "_jobs", side_effect=OSError("launchctl did not answer")):
            digest = self.today(lanes=down)["digest"]
        self.assertEqual(digest["error"], "")
        self.assertEqual(digest["unknown"], "jobs: launchctl did not answer; lane: lane store unreadable")

    def test_a_lane_one_repo_could_not_list_is_unknown_too(self):
        def partial(connection, now):
            return {**queue()(connection, now), "problems": [{"repo": "/repos/pack", "error": "lane.json unreadable"}]}

        self.assertEqual(self.today(lanes=partial)["digest"]["unknown"], "lane pack: lane.json unreadable")

DIGEST = {"merged": [{"repo": "pack", "n": 2, "titles": ["Fix the link", "Port the page"]}], "more": 1,
          "prs": [{"item": 7, "title": "Fix the link", "repo": "pack", "pr": 13}],
          "failed": [{"what": "backup failed with exit 1", "why": "the disk was full",
                      "fix": "Retry it from Today, or run: launchctl kickstart fixture/backup"}], "questions": 2, "error": ""}


class TheDigestCard(ReaderCase):
    def test_the_card_shows_merged_lines_failures_and_questions_with_the_prs_folded(self):
        self.doc["digest"] = DIGEST
        card = self.run_page("R.digest = ELS.digest.html;")["R"]["digest"]
        self.assertIn("<b>pack</b>: 2 merged · Fix the link, Port the page", card)
        self.assertIn("and 1 more repo", card)
        self.assertIn("<details><summary>1 merged item</summary>", card)
        self.assertIn("#7 Fix the link</a> · pack · PR #13", card)
        self.assertIn("backup failed with exit 1</b> · the disk was full · Retry it from Today, or run: launchctl kickstart fixture/backup", card)
        self.assertIn('<a href="/decide?area=all">2 questions wait</a>', card)

    def test_off_the_digest_and_the_foot_link_no_decide(self):
        """sd:16357: with the Decide plugin off the card says how many questions wait and links nothing."""
        self.doc["digest"] = DIGEST
        out = self.run_page("R.digest = ELS.digest.html; R.gone = ELS['foot-decide'].gone;",
                            before="document.getElementById('foot-decide').remove = function () { this.gone = true; };\nwindow.SHELL_PAGES = { Today: '/today' };\n")["R"]
        self.assertIn("<li>2 questions wait</li>", out["digest"])
        self.assertNotIn("/decide", out["digest"])
        self.assertTrue(out["gone"])
        page = (Path(now_screen.__file__).parent / "v2" / "today.html").read_text(encoding="utf-8")
        [foot] = re.findall(r'<p class="foot" id="foot">.*?</p>', page)
        self.assertNotIn("ecide", re.sub(r'<span id="foot-decide">.*?</span>', "", foot))

    def test_a_quiet_night_says_so_and_a_failed_read_says_why(self):
        self.doc["digest"] = {"merged": [], "more": 0, "prs": [], "failed": [], "questions": 0, "error": ""}
        quiet = self.run_page("R.digest = ELS.digest.html;")["R"]["digest"]
        self.assertIn("Nothing merged, failed or waiting since yesterday.", quiet)
        self.doc["digest"] = {"error": "database is locked"}
        failed = self.run_page("R.digest = ELS.digest.html;")["R"]["digest"]
        self.assertIn("The digest was not read: database is locked. Read again tries again.", failed)

    def test_unknown_failures_are_said_never_a_quiet_night(self):
        """sd:6259: a job or lane read that failed leaves the failures unknown."""
        self.doc["digest"] = {"merged": [], "more": 0, "prs": [], "failed": [], "questions": 0, "error": "",
                              "unknown": "jobs: launchctl did not answer"}
        card = self.run_page("R.digest = ELS.digest.html;")["R"]["digest"]
        self.assertNotIn("Nothing merged", card)
        self.assertIn("Failed jobs and blocked lane entries unknown: jobs: launchctl did not answer", card)
