"""Today's Working now (sd:3466): each open item's live sessions, when each started and how long it has run.

The join is `active_sessions.document`: lane entries and Fix's launch notes from the database, live herdr agents, and
the fleet's worktrees and `sd-*` processes. Every source is a seam here; nothing runs the real herdr or `ps`.
"""

import json
import os
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import test_v2_queue
import test_v2_today_reader
from fleet_support import FleetCase
from sd_dashboard import active_sessions, fix_session, fleet, now_screen
from support import NOW, ScreenCase
from test_now_screen import JobsBackend, fleet_document


def ARABIC(number):
    """`number` in Arabic-Indic digits: `str.isdigit` and `int` take them, an item number does not."""
    return str(number).translate(str.maketrans("0123456789", "\u0660\u0661\u0662\u0663\u0664\u0665\u0666\u0667\u0668\u0669"))


def lane(connection, item, *, worktree, status="running", started="2026-09-06T11:00:00Z",
         enqueued="2026-09-06T10:30:00Z", step="prepare", host="hub", entry=None, held=False):
    body = {"id": entry or f"e{item}", "item": item, "worktree": worktree, "branch": f"b{item}", "status": status,
            "enqueued_at": enqueued, "repository": "example/project", "held": held}
    if status == "running":
        body.update(started_at=started, step=step, holder={"host": host, "pid": 1, "token": "t"})
    connection.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                       (f"lane:v1:example/project:{body['id']}", NOW, json.dumps(body)))
    connection.commit()


def tree(path, branch, *, created="2026-09-06T09:00:00Z", live=True):
    return {"repo": "project", "name": Path(path).name, "path": path, "branch": branch, "live": live,
            "state": "live" if live else "abandoned", "created": created}


def sessions(trees=(), procs=()):
    return {"root": "/repos", "rootExists": True, "worktrees": list(trees), "processes": list(procs),
            "processes_error": "", "processes_truncated": False}


def agent(pane, cwd, status="working"):
    return {"agent": "claude", "pane_id": pane, "cwd": cwd, "foreground_cwd": cwd, "agent_status": status}


