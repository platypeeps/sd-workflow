"""Migration 014 and the library under two homes (sd:1439).

The tests design.md names under "Tests that catch a missed site": the schema
sweep, the round trip, the collision, the replay, the write guard, the status
count and the two-home test. Each enumerates from the schema or drives a real
path, not a list typed from the design.
"""

# A library change breaks this census and names no path of it: about 1 s or less, so the precheck runs it (sd:15960).
# select-tests: always-run

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sd_db import (
    connect,
    create_item,
    judgment,
    ledger,
    paths,
    reads,
    removal,
    repos,
    workflow,
)
from sd_db.jobs.cli import command_status
from sd_db.migrate import migrate
from sd_db.testing.wire import hub_only
from sd_db.writes import record_cost, record_skill_use, set_item_fields, upsert_repo

WHEN = "2026-09-24T00:00:00+00:00"

#: Every column of every table, classified. `key` columns must hold no path
#: under `$HOME` after 014; `history` keeps what it said (prd R5); `hub-only`
#: names a path only the hub reads; `none` never holds a repository path. A
#: column this map does not name fails the sweep, so a new column is
#: classified before it passes.
COLUMNS = {
    "build": {"history": "scope result",
                   "none": "id item role provider status started ended cost after parent lane "
                           "budget_minutes budget_usd phase run_count queued_at batch"},
    "bill": {"none": "name cost_basis cap_usd_month"},
    "cost": {"key": "repo",
             "none": "id call_id timestamp provider bill role build pass owner_pid tokens_in "
                     "tokens_out usd window_minutes used_percent source"},
    "home_asset": {"none": "id kind name geometry fields photo created_at updated_at"},
    "message": {"none": "id source watcher source_id thread author own text url at filed_at"},
    "item": {"key": "repo path external_id",
             "history": "fields body title",
             "none": "id kind branch status stage priority due source shipped_at created_at updated_at "
                     "source_commit piece gate_generation ready_digest recurrence "
                     "recurrence_anchor recurrence_lead"},
    "judgment": {"history": "answer questions ordering changed override", "key": "location",
                 "none": "id timestamp caller stage arm pair shadow provider model primitive "
                         "question_id outcome cause confidence tokens_in tokens_out duration_ms usd "
                         "override_source override_at server_ms probabilities threshold run_id "
                         "prompt_hash load_avg parent error_class error_detail"},
    "note": {"history": "body", "hub-only": "output_path",
             "none": "id item timestamp kind session resolved_at started ended exit_code harness_session"},
    "provider": {"none": "name enabled reason author_rank reviewer_rank fallback_rank"},
    "publication_claim": {"history": "payload",
                          "none": "id item active_item state created_at updated_at"},
    "repo": {"key": "path", "none": "remote mode runner_merge managed ci lane_host created_at updated_at "
                      "channels clone_profiles dependabot jira_project declarations"},
    "repo_protection": {"key": "repo", "history": "body reason",
                        "none": "observed_at status default_branch"},
    "request_outcome": {"none": "id committed_at"},
    "runner_lease": {"key": "repo", "none": "run branch exclusive acquired_at released_at"},
    "runner_run": {"key": "repo detached_from", "hub-only": "work_path retained_path log_path",
                   "history": "detail delivery_proof ignored_manifest quarantine final",
                   "none": "id build run branch owner journal_version start_step end_step "
                           "end_action outcome supervisor_pid supervisor_pgid supervisor_start "
                           "provider vendor base_head authored_head reviewed_head cancel_requested "
                           "created_at updated_at released_at step heartbeat_at model session_id "
                           "builder_pgid builder_start review_round doubts"},
    "shadow": {"none": "id tracker repo url number kind title state author first_seen last_seen reason "
                       "merged_at closed_at branch linked_issues updated_at created_at filed status assignee "
                       "review_decision checks mergeable body_keys"},
    "skill_use": {"key": "cwd", "none": "id timestamp skill surface mode"},
    "state": {"key": "key", "history": "body", "none": "id kind timestamp resolved_at"},
    # pack sd:8050: a vote's text is the board's record, kept as written.
    "vote": {"key": "repo", "history": "topic motion type moved seconded votes tally outcome follow_up source notes",
             "none": "id key date state item revision created_at updated_at"},
}


def classified() -> dict[tuple[str, str], str]:
    return {(table, column): kind
            for table, kinds in COLUMNS.items()
            for kind, names in kinds.items()
            for column in names.split()}


