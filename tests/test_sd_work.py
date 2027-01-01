"""The real CLI operates on a scratch database, without repository ceremony."""

import argparse
import contextlib
import getpass
import importlib
import importlib.machinery
import importlib.util
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))
sys.path.insert(1, str(Path(__file__).resolve().parents[1] / "lib" / "sd_pack"))

import sd_db  # noqa: E402
import sd_db.repos  # noqa: E402
import sd_db.today  # noqa: E402
import sd_db.workflow as workflow  # noqa: E402
import sd_handoff_rows  # noqa: E402
import sd_lib  # noqa: E402
import sd_work  # noqa: E402
from sd_db.workflow import NOTE_KINDS  # noqa: E402
from sd_views import HEADINGS  # noqa: E402

from tests.clean_env import clean_environment  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


def scratch_environment(home: Path) -> dict[str, str]:
    """This process's environment under a scratch `HOME`, without the caller's `CLAUDE_PID`.

    `sd today` nudges a session begun before today (sd:6955), so a child that inherited the pid of a
    Claude session started yesterday printed one more line after local midnight (sd:7154).
    """
    return {**{key: value for key, value in os.environ.items() if key != "CLAUDE_PID"}, "HOME": str(home)}


@contextlib.contextmanager
def database(*args, **kwargs):
    """`sd_db.connect` that commits and then closes: a bare `with` commits only, and the unclosed
    connection printed a ResourceWarning into whichever later test's captured stderr ran the collector
    (sd:7154)."""
    with contextlib.closing(sd_db.connect(*args, **kwargs)) as connection, connection:
        yield connection