class Join(ScreenCase):

    def setUp(self):
        super().setUp()
        self.wt = os.path.realpath(self.tmp.name) + "/wt"

    def read(self, *, fleet_doc=None, fleet_error="", herdr=list):
        return active_sessions.document(self.connection, now=NOW, sessions=fleet_doc or sessions(),
                                        sessions_error=fleet_error, herdr=herdr)

    def launch(self, item, pane, when):
        body = fix_session.NOTE.format(session="builder", item=item, pane=pane, where="~/repos/project")
        note = self.note(item, body, kind="comment")
        self.connection.execute("UPDATE note SET timestamp = ? WHERE id = ?", (when, note))
        self.connection.commit()

    def test_a_running_lane_entry_ties_its_worktree_and_a_process_to_its_item(self):
        item = self.item("lane work", status="in_progress")
        lane(self.connection, item, worktree=f"{self.wt}/a")
        found = self.read(fleet_doc=sessions(
            [tree(f"{self.wt}/a", "unrelated-branch")],
            [{"pid": "77", "elapsed": "05:00", "command": f"/pack/bin/sd-ship -C {self.wt}/a prepare"}]))
        self.assertEqual({key: "" for key in ("fleet", "lane", "launch", "herdr", "builds")}, found["sources"])
        rows = [(row["item"], row["kind"], row["started"], row["elapsed"]) for row in found["rows"]]
        self.assertEqual([(item, "worktree", "2026-09-06T09:00:00Z", "3h 0m"),
                          (item, "lane", "2026-09-06T11:00:00Z", "1h 0m"),
                          (item, "process", "2026-09-06T11:55:00Z", "5m")], rows)
        self.assertTrue(all(row["title"] == "lane work" for row in found["rows"]))
        self.assertIn("lane entry", found["rows"][0]["via"])
        self.assertEqual(f"-C {self.wt}/a", found["rows"][2]["via"])
        self.assertEqual("Lane prepare on hub", found["rows"][1]["session"])

    def test_each_row_carries_its_items_repo(self):
        # pack sd:7222: In motion groups its rows by repo, read from the item already read here; none is None.
        item = self.item("repo work", status="in_progress", repo=self.repo("/repos/alpha"))
        bare = self.item("no repo work", status="in_progress")
        lane(self.connection, item, worktree=f"{self.wt}/a")
        lane(self.connection, bare, worktree=f"{self.wt}/b")
        found = self.read()
        self.assertEqual({(item, "/repos/alpha"), (bare, None)}, {(row["item"], row["repo"]) for row in found["rows"]})

    def test_a_branch_number_ties_a_worktree_and_an_item_flag_ties_a_process(self):
        branch_item = self.item("by branch")
        flag_item = self.item("by flag")
        found = self.read(fleet_doc=sessions(
            [tree(f"{self.wt}/b", f"sessions-view-{branch_item}"), tree(f"{self.wt}/c", "no-number-here")],
            [{"pid": "8", "elapsed": "1-00:00:00", "command": f"sd-ship merge --item {flag_item}"},
             {"pid": "9", "elapsed": "00:01", "command": "sd today"}]))
        # Longest-running item first: the process has run a day, the worktree three hours.
        self.assertEqual([(flag_item, "process", f"--item {flag_item}"),
                          (branch_item, "worktree", f"branch sessions-view-{branch_item}")],
                         [(row["item"], row["kind"], row["via"]) for row in found["rows"]])
        self.assertEqual("1d 0h", found["rows"][0]["elapsed"])
        self.assertEqual("sd-ship merge (pid 8)", found["rows"][0]["session"])

    def test_a_build_branch_names_its_build_rows_item_not_the_build_id(self):
        """pack sd:15116: `build/sd-<n>` names build n; its item is that row's, and one with no row names none."""
        collided = self.item("an item whose id is the build's", status="in_progress")
        built = self.item("the build's item")
        plain = self.item("a plain branch", status="in_progress")
        orphan = self.item("an item whose id no build holds", status="in_progress")
        explicit = self.item("an explicit sd number", status="in_progress")
        self.connection.execute("INSERT INTO build (id, item, role, status) VALUES (?, ?, 'author', 'running')",
                                (collided, built))
        self.connection.commit()
        found = self.read(fleet_doc=sessions([tree(f"{self.wt}/b", f"build/sd-{collided}"),
                                              tree(f"{self.wt}/p", f"fix-{plain}"),
                                              tree(f"{self.wt}/o", f"build/sd-{orphan}"),
                                              tree(f"{self.wt}/e", f"sd-{explicit}-retry-{plain}")]))
        self.assertEqual("", found["sources"]["fleet"])
        self.assertEqual({(built, f"branch build/sd-{collided}"), (plain, f"branch fix-{plain}"),
                          (explicit, f"branch sd-{explicit}-retry-{plain}")},
                         {(row["item"], row["via"]) for row in found["rows"] if row["kind"] == "worktree"})

    def test_a_launch_note_is_a_session_while_herdr_lists_its_pane(self):
        live, ended = self.item("live fix"), self.item("ended fix")
        self.launch(live, "w9:p1", "2026-09-06T11:30:00+00:00")
        self.launch(ended, "w9:p2", "2026-09-06T10:00:00+00:00")
        found = self.read(herdr=lambda: [agent("w9:p1", "/somewhere")])
        self.assertEqual([(live, "agent", "2026-09-06T11:30:00Z", "30m", True)],
                         [(row["item"], row["kind"], row["started"], row["elapsed"], row["verified"]) for row in found["rows"]])
        self.assertIn("w9:p1", found["rows"][0]["session"])

    def test_herdr_that_did_not_answer_leaves_launches_unverified_not_ended(self):
        item = self.item("fix")
        self.launch(item, "w9:p1", "2026-09-06T11:30:00+00:00")

        def broken():
            raise active_sessions.Unread("herdr agent list gave no answer in 5 s")
        found = self.read(herdr=broken)
        self.assertEqual("herdr agent list gave no answer in 5 s", found["sources"]["herdr"])
        self.assertEqual([(item, False)], [(row["item"], row["verified"]) for row in found["rows"]])

    def test_herdr_is_not_asked_when_nothing_could_join_it(self):
        asked = []
        self.read(herdr=lambda: asked.append(1) or [])
        # A worktree whose branch names no item in this database ties nothing either.
        self.read(fleet_doc=sessions([tree(f"{self.wt}/h", "sd99999-elsewhere")]), herdr=lambda: asked.append(1) or [])
        self.assertEqual([], asked)

    def test_an_agent_in_a_joined_worktree_is_that_items_session(self):
        item = self.item("worked in a worktree")
        found = self.read(fleet_doc=sessions([tree(f"{self.wt}/d", f"sd{item}-thing")]),
                          herdr=lambda: [agent("w2:p1", f"{self.wt}/d/sub")])
        self.assertEqual([("worktree", item), ("agent", item)], [(row["kind"], row["item"]) for row in found["rows"]])
        self.assertEqual("", found["rows"][1]["started"])

    def test_a_session_in_a_build_runs_worktree_names_that_run(self):
        """sd:11165: a builder's worktree and its processes are the run's, so each row names the run; others none."""
        built, other = self.item("built", status="in_progress"), self.item("by hand", status="in_progress")
        lead = self.build(built, status="running")
        self.connection.execute("UPDATE build SET scope = 'build' WHERE id = ?", (lead,))
        self.connection.execute(
            "INSERT INTO runner_run (id, build, run, repo, branch, owner, work_path, retained_path, created_at,"
            " updated_at, step) VALUES ('run1', ?, 1, ?, 'build/sd-1', 'fixture', ?, ?, ?, ?, 'building')",
            (lead, self.repo("/repos/project"), f"{self.wt}/run1", f"{self.wt}/run1", NOW, NOW))
        self.connection.commit()
        found = self.read(fleet_doc=sessions(
            [tree(f"{self.wt}/run1", f"build/sd-{built}"), tree(f"{self.wt}/hand", f"fix-{other}")],
            [{"pid": "5", "elapsed": "01:00", "command": f"/pack/bin/sd-check -C {self.wt}/run1/sub tree"}]))
        self.assertEqual("", found["sources"]["builds"])
        self.assertEqual({(built, "worktree", "run1"), (built, "process", "run1"), (other, "worktree", None)},
                         {(row["item"], row["kind"], row["run"]) for row in found["rows"]})

    def test_a_session_for_another_item_in_a_build_runs_worktree_names_no_run(self):
        """sd:11165 lane round 1: a tie through a run's worktree names the run only for one of the run's items.
        Each tie kind: a process by `--item`, a process by `-C`, an agent by its Fix note, an agent by cwd."""
        built, other = self.item("built", status="in_progress"), self.item("by hand", status="in_progress")
        lead = self.build(built, status="running")
        self.connection.execute("UPDATE build SET scope = 'build' WHERE id = ?", (lead,))
        self.connection.execute(
            "INSERT INTO runner_run (id, build, run, repo, branch, owner, work_path, retained_path, created_at,"
            " updated_at, step) VALUES ('run1', ?, 1, ?, 'build/sd-1', 'fixture', ?, ?, ?, ?, 'building')",
            (lead, self.repo("/repos/project"), f"{self.wt}/run1", f"{self.wt}/run1", NOW, NOW))
        self.connection.commit()
        found = self.read(fleet_doc=sessions(
            [tree(f"{self.wt}/run1", f"build/sd-{built}")],
            [{"pid": "5", "elapsed": "01:00", "command": f"/pack/bin/sd-ship -C {self.wt}/run1 adjudicate --item {other}"},
             {"pid": "6", "elapsed": "01:00", "command": f"/pack/bin/sd-check -C {self.wt}/run1 tree"}]))
        self.assertEqual({(built, "worktree", "run1"), (other, "process", None), (built, "process", "run1")},
                         {(row["item"], row["kind"], row["run"]) for row in found["rows"]})
        self.assertEqual(None, active_sessions._held({f"{self.wt}/run1": ("run1", {built})}, f"{self.wt}/run1", other))
        self.assertEqual("run1", active_sessions._held({f"{self.wt}/run1": ("run1", {built})}, f"{self.wt}/run1", built))
        self.assertEqual(None, active_sessions._held({}, f"{self.wt}/run1", built))
        self.assertEqual(None, active_sessions._held({f"{self.wt}/run1": ("run1", {built})}, "", built))

    def test_a_done_item_has_no_sessions(self):
        item = self.item("finished")
        # The status alone: the pack's delivery evidence is not what this join reads.
        self.connection.execute("UPDATE item SET status = 'done' WHERE id = ?", (item,))
        self.connection.commit()
        found = self.read(fleet_doc=sessions([tree(f"{self.wt}/e", f"fix-{item}")]))
        self.assertEqual([], found["rows"])

    def test_a_clean_worktree_whose_head_landed_is_not_a_live_session(self):
        """sd:6710: an open item's clean worktree at the head a Landed note names is cleanup, not work; a dirty one
        is still live."""
        import subprocess

        def git(path, *args):
            return subprocess.run(["git", "-C", path, *args], check=True, capture_output=True, text=True,
                                  env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                                       "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}).stdout.strip()

        landed, dirty = self.item("landed", status="in_progress"), self.item("dirty", status="in_progress")
        for item, name in ((landed, "m"), (dirty, "n")):
            path = f"{self.wt}/{name}"
            os.makedirs(path)
            git(path, "init", "-q")
            git(path, "commit", "-q", "--allow-empty", "-m", "x")
            self.note(item, f"Landed: merged at 0123456789ab (head {git(path, 'rev-parse', 'HEAD')[:12]}). Cleanup.",
                      kind="comment")
        Path(f"{self.wt}/n/new.txt").write_text("x")
        found = self.read(fleet_doc=sessions([tree(f"{self.wt}/m", f"sd{landed}-a"), tree(f"{self.wt}/n", f"sd{dirty}-b")]))
        self.assertEqual([(dirty, "worktree")], [(row["item"], row["kind"]) for row in found["rows"]])

    def test_a_cancelled_builds_worktree_does_not_keep_its_item_in_working(self):
        """sd:15365: the worktree a cancelled build left is cleanup, not work; a blocked build's, one an open run
        still holds, and a process at work in a left one keep their rows."""
        left, stuck, stopping, used = (self.item(name, status="in_progress") for name in ("left", "stuck", "stopping", "used"))
        builds = {item: self.build(item, status="blocked" if item == stuck else "cancelled")
                  for item in (left, stuck, stopping, used)}
        self.connection.execute(
            "INSERT INTO runner_run (id, build, run, repo, branch, owner, work_path, retained_path, created_at,"
            " updated_at, step) VALUES ('run1', ?, 1, ?, ?, 'fixture', ?, ?, ?, ?, 'building')",
            (builds[stopping], self.repo("/repos/project"), f"build/sd-{builds[stopping]}", f"{self.wt}/{stopping}",
             f"{self.wt}/{stopping}", NOW, NOW))
        self.connection.execute("UPDATE build SET scope = 'build'")
        self.connection.commit()
        found = self.read(fleet_doc=sessions(
            [tree(f"{self.wt}/{item}", f"build/sd-{build}") for item, build in builds.items()],
            [{"pid": "5", "elapsed": "01:00", "command": f"/pack/bin/sd-check -C {self.wt}/{used} tree"}]))
        self.assertEqual({key: "" for key in found["sources"]}, found["sources"])
        self.assertEqual({(stuck, "worktree"), (stopping, "worktree"), (used, "process")},
                         {(row["item"], row["kind"]) for row in found["rows"]})

    def test_a_cancelled_builds_worktree_another_items_lane_entry_took_is_that_items(self):
        """sd:15365: a bundle that dropped its lead goes on in the lead's worktree; the lane entry names its item."""
        dropped, kept = self.item("dropped", status="in_progress"), self.item("kept", status="in_progress")
        lane(self.connection, kept, worktree=f"{self.wt}/b", status="failed")
        found = self.read(fleet_doc=sessions([tree(f"{self.wt}/b", f"build/sd-{self.build(dropped, status='cancelled')}")]))
        self.assertEqual([(kept, "worktree")], [(row["item"], row["kind"]) for row in found["rows"]])

    def test_a_fleet_that_could_not_be_read_is_a_reason_and_the_lane_still_answers(self):
        item = self.item("lane only")
        lane(self.connection, item, worktree=f"{self.wt}/f", status="pending")
        found = self.read(fleet_doc={}, fleet_error="fleet collection was stopped at its budget")
        self.assertEqual("fleet collection was stopped at its budget", found["sources"]["fleet"])
        self.assertEqual([(item, "lane", "Lane queue (pending)", "2026-09-06T10:30:00Z")],
                         [(row["item"], row["kind"], row["session"], row["started"]) for row in found["rows"]])

    def test_a_held_lane_entry_reads_held_not_pending(self):
        """sd:15382: the runner skips a held entry until its release, so Working now does not call it pending."""
        item = self.item("held")
        lane(self.connection, item, worktree=f"{self.wt}/h", status="pending", held=True)
        self.assertEqual(["Lane queue (held)"], [row["session"] for row in self.read()["rows"]])

    def test_a_lane_entry_of_the_wrong_shape_marks_the_lane_unread(self):
        item = self.item("beside a bad entry")
        lane(self.connection, item, worktree=f"{self.wt}/l", status="pending")
        for body in (None, "[1]", '{"id": "x", "item": "7"}', '{"id": "x", "item": 7, "worktree": 7}',
                     '{"id": "x", "item": 7, "status": "running", "holder": 7}'):
            with self.subTest(body=body):
                self.connection.execute("INSERT INTO state(kind, key, timestamp, body) VALUES "
                                        "('checkpoint', 'lane:v1:example/project:x', ?, ?)", (NOW, body))
                self.connection.commit()
                found = self.read()
                self.assertIn("lane entry", found["sources"]["lane"])
                self.assertEqual([], found["rows"])

    def test_a_fleet_document_of_the_wrong_shape_marks_the_fleet_unread(self):
        item = self.item("fleet shape")
        lane(self.connection, item, worktree=f"{self.wt}/m", status="pending")
        good = tree(f"{self.wt}/m", f"sd{item}-m")
        for doc in (7, {"worktrees": 7, "processes": []}, sessions([7]), sessions([{**good, "path": 7}]),
                    sessions([{**good, "branch": None}]), sessions([{**good, "live": "yes"}]),
                    sessions([{**good, "created": 7}])):
            with self.subTest(doc=doc):
                found = self.read(fleet_doc=doc)
                self.assertTrue(found["sources"]["fleet"], found["sources"])
                # The lane still answers: one source's shape is not the others'.
                self.assertEqual([(item, "lane")], [(row["item"], row["kind"]) for row in found["rows"]])

    def test_a_process_row_of_the_wrong_shape_marks_the_process_table_unread_and_worktrees_still_join(self):
        item = self.item("process shape")
        good = {"pid": "5", "elapsed": "01:00", "command": f"sd-ship merge --item {item}"}
        for procs in ([7], [{**good, "pid": 5}], [{**good, "command": ["sd-ship"]}], [{**good, "elapsed": None}]):
            with self.subTest(procs=procs):
                doc = sessions([tree(f"{self.wt}/n", f"sd{item}-n")], [good, *procs])
                found = self.read(fleet_doc=doc)
                self.assertIn("the process table", found["sources"]["fleet"])
                self.assertEqual([(item, "worktree")], [(row["item"], row["kind"]) for row in found["rows"]])
        found = self.read(fleet_doc={**sessions(), "processes_error": 7})
        self.assertIn("the process table", found["sources"]["fleet"])

    def test_a_process_with_no_command_word_is_the_process_tables_reason_not_a_crash(self):
        item = self.item("empty command")
        good = {"pid": "5", "elapsed": "01:00", "command": f"sd-ship merge --item {item}"}
        for command in ("", "   ", f"sd-ship -C {self.wt}/n\x00x prepare"):
            with self.subTest(command=command):
                found = self.read(fleet_doc=sessions([tree(f"{self.wt}/n", f"sd{item}-n")],
                                                     [good, {**good, "command": command}]))
                self.assertIn("the process table", found["sources"]["fleet"])
                self.assertEqual([(item, "worktree")], [(row["item"], row["kind"]) for row in found["rows"]])

    def test_an_item_flag_of_digits_that_are_not_ascii_names_no_item(self):
        item = self.item("superscript")
        for command in ("sd-ship --item \u00b2 prepare", "sd-ship --item=\u00b2 prepare",
                        f"sd-ship --item {ARABIC(item)} prepare", f"sd-ship --item={ARABIC(item)} prepare"):
            with self.subTest(command=command):
                found = self.read(fleet_doc=sessions(procs=[{"pid": "5", "elapsed": "01:00", "command": command}]))
                self.assertEqual("", found["sources"]["fleet"])
                self.assertEqual([], found["rows"])

    def test_a_branch_number_of_digits_that_are_not_ascii_names_no_item(self):
        item = self.item("arabic branch")
        found = self.read(fleet_doc=sessions([tree(f"{self.wt}/o", f"sd{ARABIC(item)}-thing")]))
        self.assertEqual([], found["rows"])

    def test_a_worktree_path_with_a_nul_marks_the_fleet_unread_not_a_crash(self):
        item = self.item("nul path")
        lane(self.connection, item, worktree=f"{self.wt}/p", status="pending")
        found = self.read(fleet_doc=sessions([tree(f"{self.wt}/p\x00x", f"sd{item}-p")]))
        self.assertIn("worktree", found["sources"]["fleet"])
        self.assertEqual([(item, "lane")], [(row["item"], row["kind"]) for row in found["rows"]])

    def test_a_lane_worktree_with_a_nul_marks_the_lane_unread_not_a_crash(self):
        item = self.item("nul lane")
        lane(self.connection, item, worktree=f"{self.wt}/q\x00x", status="pending")
        found = self.read()
        self.assertIn("lane entry", found["sources"]["lane"])
        self.assertEqual([], found["rows"])

    def test_an_item_flag_past_nine_ascii_digits_names_no_item(self):
        self.item("one item")
        for command in (f"sd-ship --item {'9' * 4301} prepare", "sd-ship --item=9999999999999999999 prepare",
                        "sd-ship --item 1234567890 prepare"):
            with self.subTest(command=command[:40]):
                found = self.read(fleet_doc=sessions(procs=[{"pid": "5", "elapsed": "01:00", "command": command}]))
                self.assertEqual("", found["sources"]["fleet"])
                self.assertEqual([], found["rows"])

    def test_a_branch_number_past_nine_digits_names_no_item(self):
        self.item("one item")
        found = self.read(fleet_doc=sessions([tree(f"{self.wt}/s", "sd9999999999999999999-thing")]))
        self.assertEqual({key: "" for key in ("fleet", "lane", "launch", "herdr", "builds")}, found["sources"])
        self.assertEqual([], found["rows"])

    def test_a_lane_item_past_nine_digits_marks_the_lane_unread(self):
        lane(self.connection, 9999999999999999999, worktree=f"{self.wt}/t", status="pending")
        found = self.read()
        self.assertIn("lane entry", found["sources"]["lane"])
        self.assertEqual([], found["rows"])

    def test_a_source_that_raises_anything_is_unread_by_its_class_and_now_still_answers(self):
        item = self.item("guarded")
        self.launch(item, "w9:p1", "2026-09-06T11:30:00+00:00")
        fleet_doc = sessions([tree(f"{self.wt}/u", f"sd{item}-u")])
        failures = (ValueError("v"), OverflowError("o"), TypeError("t"), KeyError("k"), IndexError("i"),
                    sqlite3.OperationalError("database is locked"))

        def now(herdr=list):
            return now_screen.document(self.connection, now=NOW, jobs=JobsBackend(self.tmp.name), herdr=herdr,
                                       fleet=lambda area: fleet_doc if area == "sessions" else {"repos": []})

        for source, target in (("fleet", "_fleet"), ("lane", "_lane"), ("launch", "_launches"), ("builds", "_runs"), ("herdr", None)):
            for failure in failures:
                with self.subTest(source=source, failure=type(failure).__name__):
                    def boom(*_, failure=failure):
                        raise failure
                    if target:
                        with patch.object(active_sessions, target, boom):
                            doc = now()
                    else:
                        doc = now(herdr=boom)
                    self.assertTrue(doc["active"]["sources"][source].startswith(type(failure).__name__),
                                    doc["active"]["sources"])
                    self.assertEqual({other: "" for other in ("fleet", "lane", "launch", "herdr", "builds") if other != source},
                                     {other: reason for other, reason in doc["active"]["sources"].items() if other != source})
                    self.assertIn("rows", doc)
        with patch.object(active_sessions, "_sessions", lambda *_: [][1]):
            doc = now()
        self.assertTrue(doc["active"]["error"].startswith("the join failed: IndexError"), doc["active"])
        self.assertEqual([], doc["active"]["rows"])

    def test_now_carries_the_sessions(self):
        item = self.item("on today")
        doc = now_screen.document(self.connection, now=NOW, jobs=JobsBackend(self.tmp.name),
                                  fleet=lambda area: sessions([tree(f"{self.wt}/g", f"x-{item}")]) if area == "sessions"
                                  else {"repos": []})
        self.assertEqual([item], [row["item"] for row in doc["active"]["rows"]])


class WorktreeStart(FleetCase):

    def test_a_worktree_carries_when_git_registered_it(self):
        pack = self.checkout("pack")
        self.worktree(pack, "lane-a", "fix/sd-1-lane-a")
        self.abandoned(pack, "lane-b", "fix/sd-2-lane-b")
        stamp = time.mktime((2026, 9, 6, 9, 0, 0, 0, 0, -1))
        os.utime(pack / ".git" / "worktrees" / "lane-a" / "commondir", (stamp, stamp))
        rows = {row["name"]: row for row in fleet.read_worktrees(".", pack)}
        self.assertEqual(datetime.fromtimestamp(stamp, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), rows["lane-a"]["created"])
        self.assertEqual("", rows["lane-b"]["created"])


class HerdrReader(ScreenCase):
    """`herdr_agents` against local-herdr's double on PATH, never the real binary."""

    def setUp(self):
        super().setUp()
        self.fixture = Path(self.tmp.name) / "herdr"
        self.fixture.mkdir()
        self.journal = Path(self.tmp.name) / "journal"
        doubles = fix_session.CHECKOUT / "local-herdr" / "tests" / "doubles"
        environment = patch.dict(os.environ, {"PATH": f"{doubles}{os.pathsep}/usr/bin:/bin", "HERDR_SESSION": "sd",
                                              "HERDR_DOUBLE_FIXTURE": str(self.fixture),
                                              "HERDR_DOUBLE_JOURNAL": str(self.journal)})
        environment.start()
        self.addCleanup(environment.stop)

    def test_a_running_session_answers_its_agents_through_its_socket(self):
        (self.fixture / "session-list.json").write_text(json.dumps(
            {"sessions": [{"name": "sd", "running": True, "socket_path": "/tmp/example.sock"}]}))
        (self.fixture / "agent-list.json").write_text(json.dumps(
            {"result": {"agents": [agent("w1:p1", "/somewhere")], "type": "agent_list"}}))
        self.assertEqual(["w1:p1"], [row["pane_id"] for row in active_sessions.herdr_agents()])
        self.assertIn("sd\t/tmp/example.sock\tagent\tlist", self.journal.read_text())

    def test_a_session_that_is_not_running_has_no_agents_and_is_not_asked(self):
        self.assertEqual([], active_sessions.herdr_agents())
        self.assertNotIn("agent", self.journal.read_text())

    def test_an_answer_that_is_not_json_is_unknown_not_empty(self):
        (self.fixture / "session-list.json").write_text("not json")
        with self.assertRaisesRegex(ValueError, "herdr session list --json: exit 0, no JSON answer"):
            active_sessions.herdr_agents()


    def test_an_answer_of_the_wrong_shape_is_unknown_not_empty(self):
        running = {"name": "sd", "running": True, "socket_path": "/tmp/example.sock"}
        good = {"sessions": [running]}
        for listed, agents in (({"sessions": 7}, None), ({"sessions": [7]}, None),
                               ({"sessions": [{**running, "running": "yes"}]}, None),
                               ({"sessions": [{**running, "socket_path": 7}]}, None),
                               (good, {"result": [1]}), (good, {"result": {"agents": 7}}),
                               (good, {"result": {"agents": [7]}}), (good, {"result": {"agents": [agent(7, "/x")]}}),
                               (good, {"result": {"agents": [agent(["w1:p1"], "/x")]}}),
                               (good, {"result": {"agents": [agent("w1:p1", 7)]}})):
            with self.subTest(listed=listed, agents=agents):
                (self.fixture / "session-list.json").write_text(json.dumps(listed))
                if agents is not None:
                    (self.fixture / "agent-list.json").write_text(json.dumps(agents))
                with self.assertRaisesRegex(ValueError, "^herdr "):
                    active_sessions.herdr_agents()

    def test_a_wrong_shape_marks_herdr_unread_and_leaves_launches_unverified(self):
        item = self.item("fix")
        note = self.note(item, fix_session.NOTE.format(session="builder", item=item, pane="w9:p1", where="~/x"), kind="comment")
        self.connection.execute("UPDATE note SET timestamp = ? WHERE id = ?", ("2026-09-06T11:30:00+00:00", note))
        self.connection.commit()
        for listed in ({"sessions": 7}, {"sessions": [{"name": "sd", "running": True}]}):
            with self.subTest(listed=listed):
                (self.fixture / "session-list.json").write_text(json.dumps(listed))
                (self.fixture / "agent-list.json").write_text(json.dumps({"result": [1]}))
                found = active_sessions.document(self.connection, now=NOW, sessions=sessions())
                self.assertTrue(found["sources"]["herdr"].startswith("herdr "), found["sources"])
                self.assertEqual([(item, False)], [(row["item"], row["verified"]) for row in found["rows"]])

    def test_an_agent_cwd_with_a_nul_marks_herdr_unread_not_a_crash(self):
        item = self.item("nul cwd")
        (self.fixture / "session-list.json").write_text(json.dumps({"sessions": [{"name": "sd", "running": True}]}))
        (self.fixture / "agent-list.json").write_text(json.dumps({"result": {"agents": [agent("w1:p1", "/x\x00y")]}}))
        found = active_sessions.document(self.connection, now=NOW,
                                         sessions=sessions([tree(os.path.realpath(self.tmp.name), f"sd{item}-r")]))
        self.assertTrue(found["sources"]["herdr"].startswith("herdr "), found["sources"])
        self.assertEqual([(item, "worktree")], [(row["item"], row["kind"]) for row in found["rows"]])


class TodayDraws(ScreenCase):
    """today.js draws the live items in its Queue view (pack sd:7234), under JavaScriptCore with the Today stand-in
    (`test_v2_today_reader`)."""

    run_page = test_v2_today_reader.TheReader.run_page

    def setUp(self):
        super().setUp()
        self.doc = now_screen.document(self.connection, now=NOW, jobs=JobsBackend(self.tmp.name), fleet=fleet_document)

    def session(self, item, kind, session, *, verified=True, started="2026-09-06T09:00:00Z", elapsed="3h 0m", repo=None):
        return {"item": item, "title": f"Item {item}", "status": "in_progress", "kind": kind, "session": session,
                "started": started, "elapsed": elapsed, "seconds": 10800, "via": f"via {kind}", "verified": verified, "repo": repo}

    def grouped(self):
        """Live rows in two repos and one with none, and ready items: one in alpha, four in beta, one in a third repo."""
        self.doc["active"] = {"rows": [self.session(7, "worktree", "Worktree wt-7", repo="/repos/alpha"),
                                       self.session(11, "lane", "Lane queue (pending)", repo=None),
                                       self.session(9, "lane", "Lane queue (running)", repo="/repos/beta")],
                              "sources": {}, "error": ""}
        def ready(n, repo):
            return {"queue": "ready", "id": n, "repo": repo, "title": f"Ready {n}", "status": "ready",
                    "detail": "P2", "since": "2026-09-06T08:00:00Z"}
        self.doc["queues"] = {"rows": [ready(21, "/repos/alpha"), *[ready(n, "/repos/beta") for n in (31, 32, 33, 34)],
                                       ready(41, "/repos/gamma"),
                                       {**ready(51, "/repos/alpha"), "queue": "build", "status": "queued"}], "error": ""}
        self.doc["queues"]["suggested"] = test_v2_queue.as_suggested(self.doc["queues"]["rows"])

    #: The Queue view's first show (pack sd:7234), which folded In motion in; its other reads answer 404 here.
    SHOW = ("document.dispatchEvent(new CustomEvent('shell:view', { detail: { id: 'queue', first: true } }));\n"
            "await flush(); await flush();\n"
            # sd:9258: a row's key is its repo row's path; `open` takes the key or the shown name, `repos` the names.
            "const keyOf = k => ([...String(ELS.queue.html || '').matchAll(/class=\"pick\" data-open=\"([^\"]*)\">([^<]*)</g)]"
            ".find(m => m[2] === k) || [0, k])[1];\n"
            "const open = k => ELS.queue.listeners.click[0]({ target: { closest: s => s === 'tr.repo' ? { dataset: { repo: keyOf(k) } } : null } });\n"
            "const press = v => ELS['queue-filters'].listeners.click[0]({ target: { closest: s => s === 'button[data-f=\"qshow\"]'"
            " ? { dataset: { v } } : null } });\n"
            "const repos = () => [...ELS.queue.html.matchAll(/<tr class=\"repo\" data-repo=\"([^\"]*)\"[\\s\\S]*?class=\"pick\""
            " data-open=\"[^\"]*\">([^<]*)</g)].map(m => m[1] && m[2]);\n")
    #: sd:15772: the Queue hides its table while Flow or Stages shows, so the rows' body answers its table, as the page's does.
    TABLE = "\ndocument.getElementById('queue').closest = sel => sel === 'table' ? document.getElementById('queue-table') : null;\n"
    AFTER = "\nANSWER = p => p === '/api/now' ? [200, DOC0] : [404, { error: 'not served here' }];\n" + TABLE

    def draw(self, body, search="?show="):
        # pack sd:7314: Suggested is on with no `show` key; these draws start from every filter off, as `?show=` keeps it.
        return self.run_page(self.SHOW + body, search=search, after=self.AFTER)

    def test_rows_from_two_repos_form_two_groups_and_a_no_repo_row_lands_in_unassociated_last(self):
        # pack sd:7222, now the Queue view's: one parent row per repo; an item with no repo is Unassociated, last.
        self.grouped()
        out = self.draw("R.repos = repos(); open('alpha'); R.alpha = ELS.queue.html; open(''); R.none = ELS.queue.html;")
        # pack sd:7679: both work one; beta's four suggested rows (counted while hidden) put it first.
        self.assertEqual(out["R"]["repos"], ["beta", "alpha", ""])
        self.assertIn('data-type="working" data-item="7"', out["R"]["alpha"])
        self.assertNotIn('data-item="9"', out["R"]["alpha"])
        self.assertIn("Unassociated", out["R"]["none"])
        self.assertIn('data-type="working" data-item="11"', out["R"]["none"])

    def test_suggested_adds_each_repos_ready_items_that_the_default_hides(self):
        # pack sd:7222's Live + next is the Suggested filter: each repo's ready items, all of them (sd:10760), in order; a repo
        # with only ready items gets its row too. Off (`?show=` empty) shows none.
        self.grouped()
        out = self.draw("R.before = repos(); press('suggested'); R.after = repos(); R.bar = ELS['queue-filters'].html;"
                        " open('beta'); R.beta = ELS.queue.html; open('alpha'); R.alpha = ELS.queue.html;")
        r = out["R"]
        self.assertEqual(r["before"], ["beta", "alpha", ""])
        self.assertEqual(r["after"], ["beta", "alpha", "gamma", ""])
        self.assertIn('data-f="qshow" data-v="suggested" aria-pressed="true"', r["bar"])
        self.assertEqual([f"#{n} Ready {n}" in r["beta"] for n in (31, 32, 33, 34)], [True, True, True, True])
        self.assertIn("#21 Ready 21", r["alpha"])
        self.assertNotIn("#51 Ready 51", r["alpha"], "a build-queue row is no suggested item")

    #: sd:15448 (operator 2026-12-22): Auto-pickup is one button in the filter row, last in it.
    PICKUP = ("R.line = (ELS['queue-filters'].html.match(/<button[^>]*(?:data-pickup|>Auto-pickup \\?)[\\s\\S]*?<\\/button>/)"
              " || [''])[0]; R.bar = ELS['queue-filters'].html;")

    def test_auto_pickup_shows_its_state_and_on_posts_the_value_read(self):
        """pack sd:6097, sd:8930: the Queue view draws auto-pickup off as an unpressed button, no end, and its press
        posts the value read. sd:15448: it sits in the filter row and writes no status line."""
        self.grouped()
        builds = {"runs": [], "error": "", "read": NOW,
                  "pickup": {"on": False, "value": None, "error": ""}}
        answer = (f"ANSWER = (p, b) => p === '/api/now' ? [200, DOC0] : p.startsWith('/api/queue/builds/pickup')"
                  f" ? [200, {{ on: true, value: 'on' }}] : p.startsWith('/api/queue/builds')"
                  f" ? [200, {json.dumps(builds)}] : [404, {{ error: 'not served here' }}];\n")
        out = self.run_page(answer + self.SHOW + self.PICKUP +
                            " ELS['queue-filters'].listeners.click[0]({ target: { closest: s => s === 'button[data-pickup]'"
                            " ? { dataset: { pickup: 'on' }, disabled: false } : null } }); await flush(); await flush();"
                            " R.said = ELS['queue-said'].textContent;",
                            search="?show=", after=self.TABLE)
        self.assertRegex(out["R"]["line"], r'^<button [^>]*data-pickup="on" aria-pressed="false" title="Auto-pickup is off\.')
        self.assertTrue(out["R"]["line"].endswith(">Auto-pickup: off</button>"))
        self.assertNotIn("until", out["R"]["line"], "On has no end")
        self.assertEqual(out["R"]["said"], "", "the button's state says it; no status line")
        self.assertEqual([(path, body) for path, body, _ in out["posts"] if "pickup" in path],
                         [("/api/queue/builds/pickup", {"on": True, "value": None})])

    def test_auto_pickup_not_read_is_a_disabled_button_with_the_error_as_title(self):
        """sd:15448: a pickup read error shows as a disabled 'Auto-pickup ?' whose title is the error."""
        self.grouped()
        builds = {"runs": [], "error": "", "read": NOW,
                  "pickup": {"on": False, "value": None, "error": "the <setting> row does not read"}}
        answer = (f"ANSWER = (p, b) => p === '/api/now' ? [200, DOC0] : p.startsWith('/api/queue/builds')"
                  f" ? [200, {json.dumps(builds)}] : [404, {{ error: 'not served here' }}];\n")
        out = self.run_page(answer + self.SHOW + self.PICKUP, search="?show=", after=self.TABLE)
        self.assertEqual(out["R"]["line"], '<button class="btn quiet sm" type="button" title="Auto-pickup not read: '
                                           'the &lt;setting&gt; row does not read" disabled>Auto-pickup ?</button>')

    def test_a_repo_row_pauses_and_resumes_its_builds_bound_to_the_value_read(self):
        """sd:11820: each repo row carries Pause builds, a paused one Resume builds; a press posts the repo and the
        paused setting the read saw."""
        self.grouped()
        paused = {"/repos/alpha": {"since": NOW, "by": "operator", "reason": "fixture <hold>"}}
        value = json.dumps(paused)
        builds = {"runs": [], "error": "", "read": NOW,
                  "pickup": {"on": False, "value": None, "paused": paused, "paused_value": value, "error": ""}}
        answer = (f"ANSWER = (p, b) => p === '/api/now' ? [200, DOC0] : p.startsWith('/api/queue/builds/pickup')"
                  f" ? [200, {{ paused: {{}}, paused_value: null }}] : p.startsWith('/api/queue/builds')"
                  f" ? [200, {json.dumps(builds)}] : [404, {{ error: 'not served here' }}];\n")
        out = self.run_page(answer + self.SHOW + "R.rows = ELS.queue.html;"
                            " ELS.queue.listeners.click[0]({ target: { closest: s => s === 'button[data-pause]'"
                            " ? { dataset: { pause: 'resume', repoPath: '/repos/alpha' }, disabled: false } : null } });"
                            " await flush(); await flush(); R.said = ELS['queue-said'].textContent;",
                            search="?show=", after=self.TABLE)
        def act(repo):
            return out["R"]["rows"].split(f'<tr class="repo" data-repo="{repo}"')[1].split('<td class="act">')[1]
        alpha, beta = act("/repos/alpha").split("</td>")[0], act("/repos/beta").split("</td>")[0]
        self.assertIn('data-pause="resume" data-repo-path="/repos/alpha"', alpha)
        self.assertIn(">Resume builds</button>", alpha)
        # Review advisory of sd:12628: the held row says why, not only since when and by whom.
        self.assertRegex(alpha, r'title="Paused since [^"]* by operator: fixture &lt;hold&gt;"')
        self.assertIn('data-pause="pause" data-repo-path="/repos/beta"', beta)
        self.assertIn(">Pause builds</button>", beta)
        self.assertEqual(out["R"]["said"], "Builds resumed.")
        self.assertEqual([(path, body) for path, body, _ in out["posts"] if "pickup" in path],
                         [("/api/queue/builds/pickup", {"on": True, "value": value, "repo": "/repos/alpha"})])

    def stopped(self, pickup, press="", answer="{ yes: true, values: { running: a.fields.length ? a.fields[0].options[0].value : '' } }"):
        """The Queue drawn with `pickup`, then `press` on the stop button, its dialog answered with `answer`, by default
        as it opens; what the bar, the dialog and the stop's line hold."""
        reply = answer
        self.grouped()
        builds = {"runs": [], "error": "", "read": NOW, "pickup": {"on": True, "value": "on", "paused": {}, "error": "",
                                                                  "paused_value": "held", "stop": None, **pickup}}
        answer = (f"ANSWER = (p, b) => p === '/api/now' ? [200, DOC0] : p.startsWith('/api/queue/builds/pickup')"
                  f" ? [200, {{ paused: {{}}, paused_value: null }}] : p.startsWith('/api/queue/builds')"
                  f" ? [200, {json.dumps(builds)}] : [404, {{ error: 'not served here' }}];\n")
        click = (f" window.shell.ask = a => {{ R.ask = a; return Promise.resolve({reply}); }};"
                 " ELS['queue-filters'].listeners.click[0]({ target: { closest: s => s === 'button[data-pause]'"
                 f" ? {{ dataset: {{ pause: '{press}', repoPath: '*' }}, disabled: false }} : null }} }});"
                 " await flush(); await flush();") if press else ""
        return self.run_page(answer + self.SHOW + "R.bar = ELS['queue-filters'].html; R.stop = ELS['queue-stop'].html;"
                             " R.hidden = ELS['queue-stop'].hidden;" + click + " R.said = ELS['queue-said'].textContent;",
                             search="?show=", after=self.TABLE)

    def test_one_button_stops_every_build(self):
        """sd:16451: the filter row ends with Stop all builds; its press posts every repository. It shows when the
        pickup state does not read too, as the server decides."""
        out = self.stopped({}, press="pause")
        self.assertRegex(out["R"]["bar"], r'<button class="btn quiet sm" type="button" data-pause="pause" data-repo-path="\*"'
                                          r'[^>]*>Stop all builds</button>$')
        self.assertTrue(out["R"]["hidden"])
        self.assertEqual([(path, body) for path, body, _ in out["posts"] if "pickup" in path],
                         [("/api/queue/builds/pickup", {"on": False, "value": "held", "repo": "*"})])
        self.assertEqual(out["R"]["said"], "Every build stopped. What runs finishes.")
        self.assertIn(">Stop all builds</button>", self.stopped({"error": "database is locked"})["R"]["bar"])

    def test_the_stop_asks_what_happens_to_what_runs_and_posts_each_choice(self):
        """sd:16550: the dialog offers both choices, Finish ongoing work first; each posts its own value, Cancel none."""
        for running, body, said in (
                ("finish", {}, "Every build stopped. What runs finishes."),
                ("now", {"now": True}, "Every build stopped; what runs ends now.")):
            with self.subTest(running=running):
                out = self.stopped({}, press="pause", answer=f"{{ yes: true, values: {{ running: '{running}' }} }}")
                [field] = out["R"]["ask"]["fields"]
                self.assertEqual([(o["value"], o["label"]) for o in field["options"]],
                                 [("finish", "Finish ongoing work"), ("now", "Stop everything now")])
                self.assertEqual([sent for path, sent, _ in out["posts"] if "pickup" in path],
                                 [{"on": False, "value": "held", "repo": "*", **body}])
                self.assertEqual(out["R"]["said"], said)
        out = self.stopped({}, press="pause", answer="{ yes: false, values: {} }")
        self.assertEqual([path for path, *_ in out["posts"] if "pickup" in path], [])

    def test_a_stop_that_lets_runs_finish_offers_to_end_them(self):
        """sd:16550: Stop everything now stays beside Resume until it is pressed; the list then says what ends, and
        where to stop what it cannot end."""
        running = [{"what": "build 12", "item": 5, "repo": "/repos/alpha", "host": "work", "step": "building",
                    "started": True, "ending": True, "first": "", "end": "sd builds cancel 12"},
                   {"what": "session 0f0f0f0f", "item": None, "repo": "/repos/<b>", "host": "work", "step": "live",
                    "started": True, "ending": False, "first": "stop it in its own window on work", "end": ""}]
        stop = {"since": NOW, "by": "operator", "reason": "fixture", "running": [], "unread": ""}
        out = self.stopped({"stop": stop}, press="now")
        self.assertRegex(out["R"]["bar"], r'data-pause="now" data-repo-path="\*"[^>]*>Stop everything now</button>'
                                          r'<button [^>]*>Resume all builds</button>$')
        self.assertEqual(out["R"]["ask"]["fields"], [])
        self.assertEqual([body for path, body, _ in out["posts"] if "pickup" in path],
                         [{"on": False, "value": "held", "repo": "*", "now": True}])
        out = self.stopped({"stop": {**stop, "now": "<operator>", "running": running}})
        self.assertNotIn("Stop everything now", out["R"]["bar"])
        self.assertIn("&lt;operator&gt; ended what ran too; Resume starts it again. 2 still run.", out["R"]["stop"])
        self.assertIn("<li>build 12: sd:5 in alpha, building on work. It stops at its next check, within minutes.</li>",
                      out["R"]["stop"])
        self.assertIn("<li>session 0f0f0f0f: &lt;b&gt;, live on work. End it: stop it in its own window on work.</li>",
                      out["R"]["stop"])

    def test_the_stop_names_who_and_why_and_lists_what_still_runs(self):
        """sd:16451, ruling #164835: the page lists each run that finishes, with the way to end it."""
        running = [{"what": "build 12", "item": 5, "repo": "/repos/alpha", "host": "the hub", "step": "building",
                    "started": True, "first": "", "end": "sd builds cancel 12"},
                   {"what": "teammate run 14", "item": 7, "repo": "/repos/beta", "host": "its lead's session", "step": "building",
                    "started": True, "first": "stop its builder in its lead's session", "end": "sd builds beat 7 --end"},
                   {"what": "build 13", "item": 6, "repo": "/repos/<b>", "host": "work", "step": "worktree",
                    "started": False, "first": "", "end": ""}]
        stop = {"since": NOW, "by": "operator", "reason": "runaway <spend>", "running": running, "unread": ""}
        out = self.stopped({"stop": stop}, press="resume")
        self.assertRegex(out["R"]["bar"], r'data-pause="resume" data-repo-path="\*"[^>]*>Resume all builds</button>$')
        self.assertFalse(out["R"]["hidden"])
        self.assertRegex(out["R"]["stop"], r"^▲ Every build is stopped since [^<]* by operator: runaway &lt;spend&gt;\."
                                           r" 2 still run, 1 waits for Resume\.<ul class=.listing.>")
        self.assertIn("<li>build 12: sd:5 in alpha, building on the hub. End it: <code>sd builds cancel 12</code></li>",
                      out["R"]["stop"])
        self.assertRegex(out["R"]["stop"], r"building on its lead(?:'|&#39;)s session\. End it: stop its builder in its lead"
                                           r"(?:'|&#39;)s session, then <code>sd builds beat 7 --end</code></li>")
        self.assertIn("<li>build 13: sd:6 in &lt;b&gt;, waits for Resume at worktree on work.</li>", out["R"]["stop"])
        self.assertEqual([body for path, body, _ in out["posts"] if "pickup" in path],
                         [{"on": True, "value": "held", "repo": "*"}])
        self.assertEqual(out["R"]["said"], "Builds resumed.")
        none = self.stopped({"stop": {**stop, "running": []}})["R"]["stop"]
        self.assertTrue(none.endswith(" Nothing still runs."), none)
        unread = self.stopped({"stop": {**stop, "running": None, "unread": "database is locked"}})["R"]["stop"]
        self.assertTrue(unread.endswith(" What still runs was not read: database is locked."), unread)

    def test_the_run_limit_is_named_while_it_holds_new_builds(self):
        """sd:16528: the line names the limit, and gives way to the stop, which holds more."""
        out = self.stopped({"limit": "new builder runs wait: the limit of 2 <b>"})["R"]
        self.assertEqual((out["hidden"], out["stop"]), (False, "▲ New builder runs wait: the limit of 2 &lt;b&gt;."))
        stop = {"since": NOW, "by": "operator", "reason": "fixture", "running": [], "unread": ""}
        self.assertIn("Every build is stopped", self.stopped({"limit": "new builder runs wait", "stop": stop})["R"]["stop"])
        self.assertTrue(self.stopped({"limit": ""})["R"]["hidden"])

    def test_a_paused_repo_with_no_row_shown_keeps_its_resume_control(self):
        """sd:11820 lane review: a paused repository whose work ended (no row) or whose rows the Show filters
        hide (gamma's one suggested item) keeps its repo row, so Resume builds stays on the Queue."""
        self.grouped()
        paused = {"/repos/gamma": {"since": NOW, "by": "operator"}, "/repos/delta": {"since": NOW, "by": "operator"}}
        builds = {"runs": [], "error": "", "read": NOW,
                  "pickup": {"on": False, "value": None, "paused": paused, "paused_value": json.dumps(paused),
                             "error": ""}}
        answer = (f"ANSWER = (p, b) => p === '/api/now' ? [200, DOC0] : p.startsWith('/api/queue/builds')"
                  f" ? [200, {json.dumps(builds)}] : [404, {{ error: 'not served here' }}];\n")
        out = self.run_page(answer + self.SHOW + "R.repos = repos(); R.rows = ELS.queue.html;",
                            search="?show=", after=self.TABLE)
        self.assertEqual(sorted(out["R"]["repos"]), sorted(["beta", "alpha", "gamma", "delta", ""]))
        for repo in ("/repos/gamma", "/repos/delta"):
            act = out["R"]["rows"].split(f'<tr class="repo" data-repo="{repo}"')[1].split('<td class="act">')[1]
            self.assertIn(f'data-pause="resume" data-repo-path="{repo}"', act.split("</td>")[0])
            self.assertIn(' by operator: no reason recorded"', act.split("</td>")[0], "a pause from before reasons")

    def test_auto_pickup_on_shows_no_end(self):
        """pack sd:8930: on reads as plain on with Turn off; it names no 09:00 end."""
        self.grouped()
        builds = {"runs": [], "error": "", "read": NOW,
                  "pickup": {"on": True, "value": "on", "error": ""}}
        answer = (f"ANSWER = (p, b) => p === '/api/now' ? [200, DOC0] : p.startsWith('/api/queue/builds')"
                  f" ? [200, {json.dumps(builds)}] : [404, {{ error: 'not served here' }}];\n")
        out = self.run_page(answer + self.SHOW + self.PICKUP, search="?show=", after=self.TABLE)
        self.assertIn('title="Auto-pickup is on:', out["R"]["line"])
        self.assertIn('data-pickup="off" aria-pressed="true"', out["R"]["line"])
        self.assertIn(">Auto-pickup: on</button>", out["R"]["line"])
        self.assertNotIn("until", out["R"]["line"], "On has no end")

    def test_auto_pickup_names_who_turned_it_and_why(self):
        """sd:12628: the button's title names the last writer and its reason, and says so when a row recorded neither."""
        self.grouped()
        for pickup, wanted in (({"on": False, "value": None, "since": NOW, "who": "build-runner",
                                 "reason": "health failed <b>after</b> a merge", "error": ""},
                                "by build-runner: health failed &lt;b&gt;after&lt;/b&gt; a merge."),
                               ({"on": False, "value": None, "since": NOW, "who": None, "reason": None, "error": ""},
                                "by an unrecorded writer: no reason recorded.")):
            builds = {"runs": [], "error": "", "read": NOW, "pickup": pickup}
            answer = (f"ANSWER = (p, b) => p === '/api/now' ? [200, DOC0] : p.startsWith('/api/queue/builds')"
                      f" ? [200, {json.dumps(builds)}] : [404, {{ error: 'not served here' }}];\n")
            out = self.run_page(answer + self.SHOW + self.PICKUP, search="?show=", after=self.TABLE)
            with self.subTest(who=pickup["who"]):
                self.assertIn("Auto-pickup is off. Set ", out["R"]["line"])
                self.assertIn(wanted, out["R"]["line"])

    def test_auto_pickup_names_who_lifted_the_newest_pause(self):
        """sd:13732: a resume removes the pause entry; the button's title still says who lifted it, when and why."""
        self.grouped()
        pickup = {"on": True, "value": "on", "since": NOW, "who": "operator", "reason": "back", "paused": {},
                  "lifted": [{"repo": "/repos/gamma", "at": NOW, "who": "dashboard", "reason": "<i>hold</i> over",
                              "paused_since": NOW, "paused_by": "operator"}], "error": ""}
        builds = {"runs": [], "error": "", "read": NOW, "pickup": pickup}
        answer = (f"ANSWER = (p, b) => p === '/api/now' ? [200, DOC0] : p.startsWith('/api/queue/builds')"
                  f" ? [200, {json.dumps(builds)}] : [404, {{ error: 'not served here' }}];\n")
        out = self.run_page(answer + self.SHOW + self.PICKUP, search="?show=", after=self.TABLE)
        self.assertIn("Builds of gamma resumed ", out["R"]["line"])
        self.assertIn("by dashboard: &lt;i&gt;hold&lt;/i&gt; over.", out["R"]["line"])

    def test_a_resume_from_an_earlier_day_names_its_date(self):
        """sd:14490: an hour alone reads as today's; a lift or set from an earlier day names its date, a same-day one does not."""
        self.grouped()
        pickup = {"on": True, "value": "on", "since": NOW, "who": "operator", "reason": "back", "paused": {},
                  "lifted": [{"repo": "/repos/gamma", "at": NOW, "who": "dashboard", "reason": "over",
                              "paused_since": NOW, "paused_by": "operator"}], "error": ""}
        builds = {"runs": [], "error": "", "read": NOW, "pickup": pickup}
        answer = (f"ANSWER = (p, b) => p === '/api/now' ? [200, DOC0] : p.startsWith('/api/queue/builds')"
                  f" ? [200, {json.dumps(builds)}] : [404, {{ error: 'not served here' }}];\n")
        out = self.run_page(answer + self.SHOW + self.PICKUP, search="?show=", after=self.TABLE)
        self.assertRegex(out["R"]["line"], r"Builds of gamma resumed 2026-09-0[567] \d\d:\d\d by dashboard")
        self.assertRegex(out["R"]["line"], r"Set 2026-09-0[567] \d\d:\d\d by operator")
        today = ("const nowIso = new Date().toISOString(), live = JSON.parse(JSON.stringify(" + json.dumps(builds) + "));\n"
                 "live.pickup.lifted[0].at = nowIso; live.pickup.since = nowIso;\n"
                 "ANSWER = (p, b) => p === '/api/now' ? [200, DOC0] : p.startsWith('/api/queue/builds')"
                 " ? [200, live] : [404, { error: 'not served here' }];\n")
        out = self.run_page(today + self.SHOW + self.PICKUP, search="?show=", after=self.TABLE)
        self.assertRegex(out["R"]["line"], r"resumed \d\d:\d\d by dashboard")
        self.assertRegex(out["R"]["line"], r"Set \d\d:\d\d by operator")

    def test_ready_items_that_could_not_be_read_say_so(self):
        self.grouped()
        self.doc["queues"] = {"rows": [], "suggested": [], "error": "database is locked"}
        out = self.draw("press('suggested'); R.note = ELS['queue-note'].textContent;")
        self.doc["queues"] = {"rows": [], "suggested": [], "error": "", "suggested_error": "the ready read failed"}
        part = self.draw("press('suggested'); R.note = ELS['queue-note'].textContent;")
        self.assertIn("Suggested items not read: the ready read failed", part["R"]["note"], "sd:15996")
        self.assertIn("Suggested items not read: database is locked", out["R"]["note"])

    def test_an_items_sessions_are_one_row_and_an_unread_source_is_said(self):
        self.doc["active"] = {"rows": [self.session(7, "worktree", "Worktree wt-7"),
                                       self.session(7, "agent", "herdr pane w1:p1", verified=False, started="", elapsed=""),
                                       self.session(9, "lane", "Lane queue (pending)", elapsed="5m")],
                              "sources": {"fleet": "", "lane": "", "launch": "", "herdr": "herdr agent list gave no answer in 5 s"},
                              "error": ""}
        out = self.draw("open(''); R.html = ELS.queue.html; R.note = ELS['queue-note'].textContent; R.hidden = ELS['queue-note'].hidden;")
        self.assertEqual(2, out["R"]["html"].count('<tr class="child" data-type="working" data-item='))
        self.assertIn('href="/items/7"', out["R"]["html"])
        self.assertIn("Worktree wt-7", out["R"]["html"])
        self.assertIn("▨", out["R"]["html"])
        self.assertIn("herdr agents not read: herdr agent list gave no answer in 5 s", out["R"]["note"])
        self.assertFalse(out["R"]["hidden"])

    def test_sessions_that_could_not_be_read_say_so_and_are_not_an_empty_list(self):
        self.doc["active"] = {"rows": [], "sources": {}, "error": "database is locked"}
        out = self.draw("R.html = ELS.queue.html; R.note = ELS['queue-note'].textContent;")
        self.assertIn("Sessions not read: database is locked", out["R"]["note"])
        self.assertNotIn("Nothing is working", out["R"]["html"])