def rows(path: Path) -> dict[str, list[tuple]]:
    """Every row of every table, sorted, so a reinserted row compares equal."""
    connection = sqlite3.connect(path)
    try:
        names = [row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")]
        return {name: sorted(connection.execute(f"SELECT * FROM {name}").fetchall(), key=repr)
                for name in names}
    finally:
        connection.close()


def version(path: Path) -> int:
    connection = sqlite3.connect(path)
    try:
        return connection.execute("PRAGMA user_version").fetchone()[0]
    finally:
        connection.close()


class HomeCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "a"
        self.home.mkdir()
        self.use_home(self.home)

    def use_home(self, home: Path):
        patcher = mock.patch.dict(os.environ, {"HOME": str(home)})
        patcher.start()
        self.addCleanup(patcher.stop)


class TheWriters(HomeCase):
    """Every library writer stores the key; `upsert_repo` refuses a bypass."""

    def setUp(self):
        super().setUp()
        self.database = self.home / ".local/share/sd/sd.db"
        migrate(self.database, home=self.home)
        self.connection = connect(self.database, home=self.home)
        self.addCleanup(self.connection.close)
        self.checkout = self.home / "repos/one"
        self.checkout.mkdir(parents=True)
        git(self.checkout, "init", "-q", "-b", "main")

    @hub_only
    def test_each_writer_stores_the_key(self):
        c = self.connection
        repos.add(c, self.checkout, home=self.home)
        self.assertEqual([row["path"] for row in repos.registered(c)], ["~/repos/one"])
        item = create_item(c, kind="task", title="t", repo=str(self.checkout))
        self.assertEqual(c.execute("SELECT repo FROM item WHERE id = ?", (item,)).fetchone()[0], "~/repos/one")
        other = create_item(c, kind="task", title="u")
        set_item_fields(c, other, repo=str(self.checkout))
        self.assertEqual(c.execute("SELECT repo FROM item WHERE id = ?", (other,)).fetchone()[0], "~/repos/one")
        record_cost(c, source="run", repo=str(self.checkout))
        record_cost(c, source="run", repo="/opt/outside")
        self.assertEqual(sorted(row[0] for row in c.execute("SELECT repo FROM cost")),
                         ["/opt/outside", "~/repos/one"])
        c.execute("INSERT INTO bill (name, cost_basis) VALUES ('b', 'metered')")
        c.commit()
        ledger.reserve(c, bill="b", bound=1.0, call_id="home-relative",
                       owner_pid=os.getpid(), repo=str(self.checkout))
        self.assertEqual(c.execute("SELECT repo FROM cost WHERE call_id = 'home-relative'")
                         .fetchone()[0], "~/repos/one")
        record_skill_use(c, "sd-ship", cwd=str(self.checkout))
        self.assertEqual(c.execute("SELECT cwd FROM skill_use").fetchone()[0], "~/repos/one")

    def test_a_judgment_location_is_stored_as_the_key(self):
        def location(value):
            row_id = judgment.record(
                self.connection, caller="c", stage="s", provider="p", primitive="noul",
                outcome="ok", location=value)
            return self.connection.execute(
                "SELECT location FROM judgment WHERE id = ?", (row_id,)).fetchone()[0]
        self.assertEqual(location(str(self.checkout)), "~/repos/one")
        self.assertEqual(location("~/repos/one"), "~/repos/one")
        self.assertEqual(location(str(self.home)), "~")
        self.assertEqual(location("/opt/outside"), "/opt/outside")
        self.assertEqual(repos.absolute_under_home(self.connection)["judgment.location"], 0)

    def test_upsert_repo_refuses_an_absolute_path_under_the_home(self):
        with self.assertRaisesRegex(paths.PathRefused, "~/repos/one"):
            upsert_repo(self.connection, str(self.checkout))
        self.assertEqual(upsert_repo(self.connection, "/opt/outside"), "/opt/outside")
        self.assertEqual(upsert_repo(self.connection, "~/repos/one"), "~/repos/one")


class TheStatusCount(HomeCase):
    """Criterion 6: `status` counts key values absolute under this home."""

    def status(self) -> str:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(command_status([]), 0)
        return out.getvalue()

    def test_zero_after_the_migration_and_one_after_a_raw_insert(self):
        database = self.home / ".local/share/sd/sd.db"
        migrate(database, home=self.home)
        self.assertIn("sd-db: 0 key value(s) absolute under this home", self.status())
        raw = sqlite3.connect(database)
        with raw:
            raw.execute("INSERT INTO repo (path, created_at, updated_at) VALUES (?, ?, ?)",
                        (str(self.home / "repos/one"), WHEN, WHEN))
        raw.close()
        text = self.status()
        self.assertIn("sd-db: 1 key value(s) absolute under this home", text)
        self.assertIn("sd-db:   repo.path: 1", text)
        raw = sqlite3.connect(database)
        with raw:
            raw.execute("INSERT INTO judgment (timestamp, caller, stage, provider, primitive, "
                        "outcome, location) VALUES (?, 'c', 's', 'p', 'noul', 'ok', ?)",
                        (WHEN, str(self.home / "repos/one")))
        raw.close()
        self.assertIn("sd-db:   judgment.location: 1", self.status())


def git(path: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True,
                          text=True).stdout.strip()


def maintenance_children(checkout: Path) -> list:
    """The maintenance or gc children one commit in `checkout` starts, from trace2.

    An unconfigured repository starts `git maintenance run --auto --detach`
    after a commit. That child holds `.git/objects/maintenance.lock` while it
    runs, and a `copytree` of the checkout races it (sd:1454).
    """
    with tempfile.TemporaryDirectory() as scratch:
        trace = Path(scratch) / "trace.json"
        subprocess.run(["git", "-C", str(checkout), "commit", "--allow-empty", "-qm", "probe"],
                       check=True, capture_output=True,
                       env={**os.environ, "GIT_TRACE2_EVENT": str(trace)})
        events = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
    return [event["argv"] for event in events if event.get("event") == "child_start"
            and {"maintenance", "gc"} & set(event.get("argv", []))]


class TwoHomes(HomeCase):
    """Criterion 4 for the library's verbs: written under A, read under B.

    Any "not registered", git failure or missing file under `B` names a site
    that still compares or opens the stored value as an absolute path.
    """

    def setUp(self):
        super().setUp()
        checkout = self.home / "repos/one"
        prd = checkout / "docs/work/2026-09-24-an-item/prd.md"
        prd.parent.mkdir(parents=True)
        prd.write_text("---\ntitle: an item\ncreated: 2026-09-24\n---\n\nbody\n", encoding="utf-8")
        git(checkout, "init", "-q", "-b", "main")
        # No background maintenance: its lock file races the copytree below (sd:1454).
        git(checkout, "config", "maintenance.auto", "false")
        git(checkout, "config", "gc.auto", "0")
        git(checkout, "config", "user.email", "fixture@example.invalid")
        git(checkout, "config", "user.name", "Fixture")
        git(checkout, "add", "-A")
        git(checkout, "commit", "-qm", "an item")
        database = self.home / ".local/share/sd/sd.db"
        migrate(database, home=self.home)
        connection = connect(database, home=self.home)
        with connection:
            repos.add(connection, checkout, home=self.home)
        # The row `work register` filed until pack sd:7064 retired it.
        key = repos.row_for(connection, str(checkout))["path"]
        create_item(connection, kind="task", status="planning", title="an item", repo=str(checkout),
                    path="docs/work/2026-09-24-an-item/prd.md", source="docs/work",
                    external_id=f"{key}::docs/work/2026-09-24-an-item/prd.md")
        self.task = workflow.capture_task(connection, title="a task", repo=str(checkout), who="fixture")
        connection.close()
        # The second machine: another login, the same `~/repos` layout.
        self.other = self.root / "b"
        shutil.copytree(self.home, self.other, symlinks=True)
        self.use_home(self.other)
        self.checkout = self.other / "repos/one"
        self.connection = connect(self.other / ".local/share/sd/sd.db", home=self.other)
        self.addCleanup(self.connection.close)

    def test_the_fixture_checkout_starts_no_background_maintenance(self):
        # sd:1454: a detached `git maintenance` holding objects/maintenance.lock
        # makes the `copytree` above raise shutil.Error.
        self.assertEqual(maintenance_children(self.checkout), [])

    @hub_only
    def test_every_lookup_finds_the_row_written_under_the_other_home(self):
        c = self.connection
        here = str(self.checkout)
        self.assertEqual(repos.registered_for(c, here, None), "~/repos/one")
        self.assertIsNotNone(repos.row_for(c, here))
        self.assertIsNotNone(repos.row_for(c, "~/repos/one"))
        self.assertEqual(repos.set_runner_merge(c, here, "auto")[0], "~/repos/one")
        self.assertEqual({row["title"] for row in reads.brief_items(c, here)}, {"an item", "a task"})
        self.assertEqual({row["title"] for row in reads.backlog_items(c, repo=here)} & {"an item", "a task"},
                         {"an item", "a task"})
        plan = removal.plan_repo(c, here, with_items=True, home=self.other)
        self.assertNotIn("not registered", repr(plan))

    def test_the_disk_path_is_the_one_under_this_home(self):
        row = self.connection.execute("SELECT repo, path FROM item WHERE title = 'an item'").fetchone()
        disk = paths.expand(row["repo"])
        self.assertEqual(disk, self.checkout)
        self.assertTrue((disk / row["path"]).is_file())
        self.assertEqual(git(disk, "rev-parse", "--show-toplevel"), str(self.checkout))


#: The equality lookups on a `path` or `repo` column in `sd_db`, per file,
#: that were read on 2026-09-24 and bind a value taken from a stored row --
#: `row["repo"]`, `run["repo"]`, a `repo.path` found by `repos.row_for` --
#: or a column that is not a repository path. A stored value is already the
#: key, so equality is right for them. A lookup whose argument comes from a
#: caller must probe `paths.keys` with `IN (...)` instead.
EQUALITY_LOOKUPS = {
    "build_base.py": (1, "`_riding` binds the queued row's item `repo` its one caller, `_press_refusal`, "
                      "read (sd:10096)"),
    "build_closed.py": (1, "`queued_fresh` binds the item row's `repo` the Build plan grouped by "
                        "(pack sd:9484)"),
    "build_lane.py": (1, "`lane_holds` binds the queued row's item `repo` to `runner_run.repo`, which the "
                      "claim wrote from that same item `repo` (sd:11408)"),
    "build_queue.py": (1, "a bundle drop's lane host lookup binds the ended run row's `repo` (pack sd:9709)"),
    "build_run_build.py": (1, "the brief's earlier-run probe binds the run row's own `repo`, as the claim wrote it "
                     "(sd:12643)"),
    "checkouts.py": (1, "`items_of` binds a stored repo key: `removal._plan_repo` passes the row path "
                     "`row_for` found, Health a `registered` row's path (sd:13614)"),
    "forge.py": (2, "`_links` matches `shadow.repo`, a slug (pack sd:15778); `_governing` binds the item row's "
                 "own `repo` (sd:15825)"),
    "progress.py": (2, "stored row values; `item.path` is repo-relative; `shadow.repo` is a slug"),
    "protection.py": (2, "`_drop_not_polled` updates or deletes by the `repo_protection.repo` it just read (sd:13640)"),
    "repos.py": (9, "`set_channels`, `set_clones`, `set_dependabot`, `set_github_issues`, `set_jira_project` and "
                 "`set_declaration` "
                 "write the row path "
                 "they read through `paths.keys` in the same transaction; `seed_clones` the path `row_for` or `add` gave; "
                 "`mine_issues` and `intake_issues` match `shadow.repo`, a slug"),
    "removal.py": (7, "`_plan_repo` rebinds `path` to the row `row_for` found, and P7's vote lookup binds it; "
                   "`_detach` reads it off the plan"),
    "runner.py": (5, "every argument is an item or run row's `repo`"),
    "runner_exec.py": (1, "the item row's `repo`"),
    "ship.py": (1, "the item row's `repo`"),
    "tickets.py": (1, "`issue_shadows` matches `shadow.repo`, a slug (pack sd:15875)"),
    "votes.py": (2, "`_get` and `rows` bind the row path `_stored` read through `repos.row_for`"),
    "writes.py": (3, "`upsert_repo`, whose guard refuses an unconverted path, writes and reads back its row "
                  "(pack sd:7366); `settle_shadow` "
                  "sets `shadow.repo`, a slug, and looks nothing up by it"),
}


class TheEqualityLookups(unittest.TestCase):
    """Design test 7, a heuristic: a new `path = ?` or `repo = ?` fails here.

    It cannot tell a stored value from a caller's; a person reads the new
    site, and either probes `paths.keys` or adds it above with the reason.
    """

    def test_no_lookup_is_added_without_a_reason(self):
        import re

        import sd_db
        pattern = re.compile(r"\b(?:path|repo) *= *\?")
        package = Path(sd_db.__file__).parent
        found = {}
        for source in sorted(package.rglob("*.py")):
            count = len(pattern.findall(source.read_text(encoding="utf-8")))
            if count:
                found[source.relative_to(package).as_posix()] = count
        self.assertEqual(found, {name: count for name, (count, _) in EQUALITY_LOOKUPS.items()})


if __name__ == "__main__":
    unittest.main()