class TaskCLI(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.home = Path(scratch.name)
        sd_db.initialise(home=self.home)
        self.environment = scratch_environment(self.home)
        # The library keys a checkout under `$HOME` as `~/...` (sd:1439), so the
        # rows this process writes and the ones the CLI writes agree only when
        # both read the scratch home.
        home = unittest.mock.patch.dict(os.environ, {"HOME": str(self.home)})
        home.start()
        self.addCleanup(home.stop)

    def call(self, *arguments, code=0, cwd=None, env=None):
        result = subprocess.run(
            [sys.executable, str(ROOT / "bin" / "sd"), *map(str, arguments)],
            cwd=str(cwd or self.home), env=env or self.environment,
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return result

    def test_an_add_without_a_priority_is_refused_but_an_idea_files(self):
        """sd:6726: a work item is filed ranked; an idea is not ranked."""
        refused = self.call("task", "add", "Unranked", code=1).stderr
        self.assertIn("sd task add needs --priority 1-4 for a task", refused)
        self.assertIn("needs --priority 1-4 for a followup", self.call("task", "add", "F", "--kind", "followup", code=1).stderr)
        self.call("task", "add", "An idea", "--kind", "idea")
        self.call("task", "add", "Ranked", "--priority", 3)

    def test_owed_by_others_marks_a_followup_and_refuses_another_kind(self):
        """sd:11218: the realm sweep files a reply the operator waits on as a followup `--owed-by others`, which
        Decide's Followups lists under Others owe me; a task takes no such mark."""
        with database(home=self.home) as connection:
            sd_db.writes.set_setting(connection, "dashboard.realms", "realm|work|Work|~/repos/work/*")
        for area in ("personal", "work"):
            state = json.loads(self.call("task", "add", "Waiting on the quote", "--kind", "followup", "--no-repo",
                                         "--priority", 3, "--ref", f"{area}-sweep:gmail-m1", "--area", area,
                                         "--owed-by", "others", "--json").stdout)
            with database(home=self.home) as connection:
                stored = connection.execute("SELECT kind, fields FROM item WHERE id = ?", (state["item"]["id"],)).fetchone()
            self.assertEqual((stored[0], json.loads(stored[1])), ("followup", {"area": area, "owed_by": "others"}))
        # Round 3 of build/sd-3311: the mark carries its realm, as the draft about it goes to that realm's account.
        before = self.call("store", "items", "--json").stdout
        refused = self.call("task", "add", "No area", "--kind", "followup", "--priority", 3, "--owed-by", "others",
                            code=1).stderr
        self.assertIn("--owed-by needs --area", refused)
        self.assertEqual(self.call("store", "items", "--json").stdout, before, "a refused add files nothing")
        # Review of build/sd-3481: the Work sweep's wait names its account by its ref, so a ref alone carries it.
        state = json.loads(self.call("task", "add", "Waiting on the review", "--kind", "followup", "--no-repo",
                                     "--priority", 3, "--ref", "work-sweep:gmail-m2", "--owed-by", "others",
                                     "--json").stdout)
        self.assertEqual(json.loads(state["item"]["fields"]), {"owed_by": "others"})
        refused = self.call("task", "add", "A task", "--priority", 3, "--owed-by", "others", code=1).stderr
        self.assertIn("--owed-by marks a followup someone else owes, not a task", refused)
        self.call("task", "add", "F", "--kind", "followup", "--priority", 3, "--owed-by", "me", code=2)

    def test_an_idea_files_with_its_area_and_a_retired_kind_names_the_new_form(self):
        """sd:11217: one kind `idea`, and `--area` says whose idea it is; the
        two retired kinds are refused with the form that replaced them."""
        with database(home=self.home) as connection:
            sd_db.writes.set_setting(connection, "dashboard.realms", "realm|work|Work|~/repos/work/*")
        filed = {}
        for area in ("work", "personal"):
            state = json.loads(self.call("task", "add", f"A {area} idea", "--kind", "idea",
                                         "--area", area, "--json").stdout)
            self.assertEqual((state["item"]["kind"], state["item"]["repo"]), ("idea", None))
            filed[state["item"]["id"]] = area
        with database(home=self.home) as connection:
            for item, area in filed.items():
                row = connection.execute("SELECT * FROM item WHERE id = ?", (item,)).fetchone()
                self.assertEqual(workflow.item_area(row), area)
                self.assertTrue(workflow.hand_idea(row))
        for retired, area in (("work-idea", "work"), ("personal-idea", "personal")):
            with self.subTest(retired=retired):
                refused = self.call("task", "add", "Old form", "--kind", retired, code=2).stderr
                self.assertIn(f"use --kind idea --area {area}", refused)
        refused = self.call("task", "add", "--priority", "3", "Area typo", "--area", "No Where", code=1)
        self.assertIn("area must be an area id", refused.stderr)

    def test_task_show_prints_the_items_review_rounds_and_cost(self):
        """sd:10401: `sd task show` gives the item's review rounds, clean ones too, and their cost; JSON is unchanged."""
        item = json.loads(self.call("task", "add", "--priority", "3", "Built", "--json").stdout)["item"]["id"]
        self.assertNotIn("reviews:", self.call("task", "show", item).stdout, "no run, no line")
        with database(home=self.home) as connection:
            lead = sd_db.create_build(connection, item=item, role="author", status="done", lane="parallel")
            connection.execute("UPDATE build SET scope = 'build' WHERE id = ?", (lead,))
            sd_db.upsert_repo(connection, "/example/repo", remote="https://github.com/example/repo.git", managed=1)
            connection.execute(
                "INSERT INTO runner_run (id, build, run, repo, branch, owner, work_path, retained_path, step, "
                "review_round, created_at, updated_at) VALUES ('r1', ?, 1, '/example/repo', 'build/sd-1', 'fixture', "
                "'/w', '/w', 'enqueued', 2, '2026-11-24T00:00:00Z', '2026-11-24T00:00:00Z')", (lead,))
            connection.execute("INSERT INTO cost (timestamp, role, build, pass, tokens_in, tokens_out, usd, "
                               "source) VALUES ('2026-11-24T00:00:00Z', 'author', ?, 'r1', 1200, 30, 3.5, 'run')",
                               (lead,))
        shown = self.call("task", "show", item).stdout
        self.assertIn("reviews: 3 rounds (2 blocking, 1 clean build, 0 lane) over 1 build runs", shown)
        self.assertIn("tokens 1,200 in, 30 out · $3.50 API-equivalent\n", shown)
        for add, said in (("UPDATE cost SET usd = NULL", "30 out · cost unknown, 1 of them with no price"),
                          ("INSERT INTO cost (timestamp, role, pass, usd, source) VALUES ('2026-11-24', 'author', 'r1', 2, 'run')",
                           "30 out · $2.00 API-equivalent, 1 of them with no price")):
            with database(home=self.home) as connection:
                connection.execute(add)
            self.assertIn(said, self.call("task", "show", item).stdout, "sd:16709: no price is not $0")
        self.assertNotIn("reviews", json.loads(self.call("task", "show", item, "--json").stdout))

    def test_experiment_designates_and_refuses_a_bad_parent(self):
        """sd:3982: `--experiment` writes the designation; a task of itself or of an undesignated item refuses."""
        first = json.loads(self.call("task", "add", "--priority", "3", "An experiment", "--json").stdout)["item"]["id"]
        second = json.loads(self.call("task", "add", "--priority", "3", "A task", "--json").stdout)["item"]["id"]
        self.assertIn("task of itself",
                      self.call("task", "edit", second, "--experiment", f"of:{second}", code=1).stderr)
        self.assertIn(f"sd:{first} is not designated experiment",
                      self.call("task", "edit", second, "--experiment", f"of:{first}", code=1).stderr)
        self.assertIn("without other changes",
                      self.call("task", "edit", first, "--experiment", "yes", "--priority", 1, code=1).stderr)
        self.call("task", "edit", first, "--experiment", "yes")
        state = json.loads(self.call("task", "edit", second, "--experiment", f"of:{first}", "--json").stdout)
        designation = json.loads(state["item"]["fields"])["experiments"]
        self.assertEqual((designation["as"], designation["of"]), ("task", first))

    def test_off_experiments_the_designation_is_refused_and_nothing_is_written(self):
        """sd:16364: exit 2, one line that names the part and where to turn it on; another edit still lands."""
        item = json.loads(self.call("task", "add", "--priority", "3", "An experiment", "--json").stdout)["item"]["id"]
        config = self.home / "off/sd-ai-command-pack/config.json"
        config.parent.mkdir(parents=True)
        config.write_text('{"plugins_off": ["project"]}', encoding="utf-8")
        env = {**self.environment, "XDG_CONFIG_HOME": str(self.home / "off")}
        before = self.call("task", "show", item, "--json").stdout
        refused = self.call("task", "edit", item, "--experiment", "yes", code=2, env=env)
        self.assertEqual((refused.stdout, refused.stderr), ("", "sd: Experiments is off on this machine, so nothing was "
                                                            "written: turn it on in Settings, Plugins\n"))
        self.assertEqual(self.call("task", "show", item, "--json").stdout, before)
        self.call("task", "edit", item, "--priority", 1, env=env)

    def test_task_lifecycle_outside_checkout_and_stale_edit(self):
        state = json.loads(self.call("task", "add", "--priority", "3", "Check the workflow", "--json").stdout)
        item = state["item"]["id"]
        edited = json.loads(self.call(
            "task", "edit", item, "--priority", 1, "--due", "2026-09-08",
            "--if-revision", state["revision"], "--json").stdout)
        refused = self.call("task", "status", item, "done", "--if-revision",
                            state["revision"], code=1)
        self.assertIn("changed", refused.stderr)
        readback = json.loads(self.call("store", "item", item, "--json").stdout)
        self.assertEqual(readback, edited)
        noted = json.loads(self.call("task", "note", item, "Verify on iPad",
                                     "--json").stdout)
        self.call("note", "resolve", noted["note"]["id"])
        resolved = json.loads(self.call("task", "show", item, "--json").stdout)
        self.assertTrue(next(note for note in resolved["notes"]
                             if note["id"] == noted["note"]["id"])["resolved_at"])
        completed = json.loads(self.call("task", "status", item, "done", "--json").stdout)
        self.assertEqual(completed["item"]["status"], "done")
        self.assertEqual(json.loads(self.call("store", "items", "--open", "--json").stdout), [])
        self.assertFalse((self.home / "docs").exists())
        self.assertFalse((self.home / ".git").exists())

    def test_task_status_refuses_a_vault_row_and_names_the_stage_move(self):
        """sd:3972: a base row moves by stage only; the refusal says so and writes nothing."""
        with database(home=self.home) as connection:
            item = sd_db.create_item(connection, kind="idea", title="Example idea", source="vault",
                                     external_id="topic:System/Databases/Topics/Example idea.md",
                                     stage="active", fields={"kind": "topic"})
        before = json.loads(self.call("task", "show", item, "--json").stdout)
        refused = self.call("task", "status", item, "done", code=1)
        self.assertIn("topic row from the vault", refused.stderr)
        self.assertIn("by stage only", refused.stderr)
        self.assertEqual(json.loads(self.call("task", "show", item, "--json").stdout), before)

    def test_task_status_closes_a_work_idea_and_reopens_it(self):
        """pack sd:9302: a work idea had no status choice, so `sd task status` could not close it."""
        item = json.loads(self.call("task", "add", "An idea", "--kind", "idea", "--json").stdout)["item"]["id"]
        closed = json.loads(self.call("task", "status", item, "done", "--reason", "not worth it", "--json").stdout)
        self.assertEqual(closed["item"]["status"], "done")
        self.assertIn("not worth it", [n for n in closed["notes"] if n["kind"] == "status_change"][-1]["body"])
        refused = self.call("task", "status", item, "ready", code=1)
        self.assertIn("cannot move to ready", refused.stderr)
        reopened = json.loads(self.call("task", "status", item, "planning", "--json").stdout)
        self.assertEqual(reopened["item"]["status"], "planning")

    def test_task_status_done_on_a_report_names_the_acknowledge_command(self):
        """sd:5065: a report closes by acknowledgement, so the refusal names that command."""
        with database(home=self.home) as connection:
            item = sd_db.create_item(connection, kind="report", title="Example report")
        refused = self.call("task", "status", item, "done", code=1)
        self.assertIn(f"`sd reports acknowledge {item} --resolve-actions`", refused.stderr)

    def test_task_status_done_refuses_an_open_followup_until_asked_to_resolve_it(self):
        """sd:10407: `done` resolved a person's followup unasked; it refuses now and names the flag."""
        item = json.loads(self.call("task", "add", "--priority", "3", "A task", "--json").stdout)["item"]["id"]
        note = json.loads(self.call("task", "note", item, "Ask example.test", "--kind", "action",
                                    "--json").stdout)["note"]["id"]
        refused = self.call("task", "status", item, "done", code=1)
        self.assertIn(f"resolve action {note}", refused.stderr)
        self.assertIn(f"`sd task status {item} done --resolve-actions`", refused.stderr)
        self.assertIn("--resolve-actions resolves actions with done",
                      self.call("task", "status", item, "blocked", "--resolve-actions", code=1).stderr)
        # sd:10407 class pass: a person's followup that opens like the lane's is still a person's.
        pasted = json.loads(self.call("task", "note", item, "Post-merge: check by hand", "--kind", "action",
                                      "--json").stdout)["note"]["id"]
        self.call("note", "resolve", note)
        self.assertIn(f"resolve action {pasted}", self.call("task", "status", item, "done", code=1).stderr)
        closed = json.loads(self.call("task", "status", item, "done", "--resolve-actions", "--json").stdout)
        self.assertEqual(closed["item"]["status"], "done")
        self.assertTrue(next(row for row in closed["notes"] if row["id"] == pasted)["resolved_at"])

    def test_the_old_followup_spellings_still_write_and_resolve_an_action(self):
        """sd:11276 lane review: standing operator text uses `--kind followup` on a note and
        `--resolve-followups` on done; the rename keeps both as the new words' aliases."""
        item = json.loads(self.call("task", "add", "--priority", "3", "A task", "--json").stdout)["item"]["id"]
        note = json.loads(self.call("task", "note", item, "Ask example.test", "--kind", "followup",
                                    "--json").stdout)["note"]
        self.assertEqual(note["kind"], "action")
        self.assertIn(f"resolve action {note['id']}", self.call("task", "status", item, "done", code=1).stderr)
        closed = json.loads(self.call("task", "status", item, "done", "--resolve-followups", "--json").stdout)
        self.assertEqual(closed["item"]["status"], "done")
        self.assertTrue(next(row for row in closed["notes"] if row["id"] == note["id"])["resolved_at"])
        # The help names the new words only.
        helped = self.call("task", "status", "--help").stdout
        self.assertIn("--resolve-actions", helped)
        self.assertNotIn("--resolve-followups", helped)

    def test_the_suggested_retry_keeps_the_evidence_and_the_revision_guard(self):
        """sd:10407 review: the refusal suggested a bare `done --resolve-actions`, which dropped
        `--reason`, `--delivered-by`, `--delivered-in` and `--if-revision` the caller gave."""
        item = json.loads(self.call("task", "add", "--priority", "3", "A task", "--json").stdout)["item"]
        self.call("task", "note", item["id"], "Ask example.test", "--kind", "action")
        revision = json.loads(self.call("task", "show", item["id"], "--json").stdout)["revision"]
        reason = "shipped by hand; it's <b>done</b>"
        refused = self.call("task", "status", item["id"], "done", "--reason", reason,
                            "--if-revision", revision, code=1).stderr
        suggested = shlex.split(re.search(r"`(sd task status [^`]+)`", refused).group(1))
        self.assertEqual(suggested, ["sd", "task", "status", str(item["id"]), "done", "--reason", reason,
                                     "--if-revision", revision, "--resolve-actions"])
        # `--delivered-by` is verified before the close, so its retry is read from the helper.
        given = argparse.Namespace(item=7, reason=None, delivered_by="a" * 40,
                                   delivered_in="/repos/example dir", if_revision=None)
        self.assertEqual(shlex.split(sd_work._retry_with_resolve(given)),
                         ["sd", "task", "status", "7", "done", "--delivered-by", "a" * 40,
                          "--delivered-in", "/repos/example dir", "--resolve-actions"])
        closed = json.loads(self.call("task", *suggested[2:], "--json").stdout)
        self.assertEqual(closed["item"]["status"], "done")
        self.assertIn(reason, closed["notes"][-1]["body"])

    def test_an_edit_with_no_field_names_the_edit_command(self):
        """sd:5065: the refusal names the command that fixes it."""
        item = json.loads(self.call("task", "add", "--priority", "3", "A task", "--json").stdout)["item"]["id"]
        refused = self.call("task", "edit", item, code=1)
        self.assertIn(f"`sd task edit {item} --due YYYY-MM-DD`", refused.stderr)

    def test_work_register_is_gone(self):
        """pack sd:7064: nothing files a `work` row; the verb is not offered."""
        refused = self.call("work", "register", "docs/work/x/prd.md", code=2)
        self.assertIn("invalid choice: 'register'", refused.stderr)

    def test_store_items_since_lists_only_rows_created_or_updated_since(self):
        """sd:5065: `--since` takes a date (00:00 UTC) or a duration; a bad value names both forms."""
        old = json.loads(self.call("task", "add", "--priority", "3", "Old", "--json").stdout)["item"]["id"]
        new = json.loads(self.call("task", "add", "--priority", "3", "New", "--json").stdout)["item"]["id"]
        touched = json.loads(self.call("task", "add", "--priority", "3", "Touched", "--json").stdout)["item"]["id"]
        with database(sd_db.default_path(self.home), write=True) as connection:
            connection.execute("UPDATE item SET created_at = '2026-01-01T00:00:00+00:00', "
                               "updated_at = '2026-01-02T00:00:00+00:00' WHERE id = ?", (old,))
            connection.execute("UPDATE item SET created_at = '2026-01-01T00:00:00+00:00' WHERE id = ?", (touched,))
            connection.commit()
        for value in ("2d", "36h", "90m", "1w", "2026-01-03"):
            with self.subTest(value=value):
                listed = json.loads(self.call("store", "items", "--since", value, "--json").stdout)
                self.assertEqual(sorted(row["id"] for row in listed), sorted([new, touched]))
        listed = json.loads(self.call("store", "items", "--since", "2026-01-02", "--json").stdout)
        self.assertEqual(sorted(row["id"] for row in listed), sorted([old, new, touched]))
        for value in ("yesterday", "2026-02-30", "5", "-2d", "0d", "99999999999w"):
            with self.subTest(value=value):
                refused = self.call("store", "items", "--since", value, code=2)
                self.assertIn("give YYYY-MM-DD (00:00 UTC) or a duration such as 90m, 6h, 2d or 1w",
                              " ".join(refused.stderr.split()))

    def test_store_items_parked_lists_the_parked_items_only(self):
        """sd:9729: `store items` hid a parked item silently; `--parked` lists it, parked."""
        kept = json.loads(self.call("task", "add", "--priority", "3", "Kept", "--json").stdout)["item"]["id"]
        parked = json.loads(self.call("task", "add", "--priority", "3", "Parked", "--json").stdout)["item"]["id"]
        with database(sd_db.default_path(self.home), write=True) as connection:
            connection.execute("UPDATE item SET status = 'parked', fields = json_set(COALESCE(fields, '{}'), '$.park', json_object('from', status, 'at', '2026-01-02T00:00:00+00:00')) WHERE id = ?", (parked,))
            connection.commit()
        listed = json.loads(self.call("store", "items", "--json").stdout)
        self.assertEqual([row["id"] for row in listed], [kept])
        listed = json.loads(self.call("store", "items", "--parked", "--json").stdout)
        self.assertEqual([(row["id"], row["status"]) for row in listed], [(parked, "parked")])

    def test_store_items_json_carries_the_latest_status_reason(self):
        """sd:9883: "blocked items whose reason says Parked" read a note per item; the row now carries it."""
        moved = json.loads(self.call("task", "add", "--priority", "3", "Moved", "--json").stdout)["item"]["id"]
        plain = json.loads(self.call("task", "add", "--priority", "3", "Plain", "--json").stdout)["item"]["id"]
        self.call("task", "status", moved, "blocked", "--reason", "first: held")
        self.call("task", "status", moved, "ready", "--reason", "Parked: waits on example.test")
        listed = {row["id"]: row for row in json.loads(self.call("store", "items", "--json").stdout)}
        self.assertEqual(listed[moved]["status_reason"], "Parked: waits on example.test")
        self.assertIsNone(listed[plain]["status_reason"], "an opening note names no reason")

    def test_a_new_reason_on_a_blocked_item_is_recorded_once(self):
        """sd:13971: `blocked` again with a new --reason wrote nothing and said nothing; the reason now
        lands as the item's status reason, and the same command run twice writes it once."""
        item = json.loads(self.call("task", "add", "--priority", "3", "Held", "--json").stdout)["item"]["id"]
        self.call("task", "status", item, "blocked", "--reason", "first: held")
        for _ in range(2):
            self.call("task", "status", item, "blocked", "--reason", "second: waits on example.test")
        listed = {row["id"]: row for row in json.loads(self.call("store", "items", "--json").stdout)}
        self.assertEqual(listed[item]["status_reason"], "second: waits on example.test")
        notes = json.loads(self.call("task", "show", item, "--json").stdout)["notes"]
        self.assertEqual(sum("second: waits" in note["body"] for note in notes), 1)
        self.call("task", "status", item, "blocked")
        listed = {row["id"]: row for row in json.loads(self.call("store", "items", "--json").stdout)}
        self.assertEqual(listed[item]["status_reason"], "second: waits on example.test",
                         "a bare repeat leaves the reason")

    def test_task_show_reads_what_store_item_reads(self):
        """sd:1112. `sd task show` is a read alias; `sd store item` stays canonical.

        Same row, same notes, same revision, in both output forms, and
        reading it changes nothing: the revision after is the one before.
        """

        state = json.loads(self.call("task", "add", "--priority", "3", "Read me", "--json").stdout)
        item = state["item"]["id"]
        self.call("task", "note", item, "--body", "A note")
        canonical = json.loads(self.call("store", "item", item, "--json").stdout)
        alias = json.loads(self.call("task", "show", item, "--json").stdout)
        self.assertEqual(alias, canonical)
        self.assertIn("A note", [note["body"] for note in alias["notes"]])
        self.assertEqual(self.call("task", "show", item).stdout,
                         self.call("store", "item", item).stdout)
        after = json.loads(self.call("store", "item", item, "--json").stdout)
        self.assertEqual(after["revision"], canonical["revision"])
        missing = self.call("task", "show", 999999, code=1)
        self.assertNotIn("Traceback", missing.stderr)

    def shimmed(self, source):
        """An environment whose child runs `source` before `sd` imports anything.

        The pack runs `sd_db` at the pinned system SHA, so a test that needs
        the library with or without an attribute sets it in the child rather
        than depending on which build the pin carries.
        """
        shim = Path(tempfile.mkdtemp(dir=self.home))
        (shim / "sitecustomize.py").write_text(source)
        return {**self.environment,
                "PYTHONPATH": f"{shim}{os.pathsep}{os.environ.get('PYTHONPATH', '')}"}

    # Stands in for the library's `task_guard` and records what `cancel_work`
    # was handed; the real pair lives in the system repository (sd:1005).
    RECORDING_CANCEL = (
        "import json, os\n"
        "import sd_db.progress as progress\n"
        "from sd_db.workflow import item_state\n"
        "def task_guard(connection, row):\n"
        "    return ''\n"
        "def cancel_work(connection, item, **keywords):\n"
        "    guard = keywords.pop('guard', None)\n"
        "    keywords['guard'] = None if guard is None else guard is task_guard\n"
        "    with open(os.environ['SD_TEST_CANCEL'], 'w') as handle:\n"
        "        json.dump({'item': item, **keywords}, handle)\n"
        "    return item_state(connection, item)\n"
        "progress.task_guard = task_guard\n"
        "progress.cancel_work = cancel_work\n")

    def test_task_cancel_hands_cancel_work_the_task_guard(self):
        """sd:1005. A task or followup is cancelled through `cancel_work`.

        The library's own guard admits work rows only, so the verb has to name
        `task_guard`; `sd work cancel` keeps the default and names none.
        """

        environment = self.shimmed(self.RECORDING_CANCEL)
        record = self.home / "cancel.json"
        environment["SD_TEST_CANCEL"] = str(record)
        state = json.loads(self.call("task", "add", "--priority", "3", "Superseded", "--kind", "followup",
                                     "--no-repo", "--json").stdout)
        item = state["item"]["id"]
        for verb, guard in (("task", True), ("work", None)):
            result = subprocess.run(
                [sys.executable, str(ROOT / "bin" / "sd"), verb, "cancel", str(item),
                 "--reason", "superseded by sd:2", "--if-revision", state["revision"]],
                cwd=str(self.home), env=environment, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(json.loads(record.read_text()), {
                "item": item, "reason": "superseded by sd:2", "who": getpass.getuser(),
                "expected_revision": state["revision"], "guard": guard}, verb)

    def test_task_cancel_on_a_library_without_task_guard_refuses_by_name(self):
        """An install older than the guard refuses; it does not cancel or crash.

        Its `cancel_work` takes no `guard`, so calling it anyway would be a
        TypeError from inside an open write, and calling it without one would
        be the work guard refusing a task for the wrong reason.
        """

        environment = self.shimmed(
            "import sd_db.progress as progress\n"
            "progress.__dict__.pop('task_guard', None)\n")
        state = json.loads(self.call("task", "add", "--priority", "3", "Not cancellable here", "--json").stdout)
        item = state["item"]["id"]
        result = subprocess.run(
            [sys.executable, str(ROOT / "bin" / "sd"), "task", "cancel", str(item),
             "--reason", "dropped"],
            cwd=str(self.home), env=environment, capture_output=True, text=True)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("sd_db.progress.task_guard", result.stderr)
        self.assertIn("Update this pack checkout", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        after = json.loads(self.call("store", "item", item, "--json").stdout)
        self.assertEqual((after["item"]["status"], after["revision"]),
                         ("planning", state["revision"]))

    def test_task_cancel_needs_a_reason(self):
        item = json.loads(self.call("task", "add", "--priority", "3", "No reason given", "--json").stdout)["item"]["id"]
        refused = self.call("task", "cancel", item, code=2)
        self.assertIn("--reason", refused.stderr)
        self.assertIn("--reason", self.call("task", "cancel", "--help").stdout)

    def test_cli_and_today_query_agree(self):
        for title in ("One", "Two"):
            state = json.loads(self.call("task", "add", "--priority", "3", title, "--json").stdout)
            self.call("task", "status", state["item"]["id"], "in_progress")
        with database(sd_db.default_path(self.home), write=False) as connection:
            expected = [dict(row) for row in sd_db.reads.today_items(connection)]
        self.assertEqual(json.loads(self.call("today", "--json").stdout), expected)

    def test_note_defaults_to_comment_without_creating_a_followup(self):
        state = json.loads(self.call("task", "add", "--priority", "3", "Parent task", "--json").stdout)
        item = state["item"]["id"]
        result = json.loads(self.call("task", "note", item, "--body", "A useful observation",
                                      "--json").stdout)
        self.assertEqual(result["note"]["kind"], "comment")
        self.assertEqual((result["item"]["kind"], result["item"]["status"]), ("task", "planning"))
        readback = json.loads(self.call("store", "item", item, "--json").stdout)
        self.assertEqual(readback["notes"], result["notes"])
        with database(sd_db.default_path(self.home), write=False) as connection:
            self.assertEqual(sd_db.reads.open_followups(connection), [])
        self.assertNotIn("advisory", self.call("task", "note", item, "--body", "Again").stderr)

    def test_a_note_waits_out_a_lock_held_past_the_busy_timeout(self):
        """sd:15239: `sd task note` gave up after one busy timeout (5 s) on a locked database; sd-ship and the
        shadow sync wait about a minute (`sd_db.database.Patient`). Another writer holds the lock for 7 s."""
        import sqlite3
        import time

        item = json.loads(self.call("task", "add", "--priority", "3", "Locked", "--json").stdout)["item"]["id"]
        holder = sqlite3.connect(sd_db.default_path(self.home), isolation_level=None)
        self.addCleanup(holder.close)
        holder.execute("BEGIN IMMEDIATE")
        note = subprocess.Popen([sys.executable, str(ROOT / "bin" / "sd"), "task", "note", str(item), "--body",
                                 "Written once the lock is free"], cwd=str(self.home),
                                env=clean_environment(HOME=str(self.home)),
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        time.sleep(7)
        holder.execute("COMMIT")
        out, err = note.communicate(timeout=120)
        self.assertEqual(note.returncode, 0, out + err)
        with database(sd_db.default_path(self.home), write=False) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM note WHERE item = ? AND body = ?",
                                                (item, "Written once the lock is free")).fetchone()[0], 1)

    def test_a_patient_connection_keeps_transaction_savepoints(self):
        """sd:15239: `transaction` through `Patient` nests as a savepoint; an inner failure rolls back alone."""
        connection = sd_handoff_rows.patient(sd_db, write=True)
        self.addCleanup(connection.close)
        with workflow.transaction(connection):
            connection.execute("CREATE TABLE fixture (x)")
            with self.assertRaises(ValueError), workflow.transaction(connection):
                connection.execute("INSERT INTO fixture VALUES (1)")
                raise ValueError
            connection.execute("INSERT INTO fixture VALUES (2)")
        self.assertEqual([row[0] for row in connection.execute("SELECT x FROM fixture")], [2])

    def harness(self, session: str | None = None, agent: str | None = None,
                mark: str | None = None) -> dict[str, str]:
        """This environment with the harness's session id, agent marker and teammate mark set as given,
        else unset."""
        bare = {key: value for key, value in self.environment.items()
                if key not in ("CLAUDE_CODE_SESSION_ID", "AI_AGENT", "SD_AGENT_SESSION")}
        return {**bare, **({"CLAUDE_CODE_SESSION_ID": session} if session else {}),
                **({"AI_AGENT": agent} if agent else {}), **({"SD_AGENT_SESSION": mark} if mark else {})}

    def test_add_and_note_record_the_harness_session_id(self):
        """pack sd:6023: add, note and an answer record `CLAUDE_CODE_SESSION_ID`; unset, the user as before."""
        session = self.harness("session-under-test")
        item = json.loads(self.call("task", "add", "--priority", "3", "Filed by a session", "--json", env=session).stdout)["item"]["id"]
        asked = json.loads(self.call("task", "note", item, "Which?\nOption: Yes (Recommended)\nOption: No", "--kind", "question", "--json",
                                     env=session).stdout)["note"]["id"]
        self.call("task", "note", item, "This one", "--kind", "decision", "--answers", asked, env=session)
        state = json.loads(self.call("task", "note", item, "Plain", "--json", env=self.harness()).stdout)
        self.assertEqual([(note["kind"], note["session"]) for note in state["notes"]],
                         [("status_change", "session-under-test"), ("question", "session-under-test"),
                          ("decision", "session-under-test"), ("comment", getpass.getuser())])

    def test_a_claim_refuses_while_another_sessions_claim_is_under_a_day_old(self):
        """sd:11059: a second session's `claimed:` note one note after another's claim is refused; the
        same session, a teammate of it, and a claim past 24 h are allowed."""
        first, second = self.harness("session-first"), self.harness("session-second")
        item = json.loads(self.call("task", "add", "--priority", "3", "Alert", "--json", env=first).stdout)["item"]["id"]
        self.call("task", "note", item, "claimed: triaging", env=first)
        refused = self.call("task", "note", item, "Claimed: triaging too", env=second, code=1).stderr
        self.assertIn("session-first claimed", refused)
        self.call("task", "note", item, "claimed: still mine", env=first)
        self.call("task", "note", item, "claimed: lead's", env=self.harness("session-first", mark="session-first:agent-1"))
        self.call("task", "note", item, "not a claim", env=second)
        with database(home=self.home) as connection:
            connection.execute("UPDATE note SET timestamp = '2026-01-01T00:00:00+00:00' WHERE item = ?", (item,))
        self.call("task", "note", item, "claimed: stale, taking it", env=second)

    def test_a_resolved_claim_holds_nothing(self):
        """Review of build/sd-2377: a claim its holder resolves with `sd note resolve` releases the item at once;
        the refusal names that command."""
        first, second = self.harness("session-first"), self.harness("session-second")
        item = json.loads(self.call("task", "add", "--priority", "3", "Alert", "--json", env=first).stdout)["item"]["id"]
        claim = json.loads(self.call("task", "note", item, "claimed: triaging", "--json", env=first).stdout)["note"]["id"]
        self.assertIn(f"sd note resolve {claim}", self.call("task", "note", item, "claimed: mine", env=second,
                                                            code=1).stderr)
        self.call("note", "resolve", claim, env=first)
        self.call("task", "note", item, "claimed: released, taking it", env=second)

    def test_a_claim_note_prints_the_session_that_holds_it(self):
        """sd:15718: `sd task show` and `sd note list` name a claim's stored session; a claim with none and every
        other note print as before, and a session's line break cannot start a line of its own."""
        first = self.harness("session-first")
        item = json.loads(self.call("task", "add", "--priority", "3", "Alert", "--json", env=first).stdout)["item"]["id"]
        self.call("task", "note", item, "plain", env=first)
        with database(home=self.home) as connection:
            for body, session in ((" Claimed: triaging", "session-first"), ("claimed: nobody", None),
                                  ("claimed: broken", "one\ntwo")):
                sd_db.add_note(connection, item, "comment", body, session=session)
            notes = {row["body"]: (row["id"], row["timestamp"][:10]) for row in sd_db.item_notes(connection, item)}
        shown = self.call("task", "show", item).stdout.splitlines()
        listed = self.call("note", "list", item).stdout.splitlines()
        for body, said in (("plain", ""), (" Claimed: triaging", "session session-first"), ("claimed: nobody", ""),
                           ("claimed: broken", "session one two")):
            with self.subTest(body=body):
                note, day = notes[body]
                self.assertIn(f"  note #{note} · comment{said and f' · {said}'}: {body}", shown)
                self.assertIn(f"- [comment #{note} {day}{said and f', {said}'}] {body.strip()}", listed)

    def test_a_status_move_records_the_harness_session_id(self):
        """pack sd:6046: `sd task status` recorded the user where add and note record the session."""
        item = json.loads(self.call("task", "add", "--priority", "3", "Moved by a session", "--json", env=self.harness()).stdout)
        state = json.loads(self.call("task", "status", item["item"]["id"], "in_progress", "--json",
                                     env=self.harness("session-under-test")).stdout)
        self.assertEqual([(note["body"].split(" by ")[0], note["session"]) for note in state["notes"]],
                         [("opened as planning", getpass.getuser()), ("planning -> in_progress", "session-under-test")])

    def test_a_note_under_ai_agent_records_the_plain_session_id(self):
        """pack sd:6046: Claude Code sets `AI_AGENT` in the lead's Bash as in a teammate's, so it tells
        neither apart; a mark from it hid the lead's own notes from its trail."""
        lead = self.harness("session-under-test", "claude-code_2-1-303_agent")
        item = json.loads(self.call("task", "add", "--priority", "3", "Filed by the lead", "--json", env=lead).stdout)["item"]["id"]
        state = json.loads(self.call("task", "note", item, "Lead ruling", "--kind", "decision", "--json",
                                     env=lead).stdout)
        self.assertEqual([note["session"] for note in state["notes"]], ["session-under-test", "session-under-test"])

    def test_a_teammate_records_its_mark_and_a_mark_from_another_session_marks_nothing(self):
        """pack sd:6046: a teammate shares its lead's session id; `bin/sd-session-beat` exports
        `SD_AGENT_SESSION=<session>:<agent>` into its Bash call, and add, note and status record it."""
        mate = self.harness("session-under-test", mark="session-under-test:agent-1")
        item = json.loads(self.call("task", "add", "--priority", "3", "Filed by a teammate", "--json", env=mate).stdout)["item"]["id"]
        self.call("task", "note", item, "Teammate ruling", "--kind", "decision", env=mate)
        self.call("task", "status", item, "in_progress", env=mate)
        stray = self.harness("session-under-test", mark="session-other:agent-1")
        state = json.loads(self.call("task", "note", item, "Lead note", "--json", env=stray).stdout)
        self.assertEqual([note["session"] for note in state["notes"]],
                         ["session-under-test:agent-1"] * 3 + ["session-under-test"])

    def test_the_beat_hooks_rewrite_runs_sd_under_the_teammates_mark(self):
        """pack sd:6046: the command `bin/sd-session-beat` hands back, run by a shell as Claude Code
        runs it, records the teammate's mark; the lead's call comes back unchanged."""
        item = json.loads(self.call("task", "add", "--priority", "3", "Shared", "--json", env=self.harness()).stdout)["item"]["id"]
        command = f"{shlex.quote(sys.executable)} {ROOT / 'bin' / 'sd'} task note {item} Marked --json"

        def rewritten(payload: dict) -> str:
            done = subprocess.run([sys.executable, str(ROOT / "bin" / "sd-session-beat")], check=False,
                                  input=json.dumps({"hook_event_name": "PreToolUse", "session_id": "session-under-test",
                                                    "tool_name": "Bash", "tool_input": {"command": command},
                                                    **payload}),
                                  capture_output=True, text=True, env=clean_environment(HOME=str(self.home)))
            self.assertEqual((done.returncode, done.stderr), (0, ""))
            return json.loads(done.stdout)["hookSpecificOutput"]["updatedInput"]["command"] if done.stdout else ""

        self.assertEqual(rewritten({}), "")
        ran = subprocess.run(["/bin/sh", "-c", rewritten({"agent_id": "agent-1"})], capture_output=True, text=True,
                             env=clean_environment(HOME=str(self.home), CLAUDE_CODE_SESSION_ID="session-under-test"),
                             check=True)
        self.assertEqual(json.loads(ran.stdout)["note"]["session"], "session-under-test:agent-1")

    def done_item(self, *merge_note):
        """A task closed by hand, optionally carrying a merge comment first."""
        item = json.loads(self.call("task", "add", "--priority", "3", "Delivered twice", "--json").stdout)["item"]["id"]
        if merge_note:
            self.call("task", "note", item, "--body", merge_note[0])
        self.call("task", "status", item, "done")
        return item

    def test_a_note_on_a_done_item_names_its_delivery_and_still_lands(self):
        """sd:1317: two lanes worked one item, and the second lane's note on the
        already-done row went in without remark. The note still lands."""
        sha = "a" * 40
        item = self.done_item(
            f"Code delivery https://github.com/example/repo/pull/336 at {sha}\n{{}}")
        since = json.loads(self.call("store", "item", item, "--json").stdout)["item"]["status_since"]
        result = self.call("task", "note", item, "--kind", "decision",
                           "--body", "Late decision", "--json")
        self.assertRegex(result.stderr, rf"sd: advisory: \S+ sd:{item} is done since {since[:10]}, delivered by #336")
        self.assertEqual("Late decision", json.loads(result.stdout)["note"]["body"])

    def test_a_done_item_without_a_merge_comment_says_none_is_recorded(self):
        item = self.done_item()
        result = self.call("task", "note", item, "--body", "Late note")
        self.assertRegex(result.stderr, rf"sd: advisory: \S+ sd:{item} is done since")
        self.assertIn("no delivery is recorded", result.stderr)
        notes = json.loads(self.call("store", "item", item, "--json").stdout)["notes"]
        self.assertEqual("Late note", notes[-1]["body"])

    def test_a_delivery_with_no_pull_request_names_its_commit(self):
        """The transition sentence `--delivered-by` and `sd work deliver` write."""
        sha = "b" * 40
        item = json.loads(self.call("task", "add", "--priority", "3", "Delivered", "--json").stdout)["item"]["id"]
        with database(sd_db.default_path(self.home), write=True) as connection:
            workflow.change_status(connection, item, "done", who="fixture",
                                   reason=f"delivered at {sha} on origin/main")
        result = self.call("task", "note", item, "--body", "Late note")
        self.assertIn(f"delivered by commit {sha[:12]}", result.stderr)

    def test_a_hand_close_that_names_a_commit_names_no_delivery(self):
        """pack sd:14488: the advisory read `delivered at <sha>` anywhere in a status note."""
        sha = "b" * 40
        item = json.loads(self.call("task", "add", "--priority", "3", "Duplicate", "--json").stdout)["item"]["id"]
        with database(sd_db.default_path(self.home), write=True) as connection:
            workflow.change_status(connection, item, "done", who="fixture",
                                   reason=f"duplicate, never delivered at {sha} on origin/main")
        result = self.call("task", "note", item, "--body", "Late note")
        self.assertNotIn("delivered by commit", result.stderr)
        self.assertIn("no delivery is recorded", result.stderr)

    def question(self, item, body="Which store?\nOption: Pack store (Recommended)\nOption: Database rows"):
        return json.loads(self.call("task", "note", item, body, "--kind", "question", "--json").stdout)["note"]["id"]

    def test_answers_records_the_decision_and_resolves_the_question_in_one_write(self):
        """sd:5014: a decision note left its question in Decisions waiting until a second verb resolved it."""
        item = json.loads(self.call("task", "add", "--priority", "3", "Asks", "--json").stdout)["item"]["id"]
        asked = self.question(item)
        state = json.loads(self.call("task", "note", item, "Database rows", "--kind", "decision",
                                     "--answers", asked, "--json").stdout)
        self.assertEqual((state["note"]["kind"], state["note"]["body"]),
                         ("decision", f"Ruling on note #{asked}: Database rows"))
        self.assertTrue(next(note for note in state["notes"] if note["id"] == asked)["resolved_at"])
        with database(sd_db.default_path(self.home), write=False) as connection:
            self.assertEqual([row["id"] for row in sd_db.reads.open_notes(connection, "question")], [])
        self.assertNotIn("Decisions waiting", self.call("today").stdout)

    def sweep_wait(self, realm="personal", kind="followup"):
        """A wait the sweep filed (`<realm>-sweep:gmail-<id>`, owed by others) and the question it asked."""
        self.waits = getattr(self, "waits", 0) + 1
        item = json.loads(self.call("task", "add", "--kind", kind, "--ref", f"{realm}-sweep:gmail-m{self.waits}", "--owed-by",
                                    "others", "--priority", "3", "Reply from the landlord", "--json").stdout)["item"]["id"]
        return item, self.question(item, workflow.SWEEP_WAIT_QUESTION.format(realm=realm))

    def status(self, item):
        return json.loads(self.call("store", "item", item, "--json").stdout)["item"]["status"]

    def test_answers_close_it_on_the_sweeps_wait_question_closes_the_followup(self):
        """sd:13023 round 9, class: every way the sweep's wait question is answered. `--answers` resolved it and
        left the followup open (it went to `done` only through the dashboard's handler)."""
        for words in (("Close it",), ("Close it (Recommended)",), ("Reply seen", "--option", "Close it")):
            with self.subTest(words=words):
                item, asked = self.sweep_wait()
                self.call("task", "note", item, *words, "--kind", "decision", "--answers", asked)
                self.assertEqual(self.status(item), "done")

    def test_a_run_limited_to_action_notes_writes_no_decision_and_no_answer(self):
        """Lead review of build/sd-3728 (sd:13023), trust boundary: the mail sweep may run any `sd task note`, so a
        hostile mail could answer a wait's question and close it. Its run sets `SD_NOTE_KINDS=action`, which `sd`
        reads after it parsed the line, so no flag order, `=` form or short flag gets past it."""
        limited = {**self.environment, "SD_NOTE_KINDS": "action"}
        item, asked = self.sweep_wait()
        before = self.call("task", "show", item, "--json").stdout
        for line in ((item, "Close it", "--kind", "decision", "--answers", asked),
                     (item, "Close it", "--kind=decision", f"--answers={asked}"),
                     ("--answers", asked, "--kind", "decision", item, "Close it"),
                     (f"--ans={asked}", "--ki=decision", item, "--body", "Close it"),
                     (item, "Seen", "--kind", "decision", "--answers", asked, "--option", "Close it"),
                     (item, "--kind", "action", "--kind", "decision", "Close it", "--answers", asked),
                     (item, "Close it", "--answers", asked), (item, "Close it", "--kind", "action", "--answers", asked),
                     (item, "Close it", "--kind", "decision"), (item, "Close it?", "--kind", "question"),
                     (item, "A remark"), (item, "A change", "--kind", "proposal")):
            with self.subTest(line=line):
                self.call("task", "note", *line, code=1, env=limited)
                self.assertEqual(self.call("task", "show", item, "--json").stdout, before)
        for kinds in ("", "Action", "decisions"):  # a limit that names no known kind allows none
            with self.subTest(kinds=kinds):
                self.call("task", "note", item, "Close it", "--kind", "decision", "--answers", asked, code=1,
                          env={**limited, "SD_NOTE_KINDS": kinds})
        self.call("task", "note", item, "The landlord moved the date", "--kind", "action", env=limited)
        self.assertEqual(self.status(item), "planning")

    def test_a_run_that_may_write_decisions_answers_only_with_the_answer_word(self):
        """sd:15857. An answer read as a `decision`, so a run allowed decision notes could answer a waiting question:
        the morning run rules routine questions and must answer none. An answer is the word `answer` in the list."""
        item = json.loads(self.call("task", "add", "--priority", "3", "Asks", "--json").stdout)["item"]["id"]
        asked = self.question(item)
        limited = {**self.environment, "SD_NOTE_KINDS": "comment,question,decision"}
        self.call("task", "note", item, "Routine: keep the default", "--kind", "decision", env=limited)
        self.call("task", "note", item, "A remark", env=limited)
        self.call("task", "note", item, "Which one?\nOption: A (Recommended)\nOption: B", "--kind", "question", env=limited)
        before = self.call("task", "show", item, "--json").stdout
        for line in ((item, "Database rows", "--kind", "decision", "--answers", asked),
                     (item, "Database rows", "--kind=decision", f"--answers={asked}"),
                     (item, "Database rows", "--kind", "decision", "--a", asked),
                     (f"--ans={asked}", "--ki=decision", item, "--body", "Database rows"),
                     (item, "Database rows", "--kind", "decision", "--answer", asked),
                     (item, "Seen", "--kind", "decision", "--answers", asked, "--option", "Database rows"),
                     (item, "Database rows", "--answers", asked)):
            with self.subTest(line=line):
                refused = self.call("task", "note", *line, code=1, env=limited)
                self.assertIn("not an answer", refused.stdout + refused.stderr)
                self.assertIn("SD_NOTE_KINDS", refused.stdout + refused.stderr)
                self.assertEqual(self.call("task", "show", item, "--json").stdout, before)
        self.call("task", "note", item, "A change", "--kind", "proposal", code=1, env=limited)  # a kind not listed
        # `answer` alone names the answer and nothing else: a bare decision refuses, the answer passes.
        only = {**self.environment, "SD_NOTE_KINDS": "answer"}
        self.call("task", "note", item, "Routine", "--kind", "decision", code=1, env=only)
        state = json.loads(self.call("task", "note", item, "Database rows", "--ki=decision", f"--a={asked}", "--json",
                                     env={**limited, "SD_NOTE_KINDS": "comment, question, decision, answer"}).stdout)
        self.assertEqual((state["note"]["kind"], state["note"]["body"]),
                         ("decision", f"Ruling on note #{asked}: Database rows"))

    def test_a_park_it_answer_parks_the_item_and_the_runs_skip_keeps_the_park(self):
        """sd:15300: a ruling that kept a building item out of the build queue left it in_progress, the run's
        skip set it ready, and auto-pickup built it again. `Park it` parks it by hand, in the answer's write."""
        body = "Keep it out of the build queue?\nOption: Park it (Recommended)\nOption: Build it again"
        for words in (("Park it",), ("Park it (Recommended)",), ("Standing item", "--option", "Park it")):
            with self.subTest(words=words):
                item = json.loads(self.call("task", "add", "--priority", "3", "Standing", "--json").stdout)["item"]["id"]
                with database(sd_db.default_path(self.home), write=True) as connection:
                    for status in ("ready", "in_progress"):
                        workflow.change_status(connection, item, status, who="fixture")
                asked = self.question(item, body)
                self.call("task", "note", item, *words, "--kind", "decision", "--answers", asked)
                self.assertEqual(self.status(item), "parked")
                with database(sd_db.default_path(self.home), write=True) as connection:
                    sd_db.writes.transition(connection, item, "ready", who="build", reason="skipped by run r1")
                    row = connection.execute("SELECT status, fields FROM item WHERE id = ?", (item,)).fetchone()
                    self.assertEqual((row["status"], sd_db.writes.status_under_park(row)), ("parked", "ready"))
                    self.assertIn(f" on question #{asked}", sd_db.writes.park_record(row)["hand"])
        other = json.loads(self.call("task", "add", "--priority", "3", "Builds", "--json").stdout)["item"]["id"]
        self.call("task", "note", other, "Build it again", "--kind", "decision", "--answers", self.question(other, body))
        self.assertEqual(self.status(other), "planning")

    def test_a_park_it_option_marked_in_front_parks_the_item(self):
        """sd:15507: a question may mark its pick in front (`writes.MARKED`), and the dashboard posts the option as
        written; `picks` read a trailing mark only, so the answer resolved the question and parked nothing."""
        for option in ("(Recommended) Park it", "Recommended: Park it", "recommended:park it"):
            for words in ((option,), ("Standing item", "--option", option)):
                with self.subTest(words=words):
                    item = json.loads(self.call("task", "add", "--priority", "3", "Standing", "--json").stdout)["item"]["id"]
                    asked = self.question(item, f"Keep it out?\nOption: Build it again\nOption: {option}")
                    self.call("task", "note", item, *words, "--kind", "decision", "--answers", asked)
                    self.assertEqual(self.status(item), "parked")
        for words in ("Recommended: Build it again", "Recommended: Park its twin", "Not recommended: Park it"):
            with self.subTest(words=words):
                item = json.loads(self.call("task", "add", "--priority", "3", "Builds", "--json").stdout)["item"]["id"]
                asked = self.question(item, "Keep it out?\nOption: Recommended: Build it again\nOption: Park it")
                self.call("task", "note", item, words, "--kind", "decision", "--answers", asked)
                self.assertEqual(self.status(item), "planning")

    def test_an_offered_option_that_starts_with_park_it_parks_the_item(self):
        """sd:16651: `Park it until ...` was offered and picked, `picks` read the bare label only, and auto-pickup
        built the item again."""
        body = ("Keep it out?\nOption: Park it until café #2 opens (Recommended)\nOption: Park it, and file the idea\n"
                "Option: Park its twin\nOption: Do not park it")
        for words, status in (
                (("Park it until café #2 opens (Recommended)",), "parked"), (("park it until café #2 opens",), "parked"),
                (("Not now", "--option", "Park it until café #2 opens"), "parked"),
                (("Park it, and file the idea",), "parked"),
                (("Park its twin",), "planning"), (("Do not park it",), "planning"),
                (("Park it only if the build fails",), "planning")):  # in words, no offered option
            with self.subTest(words=words):
                item = json.loads(self.call("task", "add", "--priority", "3", "Waits", "--json").stdout)["item"]["id"]
                self.call("task", "note", item, *words, "--kind", "decision", "--answers", self.question(item, body))
                self.assertEqual(self.status(item), status)

    def test_answers_keep_waiting_and_other_questions_leave_the_followup_open(self):
        item, asked = self.sweep_wait()
        self.call("task", "note", item, "Keep waiting", "--kind", "decision", "--answers", asked)
        self.assertEqual(self.status(item), "planning")
        other, asked = self.sweep_wait()
        plain = self.question(other, "Close the thread?\nOption: Close it (Recommended)\nOption: Not yet")
        self.call("task", "note", other, "Close it", "--kind", "decision", "--answers", plain)
        self.assertEqual(self.status(other), "planning")

    def test_answers_refuses_and_writes_nothing(self):
        item = json.loads(self.call("task", "add", "--priority", "3", "Asks", "--json").stdout)["item"]["id"]
        other = json.loads(self.call("task", "add", "--priority", "3", "Asks too", "--json").stdout)["item"]["id"]
        asked, theirs = self.question(item), self.question(other)
        comment = json.loads(self.call("task", "note", item, "Plain", "--json").stdout)["note"]["id"]
        settled = self.question(item, "Settled?\nOption: Yes (Recommended)\nOption: No")
        self.call("note", "resolve", settled)
        for name, flags, said in (
                ("no decision kind", ("--answers", asked), "--kind decision"),
                ("not a question", ("--kind", "decision", "--answers", comment), "is a comment, not a question"),
                ("another item", ("--kind", "decision", "--answers", theirs), f"belongs to sd:{other}"),
                ("resolved", ("--kind", "decision", "--answers", settled), "already resolved"),
                ("missing", ("--kind", "decision", "--answers", 999999), "no note 999999")):
            with self.subTest(name):
                before = [json.loads(self.call("task", "show", row, "--json").stdout) for row in (item, other)]
                refused = self.call("task", "note", item, "Answer", *flags, code=1)
                self.assertIn(said, refused.stderr)
                self.assertEqual([json.loads(self.call("task", "show", row, "--json").stdout)
                                  for row in (item, other)], before)

    def test_answers_writes_both_or_neither(self):
        """A resolve that fails after the ruling is written leaves no ruling behind."""
        item = json.loads(self.call("task", "add", "--priority", "3", "Asks", "--json").stdout)["item"]["id"]
        asked = self.question(item)
        before = json.loads(self.call("task", "show", item, "--json").stdout)
        args = argparse.Namespace(item=item, kind="decision", answers=asked)
        with database(sd_db.default_path(self.home), write=True) as connection, \
                unittest.mock.patch.object(workflow, "resolve_item_note", side_effect=workflow.WorkflowError("cut")):
            with self.assertRaises(workflow.WorkflowError):
                sd_work._answer(workflow, connection, args, "Pack store", "tester", None)
        self.assertEqual(json.loads(self.call("task", "show", item, "--json").stdout), before)

    def batch_question(self):
        """A filed review batch with one Approve-or-Reject question: the batch and the question's note."""
        import sd_db.review as review

        with database(home=self.home) as connection:
            item = review.file(connection, {
                "schema": 1, "queue": "nightly", "batch": "2026-10-18", "title": "Nightly review 2026-10-18",
                "source": "system@6c4317b", "mode": "open", "context": {"purpose": "Fixture batch.", "rubric": ["Pick the option that fits."], "feeds": "This test."},
                "questions": [{"subject": "cap-retries", "text": "Suggestion: cap retries.",
                               "options": ["Approve", "Reject"]}]}, who="fixture")["item"]
            connection.commit()
            return item, review.read(connection, item)["questions"][0]["note"]

    def test_option_rules_a_review_batch_question_and_approve_files_a_task(self):
        """sd:5065: `--option` rules a batch question from the CLI, as `review.rule` does."""
        item, asked = self.batch_question()
        state = json.loads(self.call("task", "note", item, "Worth a try", "--kind", "decision",
                                     "--answers", asked, "--option", "approve", "--json").stdout)
        self.assertRegex(state["note"]["body"], rf"^Ruling on note #{asked}: Approve -> sd:\d+$")
        self.assertTrue(next(note for note in state["notes"] if note["id"] == asked)["resolved_at"])
        self.assertIn(f"On note #{asked}: Worth a try", [note["body"] for note in state["notes"]])
        filed = int(state["note"]["body"].rsplit("sd:", 1)[1])
        self.assertEqual(json.loads(self.call("task", "show", filed, "--json").stdout)["item"]["kind"], "task")

    def test_option_on_a_batch_takes_the_exact_spelling_before_a_case_folded_one(self):
        """Review of build/sd-1624: a batch question may offer `Use Foo` and `Use foo`; `--option 'Use foo'`
        ruled `Use Foo`, the first case-folded match."""
        import sd_db.review as review

        with database(home=self.home) as connection:
            item = review.file(connection, {
                "schema": 1, "queue": "nightly", "batch": "2026-10-19", "title": "Nightly review 2026-10-19",
                "source": "system@6c4317b", "mode": "open", "context": {"purpose": "Fixture batch.",
                "rubric": ["Pick the option that fits."], "feeds": "This test."},
                "questions": [{"subject": "case", "text": "Which spelling?", "options": ["Use Foo", "Use foo"]}]},
                who="fixture")["item"]
            connection.commit()
            asked = review.read(connection, item)["questions"][0]["note"]
        state = json.loads(self.call("task", "note", item, "Use foo", "--kind", "decision", "--answers", asked,
                                     "--option", "Use foo", "--json").stdout)
        self.assertEqual(state["note"]["body"], f"Ruling on note #{asked}: Use foo")

    def test_an_approval_task_records_the_session_and_the_ruling_the_user(self):
        """pack sd:6046: the task an approval files is the session's, so its trail lists it; the ruling
        and its comment keep the user, because the Review page shows their session as "ruled by"."""
        item, asked = self.batch_question()
        state = json.loads(self.call("task", "note", item, "Worth a try", "--kind", "decision", "--answers", asked,
                                     "--option", "approve", "--json", env=self.harness("session-under-test")).stdout)
        filed = json.loads(self.call("task", "show", int(state["note"]["body"].rsplit("sd:", 1)[1]), "--json").stdout)
        self.assertEqual([note["session"] for note in filed["notes"]], ["session-under-test"])
        self.assertEqual({note["session"] for note in state["notes"] if note["id"] > asked}, {getpass.getuser()})

    def test_a_cli_ruling_records_its_harness_session_and_shows_in_that_sessions_trail(self):
        """pack sd:6046: a CLI ruling keeps the user as "ruled by"; its session went nowhere, so the session's
        compact trail missed its own ruling. `harness_session` keeps it, a teammate's mark included."""
        import sd_db.review as review

        with database(home=self.home) as connection:
            item = review.file(connection, {
                "schema": 1, "queue": "nightly", "batch": "2026-10-18", "title": "Nightly review 2026-10-18",
                "source": "system@6c4317b", "mode": "open", "context": {"purpose": "Fixture batch.", "rubric": ["Pick the option that fits."], "feeds": "This test."},
                "questions": [{"subject": f"cap-{number}", "text": f"Suggestion: cap {number}.",
                               "options": ["Approve", "Reject"]} for number in range(3)]}, who="fixture")["item"]
            connection.commit()
            questions = [question["note"] for question in review.read(connection, item)["questions"]]
        ruled = {}
        for asked, (env, session) in zip(questions, (
                (self.harness("session-under-test"), "session-under-test"),
                (self.harness("session-under-test", mark="session-under-test:agent-1"), "session-under-test:agent-1"),
                (self.harness(), None)), strict=True):
            state = json.loads(self.call("task", "note", item, "Worth a try", "--kind", "decision", "--answers",
                                         asked, "--option", "reject", "--json", env=env).stdout)
            mine = [note for note in state["notes"] if note["id"] > max(*questions, *ruled.values())]
            self.assertEqual([(note["kind"], note["session"], note["harness_session"]) for note in mine],
                             [("comment", getpass.getuser(), session), ("decision", getpass.getuser(), session)])
            ruled[session] = state["note"]["id"]
        with database(sd_db.default_path(self.home), write=False) as connection:
            for session in ("session-under-test", "session-under-test:agent-1"):
                self.assertEqual([row["id"] for row in sd_db.reads.session_trail(connection, session, limit=10)],
                                 [ruled[session]])

    def test_option_refuses_an_unknown_label_or_a_plain_question_and_writes_nothing(self):
        """sd:5065: an unknown label names the valid ones; `--option` needs `--answers` on a batch question."""
        item, asked = self.batch_question()
        plain = json.loads(self.call("task", "add", "--priority", "3", "Asks", "--json").stdout)["item"]["id"]
        question = self.question(plain)
        for name, row, flags, said in (
                ("unknown label", item, ("--answers", asked, "--option", "Maybe"), "its options are Approve, Reject"),
                ("no --answers", item, ("--option", "Approve"), "--option needs --answers"),
                ("not its option", plain, ("--answers", question, "--option", "Approve"),
                 "its options are Pack store, Database rows")):
            with self.subTest(name):
                before = json.loads(self.call("task", "show", row, "--json").stdout)
                refused = self.call("task", "note", row, "Answer", "--kind", "decision", *flags, code=1)
                self.assertIn(said, refused.stderr)
                self.assertEqual(json.loads(self.call("task", "show", row, "--json").stdout), before)

    def test_option_writes_the_comment_and_the_ruling_or_neither(self):
        """sd:5065: a ruling refused after the comment is written leaves no comment behind."""
        import sd_db.review as review

        item, asked = self.batch_question()
        before = json.loads(self.call("task", "show", item, "--json").stdout)
        args = argparse.Namespace(item=item, kind="decision", answers=asked, option="Reject")
        with database(sd_db.default_path(self.home), write=True) as connection, \
                unittest.mock.patch.object(review, "rule", side_effect=review.ReviewError("cut")):
            with self.assertRaises(review.ReviewError):
                sd_work._answer(workflow, connection, args, "Not now", "tester", None)
        self.assertEqual(json.loads(self.call("task", "show", item, "--json").stdout), before)

    def test_answers_on_a_batch_question_without_option_names_the_option_to_give(self):
        """sd:5065: the refusal on sd:5038 was a dead end; it now names `--option` and the labels."""
        item, asked = self.batch_question()
        refused = self.call("task", "note", item, "Approve", "--kind", "decision", "--answers", asked, code=1)
        self.assertIn("--option LABEL, one of Approve, Reject", refused.stderr)

    def test_answers_refuses_a_review_batch_question(self):
        """A batch question is Review's: its ruling may file a task, which `review.rule` writes and a note does not.
        sd:10097: a `review:` ref alone is no batch; the batch is what `review.read` reads."""
        item, asked = self.batch_question()
        before = json.loads(self.call("task", "show", item, "--json").stdout)
        refused = self.call("task", "note", item, "Pack store", "--kind", "decision", "--answers", asked, code=1)
        self.assertIn("review batch", refused.stderr)
        self.assertEqual(json.loads(self.call("task", "show", item, "--json").stdout), before)

    def test_option_rules_a_question_on_a_review_ref_item_that_is_no_batch(self):
        """sd:10097: an item a lane review filed has a `review:` ref but no batch header, so
        `review.read` refused it, the question had no parsed options and every --option was
        refused. The labels now come from the question's own `Option:` lines."""
        body = ("Skipped on build/example: the fix needs helpers that exist only on another branch.\n"
                "Option: Build it after build/example merges, on top of that branch (Recommended)\n"
                "Option: Build a main-side guard now: Retry and Build by item refuse or go fresh")
        with database(home=self.home) as connection:
            item = sd_db.create_item(connection, kind="task", title="Finding", source="task-ref",
                                     external_id="review:build-example-lane-move")
            connection.commit()
        asked = self.question(item, body)
        before = json.loads(self.call("task", "show", item, "--json").stdout)
        refused = self.call("task", "note", item, "Maybe", "--kind", "decision", "--answers", asked,
                            "--option", "Maybe", code=1)
        self.assertIn("its options are Build it after build/example merges, on top of that branch, "
                      "Build a main-side guard now", refused.stderr)
        self.assertEqual(json.loads(self.call("task", "show", item, "--json").stdout), before)
        label = "build it after build/example merges, on top of that branch"
        state = json.loads(self.call("task", "note", item, "Once it lands", "--kind", "decision",
                                     "--answers", asked, "--option", label, "--json").stdout)
        self.assertEqual(state["note"]["body"], f"Ruling on note #{asked}: Build it after build/example merges, "
                                                "on top of that branch: Once it lands")
        self.assertTrue(next(note for note in state["notes"] if note["id"] == asked)["resolved_at"])
        plain = self.question(item, body)
        state = json.loads(self.call("task", "note", item, "Build a main-side guard now", "--kind", "decision",
                                     "--answers", plain, "--json").stdout)
        self.assertEqual(state["note"]["body"], f"Ruling on note #{plain}: Build a main-side guard now")

    def test_option_rules_a_round_cap_question_with_its_text_as_the_reason(self):
        """Lead review at bd0266331: `--answers Q --option LABEL` with a reason wrote `LABEL: TEXT`, which the
        strict form refused, so neither advertised option worked. A `N: verb` line in TEXT contradicts a whole
        answer, so that is still refused. A question a run reopened over an older answer is ruled the same way."""
        body = ("Build run " + "a" * 32 + ": past the cap of 3 blocking review rounds per item (sd:1 4).\n"
                "1. a.py:1 one\n2. a.py:2 two\nOption: Fix each blocker in the next build (Recommended)\n"
                "Option: Reject each blocker and deliver")
        item = json.loads(self.call("task", "add", "--priority", "3", "Capped", "--json").stdout)["item"]["id"]
        for label, text, lines in (
                ("Fix each blocker in the next build", "both reproduce,\n2 tests show it",
                 "1: fix - both reproduce, 2 tests show it\n2: fix - both reproduce, 2 tests show it"),
                ("Reject each blocker and deliver", "Reject each blocker and deliver",
                 "1: reject - Reject each blocker and deliver\n2: reject - Reject each blocker and deliver")):
            with self.subTest(label):
                asked = self.question(item, body)
                with database(home=self.home) as connection:
                    sd_db.add_note(connection, int(item), "decision", f"Ruling on note #{asked}: FIX both")
                    connection.commit()
                refused = self.call("task", "note", item, "1: fix - a\n2: file - b", "--kind", "decision",
                                    "--answers", asked, "--option", label, code=1)
                self.assertIn("answer one line per blocker", refused.stderr)
                state = json.loads(self.call("task", "note", item, text, "--kind", "decision", "--answers", asked,
                                             "--option", label, "--json").stdout)
                self.assertEqual(state["note"]["body"], f"Ruling on note #{asked}: {lines}")
                self.assertTrue(next(note for note in state["notes"] if note["id"] == asked)["resolved_at"])

    def test_option_takes_the_exact_spelling_before_a_case_folded_one(self):
        """Review of build/sd-1624: with `Use Foo (Recommended)` and `Use foo`, `--option 'Use foo'`
        recorded `Use Foo`, the first case-folded match."""
        item = json.loads(self.call("task", "add", "--priority", "3", "Asks", "--json").stdout)["item"]["id"]
        asked = self.question(item, "Which?\nOption: Use Foo (Recommended)\nOption: Use foo")
        state = json.loads(self.call("task", "note", item, "Use foo", "--kind", "decision", "--answers", asked,
                                     "--option", "Use foo", "--json").stdout)
        self.assertEqual(state["note"]["body"], f"Ruling on note #{asked}: Use foo")

    def test_answers_rules_a_question_with_no_options_on_a_review_ref_item(self):
        """sd:8975: a plain question on a review-ref item has no label to name, so --option
        cannot rule it; `--answers` records the decision and resolves it as on any item."""
        with database(home=self.home) as connection:
            item = sd_db.create_item(connection, kind="task", title="Finding", source="task-ref",
                                     external_id="review:example-9")
            # A question from before `check_question` (pack sd:6708) has no `Option:` lines.
            asked = connection.execute(
                "INSERT INTO note (item, timestamp, kind, body) VALUES (?, ?, 'question', ?)",
                (item, "2026-11-15T20:00:00+00:00", "Do taps and nudges look the same?")).lastrowid
            connection.commit()
        state = json.loads(self.call("task", "note", item, "Confirm destructive taps only",
                                     "--kind", "decision", "--answers", asked, "--json").stdout)
        self.assertEqual((state["note"]["kind"], state["note"]["body"]),
                         ("decision", f"Ruling on note #{asked}: Confirm destructive taps only"))
        self.assertTrue(next(note for note in state["notes"] if note["id"] == asked)["resolved_at"])

    def test_an_ordinary_question_on_a_review_batch_takes_the_linked_decision_path(self):
        """sd:10505: a question asked on a batch after its header's count is no batch question;
        it was sent to `review.rule`, which refused it with and without --option."""
        item, _ = self.batch_question()
        asked = self.question(item)
        state = json.loads(self.call("task", "note", item, "Database rows", "--kind", "decision",
                                     "--answers", asked, "--json").stdout)
        self.assertEqual(state["note"]["body"], f"Ruling on note #{asked}: Database rows")
        self.assertTrue(next(note for note in state["notes"] if note["id"] == asked)["resolved_at"])
        picked = self.question(item)
        state = json.loads(self.call("task", "note", item, "Pack store", "--kind", "decision",
                                     "--answers", picked, "--option", "pack store", "--json").stdout)
        self.assertEqual(state["note"]["body"], f"Ruling on note #{picked}: Pack store")

    def test_all_public_note_kinds_parse_and_persist_without_internal_kinds(self):
        self.assertEqual(set(NOTE_KINDS), {"comment", "action", "question", "decision", "proposal"})
        state = json.loads(self.call("task", "add", "--priority", "3", "Parent task", "--json").stdout)
        item = state["item"]["id"]
        initial_notes = state["notes"]
        initial_ids = {note["id"] for note in initial_notes}
        # pack sd:6708: a question carries its options and a pick, or the CLI refuses it and writes nothing.
        refused = self.call("task", "note", item, "--kind", "question", "--body", "Recorded question", code=1)
        self.assertIn("two or more `Option:` lines and one recommended", refused.stderr)
        for kind in NOTE_KINDS:
            with self.subTest(kind=kind):
                body = f"Recorded {kind}" + ("\nOption: Yes (Recommended)\nOption: No" if kind == "question" else "")
                state = json.loads(self.call("task", "note", item, "--kind", kind,
                    "--body", body, "--if-revision", state["revision"], "--json").stdout)
                self.assertEqual(state["note"]["kind"], kind)
                self.assertEqual(state["note"]["body"], body)
        before = json.loads(self.call("store", "item", item, "--json").stdout)
        self.assertEqual([note["kind"] for note in before["notes"] if note["id"] not in initial_ids], list(NOTE_KINDS))
        self.assertEqual([note for note in before["notes"] if note["id"] in initial_ids], initial_notes)
        self.call("task", "note", item, "--body", "Forged history", "--kind", "status_change", code=2)
        self.assertEqual(json.loads(self.call("store", "item", item, "--json").stdout), before)
        help_text = self.call("task", "note", "--help").stdout
        self.assertIn("{" + ",".join(NOTE_KINDS) + "}", help_text)
        self.assertIn("default: comment", help_text)

    def test_task_add_files_every_hand_filed_kind_and_no_produced_one(self):
        """sd:730. Four item kinds shipped in migration 009 with no producer.

        `--kind` is the producer, and it is deliberately narrower than the
        CHECK: the kinds left out each have a maker of their own. `idea` is
        filed here since sd:11217 folded the two hand ideas into it; it is a
        draft article only with a `piece`, which this verb never sets.
        """
        self.assertEqual(workflow.HAND_KINDS, ("task", "followup", "idea"))
        default = json.loads(self.call("task", "add", "--priority", "3", "Standalone work", "--json").stdout)
        self.assertEqual(default["item"]["kind"], "task")

        filed = {}
        for kind in workflow.HAND_KINDS:
            with self.subTest(kind=kind):
                state = json.loads(
                    self.call("task", "add", "--priority", "3", f"A {kind}", "--kind", kind, "--json").stdout)
                self.assertEqual(state["item"]["kind"], kind)
                readback = json.loads(
                    self.call("store", "item", state["item"]["id"], "--json").stdout)
                self.assertEqual(readback["item"]["kind"], kind)
                self.assertEqual(readback["revision"], state["revision"])
                filed[kind] = state["item"]["id"]

        # `personal` and `skill-review` left item.kind (sd:7004).
        for kind in ("work", "report", "dep", "skill-review", "personal", "proposal", "nonsense"):
            with self.subTest(refused=kind):
                refused = self.call("task", "add", "--priority", "3", f"Not a {kind}", "--kind", kind, code=2)
                self.assertIn("invalid choice", refused.stderr)

        rows = json.loads(self.call("store", "items", "--json").stdout)
        self.assertEqual(sorted(row["id"] for row in rows),
                         sorted([default["item"]["id"], *filed.values()]))

    def test_a_repo_less_kind_is_filed_off_the_checkout_it_was_typed_in(self):
        """`idea` and `idea` carry no repository.

        The group is read by asking for exactly that -- `backlog_items(repo=
        NO_REPO)` -- so an idea row that took the checkout cwd happened
        to be in would be absent from the one query written to list it.
        `--no-repo` is implied and not required; `--here` asks for the
        repository the kind cannot have and is refused rather than ignored.
        """
        root = self._checkout("project")
        with database(sd_db.default_path(self.home), write=True) as connection:
            sd_db.repos.add(connection, root, home=self.home)

        ordinary = json.loads(self.call("task", "add", "--priority", "3", "Ordinary", "--json", cwd=root).stdout)
        self.assertEqual(ordinary["item"]["repo"], sd_lib.stored_repo(root))

        for kind in sorted(workflow.REPO_LESS_KINDS):
            with self.subTest(kind=kind):
                filed = json.loads(
                    self.call("task", "add", "--priority", "3", f"A {kind}", "--kind", kind, "--json",
                              cwd=root).stdout)
                self.assertIsNone(filed["item"]["repo"])
                refused = self.call("task", "add", "--priority", "3", "Insisting", "--kind", kind, "--here",
                                    cwd=root, code=1)
                self.assertIn(f"{kind} items carry no repository", refused.stderr)

        redundant = json.loads(
            self.call("task", "add", "--priority", "3", "Said twice", "--kind", "idea", "--no-repo",
                      "--json", cwd=root).stdout)
        self.assertIsNone(redundant["item"]["repo"])

        with database(sd_db.default_path(self.home), write=False) as connection:
            grouped = sorted(row["kind"] for row in
                             sd_db.reads.backlog_items(connection, repo=sd_db.reads.NO_REPO))
        # sd:809: `followup` left the set, so the loop above files none; sd:7004 took `personal`.
        self.assertEqual(sorted(workflow.REPO_LESS_KINDS), ["idea"])
        self.assertEqual(grouped, ["idea", "idea"])
        self.assertEqual(
            [row["kind"] for row in
             json.loads(self.call("store", "items", "--kind", "task", "--json").stdout)],
            ["task"])

    def test_a_followup_takes_the_repository_it_was_filed_from(self):
        """sd:809. A followup is filed by the rule a task is filed by.

        A followup from a code review is about the checkout it was typed in,
        and with no repository a checkout's brief never lists it. So the
        registered checkout enclosing cwd is the default, a linked worktree
        resolves to its main checkout, an unregistered checkout falls back to
        none, `--no-repo` opts out and `--here` refuses only where a task's
        would.
        """
        root = self._checkout("reviewed")
        unregistered = json.loads(self.call(
            "task", "add", "--priority", "3", "Before registering", "--kind", "followup", "--json",
            cwd=root).stdout)
        self.assertIsNone(unregistered["item"]["repo"])
        self.assertIn("not a registered repository", self.call(
            "task", "add", "--priority", "3", "Insisting", "--kind", "followup", "--here", cwd=root,
            code=1).stderr)

        with database(sd_db.default_path(self.home), write=True) as connection:
            sd_db.repos.add(connection, root, home=self.home)

        filed = json.loads(self.call(
            "task", "add", "--priority", "3", "Review finding", "--kind", "followup", "--json", cwd=root).stdout)
        self.assertEqual((filed["item"]["kind"], filed["item"]["repo"]),
                         ("followup", sd_lib.stored_repo(root)))
        here = json.loads(self.call(
            "task", "add", "--priority", "3", "Said here", "--kind", "followup", "--here", "--json",
            cwd=root).stdout)
        self.assertEqual(here["item"]["repo"], sd_lib.stored_repo(root))

        linked = self.home / "reviewed-linked"
        subprocess.run(["git", "worktree", "add", "-q", "-b", "side", str(linked)],
                       cwd=str(root), check=True, capture_output=True, text=True)
        from_worktree = json.loads(self.call(
            "task", "add", "--priority", "3", "From a worktree", "--kind", "followup", "--json",
            cwd=linked).stdout)
        self.assertEqual(from_worktree["item"]["repo"], sd_lib.stored_repo(root))

        opted_out = json.loads(self.call(
            "task", "add", "--priority", "3", "Nowhere", "--kind", "followup", "--no-repo", "--json",
            cwd=root).stdout)
        self.assertIsNone(opted_out["item"]["repo"])
        outside = json.loads(self.call(
            "task", "add", "--priority", "3", "Outside", "--kind", "followup", "--json").stdout)
        self.assertIsNone(outside["item"]["repo"])

        with database(sd_db.default_path(self.home), write=False) as connection:
            in_repo = sorted(row["id"] for row in
                             sd_db.reads.backlog_items(connection, repo=str(root.resolve())))
            unscoped = sorted(row["id"] for row in
                              sd_db.reads.backlog_items(connection, repo=sd_db.reads.NO_REPO))
        self.assertEqual(in_repo, sorted([filed["item"]["id"], here["item"]["id"],
                                          from_worktree["item"]["id"]]))
        self.assertEqual(unscoped, sorted([unregistered["item"]["id"],
                                           opted_out["item"]["id"], outside["item"]["id"]]))

    def test_edit_clears_a_stale_branch(self):
        """sd:2729. `--clear-branch` is the one way a stale branch name leaves a row."""
        state = json.loads(self.call("task", "add", "--priority", "3", "Worked on a branch", "--json").stdout)
        item = state["item"]["id"]
        with database(sd_db.default_path(self.home), write=True) as connection:
            sd_db.writes.set_item_fields(connection, item, branch="feat/gone")
        before = json.loads(self.call("store", "item", item, "--json").stdout)
        refused = self.call("task", "edit", item, "--clear-branch",
                            "--if-revision", state["revision"], code=1)
        self.assertIn("changed", refused.stderr)
        cleared = json.loads(self.call(
            "task", "edit", item, "--clear-branch",
            "--if-revision", before["revision"], "--json").stdout)
        self.assertIsNone(cleared["item"]["branch"])
        self.assertEqual(cleared["notes"][-1]["body"], f"Updated branch by {getpass.getuser()}")

    def test_edit_branch_sets_a_branch_and_clear_branch_refuses_in_progress(self):
        """sd:7659. `--branch` re-sets one; a clear never strands an in_progress row."""
        state = json.loads(self.call("task", "add", "--priority", "3", "Branch to set", "--json").stdout)
        item = state["item"]["id"]
        with database(sd_db.default_path(self.home), write=True) as connection:
            sd_db.writes.set_item_fields(connection, item, branch="feat/old")
            sd_db.writes.transition(connection, item, "in_progress", who="test", reason="work")
        refused = self.call("task", "edit", item, "--clear-branch", code=1)
        self.assertIn("in_progress item records its branch", refused.stderr)
        set_to = json.loads(self.call("task", "edit", item, "--branch", "feat/new", "--json").stdout)
        self.assertEqual(set_to["item"]["branch"], "feat/new")
        self.call("task", "edit", item, "--branch", "x", "--clear-branch", code=2)

    def test_task_show_json_names_the_items_area(self):
        """sd:12276. A script checks `--area` through `show --json`; the revision stays the row's."""
        item = json.loads(self.call("task", "add", "--priority", "3", "Area shown", "--json").stdout)["item"]["id"]
        self.assertIsNone(json.loads(self.call("task", "show", item, "--json").stdout)["item"]["area"])
        tagged = json.loads(self.call("task", "edit", item, "--area", "home", "--json").stdout)
        shown = json.loads(self.call("task", "show", item, "--json").stdout)
        self.assertEqual(shown["item"]["area"], "home")
        self.assertEqual(shown["revision"], tagged["revision"])

    def test_edit_area_sets_and_clears_the_items_own_area_and_refuses_another(self):
        """pack sd:8010. `--area home` keeps the area in `fields`; `--clear-area` drops it."""
        state = json.loads(self.call("task", "add", "--priority", "3", "Clean the gutters", "--json").stdout)
        item = state["item"]["id"]
        refused = self.call("task", "edit", item, "--area", "all", code=1)
        self.assertIn("area must be an area id", refused.stderr)
        self.call("task", "edit", item, "--area", "home", "--clear-area", code=2)
        stale = self.call("task", "edit", item, "--title", "Gutters", "--json")
        self.assertNotEqual(json.loads(stale.stdout)["revision"], state["revision"])
        refused = self.call("task", "edit", item, "--area", "home", "--if-revision", state["revision"], code=1)
        self.assertIn("changed", refused.stderr)
        tagged = json.loads(self.call("task", "edit", item, "--area", "home", "--json").stdout)
        self.assertEqual(json.loads(tagged["item"]["fields"]), {"area": "home"})
        self.assertEqual(tagged["notes"][-1]["body"], f"Updated area by {getpass.getuser()}")
        self.assertIn("  area: home\n", self.call("task", "show", item, "--audit").stdout)
        cleared = json.loads(self.call("task", "edit", item, "--clear-area", "--json").stdout)
        self.assertIsNone(cleared["item"]["fields"])
        self.assertNotIn("area:", self.call("task", "show", item).stdout)

    def test_edit_blocked_by_sets_the_set_shows_it_and_clears_it(self):
        """pack sd:9570. `--blocked-by M`, repeated, sets the items one waits on; `--clear-blocked-by` drops them;
        a done changes no status: the build reads the set."""
        add = lambda title: json.loads(self.call("task", "add", "--priority", "3", title, "--json").stdout)["item"]["id"]  # noqa: E731
        first, second, item = add("First"), add("Second"), add("Waits")
        self.call("task", "edit", item, "--blocked-by", 5, "--clear-blocked-by", code=2)
        self.assertIn(f"item {item} cannot wait on itself",
                      self.call("task", "edit", item, "--blocked-by", item, code=1).stderr)
        state = json.loads(self.call("task", "edit", item, "--blocked-by", f"sd:{second}", "--blocked-by", first,
                                     "--json").stdout)
        self.assertEqual(json.loads(state["item"]["fields"]), {"blocked_by": [first, second]})
        shown = self.call("task", "show", item).stdout
        self.assertIn(f"  waits on: sd:{first}, sd:{second}\n", shown)
        self.assertIn(f"Waits on sd:{first}, sd:{second}; set by", shown)
        self.call("task", "status", first, "done")
        self.assertIn("  planning  Waits", self.call("task", "show", item).stdout, "a done moves no dependent")
        # sd:12261 ruling: Ready lands while a waits-on item is open, and the reply names the wait.
        self.assertEqual(json.loads(self.call("task", "status", item, "ready", "--json").stdout)["waits"],
                         f"waits on sd:{second}")
        self.call("task", "status", item, "planning")
        moved = self.call("task", "status", item, "ready").stdout
        self.assertIn("  ready  Waits", moved)
        self.assertIn(f"  ready; waits on sd:{second}: no build starts until it is done\n", moved)
        cleared = json.loads(self.call("task", "edit", item, "--clear-blocked-by", "--json").stdout)
        self.assertIsNone(cleared["item"]["fields"])
        self.assertNotIn("waits on:", self.call("task", "show", item).stdout)

    def test_edit_work_kind_marks_an_item_mechanical_and_back(self):
        """sd:10758. `--work-kind mechanical` sets `fields.work_kind`, half a bundle slot; `normal` drops it."""
        item = json.loads(self.call("task", "add", "--priority", "3", "Rename", "--json").stdout)["item"]["id"]
        self.call("task", "edit", item, "--work-kind", "small", code=2)
        state = json.loads(self.call("task", "edit", item, "--work-kind", "mechanical", "--json").stdout)
        self.assertEqual(json.loads(state["item"]["fields"]), {"work_kind": "mechanical"})
        self.assertEqual(state["notes"][-1]["body"], f"Updated work_kind by {getpass.getuser()}")
        again = json.loads(self.call("task", "edit", item, "--work-kind", "mechanical", "--json").stdout)
        self.assertEqual(again["revision"], state["revision"], "an equal value writes nothing")
        cleared = json.loads(self.call("task", "edit", item, "--work-kind", "normal", "--json").stdout)
        self.assertIsNone(cleared["item"]["fields"])

    def test_edit_work_kind_design_marks_a_design_item(self):
        """sd:12044. A ruling that says design first needs a verb: `--work-kind design`
        sets `fields.work_kind` to the kind a build reads as a design item."""
        item = json.loads(self.call("task", "add", "--priority", "3", "Plan", "--json").stdout)["item"]["id"]
        state = json.loads(self.call("task", "edit", item, "--work-kind", "design", "--json").stdout)
        self.assertEqual(json.loads(state["item"]["fields"]), {"work_kind": "design"})
        again = json.loads(self.call("task", "edit", item, "--work-kind", "design", "--json").stdout)
        self.assertEqual(again["revision"], state["revision"], "an equal value writes nothing")
        # Until a design run starts, the mark is the operator's to undo (lead review of build/sd-2933).
        back = json.loads(self.call("task", "edit", item, "--work-kind", "normal", "--json").stdout)
        self.assertIsNone(back["item"]["fields"])

    def test_edit_urgent_sets_the_flag_and_not_urgent_drops_it(self):
        """sd:11327. `--urgent` sets `fields.urgent`, the second-branch grant; `--not-urgent` drops it."""
        item = json.loads(self.call("task", "add", "--priority", "3", "Hotfix", "--json").stdout)["item"]["id"]
        self.call("task", "edit", item, "--urgent", "--not-urgent", code=2)
        state = json.loads(self.call("task", "edit", item, "--urgent", "--json").stdout)
        self.assertEqual(json.loads(state["item"]["fields"]), {"urgent": True})
        self.assertEqual(state["notes"][-1]["body"], f"Updated urgent by {getpass.getuser()}")
        cleared = json.loads(self.call("task", "edit", item, "--not-urgent", "--json").stdout)
        self.assertIsNone(cleared["item"]["fields"])

    def _registered(self, name):
        root = self._checkout(name)
        with database(sd_db.default_path(self.home), write=True) as connection:
            sd_db.repos.add(connection, root, home=self.home)
        return root

    def _pack_item(self):
        """An item filed in a checkout named for the pack: a hotfix mark is for the pack and system only."""
        pack = self._registered("sd-workflow")
        return json.loads(self.call("task", "add", "--priority", "1", "Lane fix", "--belongs-to", str(pack),
                                    "--json").stdout)["item"]["id"]

    def test_edit_hotfix_refuses_outside_the_pack_and_system_and_reads_the_moved_repo(self):
        """sd:12792: Hot on an item in another repository refuses, writing nothing; in the edit that moves it to
        the pack it is taken, as the repository the row will hold."""
        other, pack = self._registered("other"), self._registered("sd-workflow")
        item = json.loads(self.call("task", "add", "--priority", "1", "Lane fix", "--belongs-to", str(other),
                                    "--json").stdout)["item"]["id"]
        before = json.loads(self.call("task", "show", item, "--json").stdout)["revision"]
        refused = self.call("task", "edit", item, "--hotfix", "hot", code=1).stderr
        self.assertIn("a hotfix mark is for the pack and system only, not other", refused)
        self.assertEqual(json.loads(self.call("task", "show", item, "--json").stdout)["revision"], before)
        moved = json.loads(self.call("task", "edit", item, "--belongs-to", str(pack), "--hotfix", "hot",
                                     "--json").stdout)
        self.assertEqual(json.loads(moved["item"]["fields"]), {"hotfix": "hot"})

    def test_edit_hotfix_sets_hot_refuses_super_and_off_drops_it(self):
        """`--hotfix hot` sets `fields.hotfix` with a note; `super` is refused: the pin sets it; `off` drops it."""
        item = self._pack_item()
        state = json.loads(self.call("task", "edit", item, "--hotfix", "hot", "--json").stdout)
        self.assertEqual(json.loads(state["item"]["fields"]), {"hotfix": "hot"})
        self.assertEqual(state["notes"][-1]["body"], f"Hotfix hot by {getpass.getuser()}")
        refused = self.call("task", "edit", item, "--hotfix", "super", code=1).stderr
        self.assertIn("sd-ship hotfix pin --item N", refused)
        cleared = json.loads(self.call("task", "edit", item, "--hotfix", "off", "--json").stdout)
        self.assertIsNone(cleared["item"]["fields"])
        self.assertEqual(cleared["notes"][-1]["body"], f"Hotfix off by {getpass.getuser()}")

    def test_edit_hotfix_with_a_stale_revision_refuses(self):
        """Failure table, mark set: an edit that raced another edit refuses, and the mark is not written."""
        item = self._pack_item()
        before = json.loads(self.call("task", "show", item, "--json").stdout)
        self.call("task", "edit", item, "--title", "Lane fix, renamed")
        self.call("task", "edit", item, "--hotfix", "hot", "--if-revision", before["revision"], code=1)
        after = json.loads(self.call("task", "show", item, "--json").stdout)
        self.assertIsNone(after["item"]["fields"])

    def test_edit_area_takes_personal_and_any_other_area_id(self):
        """pack sd:8062, sd:15785. `--area` takes home, hoa, personal and any
        other area id, a plugin's or a dashboard.realms line's."""
        item = json.loads(self.call("task", "add", "--priority", "3", "Plan the trip", "--json").stdout)["item"]["id"]
        tagged = json.loads(self.call("task", "edit", item, "--area", "personal", "--json").stdout)
        self.assertEqual(json.loads(tagged["item"]["fields"]), {"area": "personal"})
        with database(sd_db.default_path(self.home), write=True) as connection:
            sd_db.writes.set_setting(connection, "dashboard.realms", "realm|work|Work|/repos/*\n")
        tagged = json.loads(self.call("task", "edit", item, "--area", "work", "--json").stdout)
        self.assertEqual(json.loads(tagged["item"]["fields"]), {"area": "work"})
        self.assertIn("  area: work\n", self.call("task", "show", item).stdout)
        tagged = json.loads(self.call("task", "edit", item, "--area", "alpha", "--json").stdout)
        self.assertEqual(json.loads(tagged["item"]["fields"]), {"area": "alpha"})
        refused = self.call("task", "edit", item, "--area", "Alpha", code=1)
        self.assertIn("area must be an area id", refused.stderr)

    # Stands in for the library's `edit_item` and records what it was handed:
    # the pin may predate the unpark (sd:3007), and the library's own tests
    # cover what it does with the park.
    RECORDING_EDIT = (
        "import json, os\n"
        "import sd_db.workflow as workflow\n"
        "def edit_item(connection, item, changes, **keywords):\n"
        "    with open(os.environ['SD_TEST_EDIT'], 'w') as handle:\n"
        "        json.dump({'item': item, 'changes': changes, **keywords}, handle)\n"
        "    return workflow.item_state(connection, item)\n"
        "workflow.edit_item = edit_item\n")

    def test_edit_unpark_hands_edit_item_an_unpark_and_the_revision(self):
        """sd:3007. `--unpark` ends the park, checked against `--if-revision`."""
        environment = self.shimmed(self.RECORDING_EDIT)
        record = self.home / "edit.json"
        environment["SD_TEST_EDIT"] = str(record)
        state = json.loads(self.call("task", "add", "--priority", "3", "Parked at P4", "--json").stdout)
        item = state["item"]["id"]
        self.call("task", "edit", item, "--unpark", "--if-revision", state["revision"], env=environment)
        self.assertEqual(json.loads(record.read_text()), {
            "item": item, "changes": {"parked": False}, "who": getpass.getuser(),
            "expected_revision": state["revision"]})
        self.assertIn("--unpark", self.call("task", "edit", "--help").stdout)

    def test_edit_park_parks_once_and_refuses_unpark_and_a_done_item(self):
        """sd:5905. `--park` moves the item to parked, the reverse of `--unpark` (sd:11275)."""
        item = json.loads(self.call("task", "add", "--priority", "3", "Not now", "--json").stdout)["item"]["id"]
        parked = json.loads(self.call("task", "edit", item, "--park", "--json").stdout)
        self.assertEqual(parked["item"]["status"], "parked")
        self.assertEqual(parked["notes"][-1]["body"], f"Parked by {getpass.getuser()}")
        again = self.call("task", "edit", item, "--park").stdout
        self.assertIn("already parked; not parked again", again)
        self.assertEqual(json.loads(self.call("task", "show", item, "--json").stdout)["revision"],
                         parked["revision"])
        self.assertIn("not allowed with argument",
                      self.call("task", "edit", item, "--park", "--unpark", code=2).stderr)
        done = json.loads(self.call("task", "add", "--priority", "3", "Shipped", "--json").stdout)["item"]["id"]
        self.call("task", "status", done, "done")
        self.assertIn("is done", self.call("task", "edit", done, "--park", code=1).stderr)
        self.assertIn("--park", self.call("task", "edit", "--help").stdout)

    def test_edit_park_reason_lands_in_the_audit_note(self):
        """sd:9520. `--reason` rides on `--park` alone."""
        item = json.loads(self.call("task", "add", "--priority", "3", "Not now", "--json").stdout)["item"]["id"]
        self.assertIn("--reason needs --park",
                      self.call("task", "edit", item, "--priority", "2", "--reason", "why", code=1).stderr)
        parked = json.loads(self.call("task", "edit", item, "--park", "--reason", "stale",
                                      "--json").stdout)
        self.assertEqual(parked["notes"][-1]["body"], f"Parked by {getpass.getuser()}: stale")
        self.assertIn("--reason", self.call("task", "edit", "--help").stdout)

    def test_a_followup_set_ready_says_no_build_takes_it(self):
        """sd:16606: a ready followup of a repository built never, and nothing said so."""
        root = self._checkout("widget")
        with database(sd_db.default_path(self.home), write=True) as connection:
            sd_db.repos.add(connection, root, home=self.home)

        def ready(kind, *place, code=0):
            state = json.loads(self.call("task", "add", "--priority", "3", "Fix it", "--kind", kind, *place,
                                         "--json").stdout)
            item = state["item"]["id"]
            return item, self.call("task", "status", item, "ready", "--json", code=code)

        item, moved = ready("followup", "--belongs-to", root)
        self.assertEqual(json.loads(moved.stdout)["item"]["status"], "ready")
        self.assertEqual(moved.stderr, "sd: advisory: no build takes a followup; if a builder can do it: "
                                       f"sd task edit {item} --kind task\n")
        self.assertNotIn("no build takes", self.call("task", "status", item, "planning").stderr)
        self.assertNotIn("no build takes", ready("task", "--belongs-to", root)[1].stderr)
        self.assertNotIn("no build takes", ready("followup", "--no-repo")[1].stderr)
        self.assertNotIn("no build takes", ready("idea", code=1)[1].stderr)

    def test_edit_moves_a_followup_and_changes_its_details(self):
        """sd:809. `edit_item` edits a followup's title, body, priority, due
        date and repository, as it does a task's. Before sd:809 it refused
        every field but `kind`."""
        first, second = self._checkout("first"), self._checkout("second")
        with database(sd_db.default_path(self.home), write=True) as connection:
            sd_db.repos.add(connection, first, home=self.home)
            sd_db.repos.add(connection, second, home=self.home)
        state = json.loads(self.call(
            "task", "add", "--priority", "3", "Filed off its checkout", "--kind", "followup", "--json").stdout)
        item = state["item"]["id"]
        self.assertIsNone(state["item"]["repo"])

        moved = json.loads(self.call(
            "task", "edit", item, "--belongs-to", first, "--title", "Fix the finding",
            "--priority", 2, "--due", "2026-09-20", "--if-revision", state["revision"],
            "--json").stdout)
        row = moved["item"]
        self.assertEqual((row["kind"], row["repo"], row["title"], row["priority"], row["due"]),
                         ("followup", sd_lib.stored_repo(first), "Fix the finding", 2, "2026-09-20"))
        self.assertEqual(moved["notes"][-1]["body"],
                         f"Updated due, priority, repo, title by {getpass.getuser()}")

        again = json.loads(self.call(
            "task", "edit", item, "--belongs-to", ".", "--json", cwd=second).stdout)
        self.assertEqual(again["item"]["repo"], sd_lib.stored_repo(second))

        bodied = json.loads(self.call(
            "task", "edit", item, "--body", "The finding is at line 12", "--json").stdout)
        self.assertEqual(json.loads(bodied["item"]["body"]), {"text": "The finding is at line 12"})
        self.assertEqual(bodied["notes"][-1]["body"], f"Updated body by {getpass.getuser()}")

        # Leaving for a repository-less kind still needs the repository cleared.
        refused = self.call("task", "edit", item, "--kind", "idea", code=1)
        self.assertIn("idea items carry no repository", refused.stderr)
        self.assertEqual(json.loads(self.call("store", "item", item, "--json").stdout), bodied)

        cleared = json.loads(self.call("task", "edit", item, "--no-repo", "--json").stdout)
        self.assertIsNone(cleared["item"]["repo"])
        self.assertEqual(cleared["item"]["kind"], "followup")

    def test_help_names_the_repository_less_kinds_the_library_holds(self):
        """sd:809. The help said "the four others"; it names the three.

        The names are spelled in the help because the parser may not import
        the library to read them, so this reads them from the library and
        fails the day the two disagree.
        """
        for verb in ("add", "edit"):
            with self.subTest(verb=verb):
                text = " ".join(self.call("task", verb, "--help").stdout.split())
                text = text.replace("- ", "-")
                for kind in sorted(workflow.REPO_LESS_KINDS):
                    self.assertIn(kind, text)
                self.assertNotIn("four", text)
        add = " ".join(self.call("task", "add", "--priority", "3", "--help").stdout.split()).replace("- ", "-")
        self.assertIn("a followup takes a checkout as a task does", add)
        self.assertIn("and an idea carries no repository", add)

    def test_c_runs_sd_in_another_checkout(self):
        """sd:11273: `sd -C DIR` acts on DIR from any cwd, as the lane commands do; first and once."""
        root = self._checkout("elsewhere")
        with database(sd_db.default_path(self.home), write=True) as connection:
            sd_db.repos.add(connection, root, home=self.home)
        here = json.loads(self.call("-C", root, "task", "add", "--priority", "3", "Over there",
                                    "--kind", "followup", "--here", "--json").stdout)
        self.assertEqual(here["item"]["repo"], sd_lib.stored_repo(root))
        self.call("-C", root, "today", "--here")
        self.assertIn("-C: give it once", self.call("-C", root, "-C", root, "today", code=2).stderr)
        self.assertIn("not a directory", self.call("-C", root / "missing", "today", code=2).stderr)

    def _checkout(self, name):
        """A real checkout, because the repository is resolved by asking git."""
        root = self.home / name
        root.mkdir()
        def run(*args):
            return subprocess.run(["git", *args], cwd=str(root), check=True,
                                  capture_output=True, text=True)

        run("init", "-q", "-b", "main")
        run("config", "user.email", "t@example.com")
        run("config", "user.name", "T")
        (root / "README.md").write_text("x\n")
        run("add", "README.md")
        run("commit", "-qm", "first")
        return root

    def test_a_new_task_takes_the_repository_it_was_filed_from(self):
        """The default is cwd's registered checkout, and never a refusal.

        Two cases carry the design. A linked worktree resolves to its main
        checkout, because `--show-toplevel` names the temporary worktree,
        which is deleted long before anyone reads the row back. An
        unregistered checkout falls back to no repository: `capture_task`
        rejects an unregistered path, so a default that passed cwd through
        would make the verb fail everywhere it used to work.
        """
        root = self._checkout("project")

        unregistered = json.loads(
            self.call("task", "add", "--priority", "3", "Before registering", "--json", cwd=root).stdout)
        self.assertIsNone(unregistered["item"]["repo"])
        self.assertIn("not a registered repository",
                      self.call("task", "add", "--priority", "3", "Insisting", "--here", cwd=root, code=1).stderr)

        with database(sd_db.default_path(self.home), write=True) as connection:
            sd_db.repos.add(connection, root, home=self.home)

        filed = json.loads(self.call("task", "add", "--priority", "3", "Inside", "--json", cwd=root).stdout)
        self.assertEqual(filed["item"]["repo"], sd_lib.stored_repo(root))

        linked = self.home / "linked"
        subprocess.run(["git", "worktree", "add", "-q", "-b", "side", str(linked)],
                       cwd=str(root), check=True, capture_output=True, text=True)
        from_worktree = json.loads(
            self.call("task", "add", "--priority", "3", "From a worktree", "--json", cwd=linked).stdout)
        self.assertEqual(from_worktree["item"]["repo"], sd_lib.stored_repo(root))

        opted_out = json.loads(
            self.call("task", "add", "--priority", "3", "Neither", "--no-repo", "--json", cwd=root).stdout)
        self.assertIsNone(opted_out["item"]["repo"])

        outside = json.loads(self.call("task", "add", "--priority", "3", "Outside", "--json").stdout)
        self.assertIsNone(outside["item"]["repo"])

        self.call("task", "add", "--priority", "3", "Both", "--here", "--no-repo", cwd=root, code=2)

    def test_store_items_here_lists_only_this_checkouts_items(self):
        """sd:3197. `--here` resolves the checkout as `task add --here` does, and refuses as it does."""
        root, other = self._checkout("listed"), self._checkout("elsewhere")
        self.assertIn("not a registered repository",
                      self.call("store", "items", "--here", cwd=root, code=1).stderr)
        self.assertIn("Git checkout", self.call("store", "items", "--here", code=1).stderr)
        with database(sd_db.default_path(self.home), write=True) as connection:
            sd_db.repos.add(connection, root, home=self.home)
            sd_db.repos.add(connection, other, home=self.home)
        self.call("task", "add", "--priority", "3", "Mine", cwd=root)
        self.call("task", "add", "--priority", "3", "Theirs", cwd=other)
        self.call("task", "add", "--priority", "3", "Nobody's", "--no-repo", cwd=root)
        done = json.loads(self.call("task", "add", "--priority", "3", "Mine, done", "--json", cwd=root).stdout)["item"]["id"]
        self.call("task", "status", done, "done")
        linked = self.home / "listed-linked"
        subprocess.run(["git", "worktree", "add", "-q", "-b", "side", str(linked)],
                       cwd=str(root), check=True, capture_output=True, text=True, env=clean_environment())
        for cwd in (root, linked):
            with self.subTest(cwd=cwd.name):
                listed = json.loads(self.call("store", "items", "--open", "--here", "--json", cwd=cwd).stdout)
                self.assertEqual([row["title"] for row in listed], ["Mine"])

    def test_store_items_filters_by_belongs_to_ref_and_grep(self):
        """sd:8854: `--belongs-to`, `--ref` and `--grep` answer what sessions read sd.db for.

        `--grep` matches title, body and note bodies and names each hit; it and
        `--ref` also read a done item older than the week the listing keeps.
        """
        root, other = self._checkout("searched"), self._checkout("unsearched")
        with database(sd_db.default_path(self.home), write=True) as connection:
            sd_db.repos.add(connection, root, home=self.home)
            sd_db.repos.add(connection, other, home=self.home)

        def add(*args, cwd):
            return json.loads(self.call("task", "add", "--priority", "3", *args, "--json", cwd=cwd).stdout)["item"]["id"]

        titled = add("Rotate the Widget key", cwd=root)
        bodied = add("Plain", "--body", "the widget log", "--ref", "astra:s12", cwd=other)
        noted = add("Quiet", cwd=root)
        note = json.loads(self.call("task", "note", noted, "a WIDGET clue", "--json").stdout)["note"]["id"]
        old = add("Old widget", "--ref", "job:sync:42", cwd=root)
        self.call("task", "status", old, "done")
        add("Unrelated", cwd=root)
        with database(sd_db.default_path(self.home), write=True) as connection:
            connection.execute("UPDATE note SET timestamp = '2025-01-01T00:00:00Z' WHERE item = ?", (old,))
            connection.execute("UPDATE item SET created_at = '2025-01-01T00:00:00Z' WHERE id = ?", (old,))

        def items(*args):
            return json.loads(self.call("store", "items", *args, "--json").stdout)

        self.assertNotIn(old, [row["id"] for row in items()])
        found = {row["id"]: row["matches"] for row in items("--grep", "widget")}
        self.assertEqual(found, {titled: ["title"], bodied: ["body"], noted: [f"note #{note}"], old: ["title"]})
        self.assertEqual([row["id"] for row in items("--ref", "astra:s12")], [bodied])
        self.assertEqual([row["id"] for row in items("--ref", "job:sync:42")], [old])
        self.assertEqual([row["id"] for row in items("--grep", "widget", "--belongs-to", str(other))], [bodied])
        self.assertEqual([row["id"] for row in items("--grep", "widget", "--open")], [titled, bodied, noted])
        self.assertEqual(items("--grep", "100%"), [])
        text = self.call("store", "items", "--grep", "widget").stdout
        self.assertIn(f"  match: note #{note}", text)

    def test_a_filed_task_can_be_moved_between_repositories_and_off_them(self):
        """The move a hand-written `UPDATE item.repo` used to be (sd:507, sd:452).

        `repo` was the one capture-time field `edit` could not change, so a row
        filed from the wrong directory stayed mis-attributed. The rule it has
        to obey is the same one `add` obeys -- the `repo` table decides what a
        repository is -- and the note the library already writes for every
        edited field is what records the move, so nothing here re-implements
        either half.
        """
        first, second = self._checkout("first"), self._checkout("second")
        with database(sd_db.default_path(self.home), write=True) as connection:
            sd_db.repos.add(connection, first, home=self.home)
            sd_db.repos.add(connection, second, home=self.home)

        state = json.loads(self.call("task", "add", "--priority", "3", "Filed nowhere", "--json").stdout)
        item = state["item"]["id"]
        self.assertIsNone(state["item"]["repo"])

        moved = json.loads(self.call("task", "edit", item, "--belongs-to", first, "--json").stdout)
        self.assertEqual(moved["item"]["repo"], sd_lib.stored_repo(first))

        # The path is read the way `add` reads cwd, so `.` inside a checkout
        # names that checkout rather than a directory the `repo` table has
        # never heard of. The flag is `--belongs-to` and not `--repo` because
        # R10-D6 refuses that option name anywhere under `bin/`, and `add`
        # answered the same question without it one verb earlier.
        again = json.loads(
            self.call("task", "edit", item, "--belongs-to", ".", "--json", cwd=second).stdout)
        self.assertEqual(again["item"]["repo"], sd_lib.stored_repo(second))

        cleared = json.loads(self.call("task", "edit", item, "--no-repo", "--json").stdout)
        self.assertIsNone(cleared["item"]["repo"])

    def test_an_idea_row_moves_to_a_repository_and_back_and_keeps_its_kind(self):
        """sd:5142: `--belongs-to` and `--no-repo` move an idea; every other field edit on it stays refused."""
        root = self._checkout("ideas")
        with database(sd_db.default_path(self.home), write=True) as connection:
            sd_db.repos.add(connection, root, home=self.home)
            item = sd_db.writes.create_item(connection, kind="idea", title="Blog idea", source="vault",
                                            external_id="blog-idea:Blog Ideas/Blog idea.md")
        moved = json.loads(self.call("task", "edit", item, "--belongs-to", root, "--json").stdout)
        self.assertEqual((moved["item"]["kind"], moved["item"]["repo"]), ("idea", sd_lib.stored_repo(root)))
        cleared = json.loads(self.call("task", "edit", item, "--no-repo", "--json").stdout)
        self.assertEqual((cleared["item"]["kind"], cleared["item"]["repo"]), ("idea", None))
        refused = self.call("task", "edit", item, "--title", "Renamed", code=1)
        self.assertIn("idea items use their own editing workflow", refused.stderr)

    def test_the_move_is_recorded_on_the_item_rather_than_happening_silently(self):
        root = self._checkout("recorded")
        with database(sd_db.default_path(self.home), write=True) as connection:
            sd_db.repos.add(connection, root, home=self.home)
        state = json.loads(self.call("task", "add", "--priority", "3", "Mis-filed", "--json").stdout)
        item = state["item"]["id"]
        before = {note["id"] for note in state["notes"]}
        moved = json.loads(self.call("task", "edit", item, "--belongs-to", root, "--json").stdout)
        added = [note for note in moved["notes"] if note["id"] not in before]
        self.assertEqual([note["kind"] for note in added], ["comment"])
        self.assertIn("repo", added[0]["body"])

    def test_the_move_is_visible_without_asking_for_json(self):
        """The other half of sd:452: `repo` was the field no output showed.

        `--belongs-to` wrote the database and printed the same five words back,
        so the only way to see the move was `--json`. It prints now -- but only
        where it says something, because a path on every row of every listing
        is a field nobody reads.
        """
        root = self._checkout("visible")
        with database(sd_db.default_path(self.home), write=True) as connection:
            sd_db.repos.add(connection, root, home=self.home)
        item = json.loads(self.call("task", "add", "--priority", "3", "Mis-filed", "--json").stdout)["item"]["id"]

        # The move, made from inside the destination, where "which repository"
        # is otherwise answered by where the caller is standing.
        moved = self.call("task", "edit", item, "--belongs-to", ".", cwd=root)
        self.assertIn(f"repo: {sd_lib.stored_repo(root)}", moved.stdout)

        # Read back from outside every checkout: nothing else answers it.
        self.assertIn(f"repo: {sd_lib.stored_repo(root)}",
                      self.call("store", "item", item).stdout)

        # The control. Standing in the row's own checkout, an ordinary listing
        # does not grow a repo line.
        listed = self.call("store", "items", cwd=root)
        self.assertIn("Mis-filed", listed.stdout)
        self.assertNotIn("repo:", listed.stdout)

        # And a linked worktree of it is still standing in it: the row carries
        # the main checkout, which is the spelling `add` resolved it to.
        linked = self.home / "visible-linked"
        subprocess.run(["git", "worktree", "add", "-q", "-b", "side", str(linked)],
                       cwd=str(root), check=True, capture_output=True, text=True)
        self.assertNotIn("repo:", self.call("store", "items", cwd=linked).stdout)

        # Clearing it is a move too, and says so rather than printing a blank.
        cleared = self.call("task", "edit", item, "--no-repo", cwd=root)
        self.assertIn(f"repo: {sd_work.NO_CHECKOUT}", cleared.stdout)
        # ...and afterwards there is no path to name, so nothing is named.
        self.assertNotIn("repo:", self.call("store", "item", item).stdout)

    def test_an_unregistered_repository_is_refused_without_moving_the_row(self):
        """The `repo` table is the authority, and a refusal changes nothing."""
        stranger = self._checkout("stranger")
        state = json.loads(self.call("task", "add", "--priority", "3", "Stays put", "--json").stdout)
        item = state["item"]["id"]
        refused = self.call("task", "edit", item, "--belongs-to", stranger, code=1)
        self.assertIn("not registered", refused.stderr)
        readback = json.loads(self.call("store", "item", item, "--json").stdout)
        self.assertIsNone(readback["item"]["repo"])
        self.assertEqual(readback["revision"], state["revision"])

    # Stands in for a library whose `edit_item` reports success and writes nothing.
    DROPPING_EDIT = (
        "import sd_db.workflow as workflow\n"
        "def edit_item(connection, item, changes, **keywords):\n"
        "    return workflow.item_state(connection, item)\n"
        "workflow.edit_item = edit_item\n")

    def _detached(self, name):
        root = self._checkout(name)
        subprocess.run(["git", "checkout", "-q", "--detach"], cwd=str(root), check=True,
                       capture_output=True, text=True, env=clean_environment())
        with database(sd_db.default_path(self.home), write=True) as connection:
            sd_db.repos.add(connection, root, home=self.home)
        return root

    def test_belongs_to_names_a_registered_checkout_on_a_detached_head(self):
        """sd:4740. `~/...`, `.` and an absolute path each set the repo from a detached HEAD."""
        root = self._detached("detached")
        for spelling, cwd in ((f"~/{root.name}", self.home), (".", root), (str(root), self.home)):
            item = json.loads(self.call("task", "add", "--priority", "3", "Mis-filed", "--json").stdout)["item"]["id"]
            self.call("task", "edit", item, "--belongs-to", spelling, cwd=cwd)
            row = json.loads(self.call("store", "item", item, "--json").stdout)["item"]
            self.assertEqual(row["repo"], sd_lib.stored_repo(root), spelling)

    def test_a_belongs_to_that_changed_nothing_is_a_refusal_naming_the_path(self):
        """sd:4740. A library that returns the row unchanged exited 0 and printed it."""
        root = self._detached("dropped")
        state = json.loads(self.call("task", "add", "--priority", "3", "Mis-filed", "--json").stdout)
        item = state["item"]["id"]
        environment = self.shimmed(self.DROPPING_EDIT)
        refused = self.call("task", "edit", item, "--belongs-to", f"~/{root.name}", code=1, env=environment)
        self.assertIn(f"--belongs-to ~/{root.name}", refused.stderr)
        self.assertIn(f"expected item {item} to belong to {sd_lib.stored_repo(root)}", refused.stderr)
        self.assertIn("belongs to no checkout", refused.stderr)
        readback = json.loads(self.call("store", "item", item, "--json").stdout)
        self.assertEqual(readback["revision"], state["revision"])

    def test_a_no_repo_that_changed_nothing_is_a_refusal(self):
        """sd:4740. The same read-back guards the clearing spelling."""
        root = self._detached("kept")
        item = json.loads(self.call("task", "add", "--priority", "3", "Filed", "--belongs-to", str(root), "--json").stdout)["item"]["id"]
        refused = self.call("task", "edit", item, "--no-repo", code=1, env=self.shimmed(self.DROPPING_EDIT))
        self.assertIn(f"expected item {item} to belong to no checkout", refused.stderr)

    def test_a_home_that_cannot_be_expanded_is_a_refusal_not_a_traceback(self):
        """sd:1000 (1c0e15d3a773): `~nobody/x` raised RuntimeError out of `expanduser`."""
        state = json.loads(self.call("task", "add", "--priority", "3", "Stays put", "--json").stdout)
        refused = self.call("task", "edit", state["item"]["id"], "--belongs-to",
                            "~sd-no-such-user-1000/x", code=1)
        self.assertIn("--belongs-to: cannot expand ~sd-no-such-user-1000/x", refused.stderr)
        self.assertNotIn("Traceback", refused.stderr)

    def test_json_help_names_where_the_item_id_is(self):
        """sd:5742: a caller read `.get('id')` off `task add --json`, printed `None` and filed the item twice."""
        filed = json.loads(self.call("task", "add", "--priority", "3", "Shape", "--json").stdout)
        self.assertNotIn("id", filed)
        self.assertIsInstance(filed["item"]["id"], int)
        for verb in (("task", "add"), ("task", "edit"), ("task", "show"), ("task", "status")):
            said = " ".join(self.call(*verb, "--help").stdout.split())
            self.assertIn('{"item": {"id": N, ...}, "notes": [...], "revision": ...}', said, verb)

    def test_here_help_names_the_registration_the_refusal_needs(self):
        """sd:1000 (6b9855085e9c): the help said any checkout; the refusal needs a registered one."""
        said = " ".join(self.call("task", "add", "--priority", "3", "--help").stdout.split())
        self.assertIn("refuse unless this is a checkout registered in the sd database", said)

    def test_add_belongs_to_files_the_item_into_another_checkout_in_one_call(self):
        """sd:3567. Filing into another repository took an add and then an edit."""
        first, second, stranger = self._checkout("first"), self._checkout("second"), self._checkout("stranger")
        with database(sd_db.default_path(self.home), write=True) as connection:
            sd_db.repos.add(connection, first, home=self.home)
            sd_db.repos.add(connection, second, home=self.home)
        linked = self.home / "first-linked"
        subprocess.run(["git", "worktree", "add", "-q", "-b", "side", str(linked)],
                       cwd=str(first), check=True, capture_output=True, text=True, env=clean_environment())
        filed = json.loads(self.call("task", "add", "--priority", "3", "For the other repo", "--belongs-to", linked,
                                     "--json", cwd=second).stdout)
        self.assertEqual(filed["item"]["repo"], sd_lib.stored_repo(first))
        here = json.loads(self.call("task", "add", "--priority", "3", "Here", "--belongs-to", ".", "--json", cwd=second).stdout)
        self.assertEqual(here["item"]["repo"], sd_lib.stored_repo(second))
        before = json.loads(self.call("store", "items", "--json").stdout)
        refused = self.call("task", "add", "--priority", "3", "Nowhere", "--belongs-to", stranger, code=1)
        self.assertIn("not registered", refused.stderr)
        idea = self.call("task", "add", "--priority", "3", "Mine", "--kind", "idea", "--belongs-to", first, code=1)
        self.assertIn("--belongs-to: idea items carry no repository", idea.stderr)
        self.assertEqual(json.loads(self.call("store", "items", "--json").stdout), before)
        for other in ("--here", "--no-repo"):
            self.call("task", "add", "--priority", "3", "Both", "--belongs-to", first, other, code=2)

    def test_belongs_to_and_no_repo_are_the_same_field_and_cannot_both_be_given(self):
        state = json.loads(self.call("task", "add", "--priority", "3", "One or the other", "--json").stdout)
        self.call("task", "edit", state["item"]["id"], "--belongs-to", self.home,
                  "--no-repo", code=2)
        self.assertIn("requires a field",
                      self.call("task", "edit", state["item"]["id"], code=1).stderr)

    def test_help_says_how_to_defer_close_a_report_and_what_each_note_kind_is(self):
        """sd:5065: how to defer, a report is closed elsewhere, and a note kind needs a meaning."""
        def said(*verb):
            return " ".join(self.call(*verb, "--help").stdout.split()).replace("- ", "-")

        self.assertIn("to defer the item, set a later date, or park it with --park", said("task", "edit"))
        self.assertIn("`report`, a scheduled job's run, closes with `sd reports acknowledge N`",
                      said("store", "items"))
        # sd:7004: a skill review is a task now, so the kind names no review.
        self.assertNotIn("skill-review", said("store", "items"))
        self.assertIn("a report closes with `sd reports acknowledge N`", said("task", "status"))
        note = said("task", "note")
        for kind in NOTE_KINDS:
            with self.subTest(kind=kind):
                self.assertRegex(note, rf"\b{kind} \(")

    def test_kind_help_says_the_kinds_come_from_the_installed_library(self):
        """sd:1000 (0f93e3b2bf82): a followup takes a checkout only on an sd_db from sd:809 on."""
        said = " ".join(self.call("task", "add", "--priority", "3", "--help").stdout.split())
        self.assertIn("from the kinds the installed sd_db offers", said)
        self.assertIn("(an sd_db older than sd:809 files it with none)", said)

    def test_the_kind_lists_are_the_library_s_and_the_pack_keeps_no_copy(self):
        """sd:743. `add` and `edit` offer exactly `workflow.HAND_KINDS`.

        The pack's `ADD_KINDS` was the list the library's `HAND_KINDS` was
        copied from, and two copies of one list drift. So the pack holds
        neither `ADD_KINDS` nor `REPO_LESS_KINDS`, and both verbs' `--kind`
        read the library's tuple, in the library's order.
        """
        self.assertFalse(hasattr(sd_work, "ADD_KINDS"))
        self.assertFalse(hasattr(sd_work, "REPO_LESS_KINDS"))
        offered = "{" + ",".join(workflow.HAND_KINDS) + "}"
        for verb in ("add", "edit"):
            with self.subTest(verb=verb):
                self.assertIn(offered, self.call("task", verb, "--help").stdout)

    def test_building_the_parser_imports_no_sd_db(self):
        """The choices are read when argparse asks, not when the parser is built.

        `sd --help` answers in guest mode, and every entrypoint reaches `sd_db`
        through `sd_lib.import_sd_db`; a parser that imported the library to
        spell its choices would do both wrong on every invocation.
        """
        probe = (
            "import sys; sys.path.insert(0, sys.argv[1]); "
            "import importlib.machinery as m, importlib.util as u; "
            "loader = m.SourceFileLoader('sd', sys.argv[2]); "
            "spec = u.spec_from_loader('sd', loader); "
            "sd = u.module_from_spec(spec); loader.exec_module(sd); import sd_main as sd; "
            "sd.build_parser(); "
            "print(sorted(name for name in sys.modules if name.split('.')[0] == 'sd_db'))"
        )
        result = subprocess.run(
            [sys.executable, "-c", probe, str(ROOT / "bin"), str(ROOT / "bin" / "sd")],
            env=self.environment, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "[]")

    def test_edit_moves_a_task_with_a_repository_to_a_repo_less_kind_in_one_edit(self):
        """sd:743. `--kind idea --no-repo` is one edit, attributed and noted."""
        root = self._checkout("reclassified")
        with database(sd_db.default_path(self.home), write=True) as connection:
            sd_db.repos.add(connection, root, home=self.home)
        state = json.loads(self.call("task", "add", "--priority", "3", "Not work at all", "--json", cwd=root).stdout)
        item = state["item"]["id"]
        self.assertEqual((state["item"]["kind"], state["item"]["repo"]),
                         ("task", sd_lib.stored_repo(root)))
        before = {note["id"] for note in state["notes"]}

        moved = json.loads(self.call(
            "task", "edit", item, "--kind", "idea", "--no-repo",
            "--if-revision", state["revision"], "--json").stdout)
        self.assertEqual((moved["item"]["kind"], moved["item"]["repo"]), ("idea", None))
        added = [note for note in moved["notes"] if note["id"] not in before]
        self.assertEqual([note["kind"] for note in added], ["comment"])
        self.assertEqual(added[0]["body"].splitlines()[0],
                         f"Changed kind task -> idea by {getpass.getuser()}")

        with database(sd_db.default_path(self.home), write=False) as connection:
            row = connection.execute("SELECT kind, repo FROM item WHERE id = ?", (item,)).fetchone()
        self.assertEqual((row["kind"], row["repo"]), ("idea", None))
        self.assertEqual(json.loads(self.call("store", "item", item, "--json").stdout), moved)

    def test_edit_refuses_a_produced_kind_at_the_parser_without_touching_the_row(self):
        state = json.loads(self.call("task", "add", "--priority", "3", "Stays a task", "--json").stdout)
        item = state["item"]["id"]
        for kind in ("report", "work", "dep", "skill-review", "personal", "proposal", "nonsense"):
            with self.subTest(kind=kind):
                refused = self.call("task", "edit", item, "--kind", kind, code=2)
                self.assertIn("invalid choice", refused.stderr)
        readback = json.loads(self.call("store", "item", item, "--json").stdout)
        self.assertEqual(readback, state)

    def test_the_library_s_kind_refusal_reaches_the_caller_without_a_traceback(self):
        """A contribution task keeps its kind, and `edit_item` is what says so."""
        state = json.loads(self.call("task", "add", "--priority", "3", "Upstream pull request", "--json").stdout)
        item = state["item"]["id"]
        with database(sd_db.default_path(self.home), write=True) as connection:
            sd_db.writes.set_item_fields(
                connection, item, fields={"contribution": {"url": "https://example.invalid/pr/1"}})
            connection.commit()
        before = json.loads(self.call("store", "item", item, "--json").stdout)

        refused = self.call("task", "edit", item, "--kind", "idea", code=1)
        self.assertIn(f"item {item} carries contribution metadata", refused.stderr)
        self.assertTrue(refused.stderr.startswith("sd: "), refused.stderr)
        self.assertNotIn("Traceback", refused.stderr)
        self.assertEqual(json.loads(self.call("store", "item", item, "--json").stdout), before)

    def test_refusals_and_usage_have_distinct_exit_codes(self):
        self.assertIn("no item", self.call("store", "item", 9999, code=1).stderr)
        self.call("task", "add", "Task", "--priority", 9, code=2)
        self.assertIn("Git checkout", self.call("task", "add", "--priority", "3", "Task", "--here", code=1).stderr)
        self.call("task", "add", "--priority", "3", "Task", "--due", "tomorrow", code=1)


class TaskAddBuild(unittest.TestCase):
    """sd:9063: `sd builds build` is the one verb that starts a build; `task add` has no `--build`."""

    setUp = TaskCLI.setUp
    call = TaskCLI.call

    def test_add_takes_no_build_flag_and_files_nothing(self):
        refused = self.call("task", "add", "--priority", "3", "Build me", "--build", "--no-repo", code=2)
        self.assertIn("--build", refused.stderr)
        self.assertEqual(json.loads(self.call("store", "items", "--json").stdout), [])


class TaskRef(unittest.TestCase):
    """sd:1902. `sd task add --ref` files one row per occurrence and prints it back."""

    # Borrowed, not inherited: a subclass would run every `TaskCLI` test twice.
    setUp = TaskCLI.setUp
    call = TaskCLI.call

    def add(self, *arguments):
        return json.loads(self.call("task", "add", "--priority", "3", *arguments, "--json").stdout)

    def rows(self):
        return json.loads(self.call("store", "items", "--json").stdout)

    def test_help_lists_ref(self):
        self.assertIn("--ref", self.call("task", "add", "--priority", "3", "--help").stdout)

    def test_a_second_add_with_the_same_ref_refuses_and_leaves_the_row(self):
        """sd:3703. Two items filed with `--ref sd:3399` overwrote sd:3407 twice; an add files, an edit changes."""
        first = self.add("repo-sync failed", "--kind", "followup", "--ref", "job:repo-sync:42",
                         "--body", "log at line 9")
        refused = self.call("task", "add", "--priority", "3", "repo-sync failed: core", "--kind", "followup",
                            "--ref", "job:repo-sync:42", "--body", "", code=1)
        item = first["item"]["id"]
        self.assertIn(f"sd:{item} (planning) already carries --ref job:repo-sync:42", refused.stderr)
        self.assertIn(f"sd task edit {item}", refused.stderr)
        self.assertEqual(len(self.rows()), 1)
        shown = json.loads(self.call("store", "item", item, "--json").stdout)
        self.assertEqual((shown["item"]["title"], shown["item"]["body"], shown["revision"]),
                         (first["item"]["title"], first["item"]["body"], first["revision"]))
        self.assertIn("  ref: job:repo-sync:42", self.call("task", "show", item).stdout)

    def test_a_done_or_cancelled_row_is_never_overwritten(self):
        for status, ref in (("done", "job:repo-sync:42"), ("cancelled", "job:repo-sync:43")):
            with self.subTest(status=status):
                first = self.add("repo-sync failed", "--kind", "followup", "--ref", ref)
                item = first["item"]["id"]
                if status == "done":
                    self.call("task", "status", item, "done")
                else:
                    self.call("task", "cancel", item, "--reason", "not needed")
                before = json.loads(self.call("store", "item", item, "--json").stdout)
                refused = self.call("task", "add", "--priority", "3", "other work", "--kind", "followup", "--ref", ref, code=1)
                self.assertIn(f"sd:{item} ({before['item']['status']}) already carries", refused.stderr)
                self.assertEqual(json.loads(self.call("store", "item", item, "--json").stdout), before)
        later = self.add("repo-sync failed", "--kind", "followup", "--ref", "job:repo-sync:44")
        self.assertNotIn(later["item"]["id"], [row["id"] for row in self.rows()[:2]])
        self.assertEqual(len(self.rows()), 3)

    def test_add_prints_the_new_id_first(self):
        """sd:3703. sd:3161 was a second add made to read the first one's id back."""
        shown = self.call("task", "add", "--priority", "3", "one row").stdout
        self.assertRegex(shown.splitlines()[0], r"^\S+ sd:\d+  planning  one row · P3$")

    def test_today_carries_the_ref(self):
        state = self.add("HOA alarm follow-up", "--ref", "hoa:a2-vsd")
        self.call("task", "status", state["item"]["id"], "in_progress")
        (row,) = json.loads(self.call("today", "--json").stdout)
        self.assertEqual((row["id"], row["ref"]), (state["item"]["id"], "hoa:a2-vsd"))

    def test_a_hub_ref_files_and_lists_under_attention(self):
        """pack sd:7358: a satellite files `--ref hub:<host>-<slug>`; the hub's `sd today` lists it.

        The scratch database names no hub, so the fence is off and this machine is the hub.
        """
        item = self.add("Read the release thread", "--kind", "followup", "--ref", "hub:sat-mail-release")["item"]["id"]
        shown = self.call("today").stdout
        attention = shown.partition("Attention")[2].partition("Operations")[0]
        self.assertIn(f"#{item}", attention)
        self.assertIn("hub request", attention)

    def test_a_ref_the_upsert_cannot_keep_is_refused(self):
        for arguments, reason in (
            (("--ref", "job"), "<source>:<id>"),
            (("--ref", ":42"), "<source>:<id>"),
            (("--ref", "job:x", "--kind", "idea"), "task or a followup"),
            (("--ref", "job:x", "--due", "2026-01-01", "--recur", "FREQ=WEEKLY"), "--recur"),
        ):
            with self.subTest(arguments=arguments):
                refused = self.call("task", "add", "--priority", "3", "x", *arguments, code=1)
                self.assertIn(reason, refused.stderr)
        self.assertEqual(self.rows(), [])


class Recurrence(unittest.TestCase):
    """sd:1428. `--recur` and `--recur-anchor` reach the rule sd:1099 stores.

    The library owns every rule about a rule: its grammar, the default
    anchor, the kinds that may recur and the due date a series needs. These
    tests read its refusals back through the CLI, so the day the pack starts
    deciding one of them itself, the message stops being the library's.
    """

    # Borrowed, not inherited: a subclass would run every `TaskCLI` test twice.
    setUp = TaskCLI.setUp
    call = TaskCLI.call

    def add(self, *arguments):
        return json.loads(self.call("task", "add", "--priority", "3", *arguments, "--json").stdout)

    def test_add_stores_the_rule_with_the_library_s_default_anchor(self):
        state = self.add("File the weekly report", "--due", "2026-01-01", "--recur", "freq=weekly")
        self.assertEqual(state["item"]["recurrence"], "FREQ=WEEKLY")
        self.assertEqual(state["item"]["recurrence_anchor"], "schedule")
        anchored = self.add("Service the boiler", "--due", "2026-01-01",
                            "--recur", "FREQ=YEARLY", "--recur-anchor", "completion")
        self.assertEqual(anchored["item"]["recurrence_anchor"], "completion")

    def test_add_prints_the_rule_without_json(self):
        shown = self.call("task", "add", "--priority", "3", "Weekly", "--due", "2026-01-01", "--recur", "FREQ=WEEKLY").stdout
        self.assertIn("recurs FREQ=WEEKLY (schedule)", shown)

    def test_a_recurring_followup_takes_its_rule(self):
        state = self.add("Chase the vendor", "--kind", "followup", "--due", "2026-01-01",
                         "--recur", "FREQ=MONTHLY")
        self.assertEqual((state["item"]["kind"], state["item"]["recurrence"]),
                         ("followup", "FREQ=MONTHLY"))

    def test_add_refusals_are_the_library_s(self):
        before = json.loads(self.call("store", "items", "--json").stdout)
        cases = (
            (("--recur", "FREQ=WEEKLY"), "a recurring item needs a due date"),
            (("--due", "2026-01-01", "--recur-anchor", "completion"),
             "recurrence_anchor needs a recurrence rule"),
            (("--due", "2026-01-01", "--recur", "FREQ=WEEKLY", "--recur-anchor", "sometimes"),
             "recurrence_anchor must be schedule or completion"),
            (("--due", "2026-01-01", "--recur", "FREQ=HOURLY"), "FREQ"),
            (("--kind", "idea", "--due", "2026-01-01", "--recur", "FREQ=WEEKLY"),
             "idea items cannot recur"),
        )
        for arguments, message in cases:
            with self.subTest(arguments=arguments):
                refused = self.call("task", "add", "--priority", "3", "Refused", *arguments, code=1)
                self.assertIn(message, refused.stderr)
                self.assertNotIn("Traceback", refused.stderr)
        self.assertEqual(json.loads(self.call("store", "items", "--json").stdout), before)

    def test_edit_sets_changes_and_clears_the_rule(self):
        item = self.add("Water the plants", "--due", "2026-01-01")["item"]["id"]
        edited = json.loads(self.call("task", "edit", item, "--recur", "FREQ=WEEKLY", "--json").stdout)
        self.assertEqual((edited["item"]["recurrence"], edited["item"]["recurrence_anchor"]),
                         ("FREQ=WEEKLY", "schedule"))
        anchored = json.loads(self.call("task", "edit", item, "--recur-anchor", "completion",
                                        "--json").stdout)
        self.assertEqual(anchored["item"]["recurrence_anchor"], "completion")
        cleared = json.loads(self.call("task", "edit", item, "--clear-recur", "--json").stdout)
        self.assertEqual((cleared["item"]["recurrence"], cleared["item"]["recurrence_anchor"]),
                         (None, None))
        self.call("task", "edit", item, "--recur", "FREQ=WEEKLY", "--clear-recur", code=2)
        refused = self.call("task", "edit", item, "--recur-anchor", "completion", code=1)
        self.assertIn("recurrence_anchor needs a recurrence rule", refused.stderr)

    def test_recur_lead_on_add_and_edit_and_cleared_with_the_rule(self):
        # pack sd:5648.
        state = self.add("Pay the dues", "--due", "2026-01-10", "--recur", "FREQ=MONTHLY", "--recur-lead", "3")
        item = state["item"]["id"]
        self.assertEqual(state["item"]["recurrence_lead"], 3)
        edited = json.loads(self.call("task", "edit", item, "--recur-lead", "7", "--json").stdout)
        self.assertEqual(edited["item"]["recurrence_lead"], 7)
        shown = self.call("task", "edit", item, "--recur-lead", "5").stdout
        self.assertIn("recurs FREQ=MONTHLY (schedule, shows 5d early)", shown)
        cleared = json.loads(self.call("task", "edit", item, "--clear-recur", "--json").stdout)
        self.assertEqual((cleared["item"]["recurrence"], cleared["item"]["recurrence_lead"]), (None, None))

    def test_store_items_names_the_day_a_scheduled_occurrence_opens(self):
        self.add("Renew the licence", "--due", "2099-01-10", "--recur", "FREQ=YEARLY", "--recur-lead", "3")
        self.assertIn("recurs FREQ=YEARLY (schedule, shows 3d early) · opens 2099-01-07",
                      self.call("store", "items").stdout)
        rows = json.loads(self.call("store", "items", "--json").stdout)
        self.assertEqual([(row["opens_on"], row["scheduled"]) for row in rows], [("2099-01-07", 1)])

    def test_recur_lead_refusals(self):
        before = json.loads(self.call("store", "items", "--json").stdout)
        for arguments, code, message in (
                (("--due", "2026-01-10", "--recur", "FREQ=WEEKLY", "--recur-lead", "-1"), 1,
                 "recurrence_lead must be a whole number of days"),
                (("--due", "2026-01-10", "--recur", "FREQ=WEEKLY", "--recur-lead", "1.5"), 2, "invalid int"),
                (("--due", "2026-01-10", "--recur", "FREQ=WEEKLY", "--recur-lead", "soon"), 2, "invalid int"),
                (("--due", "2026-01-10", "--recur-lead", "3"), 1, "recurrence_lead needs a recurrence rule")):
            with self.subTest(arguments=arguments):
                refused = self.call("task", "add", "--priority", "3", "Refused", *arguments, code=code)
                self.assertIn(message, refused.stderr)
                self.assertNotIn("Traceback", refused.stderr)
        self.assertEqual(json.loads(self.call("store", "items", "--json").stdout), before)
        plain = self.add("Plain", "--due", "2026-01-10")["item"]["id"]
        refused = self.call("task", "edit", plain, "--recur-lead", "3", code=1)
        self.assertIn("recurrence_lead needs a recurrence rule", refused.stderr)

    def test_completion_names_the_next_occurrence(self):
        item = self.add("Weekly filing", "--due", "2026-01-01", "--recur", "FREQ=WEEKLY")["item"]["id"]
        completed = json.loads(self.call("task", "status", item, "done", "--json").stdout)
        spawned = completed["next_occurrence"]
        self.assertIsInstance(spawned, int)
        self.assertIsNone(completed["next_occurrence_reason"])
        following = json.loads(self.call("store", "item", spawned, "--json").stdout)["item"]
        self.assertEqual((following["due"], following["recurrence"]), ("2026-01-08", "FREQ=WEEKLY"))
        shown = self.call("task", "status", spawned, "done").stdout
        self.assertRegex(shown, rf"next occurrence: \S+ sd:{spawned + 1} · due 2026-01-15")

    def test_a_completion_that_ends_the_series_says_so(self):
        """The runtime case the write-time checks cannot see: no `due` left."""
        item = self.add("Ends", "--due", "2026-01-01", "--recur", "FREQ=WEEKLY")["item"]["id"]
        with database(sd_db.default_path(self.home), write=True) as connection:
            sd_db.writes.set_item_fields(connection, item, due=None)
            connection.commit()
        shown = self.call("task", "status", item, "done").stdout
        self.assertIn("recurrence ended: ", shown)
        self.assertIn("no due date", shown)
        self.assertNotIn("next occurrence: ", shown)

    def test_a_completion_that_ends_the_series_carries_its_reason_in_json(self):
        item = self.add("Ends", "--due", "2026-01-01", "--recur", "FREQ=WEEKLY")["item"]["id"]
        with database(sd_db.default_path(self.home), write=True) as connection:
            sd_db.writes.set_item_fields(connection, item, due=None)
            connection.commit()
        completed = json.loads(self.call("task", "status", item, "done", "--json").stdout)
        self.assertIsNone(completed["next_occurrence"])
        self.assertIn("no due date", completed["next_occurrence_reason"])

    def test_a_task_that_does_not_recur_prints_no_occurrence_line(self):
        item = self.add("Once")["item"]["id"]
        shown = self.call("task", "status", item, "done").stdout
        self.assertNotIn("occurrence", shown)
        self.assertNotIn("recur", shown)

    def test_help_names_both_flags_and_both_anchors(self):
        for verb in ("add", "edit"):
            with self.subTest(verb=verb):
                text = self.call("task", verb, "--help").stdout
                for word in ("--recur", "--recur-anchor", "schedule", "completion"):
                    self.assertIn(word, text)
        self.assertIn("--clear-recur", self.call("task", "edit", "--help").stdout)


def load_cli():
    """`bin/sd` as a module, so `main` runs in-process."""
    loader = importlib.machinery.SourceFileLoader("sd_cli_for_replay", str(ROOT / "bin" / "sd"))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return importlib.import_module("sd_main")  # bin/sd's body (sd:11310)


class NoSelfInstall(unittest.TestCase):
    """sd:3280: `sd_db.self_install` is gone; a read verb runs without it."""

    def test_a_read_verb_runs_with_no_self_install_module(self):
        with unittest.mock.patch.object(sd_work, "run", unittest.mock.Mock(return_value=0)) as run:
            self.assertEqual(load_cli().main(["task", "show", "5"]), 0)
        run.assert_called_once()
        self.assertNotIn("sd_db.self_install", sys.modules)


class OneItemIdSpelling(unittest.TestCase):
    """sd:3500. Every positional named `item` reads 234, sd:234 and item:234.

    `sd task show sd:3432` was an invalid int while `sd note list sd:3432`
    worked, and `sd task contribution show 1429` refused a bare id.
    """

    setUp = TaskCLI.setUp
    call = TaskCLI.call

    def item_positionals(self):
        sd = importlib.import_module("sd_main")  # bin/sd's body (sd:11310)
        found = []

        def walk(parser, path):
            for action in parser._actions:
                if isinstance(action, argparse._SubParsersAction):
                    for name, child in action.choices.items():
                        walk(child, (*path, name))
                elif not action.option_strings and action.dest == "item":
                    found.append((" ".join(path), action.type))

        walk(sd.build_parser(), ())
        # `sd-ship lane` builds its own parser (sd:3715).
        walk(importlib.import_module("sd_ship_cli").parser(), ("sd-ship",))  # split from bin/sd-ship (sd:11310)
        return found

    def test_every_item_positional_takes_item_id(self):
        import sd_notes

        found = self.item_positionals()
        paths = [path for path, _ in found]
        self.assertIn("task show", paths, "the walk missed a verb that exists")
        self.assertIn("sd-ship lane retry", paths, "the walk missed sd-ship's lane verbs")
        wrong = [path for path, kind in found if kind is not sd_notes.item_id]
        self.assertEqual(wrong, [])

    def test_item_id_reads_three_spellings_and_refuses_others(self):
        import sd_notes

        self.assertEqual({sd_notes.item_id(text) for text in ("234", "sd:234", "item:234")}, {234})
        for text in ("x234", "sd:", "item:-1", "issue:234"):
            with self.assertRaises(argparse.ArgumentTypeError, msg=text):
                sd_notes.item_id(text)

    def test_task_show_takes_sd_and_item_spellings(self):
        item = json.loads(self.call("task", "add", "--priority", "3", "Spell me", "--json").stdout)["item"]["id"]
        for spelling in (f"sd:{item}", f"item:{item}"):
            shown = json.loads(self.call("task", "show", spelling, "--json").stdout)
            self.assertEqual(shown["item"]["id"], item)

    def test_note_body_is_positional_and_body_flag_still_works(self):
        item = json.loads(self.call("task", "add", "--priority", "3", "Note me", "--json").stdout)["item"]["id"]
        positional = json.loads(self.call("task", "note", item, "Positional text", "--json").stdout)
        self.assertEqual(positional["note"]["body"], "Positional text")
        flagged = json.loads(self.call("task", "note", item, "--body", "Flag text", "--json").stdout)
        self.assertEqual(flagged["note"]["body"], "Flag text")
        both = self.call("task", "note", item, "One", "--body", "Two", code=1)
        self.assertIn("not both", both.stderr)
        neither = self.call("task", "note", item, code=1)
        self.assertIn("the note text", neither.stderr)

    def test_task_resolve_is_gone(self):
        refused = self.call("task", "resolve", "1", code=2)
        self.assertIn("invalid choice: 'resolve'", refused.stderr)

    def test_contribution_key_takes_a_bare_or_sd_id(self):
        import sd_db.contributions as contributions

        for spelling in ("1429", "sd:1429", "item:1429"):
            self.assertEqual(contributions._key(spelling), "item:1429")


class FieldEditsFold(unittest.TestCase):
    """sd:3511. 'Updated X by Y' notes were 29 percent of the notes on open items.

    `sd task show` folds them into one count line unless `--audit`; the store
    and `--json` keep every note.
    """

    setUp = TaskCLI.setUp
    call = TaskCLI.call

    def test_show_folds_field_edits_unless_audit(self):
        item = json.loads(self.call("task", "add", "--priority", "3", "Fold me", "--json").stdout)["item"]["id"]
        self.call("task", "edit", item, "--priority", 2)
        self.call("task", "edit", item, "--due", "2026-12-01")
        self.call("task", "note", item, "--body", "Updated priority by hand, a person wrote this")
        plain = self.call("task", "show", item).stdout
        self.assertNotIn("Updated priority by", plain.replace("Updated priority by hand", ""))
        self.assertNotIn("Updated due by", plain)
        self.assertIn(f"2 field edits hidden; sd task show {item} --audit shows them", plain)
        self.assertIn("Updated priority by hand, a person wrote this", plain)
        audit = self.call("task", "show", item, "--audit").stdout
        self.assertIn("Updated due by", audit)
        self.assertNotIn("field edits hidden", audit)
        bodies = [note["body"] for note in json.loads(self.call("task", "show", item, "--json").stdout)["notes"]]
        self.assertEqual(sum(body.startswith("Updated ") and " by " in body for body in bodies), 3)

    def test_the_predicate_reads_what_edit_item_writes(self):
        audit = workflow.is_audit_note
        for body in ("Updated priority by operator", "Updated due, title by dashboard",
                     "Changed kind task -> followup by operator\nUpdated repo by operator", "Unparked by operator",
                     "Parked by operator", "Parked by night-triage: untouched 30 days"):
            self.assertTrue(audit({"kind": "comment", "body": body}), body)
        for note in ({"kind": "comment", "body": "Updated priority by hand, a person wrote this"},
                     {"kind": "decision", "body": "Updated priority by operator"},
                     {"kind": "comment", "body": "Updated priority by operator\nand a second thought"}):
            self.assertFalse(audit(note), note)


class TodayIsTheDashboardsToday(unittest.TestCase):
    """sd:3501. `sd today` printed work rows only: no reports, no followups, no
    decisions, no overdue mark, and due rows in oldest-in-status order."""

    setUp = TaskCLI.setUp
    call = TaskCLI.call

    def task(self, title, *flags):
        return json.loads(self.call("task", "add", "--priority", "3", title, *flags, "--json").stdout)["item"]["id"]

    def test_today_prints_each_section_and_marks_overdue(self):
        late = self.task("Late one", "--due", "2020-01-02")
        later = self.task("Later one", "--due", "2020-01-01")
        self.call("task", "status", late, "in_progress")
        open_item = self.task("Has a followup")
        self.call("task", "note", open_item, "--body", "Chase the vendor", "--kind", "action")
        closed = self.task("Done with a followup")
        self.call("task", "note", closed, "--body", "Owed on a done item", "--kind", "action")
        self.call("task", "status", closed, "done", "--reason", "test", "--resolve-actions")
        asked = json.loads(self.call("task", "note", open_item, "--kind", "question", "--json",
                                     "--body", "Which store?\nOption: Pack store (Recommended)\nOption: Database rows").stdout)
        log = self.home / "run.log"
        log.write_text("Observed drift.\nSD_REPORT_ATTENTION: two stale rows\n")
        report = json.loads(self.call(
            "reports", "ingest", "fixture", "--run-id", "r1", "--started", "2026-09-08T00:00:00Z",
            "--ended", "2026-09-08T00:01:00Z", "--exit-code", "0", "--log", log, "--json").stdout)["item"]["id"]

        lines = self.call("today", env={**self.environment, "COLUMNS": "120"}).stdout.splitlines()
        # sd:5098: every section prints, in one order, as a table; a hand close is one line, not a row.
        heads = [line for line in lines if line.endswith(")") and line.split(" (")[0] in HEADINGS.values()]
        self.assertEqual(heads, ["Attention (1)", "Operations, this machine (0)", "Decisions (1)", "Landing now (0)", "Queues (0)", "Delivered (0)", "Planned (0)",
                                 "Blocked (0)", "Unscheduled (1)", "Actions (1)", "Work (2)"])
        self.assertEqual(lines[lines.index("Delivered (0)") + 1], "+1 closed by hand")
        text = "\n".join(lines)
        self.assertRegex(text, rf"#{report} +fleet +planning ")
        # sd:5014: the note id is what `sd task note --answers` takes.
        self.assertRegex(text, rf"#{open_item} +fleet +planning +#{asked['note']['id']} +Which store\?")
        self.assertRegex(text, rf"#{open_item} +fleet +planning +#[0-9]+ +Chase the vendor")
        self.assertNotIn("Owed on a done item", text)
        work = lines[lines.index("Work (2)") + 3:]
        self.assertEqual([line.split()[0] for line in work], [f"#{later}", f"#{late}"])
        self.assertTrue(all(" late " in line for line in work), work)

    def test_today_snooze_holds_a_today_row_by_its_id_and_clear_shows_it_again(self):
        """sd:14782: `/api/snooze` refuses without a browser session, so a session could not clear a fixed row.
        `sd today snooze` reads the row's `seen` from Today itself, as the page would post it."""
        sys.path.insert(0, str(ROOT / "dashboard"))
        self.addCleanup(sys.path.remove, str(ROOT / "dashboard"))
        from sd_dashboard import now_screen, snooze

        late = self.task("Late one", "--due", "2020-01-02")
        held = json.loads(self.call("today", "snooze", f"item:{late}", "--until", "2d", "--json").stdout)
        self.assertEqual(held["key"], f"today:item:{late}")
        now = sd_db.writes.now()
        with database(sd_db.default_path(self.home)) as connection:
            (row,) = [row for row in now_screen.work_rows(connection, now) if row["id"] == f"item:{late}"]
            self.assertEqual(sd_db.writes.snoozed(connection, now=now),
                             {f"today:item:{late}": {"until": held["until"], "seen": snooze.fingerprint(row)}})

        refused = self.call("today", "snooze", "item:999999", "--until", "1d", code=1).stderr
        self.assertIn("sd: item:999999 is not a Today row now; its kind's rows: ", refused)
        for until in ("next tuesday", "40d", "0d", "2020-01-01T00:00:00+00:00"):
            with self.subTest(until):
                self.call("today", "snooze", f"item:{late}", "--until", until, code=1)

        self.assertEqual(self.call("today", "snooze", f"item:{late}", "--clear").stdout.strip(),
                         f"today:item:{late} shows again")
        with database(sd_db.default_path(self.home)) as connection:
            self.assertEqual(sd_db.writes.snoozed(connection, now=sd_db.writes.now()), {})
        self.assertIn(f"item:{late} is not snoozed",
                      self.call("today", "snooze", f"item:{late}", "--clear", code=1).stderr)
        self.call("today", "snooze", f"item:{late}", code=2)

    _checkout = TaskCLI._checkout

    def test_today_here_keeps_this_repo_its_companions_and_their_open_issues(self):
        """sd:8844: --here is --only for cwd's registered repository and its companions, with an Issues section."""
        roots = {name: self._checkout(name) for name in ("app", "lib", "other", "notes")}
        (roots["notes"] / "20-map").mkdir()
        (roots["notes"] / "20-map" / "MAP-source-watchlist.md").write_text(
            "| `example/other` | pinned |\n| https://github.com/example/gone | not registered |\n")
        with database(sd_db.default_path(self.home), write=True) as connection:
            for name, root in roots.items():
                sd_db.repos.add(connection, root, remote=f"https://github.com/example/{name}.git", home=self.home)
            sd_db.writes.set_setting(connection, "sd.status_companions", "~/app=~/lib")
            for name, number, reason in (("app", 901, None), ("app", 902, "assigned"), ("other", 903, None)):
                sd_db.writes.upsert_shadow(connection, tracker="github", repo=f"example/{name}", number=number,
                                           url=f"https://github.com/example/{name}/issues/{number}",
                                           title=f"Issue {number}", kind="issue", state="open", reason=reason)
        made = {name: self.task(f"Work in {name}", "--belongs-to", root) for name, root in roots.items()}

        text = self.call("today", "--here", "--all", cwd=roots["app"]).stdout
        self.assertIn(f"#{made['app']} ", text)
        self.assertIn(f"#{made['lib']} ", text)
        self.assertNotIn(f"#{made['other']} ", text)
        lines = text.splitlines()
        issues = lines[lines.index("Issues (2)") + 3:]
        self.assertRegex(issues[0], r"^#902 +app +open +needs you +Issue 902")
        self.assertRegex(issues[1], r"^#901 +app +open +- +Issue 901")
        self.assertNotIn("Issues (", self.call("today", cwd=roots["app"]).stdout)

        # A research repository's companions are the registered repositories its watchlist names.
        text = self.call("today", "--here", cwd=roots["notes"]).stdout
        self.assertIn(f"#{made['other']} ", text)
        self.assertNotIn(f"#{made['app']} ", text)
        self.assertIn("Issues (1)", text)

        refused = self.call("today", "--here", code=1).stderr
        self.assertIn("--here", refused)
        self.assertIn("not a registered repository", refused)

    def test_today_here_shows_this_machines_operations_findings(self):
        """sd:14039: a job report is fleet-wide, so --here's repository filter hid every finding naming this host."""
        import socket

        root = self._checkout("app")
        with database(sd_db.default_path(self.home), write=True) as connection:
            sd_db.repos.add(connection, root, remote="https://github.com/example/app.git", home=self.home)
        host = socket.gethostname().split(".")[0].lower()
        log = self.home / "run.log"
        log.write_text(f"SD_REPORT_ATTENTION: fixture on {host}: two stale rows\n")
        report = json.loads(self.call(
            "reports", "ingest", "fixture", "--run-id", "r1", "--started", "2026-09-08T00:00:00Z",
            "--ended", "2026-09-08T00:01:00Z", "--exit-code", "0", "--log", log, "--json").stdout)["item"]["id"]

        lines = self.call("today", "--here", cwd=root, env={**self.environment, "COLUMNS": "120"}).stdout.splitlines()
        self.assertIn("Operations, this machine (1)", lines)
        self.assertTrue(any(line.startswith(f"#{report} ") and "two stale rows" in line for line in lines), lines)

    def test_today_here_never_folds_an_issue_into_a_row_the_view_cuts(self):
        """Review of sd:12224: the default view prints five rows a capped section; an issue folded into the sixth
        showed nowhere. It stays an Issues row unless a printed row names it; `--all` prints the item's row."""
        root = self._checkout("app")
        with database(sd_db.default_path(self.home), write=True) as connection:
            sd_db.repos.add(connection, root, remote="https://github.com/example/app.git", home=self.home)
            sd_db.writes.upsert_shadow(connection, tracker="github", repo="example/app", number=902,
                                       url="https://github.com/example/app/issues/902", title="Issue 902",
                                       kind="issue", state="open", reason="assigned")
        for number in range(8):  # rows of one rank sort by id, so the mapped item comes ninth, past the cut
            self.task(f"Other {number}", "--belongs-to", root)
        mapped = self.task("Fix the crash", "--belongs-to", root, "--ref", "github:example/app#902")

        cut = self.call("today", "--here", cwd=root).stdout.splitlines()
        printed = [line for line in cut if line.startswith(f"#{mapped} ")]
        listed = [line for line in cut if line.startswith("#902 ")]
        self.assertTrue(any("app#902 · Fix the crash" in line for line in printed) or listed, cut)
        self.assertFalse(printed and listed, cut)
        whole = self.call("today", "--here", "--all", cwd=root).stdout.splitlines()
        self.assertTrue(any(line.startswith(f"#{mapped} ") and "app#902 · " in line for line in whole), whole)
        self.assertFalse(any(line.startswith("#902 ") for line in whole), whole)

    def test_today_here_shows_an_issue_an_item_maps_to_once_as_the_items_row(self):
        """sd:12224: an open issue an open item is filed under is that item's row, naming the issue; no Issues row."""
        root = self._checkout("app")
        with database(sd_db.default_path(self.home), write=True) as connection:
            sd_db.repos.add(connection, root, remote="https://github.com/example/app.git", home=self.home)
            for number in (901, 902):
                sd_db.writes.upsert_shadow(connection, tracker="github", repo="example/app", number=number,
                                           url=f"https://github.com/example/app/issues/{number}",
                                           title=f"Issue {number}", kind="issue", state="open", reason="assigned")
        mapped = self.task("Fix the crash", "--belongs-to", root, "--ref", "github:example/app#902")

        lines = self.call("today", "--here", "--all", cwd=root).stdout.splitlines()
        rows = [line for line in lines if line.startswith(f"#{mapped} ")]
        self.assertEqual(len(rows), 1, lines)
        self.assertIn("app#902 · Fix the crash", rows[0])
        issues = lines[lines.index("Issues (1)") + 3:]
        self.assertRegex(issues[0], r"^#901 +app +open +needs you +Issue 901")
        self.assertFalse(any(line.startswith("#902 ") for line in lines), lines)
        self.assertIn("1 issues", lines[0])

    def test_today_shows_gate_holders_and_an_unknown_gate(self):
        """sd:5098: the holders `sd gate status --json` reads; a failed read is unknown, not an idle gate."""
        import fcntl
        slots = self.home / "slots"
        slots.mkdir()
        lock = slots / "slot.1.lock"
        lock.write_text(f"{os.getpid()}\n")
        (slots / "slot.1.info").write_text(json.dumps({"pid": os.getpid(), "label": "fixture tests", "since": 0}))
        held = os.open(lock, os.O_RDWR)
        self.addCleanup(os.close, held)
        fcntl.flock(held, fcntl.LOCK_EX)
        lines = self.call("today", env={**self.environment, "SD_GATE_SLOTS_DIR": str(slots)}).stdout.splitlines()
        self.assertTrue(any(re.fullmatch(r"Gate slots: 1 holding \(fixture tests since .*\) · 0 waiting · load \S+, limit off", line)
                            for line in lines), lines)
        # A folder the queue lock cannot be made in: the read fails.
        unreadable = self.home / "unreadable"
        unreadable.mkdir(mode=0o500)
        self.addCleanup(unreadable.chmod, 0o700)
        lines = self.call("today", env={**self.environment, "SD_GATE_SLOTS_DIR": str(unreadable)}).stdout.splitlines()
        self.assertTrue(any(line.startswith("Gate slots: unknown (") for line in lines), lines)

    def test_today_nudges_a_session_begun_before_today(self):
        """sd:6955: a lead session that outlives its day gets one line saying to end it."""
        import datetime

        stub = self.home / "stub-bin"
        stub.mkdir()
        ps = stub / "ps"
        yesterday = datetime.datetime.now() - datetime.timedelta(days=1)
        ps.write_text(f"#!/bin/sh\necho '{yesterday:%a %b %d} 09:15:00 {yesterday:%Y}'\n")
        ps.chmod(0o755)
        env = {**self.environment, "PATH": f"{stub}{os.pathsep}{os.environ['PATH']}", "CLAUDE_PID": "4242"}
        self.assertIn(f"This session started {yesterday:%Y-%m-%d} 09:15 ", self.call("today", env=env).stdout)
        env.pop("CLAUDE_PID")
        self.assertNotIn("This session started", self.call("today", env=env).stdout)

    def test_session_age_line_is_quiet_for_today_and_unread_starts(self):
        """sd:6955: today's start, no `$CLAUDE_PID` and no `ps` answer each print nothing."""
        import datetime

        day = datetime.date(2026, 10, 31)
        line = sd_work._session_age_line({"CLAUDE_PID": "7"}, started=lambda pid: "Fri Oct 30 22:05:09 2026",
                                         today=day)
        self.assertRegex(line, r"^This session started 2026-10-30 22:05 \S+; end it after today's merges "
                               r"and start a fresh one from sd today\.$")
        self.assertIsNone(sd_work._session_age_line({"CLAUDE_PID": "7"}, today=day,
                                                    started=lambda pid: "Sat Oct 31 00:01:00 2026"))
        self.assertIsNone(sd_work._session_age_line({}, started=lambda pid: "Fri Oct 30 22:05:09 2026", today=day))
        self.assertIsNone(sd_work._session_age_line({"CLAUDE_PID": "7"}, started=lambda pid: None, today=day))

    def test_today_reads_the_lanes_own_key_prefix(self):
        import sd_lane
        self.assertEqual(sd_db.today.LANE_KEY_PREFIX, sd_lane.KEY_PREFIX)

    def test_today_json_stays_the_work_rows(self):
        self.call("task", "status", self.task("Busy"), "in_progress")
        rows = json.loads(self.call("today", "--json").stdout)
        self.assertEqual([row["title"] for row in rows], ["Busy"])

    def test_today_repo_keeps_one_repositorys_rows(self):
        """pack sd:6488: `--only NAME` filters every section and the counts; `fleet` is no repository."""
        app, lib = "~/repos/example.test/app", "~/repos/example.test/lib"
        with database(sd_db.default_path(self.home), write=True) as connection:
            for repo in (app, lib):
                sd_db.upsert_repo(connection, repo)
            made = {}
            for repo in (app, lib, None):
                made[repo] = item = sd_db.create_item(connection, kind="task", title=f"Open {repo}", repo=repo)
                sd_db.create_item(connection, kind="task", title=f"Busy {repo}", repo=repo, status="in_progress")
                sd_db.writes.add_note(connection, item, "action", f"Chase {repo}")
            connection.commit()
        env = {**self.environment, "COLUMNS": "120"}

        def heads(*flags):
            lines = self.call("today", *flags, env=env).stdout.splitlines()
            return lines[0], [line for line in lines if line.endswith(")") and line.split(" (")[0] in HEADINGS.values()]

        summary, found = heads("--only", "app")
        self.assertIn("1 unscheduled · 1 actions · 1 work", summary)
        self.assertIn("Actions (1)", found)
        text = self.call("today", "--only", "app", env=env).stdout
        self.assertRegex(text, rf"#{made[app]} +app ")
        self.assertNotRegex(text, rf"(?m)^#({made[lib]}|{made[None]}) ")
        summary, found = heads("--only", "app", "--only", "fleet")
        self.assertIn("2 unscheduled · 2 actions · 2 work", summary)
        self.assertRegex(self.call("today", "--only", "fleet", env=env).stdout, rf"#{made[None]} +fleet ")
        rows = json.loads(self.call("today", "--only", "lib", "--json").stdout)
        self.assertEqual([(row["title"], row["repo"]) for row in rows], [(f"Busy {lib}", lib)])
        refused = self.call("today", "--only", "nope", code=2)
        self.assertIn("unknown repository 'nope'; known: app, lib, fleet", refused.stderr)
        self.assertEqual(refused.stdout, "")

    def test_today_all_lists_every_row_of_a_capped_section(self):
        """pack sd:6959: the text view caps a section at five rows; `--all` prints them all and no `more` line."""
        for number in range(8):
            self.task(f"Unscheduled {number}")
        env = {**self.environment, "COLUMNS": "120"}
        capped = self.call("today", env=env).stdout
        self.assertIn("Unscheduled (8)", capped)
        self.assertIn("… 3 more", capped)
        text = self.call("today", "--all", env=env).stdout
        self.assertEqual(len(re.findall(r"Unscheduled \d", text)), 8)
        self.assertNotIn(" more", text)
        scoped = self.call("today", "--all", "--only", "fleet", env=env).stdout
        self.assertEqual(len(re.findall(r"Unscheduled \d", scoped)), 8)
        self.assertEqual(json.loads(self.call("today", "--all", "--json").stdout),
                         json.loads(self.call("today", "--json").stdout))


if __name__ == "__main__":
    unittest.main()
