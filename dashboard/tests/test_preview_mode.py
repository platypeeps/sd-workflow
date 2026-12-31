"""Preview mode in the dashboard (sd:15925): what `Page.preview` hides, what `SD_PREVIEW` makes of a server, and what a
preview's one POST door refuses."""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from sd_dashboard import (
    command_journal,
    now_screen,
    pack_module,
    preview,
    routes,
    runtime,
    server,
    tasks_screen,
    v2,
)
from sd_dashboard.v2 import pages, plugins
from sd_db import (
    activity_reads,
    build,
    connect,
    pr_attention,
    repos,
    teammate,
    upsert_repo,
    writes,
)
from sd_db.database import transaction
from sd_db.migrate import initialise
from support import NOW, ScreenCase, with_built_ins  # type: ignore[import-not-found]
from test_now_screen import JobsBackend, fleet_document  # type: ignore[import-not-found]
from test_v2_shell_shared import run_js  # type: ignore[import-not-found]
from test_workflow_actions import BrowserSession  # type: ignore[import-not-found]

SHELL_JS = (v2.STATIC / "shell.js").read_text(encoding="utf-8")

#: A page behind the switch, with a read, a write, a Run action and an upload; its write is no journaled command.
TRIAL = """from sd_dashboard.v2.pages import Action, Api, Page, Upload

PAGE = Page(section="Trial", routes=("/trial",), html="today.html", item="sd:15925", preview={preview},
            api=(Api("/api/trial", lambda read: {{"trial": 1}}), Api("/api/trial/save", write=lambda payload, who: lambda c: {{}})),
            actions=(Action("trial.go", "Go", lambda *given: None),), uploads=(Upload("/api/trial/file", (".txt",), 10),))
"""

#: The POSTs a preview on a copy still answers: each writes rows of the database it serves, and nothing else.
ROWS_ONLY = {
    "/api/briefs/read", "/api/contributions/acknowledge", "/api/contributions/dismiss", "/api/contributions/task",
    "/api/contributions/view", "/api/decisions/answer", "/api/decide/decisions/reverse", "/api/designs/view",
    "/api/documents/view", "/api/issues/categories", "/api/issues/view", "/api/items", "/api/items/1",
    "/api/items/1/cancel", "/api/items/1/cancel-task", "/api/items/1/notes", "/api/items/1/status",
    "/api/notes/1/answer", "/api/notes/1/resolve", "/api/reports/1/acknowledge", "/api/reports/1/reopen",
    "/api/decide/review/rule", "/api/decide/review/withdraw", "/api/briefs/rule", "/api/slack/read", "/api/snooze", "/api/triage/decline",
}


def posts(built_in=()) -> set[str]:
    """Every POST address the pack answers: each table route's, with each word its pattern lists, and each page's, core or `built_in`."""
    found = set()
    for held in routes.ROUTES.values():
        for route in (route for route in held if route.method == "POST"):
            spelled = {route.pattern}
            while any("(" in text for text in spelled):
                spelled = {one for text in spelled for one in _spell(text)}
            found |= {path for path in spelled if routes.route_for("POST", path)[0] is route}
    for page in (*v2.CORE, *built_in):
        found |= {entry.path or entry.example for entry in page.api if entry.write}
        found |= {entry.path for entry in page.uploads}
    return found


def _spell(text: str) -> list[str]:
    """`text` with its first group replaced by each word it lists, or by one value its character class takes."""
    group = re.search(r"\(([^()]*)\)(\??)", text)
    if group is None:
        return [text]
    words = group[1].split("|") if "[" not in group[1] else ["sd-review" if group[1].startswith("sd-") else "1"]
    return [text[:group.start()] + word + text[group.end():] for word in (*words, *([""] if group[2] else []))]


class TheSwitch(BrowserSession):
    """`Page.preview`: the page, its routes and its Run actions are there only where the switch names it."""

    def setUp(self):
        super().setUp()
        self.tmp_home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(mock.patch.dict(os.environ, {"HOME": str(self.tmp_home)}))
        os.environ.pop("SD_PREVIEW", None)
        self.addCleanup(v2.extend, (), {}, {})

    def collect(self, named=None, number=15925):
        """The fixture page as a server started with `SD_PREVIEW=named` registers it."""
        with tempfile.TemporaryDirectory() as directory:
            package = Path(directory) / "trial_pages"
            package.mkdir()
            (package / "__init__.py").write_text("")
            (package / "trial.py").write_text(TRIAL.format(preview=number))
            sys.path.insert(0, directory)
            try:
                with mock.patch.dict(os.environ, {"SD_PREVIEW": named} if named else {}):
                    return pages.collect([str(package)], "trial_pages")
            finally:
                sys.path.remove(directory)
                for name in [name for name in sys.modules if name.split(".")[0] == "trial_pages"]:
                    del sys.modules[name]

    def test_off_registers_no_page_route_or_job(self):
        for named, status, actions in ((None, 404, set()), ("16000", 404, set()), ("16000,15925", 200, {"trial.go"})):
            with self.subTest(named=named):
                v2.extend(self.collect(named), {}, {})
                for path in ("/trial", "/api/trial"):
                    self.assertEqual(self.request(path, headers={"Cookie": self.cookie})[0], status, path)
                self.assertEqual(set(v2.run_actions()), actions)
                self.assertEqual("Trial\t/trial\tnew\tsd:15925" in v2.listing(), status == 200)
        self.assertEqual(len(self.collect(number=0)), 1, "a page that names no preview item is always there")

    def test_an_unreadable_row_is_unknown_not_off(self):
        store = self.tmp_home / ".local/share/sd/sd.db"
        store.parent.mkdir(parents=True)
        store.write_bytes(b"this is no database" * 100)
        with self.assertRaises(pack_module("sd_lib").DatabaseUnreadable):
            self.collect()
        self.assertEqual(len(self.collect("15925")), 1, "the variable alone answers for the item it names")

    def test_a_plugin_whose_switch_does_not_read_is_skipped_by_name(self):
        """One plugin's unknown switch must not stop the dashboard: `plugins.load` names it, as any page that fails."""
        root = self.tmp_home / "ex"
        (root / "pages").mkdir(parents=True)
        (root / "pages" / "ex.py").write_text(TRIAL.format(preview=15925))
        with mock.patch.dict(os.environ, {"SD_PREVIEW": "15925;x"}):
            *_, loaded, skipped = plugins.load([{"prefix": "ex", "root": str(root), "pages": str(root / "pages"), "readable": True}],
                                               v2.CORE, v2.TYPES, {})
        self.assertEqual(loaded, [])
        self.assertIn("SD_PREVIEW is not a comma-separated list of item ids", skipped[0]["why"])


class TheMode(unittest.TestCase):
    """What `SD_PREVIEW` and the server's own database make of it."""

    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(mock.patch.dict(os.environ, {"HOME": str(self.home)}))
        os.environ.pop("SD_PREVIEW", None)
        self.live = self.home / ".local/share/sd/sd.db"
        self.live.parent.mkdir(parents=True)
        self.live.write_bytes(b"")

    def test_a_server_with_no_variable_is_no_preview(self):
        self.assertIsNone(preview.mode(None))
        self.assertIsNone(preview.mode(None, {"SD_PREVIEW": ""}))

    def test_a_database_of_its_own_is_a_copy_and_any_name_of_the_live_file_is_live(self):
        copy, link, hard = (self.home / name for name in ("copy.db", "link.db", "hard.db"))
        copy.write_bytes(b"")
        link.symlink_to(self.live)
        os.link(self.live, hard)
        for database, data in ((None, "live"), (str(copy), "copy"), (str(self.live), "live"), (link, "live"), (hard, "live"),
                               ("~/.local/share/sd/sd.db", "live"), (str(self.live.parent / "../sd/sd.db"), "live")):
            with self.subTest(database=database):
                self.assertEqual(preview.mode(database, {"SD_PREVIEW": "15925,16000"}), {"items": [15925, 16000], "data": data})
        self.live.unlink()  # a satellite holds no file at the live path, and `connect` still sends that path to the hub
        self.assertEqual(preview.mode(str(self.live), {"SD_PREVIEW": "15925"}), {"items": [15925], "data": "live"})

    def test_a_variable_that_is_no_id_list_stops_the_start(self):
        for named in ("15925;x", "on", " 15925", "15925\n"):
            with self.subTest(named=named), mock.patch.dict(os.environ, {"SD_PREVIEW": named}), \
                    mock.patch.object(runtime, "installed_library"), mock.patch.object(server, "build") as build, \
                    mock.patch("sys.stderr", new_callable=io.StringIO) as said, self.assertRaises(SystemExit):
                server.main([])
            self.assertIn("SD_PREVIEW is not a comma-separated list of item ids", said.getvalue())
            build.assert_not_called()

    def start(self, **environment):
        """`main`'s own start of a served dashboard, with the server it builds and what it resumed."""
        self.addCleanup(plugins.install, [])  # the start loads the built-in plugins
        listening = mock.Mock(server_address=("127.0.0.1", 8767), restart_probe=None, piece_sweep=None)
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.home), **environment}), mock.patch.object(runtime, "installed_library"), \
                mock.patch.object(command_journal, "resume") as resume, \
                mock.patch.object(server, "build", return_value=listening) as build:
            self.assertEqual(server.main(["--database", str(self.home / "copy.db")]), 0)
        return listening, build.call_args.kwargs, resume

    def test_a_preview_starts_none_of_the_live_servers_background_writes(self):
        """The live server watches each open run and sweeps the pieces; a second one would end and queue them twice."""
        listening, options, resume = self.start(SD_PREVIEW="15925")
        self.assertEqual(options["preview"], {"items": [15925], "data": "copy"})
        self.assertIsNone(options["jev"])
        self.assertIsNone(listening.piece_sweep)
        resume.assert_not_called()
        listening, options, resume = self.start()
        self.assertNotIn("preview", options)
        self.assertIsNotNone(listening.piece_sweep)
        resume.assert_called_once()

    def test_the_variable_passes_through_to_the_service(self):
        with mock.patch.dict(os.environ, {"SD_PREVIEW": "15925"}):
            self.assertEqual(runtime._launch_environment().get("SD_PREVIEW"), "15925")


class TheDoor(BrowserSession):
    """`_post` on a preview. Every core POST address is enumerated, so a new one is refused until it is listed here."""

    def setUp(self):
        super().setUp()
        self.addCleanup(v2.extend, (), {}, {})
        scope: dict = {}
        exec(TRIAL.format(preview=0), scope)  # noqa: S102  # nosec B102 - this file's own fixture page
        with_built_ins(self)
        self.built_in = (*v2.registry.PAGES[len(v2.CORE):], *v2.registry.PARTS)
        v2.extend((*self.built_in, scope["PAGE"]), {}, {})

    def preview(self, data):
        self.listening.RequestHandlerClass.preview = {"items": [15925], "data": data}

    def refused(self, path, payload=None, **headers):
        """Whether the door refused `path` before any handler ran."""
        with mock.patch.object(server, "action_route", side_effect=ValueError("a handler ran")), \
                mock.patch("sd_dashboard.source_intake.stage", return_value=(400, {"error": "a handler ran"})):
            status, _, answer = self.post(path, payload or {}, **headers)
        self.assertIn(status, (400, 403), (path, answer))
        self.assertEqual(status == 400, answer["error"] == "a handler ran", (path, answer))
        return status == 403

    def test_a_live_mode_preview_refuses_every_post(self):
        self.preview("live")
        before = self.snapshot()
        for path in (*sorted(posts(self.built_in)), "/api/trial/save", "/api/nowhere"):
            with self.subTest(path=path):
                status, _, answer = self.post(path, {"title": "A task"})
                self.assertEqual((status, answer), (403, {"error": "This preview shows the live data and saves nothing."}))
        self.assertTrue(self.refused("/api/trial/file", **{"Content-Type": "application/octet-stream"}))
        self.assertEqual(self.snapshot(), before)

    def test_a_preview_refuses_a_command_and_a_run_action(self):
        self.preview("copy")
        every = posts(self.built_in)
        self.assertGreater(len(every), 90, "the enumeration lost its routes")
        self.assertEqual({path for path in every if not self.refused(path)}, ROWS_ONLY)
        commands = {path for path in every if command_journal.command(path)}
        self.assertIn("/api/actions/run", commands)
        self.assertEqual(commands & ROWS_ONLY, set())
        self.assertTrue(self.refused("/api/trial/save"), "a plugin's write may leave the database, and no field says")
        self.assertTrue(self.refused("/api/trial/file", **{"Content-Type": "application/octet-stream"}))

    def test_a_capture_that_starts_a_build_is_refused_and_a_plain_one_lands_on_the_copy(self):
        """Fix and Build on capture wake the live build dispatcher; the same address files a plain task."""
        self.preview("copy")
        before = self.snapshot()
        for payload in ({"fix": ["flaky:example:1"]}, {"title": "A", "build": True, "ref": "broken:1"}):
            with self.subTest(payload=payload):
                status, _, answer = self.post("/api/items", payload)
                self.assertEqual(status, 403)
                self.assertIn("This preview runs nothing outside its copy of the data", answer["error"])
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.post("/api/items", {"title": "Book the review"})[0], 201)

    def test_a_request_with_no_session_learns_nothing_of_the_preview(self):
        self.preview("live")
        status, _, answer = self.post("/api/items", {"title": "A"}, Cookie="")
        self.assertEqual(status, 403)
        self.assertNotIn("preview", answer["error"])

    def test_with_no_variable_every_address_reaches_its_handler(self):
        self.assertIsNone(self.listening.RequestHandlerClass.preview)
        self.assertEqual({path for path in posts(self.built_in) if self.refused(path)}, set())

    def test_sections_js_names_the_preview_and_nothing_on_the_live_server(self):
        self.assertIn("window.SHELL_PREVIEW = null;", self.request("/ui/sections.js")[2])
        self.preview("copy")
        self.assertIn('window.SHELL_PREVIEW = {"items": [15925], "data": "copy"};', self.request("/ui/sections.js")[2])


class TheStrip(unittest.TestCase):
    """The shell's strip: this is the preview, of which items, on which data. It holds no control."""

    def strip(self, shown):
        found = re.search(r"^  // preview:start\n(.*?)^  // preview:end$", SHELL_JS, re.S | re.M)
        assert found is not None, "shell.js has no preview:start block"
        return run_js(f"""window.SHELL_PREVIEW = {json.dumps(shown)};
R.first = [];
const main = {{ prepend: el => R.first.push([el.className, el.textContent]) }};
document.createElement = () => ({{}});
{found[1]}""")["first"]

    def test_it_says_which_items_and_which_data(self):
        self.assertEqual(self.strip({"items": [15925, 16000], "data": "copy"}), [
            ["since", "Preview of sd:15925 and sd:16000, on a copy of the data: an edit stays here, and a button that runs something is refused."]])
        self.assertEqual(self.strip({"items": [15925], "data": "live"}), [
            ["since", "Preview of sd:15925, on the live data: it saves nothing."]])

    def test_the_live_server_draws_none(self):
        self.assertEqual(self.strip(None), [])


class PreviewCase(ScreenCase):
    """A preview item in two repositories, its lane entries and its runs, with sd:15925's switch on."""

    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.dict(os.environ, {"HOME": self.tmp.name, "SD_PREVIEW": "15925"}))
        self.checkout, self.other = "/repos/example", "/repos/second"
        for path, name in ((self.checkout, "example"), (self.other, "second")):
            upsert_repo(self.connection, path, remote=f"git@github.com:Example/{name}.git")
        self.train, self.member, self.plain = (self.item(title) for title in ("A large change", "Its half elsewhere", "A plain task"))

    def declare(self, path, value):
        repos.set_declaration(self.connection, path, "preview", value)

    def served(self):
        self.declare(self.checkout, {"kind": "served", "start": ["serve"], "address": "http://127.0.0.1:8768/today",
                                     "trains": {str(self.train): self.train}})

    def entry(self, ident, status, *, item, branch, repository="example/example", at="2026-01-02T00:00:00Z", **more):
        body = {"id": ident, "item": item, "status": status, "title": f"feat: {ident}", "branch": branch, "repository": repository,
                "enqueued_at": at, **more}
        self.connection.execute("INSERT INTO state (kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                                (f"lane:v1:{repository}:{ident}", NOW, json.dumps(body)))

    def run_of(self, item, branch, *, repo=None, created="2026-01-01T00:00:00+00:00", released=None, outcome=None, parent=None,
               scope=teammate.SCOPE, status="done", work="/w", step="building", head=None):
        held = self.connection.execute("INSERT INTO build (item, role, status, scope, parent, run_count) VALUES (?, 'author', ?, ?, ?, 1)",
                                       (item, status, scope, parent)).lastrowid
        if parent is None:
            self.connection.execute(
                "INSERT INTO runner_run (id, build, run, repo, branch, owner, work_path, retained_path, created_at, updated_at, "
                "released_at, outcome, step, authored_head) VALUES (?, ?, 1, ?, ?, 'operator', ?, ?, ?, ?, ?, ?, ?, ?)",
                (f"run-{held}", held, repo or self.checkout, branch, str(work), str(work), created, created, released, outcome, step, head))
        return held

    def switch(self, value):
        """`sd.preview` in the live store, the one `sd` opens by default; the panel is served from another file, a copy."""
        live = Path(self.tmp.name) / ".local/share/sd/sd.db"
        if not live.exists():
            live.parent.mkdir(parents=True)
            initialise(live)
        with contextlib.closing(connect(live)) as connection:
            writes.set_setting(connection, "sd.preview", value)

    def panel(self, item=None):
        self.connection.commit()
        return tasks_screen.details(self.connection, item or self.train, now=NOW)["preview"]

    def slices(self):
        return [(one["state"], one["title"], one["why"]) for one in self.panel()["slices"]]


class ThePanel(PreviewCase):
    """An item page's Preview panel (sd:16350): what `/api/tasks/<id>` says of a preview item, and only behind sd:15925's switch."""

    def test_off_says_nothing_and_on_names_the_state_the_address_and_no_slice(self):
        self.served()
        found = self.panel()
        self.assertEqual(found.pop("size")["state"], "fine")
        self.assertEqual((sorted(found.pop("controls")), found.pop("turns"), found.pop("restart")), (["off", "on", "start", "stop"], [], ""))
        self.assertEqual(found, {"error": "", "state": "off", "slices": [], "places": [
            {"repo": "example", "address": "http://127.0.0.1:8768/today", "error": ""}]})
        self.assertIsNone(self.panel(self.plain), "no declaration and no switch names it")
        for named in ("", "16000", str(self.train)):
            with self.subTest(named=named), mock.patch.dict(os.environ, {"SD_PREVIEW": named}):
                self.assertIsNone(self.panel())

    def test_the_state_is_the_items_own_switch(self):
        with mock.patch.dict(os.environ, {"SD_PREVIEW": f"15925,{self.train}"}):
            self.assertEqual(self.panel()["state"], "here")
            self.switch(f"9{self.train},{self.train}")
            self.assertEqual(self.panel()["state"], "everyone")
        self.assertEqual(self.panel()["state"], "everyone")
        self.switch(f"9{self.train}")
        self.assertIsNone(self.panel(), "an id that ends in this one is another item")

    def test_on_a_copy_the_switch_is_the_live_one(self):
        """The registry of pages reads the live row, so the panel does: the copy's row is up to a day old."""
        self.switch(str(self.train))  # turned on after the copy was taken
        self.assertEqual((self.panel() or {}).get("state"), "everyone")
        writes.set_setting(self.connection, "sd.preview", str(self.train))
        self.switch(None)  # turned off after it
        self.assertIsNone(self.panel())
        self.served()
        self.assertEqual(self.panel()["state"], "off")

    def test_a_switch_that_does_not_read_is_unknown_not_off(self):
        self.served()
        store = Path(self.tmp.name) / ".local/share/sd/sd.db"
        store.parent.mkdir(parents=True)
        store.write_bytes(b"this is no database" * 100)
        with mock.patch.dict(os.environ, {"SD_PREVIEW": ""}):
            self.assertIn("the workflow database did not open", self.panel()["error"])

    def test_each_repository_says_its_address_none_or_why_it_does_not_read(self):
        self.declare(self.checkout, {"kind": "none", "trains": {str(self.train): self.train}})
        self.declare(self.other, {"kind": "served", "start": ["serve"], "address": "javascript:alert(1)",
                                  "trains": {str(self.train): self.member}})
        found = self.panel()
        self.assertEqual(found["places"][0], {"repo": "example", "address": None, "error": ""})
        self.assertEqual((found["places"][1]["repo"], found["places"][1]["address"]), ("second", None))
        self.assertIn("address is an http or https URL", found["places"][1]["error"])

    def test_the_slices_are_building_in_the_lane_waiting_and_landed(self):
        self.served()
        self.declare(self.other, {"kind": "none", "trains": {str(self.train): self.member}})
        self.entry("first", "merged", item=self.train, branch="one", finished_at="2026-01-02T01:00:00Z")
        self.entry("second", "merged", item=self.plain, slices=[self.train], branch="two", finished_at="2026-01-03T01:00:00Z")
        self.entry("half", "merged", item=self.member, branch="one", repository="example/second", finished_at="2026-01-04T01:00:00Z")
        self.entry("queued", "pending", item=self.train, branch="three")
        self.entry("refused", "failed", item=self.train, branch="four")
        self.entry("dropped", "cancelled", item=self.train, branch="five")
        self.entry("alien", "running", item=self.plain, branch="six")
        self.run_of(self.train, "seven")
        self.run_of(self.train, "eight", released="2026-01-05T00:00:00+00:00", outcome="done")
        self.run_of(self.train, "nine", released="2026-01-05T00:00:00+00:00", outcome="blocked")
        self.run_of(self.train, "ten", released="2026-01-05T00:00:00+00:00", outcome="done", status="cancelled")
        self.assertEqual(self.slices(), [
            ("building", "seven", ""), ("lane", "feat: queued", "pending"), ("waiting", "feat: refused", "failed in the lane"),
            ("waiting", "eight", "built, not in the lane"),
            ("landed", "feat: half", ""), ("landed", "feat: second", ""), ("landed", "feat: first", "")])

    def test_a_branch_is_one_slice_at_its_newest_step(self):
        self.served()
        done = {"released": "2026-01-01T01:00:00+00:00", "outcome": "done"}
        self.run_of(self.train, "one", scope=build.SCOPE)  # a build run holds on while the lane has its branch
        self.entry("a", "running", item=self.train, branch="one")
        self.run_of(self.train, "two", **done)  # landed under another item: not waiting
        self.entry("b", "merged", item=self.plain, branch="two", finished_at="2026-01-02T01:00:00Z")
        self.run_of(self.train, "three", **done)  # the same branch name in another repository is another slice
        self.entry("c", "merged", item=self.plain, branch="three", repository="example/second", finished_at="2026-01-02T01:00:00Z")
        self.entry("d", "failed", item=self.train, branch="four")  # built again after the lane refused it
        self.run_of(self.train, "four", created="2026-01-03T00:00:00+00:00")
        self.run_of(self.train, "five", **done)  # two sessions on one branch
        self.run_of(self.train, "five", **done)
        self.entry("e", "failed", item=self.train, branch="six")
        self.entry("f", "merged", item=self.train, branch="six", finished_at="2026-01-02T02:00:00Z")
        lead = self.run_of(self.plain, "seven")  # a bundle's run is its lead's
        self.run_of(self.train, "seven", parent=lead)
        self.assertEqual(sorted(self.slices()), [
            ("building", "four", ""), ("building", "seven", ""), ("landed", "feat: f", ""), ("lane", "feat: a", "running"),
            ("waiting", "five", "built, not in the lane"), ("waiting", "three", "built, not in the lane")])

    def test_a_blocked_build_with_commits_waits_after_its_supervisor_exits(self):
        """A build enters review only with a commit, so a run that ended there, or later, holds work to land."""
        self.served()
        ended = {"scope": build.SCOPE, "status": "blocked", "released": "2026-01-01T01:00:00+00:00"}
        for step in ("claimed", "worktree", "building", "reviewing", "fixing", "enqueuing"):
            self.run_of(self.train, step, step=step, outcome="blocked", **ended)
        self.run_of(self.train, "lost", step="reviewing", outcome="interrupted", **ended)  # its second loss blocks the build
        self.run_of(self.train, "landed", step="enqueuing", outcome="blocked", **ended)
        self.entry("a", "merged", item=self.train, branch="landed", finished_at="2026-01-02T01:00:00Z")  # enqueued by hand
        self.assertEqual(sorted(self.slices()), [("landed", "feat: a", ""), *(
            ("waiting", name, "built, not in the lane") for name in ("enqueuing", "fixing", "lost", "reviewing"))])

    def test_a_branch_with_no_diff_holds_no_slice(self):
        """Its review refused an empty diff, so nothing waits to land, whatever an earlier run of the branch left."""
        self.served()
        blocked = {"scope": build.SCOPE, "status": "blocked", "step": "reviewing", "outcome": "blocked"}
        self.run_of(self.train, "one", released="2026-01-01T01:00:00+00:00", **blocked)
        empty = self.run_of(self.train, "one", created="2026-01-02T00:00:00+00:00", released="2026-01-02T01:00:00+00:00", **blocked)
        self.connection.execute("UPDATE runner_run SET detail = ? WHERE build = ?", (
            f"build run r ended at step reviewing: {activity_reads.NO_DIFF} at 0123456789ab: nothing to review; see /o", empty))
        self.assertEqual(self.slices(), [])
        # Fresh work on the branch is as old as itself, not as the runs that left nothing (lane review of build/sd-5252).
        self.run_of(self.train, "one", created="2026-02-01T00:00:00+00:00")
        [slot], _ = preview._slices(self.connection, {self.train}, activity_reads.item_runs(self.connection, [self.train]))
        self.assertEqual((slot["state"], slot["since"]), ("building", "2026-02-01T00:00:00+00:00"))

    def test_a_landed_members_slice_stays_landed_when_its_lead_runs_again(self):
        """Lane review of build/sd-5252: a delivered member keeps its `run_count`, so its lead's later run is not its own."""
        self.served()
        lead = self.run_of(self.plain, "one", scope=build.SCOPE, step="enqueued", outcome="done", released="2026-01-01T01:00:00+00:00")
        self.run_of(self.train, "one", scope=build.SCOPE, parent=lead)
        self.entry("a", "merged", item=self.plain, slices=[self.train], branch="one", finished_at="2026-01-02T01:00:00Z")
        self.connection.execute("UPDATE build SET run_count = 2, status = 'blocked' WHERE id = ?", (lead,))
        self.connection.execute(
            "INSERT INTO runner_run (id, build, run, repo, branch, owner, work_path, retained_path, created_at, updated_at, released_at, "
            "outcome, step) SELECT id || '-again', build, 2, repo, branch, owner, work_path, retained_path, '2026-01-03T00:00:00+00:00', "
            "updated_at, '2026-01-03T01:00:00+00:00', 'blocked', 'reviewing' FROM runner_run WHERE build = ?", (lead,))
        self.assertEqual(self.slices(), [("landed", "feat: a", "")])

    def test_a_cancelled_retry_leaves_the_failure_it_would_have_replaced(self):
        self.served()
        for branch, item in (("one", self.train), ("two", self.plain)):  # the retry may name another item of the branch
            self.entry(f"{branch}-failed", "failed", item=self.train, branch=branch)
            self.entry(f"{branch}-retry", "cancelled", item=item, branch=branch, at="2026-01-03T00:00:00Z")
        self.run_of(self.train, "three", released="2026-01-01T01:00:00+00:00", outcome="done")
        self.entry("three-dropped", "cancelled", item=self.train, branch="three")  # the operator took it out of the lane
        self.assertEqual(self.slices(), [("waiting", "feat: one-failed", "failed in the lane"),
                                         ("waiting", "feat: two-failed", "failed in the lane")])

    def test_a_side_branch_is_a_slice_of_the_branch_it_merges_into(self):
        """`teammate start --into`: the side branch lands with its bundle, as `teammate.unlanded` reads it."""
        self.served()
        done = {"released": "2026-01-01T01:00:00+00:00", "outcome": "done"}

        def side(branch, into, **run):
            held = self.run_of(self.train, branch, **run)
            self.connection.execute("INSERT INTO note (item, timestamp, kind, body) VALUES (?, ?, 'comment', ?)", (
                self.train, NOW, f"Teammate run run-{held} started by operator: worktree /w, branch {branch}, budget 60 min; merges into {into}"))

        side("side-landed", "one", **done)
        self.entry("a", "merged", item=self.plain, slices=[self.train], branch="one", finished_at="2026-01-02T01:00:00Z")
        side("side-queued", "two", **done)
        self.entry("b", "pending", item=self.train, branch="two")
        side("side-late", "one", created="2026-01-02T02:00:00+00:00", released="2026-01-02T03:00:00+00:00", outcome="done")
        side("side-open", "one")
        side("side-alien", "three", **done)  # that branch landed without this item
        self.entry("c", "merged", item=self.plain, branch="three", finished_at="2026-01-02T01:00:00Z")
        side("side-dropped", "four", **done)
        self.entry("d", "cancelled", item=self.train, branch="four", finished_at="2026-01-02T01:00:00Z")
        side("side-elsewhere", "five", **done)  # the bundle's name in another repository
        self.entry("e", "merged", item=self.train, branch="five", repository="example/second", finished_at="2026-01-02T01:00:00Z")
        self.assertEqual(sorted((state, title) for state, title, _ in self.slices()), [
            ("building", "side-open"), ("landed", "feat: a"), ("landed", "feat: e"), ("lane", "feat: b"),
            ("waiting", "side-alien"), ("waiting", "side-dropped"), ("waiting", "side-elsewhere"), ("waiting", "side-late")])

    def test_a_lane_row_with_no_title_branch_or_time_still_shows(self):
        self.served()
        for ident in ("x", "y"):
            self.entry(ident, "merged", item=self.train, branch=None, title=None, finished_at=7)
        self.assertEqual([(one["title"], one["at"]) for one in self.panel()["slices"]], [("sd:%d" % self.train, None)] * 2)


class TheControls(PreviewCase):
    """Start, Stop, Turn on for everyone and Turn off (sd:16352), on a live server: `sd.preview` names 15925, no variable."""

    def setUp(self):
        super().setUp()
        os.environ["SD_PREVIEW"] = ""
        self.switch("15925")
        self.train = self.item("A large change", repo=self.checkout)
        self.policy(self.checkout, "managed")
        self.addCleanup(pages.OFF.clear)

    def policy(self, path, mode):
        repos.set_declaration(self.connection, path, "policy", {"mode": mode})

    def held(self):
        """`sd.preview` as the live store holds it, and the repository's `preview` declaration."""
        with contextlib.closing(connect(Path(self.tmp.name) / ".local/share/sd/sd.db", write=False)) as live:
            row = writes.read_settings(live, ["sd.preview"]).get("sd.preview")
        return row, (repos.declarations(self.connection, self.checkout) or {}).get("preview")

    def press(self, action, item=None):
        self.connection.commit()
        return preview.request({"item": item or self.train, "action": action})(self.connection)

    def offered(self, item=None):
        return sorted(action for action, one in self.panel(item)["controls"].items() if not one["why"])

    def test_an_item_moved_during_the_press_writes_to_its_new_repository_only(self):
        first, second = ({"kind": "served", "start": ["serve"], "address": f"http://127.0.0.1:876{n}/", "trains": {str(n): n}} for n in (7, 8))
        self.declare(self.checkout, first)
        self.declare(self.other, second)

        @contextlib.contextmanager
        def moved_before(connection):
            connection.execute("UPDATE item SET repo = ? WHERE id = ?", (self.other, self.train))
            connection.commit()
            with transaction(connection):
                yield

        with mock.patch.object(preview, "transaction", moved_before):
            self.press("start")
        held = (repos.declarations(self.connection, self.other) or {})["preview"]
        self.assertEqual(self.held()[1], first, "the repository it left keeps its own declaration")
        self.assertEqual(held["trains"], {"8": 8, str(self.train): self.train})

    def test_start_names_the_item_in_its_repository_and_stop_takes_it_out(self):
        base = {"kind": "served", "start": ["serve", "it's"], "address": "http://127.0.0.1:8768/", "trains": {"7": 8}}
        self.assertIsNone(self.panel(), "its repository declares no preview, so none can start")
        self.declare(self.checkout, base)
        found = self.panel()
        self.assertEqual((found["state"], self.offered()), ("none", ["start"]))
        self.assertNotIn("size", found)
        self.press("start")
        named = {**base, "trains": {"7": 8, str(self.train): self.train}}
        self.assertEqual(self.held(), ("15925", named))
        self.assertEqual((self.panel()["state"], self.offered()), ("off", ["on", "stop"]))
        self.press("stop")
        self.assertEqual(self.held(), ("15925", base))

    def test_a_refused_declaration_writes_nothing(self):
        self.declare(self.checkout, {"kind": "served", "start": [], "address": "http://127.0.0.1:8768/", "trains": {str(self.train): 1}})
        before = self.held()
        for action in ("start", "stop", "on"):
            with self.subTest(action=action):
                status, answer = self.press(action)
                self.assertEqual((status, answer["reload"]), (409, True))
                self.assertIn("start is a list of 1 to 64 arguments", answer["error"])
        self.assertEqual(self.held(), before)

    def test_a_second_press_writes_nothing_and_says_so(self):
        self.served()
        for action, said in (("start", "names this item already"), ("off", "not on for everyone")):
            before = self.connection.total_changes
            status, answer = self.press(action)
            self.assertEqual((status, self.connection.total_changes), (409, before))
            self.assertIn(said, answer["error"])
        self.press("on")
        self.assertEqual(self.press("on")[0], 409)
        self.press("stop")
        self.assertEqual(self.press("stop")[0], 409)
        self.assertEqual(self.held()[0], f"15925,{self.train}")

    def test_a_closed_item_starts_no_preview(self):
        self.declare(self.checkout, {"kind": "none"})
        self.assertEqual(self.offered(), ["start"])
        self.connection.execute("UPDATE item SET status = 'done' WHERE id = ?", (self.train,))
        self.assertIsNone(self.panel())
        self.assertIn("closed", self.press("start")[1]["error"])

    def test_turn_on_adds_the_id_and_turn_off_removes_the_id_and_keeps_the_others(self):
        self.served()
        self.switch(f"15925,9{self.train},7")
        self.press("on")
        self.assertEqual(self.held()[0], f"15925,9{self.train},7,{self.train}")
        self.assertEqual((self.panel()["state"], self.offered()), ("everyone", ["off", "stop"]))
        self.press("off")
        self.assertEqual(self.held()[0], f"15925,9{self.train},7")

    def test_turning_the_last_id_off_unsets_the_row(self):
        self.switch(str(self.train))
        with mock.patch.object(preview, "TRAIN", self.train):
            self.press("off")
            self.assertIsNone(self.held()[0])
            self.assertIsNone(self.panel())

    def test_only_a_managed_repository_offers_turn_on_for_everyone(self):
        self.served()
        self.assertIn("on", self.offered())
        for path, mode in ((self.checkout, "org"), (self.checkout, "external"), (self.other, "org")):
            with self.subTest(path=path, mode=mode):
                self.policy(self.checkout, "managed")
                self.declare(self.other, {"kind": "none", "trains": {str(self.train): self.member}})
                self.policy(self.other, "managed")
                self.assertIn("on", self.offered())
                self.policy(path, mode)
                self.assertNotIn("on", self.offered())
                status, answer = self.press("on")
                self.assertEqual((status, self.held()[0]), (409, "15925"))
                self.assertIn(f"{Path(path).name} is not managed", answer["error"])
        self.declare(self.checkout, {"kind": "none"})
        self.policy(self.checkout, "org")
        self.policy(self.other, "managed")
        self.assertNotIn("on", self.offered(), "its own repository counts when only another one names it")

    def test_a_row_that_moved_since_the_read_is_not_overwritten(self):
        self.served()
        lib = pack_module("sd_lib")
        real = lib.set_fleet_setting

        def late(*given, **shown):
            self.switch("15925,77")
            return real(*given, **shown)

        with mock.patch.object(lib, "set_fleet_setting", late):
            status, answer = self.press("on")
        self.assertEqual((status, answer["reload"], self.held()[0]), (409, True, "15925,77"))

    def test_with_the_switch_off_the_address_answers_as_if_it_were_absent(self):
        self.served()
        self.switch(None)
        for action in ("start", "stop", "on", "off"):
            self.assertEqual(self.press(action), (404, {"error": "No such action."}))

    def test_a_switch_that_does_not_read_writes_nothing(self):
        self.served()
        self.switch("no id list")
        with self.assertRaisesRegex(ValueError, "invalid sd.preview policy"):
            self.press("on")
        self.assertEqual(self.held()[0], "no id list")

    def test_a_request_of_another_shape_is_refused_before_a_read(self):
        for payload in ({}, {"item": self.train}, {"item": str(self.train), "action": "on"}, {"item": True, "action": "on"},
                        {"item": 0, "action": "on"}, {"item": 10**18, "action": "on"}, {"item": 1, "action": ["on"]},
                        {"item": 1, "action": "restart"}, {"item": 1, "action": "on", "value": "7"}):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                preview.request(payload)
        self.assertEqual(self.press("on", 99999)[0], 404)

    def test_no_control_gives_a_line_with_a_value_to_copy(self):
        """`sd db repo declare` and `sd config set` replace the whole row: a line copied from the panel would write an old
        declaration, or drop an id another turned on since the panel loaded."""
        for environ, held in (("", "15925,7"), ("", f"15925,7,{self.train}"), ("15925", "15925,7"), ("15925", f"15925,7,{self.train}")):
            for trains in ({}, {str(self.train): self.train}):
                with self.subTest(environ=environ, held=held, trains=trains), mock.patch.dict(os.environ, {"SD_PREVIEW": environ}):
                    self.switch(held)
                    self.declare(self.checkout, {"kind": "served", "start": ["old-serve"], "address": "http://127.0.0.1:8768/", "trains": trains})
                    said = json.dumps((self.panel() or {"controls": {}})["controls"])
                    for part in ("old-serve", "sd config", "15925"):
                        self.assertNotIn(part, said)

    def test_a_preview_server_offers_none_and_names_the_live_dashboard(self):
        self.served()
        with mock.patch.dict(os.environ, {"SD_PREVIEW": "15925"}):
            self.assertEqual(self.offered(), [])
            self.assertEqual(self.panel()["controls"]["on"]["why"], "this server is a preview; press it on the live dashboard")

    def trial(self):
        """The fixture page as a server that starts now registers it."""
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "trial.py").write_text(TRIAL.format(preview=self.train), encoding="utf-8")
            return pages.collect([folder], plugins._package("trial", Path(folder)))

    def test_a_row_newer_than_the_start_reads_as_pending(self):
        self.served()
        self.assertEqual(self.trial(), ())
        found = self.panel()
        self.assertEqual((found["turns"], found["restart"]), (
            ["the page Trial at /trial", "the route /api/trial", "the route /api/trial/save", "the route /api/trial/file", "the job Go"], ""))
        self.press("on")
        self.assertEqual(self.panel()["restart"], f"launchctl kickstart -k gui/{os.getuid()}/{runtime.LABEL}")
        with mock.patch.object(pages, "PAGES", (*pages.PAGES, *self.trial())):  # the restart
            found = self.panel()
            self.assertEqual((len(found["turns"]), found["restart"]), (5, ""))
            self.press("off")
            self.assertIn("kickstart", self.panel()["restart"], "it is still served until the next one")
            # Its last slice landed and its preview stopped: nothing names it and it cannot start, but it is served.
            self.declare(self.checkout, {"kind": "none"})
            self.connection.execute("UPDATE item SET status = 'done' WHERE id = ?", (self.train,))
            found = self.panel() or {}
            self.assertEqual((found.get("state"), self.offered() if found else None), ("none", []))
            self.assertIn("kickstart", found["restart"])
        self.assertIsNone(self.panel(), "the restart hid the page, so nothing is left to say")

    def test_a_pages_further_addresses_are_named(self):
        """`Page.more`: a row's own page turns on with the page it belongs to."""
        page = pages.Page("Trial", ("/trial", "/try"), "a.html", "", more=((r"/trial/[0-9]+", "b.html"),), preview=self.train)
        with mock.patch.dict(pages.OFF, {"trial": page}):
            self.assertEqual(preview._turns(self.train)[0], ["the page Trial at /trial, /try, /trial/[0-9]+"])

    def test_a_plugins_part_with_no_page_counts_and_names_no_address(self):
        """A part (sd:16358) has writes and no route: `pages.PARTS` holds it once it is served, `pages.OFF` until then."""
        part = pages.Page("Trial", (), "", self.train, api=(pages.Api("/api/trial/save", write=print),), preview=self.train)
        with mock.patch.dict(pages.OFF, {"trial": part}):
            self.assertEqual(preview._turns(self.train), (["the route /api/trial/save"], False, True))
        with mock.patch.object(pages, "PARTS", (part,)):
            self.assertEqual(preview._turns(self.train), (["the route /api/trial/save"], True, False))

    def test_the_items_own_parts_are_named(self):
        self.assertTrue(preview._turns(preview.TRAIN)[0])


class TheSize(PreviewCase):
    """The size check (sd:16351): how much of a preview item is not on main, what it recommends, and its row in Today."""

    LAND = "Land what is reviewed now. Split what is left by area into slices that land in order."
    PAUSE = "Pause new work on this item until no slice waits for review."

    def setUp(self):
        super().setUp()
        self.served()

    def git(self, *args, cwd=None):
        subprocess.run(["git", "-c", "user.name=operator", "-c", "user.email=operator@example.test", *args],
                       cwd=cwd or self.main, check=True, capture_output=True)

    def tree(self, name, lines=0, *, base="main"):
        """A worktree on branch `name` with one commit of `lines` lines more than `base`."""
        self.main = Path(self.tmp.name) / "main"
        if not self.main.exists():
            self.main.mkdir()
            self.git("init", "-q", "-b", "main")
            (self.main / "kept").write_text("kept\n")
            self.git("add", ".")
            self.git("commit", "-qm", "chore: start")
        where = Path(self.tmp.name) / f"tree-{name}"
        self.git("worktree", "add", "-q", "-b", name, str(where), base)
        (where / f"{name} é.txt").write_text("line\n" * lines)
        self.git("add", ".", cwd=where)
        self.git("commit", "-qm", "feat: more", cwd=where)
        return where

    def tip(self, ref):
        return subprocess.run(["git", "rev-parse", ref], cwd=self.main, check=True, capture_output=True, text=True).stdout.strip()

    def size(self, item=None):
        return self.panel(item)["size"]

    def open_run(self, name, lines=0, **more):
        work = self.tree(name, lines)
        self.run_of(self.train, name, created=NOW, work=work, **more)
        return work

    def waits(self, count, start=0):
        for number in range(start, count):
            self.open_run(f"built-{number}", released=NOW, outcome="done")

    def today(self):
        self.connection.commit()
        return now_screen.document(self.connection, now=NOW, jobs=JobsBackend(self.tmp.name), fleet=fleet_document)["needs"]

    def rows(self):
        return [row for row in self.today() if "preview" in row["id"]]

    def test_the_lines_recommend_on_each_side_of_both_seeds(self):
        work = self.open_run("one", 1999)
        for lines, state, advice in ((1999, "fine", ""), (2000, "big", self.LAND), (7999, "big", self.LAND), (8000, "too_big", self.PAUSE)):
            with self.subTest(lines=lines):
                (work / "one é.txt").write_text("line\n" * lines)
                found = self.size()
                self.assertEqual((found["lines"], found["state"], found["advice"]), (lines, state, advice))
        self.assertEqual((found["paths"], found["commits"], found["why"], found["unread"]), (1, 1, ["8,000 lines not on main"], []))

    def test_an_untracked_link_is_a_path_and_never_the_lines_of_what_it_names(self):
        work = self.open_run("one", 5)
        outside = Path(self.tmp.name) / "outside.txt"
        outside.write_text("line\n" * 9000)
        (work / "link").symlink_to(outside)
        found = self.size()
        self.assertEqual((found["lines"], found["paths"], found["state"], found["unread"]), (5, 2, "fine", []))

    def test_a_run_that_ended_counts_until_its_branch_lands(self):
        self.tree("start")
        repo = "~/main"
        upsert_repo(self.connection, repo, remote="git@github.com:Example/third.git")
        work = self.tree("one", 8000)
        self.run_of(self.train, "one", repo=repo, created=NOW, released=NOW, outcome="done", work=work)

        def counted(lines, state, paths=1):
            found = self.size()
            self.assertEqual((found["lines"], found["paths"], found["state"], found["unread"]), (lines, paths, state, []))

        (work / "left").write_text("not committed\n")
        counted(8001, "too_big", 2)
        self.git("add", ".", cwd=work)
        self.git("commit", "-qm", "feat: left", cwd=work)
        self.git("switch", "-qc", "next", cwd=work)  # another run took the worktree
        (work / "alien").write_text("line\n" * 50)
        counted(8001, "too_big", 2)
        self.git("worktree", "remove", "--force", str(work))
        counted(8001, "too_big", 2)
        self.entry("a", "pending", item=self.train, branch="one", repository="example/third", at=NOW)
        counted(8001, "too_big", 2)
        self.entry("a2", "merged", item=self.train, branch="one", repository="example/third", at=NOW, finished_at=NOW)
        counted(0, "fine", 0)
        self.run_of(self.train, "deleted", repo=repo, created=NOW, released=NOW, outcome="done", work=work)
        self.assertEqual(self.size()["state"], "unknown", "no worktree and no branch to read")

    def test_a_branch_landed_by_hand_and_deleted_waits_no_longer(self):
        """sd:16574: it landed in another item's pull request, so no lane entry of this item names it."""
        work = self.tree("one", 5)
        repo = "~/main"
        upsert_repo(self.connection, repo, remote="git@github.com:Example/third.git")
        ended = datetime.fromisoformat(NOW) - timedelta(days=4)
        self.run_of(self.train, "one", repo=repo, created=ended.isoformat(), released=ended.isoformat(), outcome="done", work=work,
                    head=self.tip("one"))

        def lands(message, days):
            at = (ended + timedelta(days=days)).isoformat()
            with mock.patch.dict(os.environ, {"GIT_COMMITTER_DATE": at}):
                self.git("commit", "-q", "--allow-empty", "-m", message)

        def waits(slices, state):
            found = self.panel()
            self.assertEqual(([one["title"] for one in found["slices"] if one["state"] == "waiting"], found["size"]["state"]), (slices, state))

        lands(f"feat: before the run ended\n\nsd:{self.train}", -1)
        self.git("worktree", "remove", "--force", str(work))
        self.git("branch", "-m", "one", "kept-one")
        lands(f"feat: another item\n\nsd:{self.train}0", 1)
        waits(["one"], "too_big")  # main names the item only before the run ended
        self.run_of(self.train, "two", repo=repo, created=ended.isoformat(), released=ended.isoformat(), outcome="blocked")
        lands(f"feat: two\n\nRefs: sd:{self.train}", 1)
        self.entry("two", "merged", item=self.train, branch="two", repository="example/third", at=ended.isoformat(),
                   finished_at=(ended + timedelta(days=1)).isoformat(), merge_commit=self.tip("HEAD"))
        waits(["one"], "too_big")  # a commit that names the item and holds none of the run's work
        self.git("merge", "-q", "--squash", "kept-one")
        lands(f"feat: batch of changes\n\nIt carries a slice of (sd:{self.train}).", 1)
        self.assertEqual((self.main / "one é.txt").read_text(), "line\n" * 5, "main has the run's work")
        waits([], "fine")
        self.assertEqual(self.rows(), [])
        for ref in ("refs/heads/one", "refs/remotes/origin/one"):
            with self.subTest(ref=ref):
                self.git("update-ref", ref, "kept-one")
                waits(["one"], "too_big")
                self.git("update-ref", "-d", ref)
        work.mkdir()
        waits(["one"], "too_big")  # the worktree is there, on whatever branch or none
        work.rmdir()
        with mock.patch.object(pack_module("sd_review_material"), "read_git_material", side_effect=ValueError("no answer")):
            waits(["one"], "too_big")  # an unread repository is no proof

    def test_a_commit_that_only_names_the_item_lands_no_branch(self):
        """sd:16624: main holds the run's own tip, or the lines it changed, before its slice waits no longer."""
        work = self.tree("one", 20)
        (work / "kept").write_text("kept by one\n")
        (work / "pixel.bin").write_bytes(bytes(range(256)))
        (work / "one é.txt").chmod(0o755)
        small = {f"small-{number}": "a\nb\n" for number in range(10)}
        for name, text in small.items():
            (work / name).write_text(text)
        self.git("add", ".", cwd=work)
        self.git("commit", "-qm", "feat: the rest", cwd=work)
        head, start = self.tip("one"), self.tip("main")
        upsert_repo(self.connection, "~/main", remote="git@github.com:Example/third.git")
        ended = (datetime.fromisoformat(NOW) - timedelta(days=4)).isoformat()
        self.run_of(self.train, "one", repo="~/main", created=ended, released=ended, outcome="done", work=work, head=head)
        self.git("worktree", "remove", "--force", str(work))
        self.git("branch", "-D", "one")

        def waits(*landed, named=f"sd:{self.train}"):
            """Whether the slice waits once main has one commit for each of `landed`: files of the run's, or a text for each file."""
            self.git("reset", "-q", "--hard", start)
            for files in landed:
                if isinstance(files, tuple):
                    self.git("checkout", head, "--", *files)
                else:
                    for name, text in files.items():
                        (self.main / name).write_text(text)
                self.git("add", ".")
                self.git("commit", "-qm", f"feat: more\n\nRefs: {named}")
            return [one["title"] for one in self.panel()["slices"] if one["state"] == "waiting"] == ["one"]

        rest = ("one é.txt", "kept", "pixel.bin")
        everything = (*rest, *small)
        self.assertTrue(waits({"other": "line\n" * 20}), "it touches none of the run's files")
        self.assertTrue(waits({"one é.txt": "else\n" * 20, "kept": "other\n", "pixel.bin": "x"}), "the same files, other lines")
        self.assertTrue(waits(("one é.txt",)), "a file of the run is on no commit")
        self.assertTrue(waits(everything, named="none"), "no commit names the item")
        self.assertFalse(waits(everything))
        self.assertFalse(waits(rest, tuple(small)), "in two commits")
        for left, waiting in ((4, False), (5, True)):  # of its 42 changed lines: the patch's own headers are none (sd:16624)
            with self.subTest(left=left):
                self.assertEqual(waits(rest, {**small, **{f"small-{number}": "a\n" for number in range(left)}}), waiting)
        self.assertTrue(waits(everything[1:], {"one é.txt": "line\n" * 20}), "its mode is not on main")
        self.assertTrue(waits(("one é.txt", "kept", *small), {"pixel.bin": "x"}), "its binary file is another one on main")
        self.assertFalse(waits(everything, {"one é.txt": "else\n"}), "changed again since")
        self.git("reset", "-q", "--hard", start)
        self.git("merge", "-q", "--no-ff", "-m", "chore: a merge that names no item", head)
        self.assertEqual(self.size()["state"], "fine", "main holds the tip itself")
        for unread in (None, "", "f" * 40, "--all"):
            with self.subTest(unread=unread):
                self.connection.execute("UPDATE runner_run SET authored_head = ?", (unread,))
                self.assertTrue(waits(everything), "with no tip to read, nothing proves it landed")

    def test_a_lane_entry_with_no_run_counts_its_branch(self):
        """sd:16438: a branch queued by hand has no run, and its lines counted as none."""
        work = self.tree("one", 8000)
        lane = {"item": self.train, "branch": "one", "repository": "example/third", "at": NOW}

        def counted(state, lines, *unread):
            found = self.size()
            self.assertEqual((found["state"], found["lines"], found["unread"]), (state, lines, list(unread)))

        self.entry("a", "pending", worktree=str(work), **lane)
        counted("too_big", 8000)
        upsert_repo(self.connection, "~/main", remote="git@github.com:Example/third.git")
        side = self.tree("side", 10, base="one")
        held = self.run_of(self.train, "side", repo="~/main", created=NOW, work=side)
        self.connection.execute("INSERT INTO note (item, timestamp, kind, body) VALUES (?, ?, 'comment', ?)", (
            self.train, NOW, f"Teammate run run-{held} started by operator: worktree /w, branch side, budget 60 min; merges into one"))
        counted("too_big", 8010)
        self.connection.execute("DELETE FROM runner_run")
        self.git("worktree", "remove", "--force", str(work))
        counted("too_big", 8000)
        for worktree in (None, 7, ""):
            with self.subTest(worktree=worktree):
                self.entry("a", "failed", worktree=worktree, **lane)
                counted("too_big", 8000)
        self.git("branch", "-D", "one")
        counted("unknown", 0, "one: cannot read the complete review subject")
        self.connection.execute("DELETE FROM repo WHERE path = '~/main'")
        counted("unknown", 0, "one: its repository is not registered")
        self.entry("a", "merged", finished_at=NOW, **lane)
        counted("fine", 0)

    def test_the_days_without_a_landing_recommend_on_each_side_of_both_seeds(self):
        work = str(self.tree("two"))
        for hours, state, why in ((23, "fine", []), (24, "big", ["no landing in 1 day of open work"]), (71, "big", ["no landing in 2 days of open work"]),
                                  (72, "too_big", ["no landing in 3 days of open work"])):
            with self.subTest(hours=hours):
                self.connection.execute("DELETE FROM state")
                at = (datetime.fromisoformat(NOW) - timedelta(hours=hours)).isoformat()
                self.entry("first", "merged", item=self.train, branch="one", started_at="2026-01-02T00:00:00Z", finished_at=at)
                self.assertEqual(self.size()["state"], "fine", "nothing is open, so nothing waits to land")
                self.entry("queued", "pending", item=self.train, branch="two", at="2026-01-03T00:00:00Z", worktree=work)
                self.assertEqual((self.size()["state"], self.size()["why"], self.size()["landed_at"]), (state, why, at))

    def test_open_work_counts_from_its_own_start_not_from_an_old_landing_or_its_last_step(self):
        self.entry("first", "merged", item=self.train, branch="one", finished_at="2026-01-02T00:00:00Z")
        self.open_run("two", released=NOW, outcome="done")
        self.assertEqual(self.size()["state"], "fine", "work that starts after a quiet month is not late")
        started = (datetime.fromisoformat(NOW) - timedelta(days=3)).isoformat()
        self.run_of(self.train, "three", created=started, released=started, outcome="done")
        self.entry("third", "failed", item=self.train, branch="three", at=NOW, finished_at=NOW)
        self.assertEqual(self.size()["why"], ["no landing in 3 days of open work"])

    def test_the_waiting_slices_recommend_on_each_side_of_both_seeds(self):
        done = 0
        self.entry("refused", "failed", item=self.train, branch="four", at=NOW, finished_at=NOW,
                   worktree=str(self.tree("four")))  # it has a lane entry
        for count, state in ((2, "fine"), (3, "big"), (5, "big"), (6, "too_big")):
            with self.subTest(count=count):
                self.waits(count, done)
                done = count
                self.assertEqual((self.size()["waiting"], self.size()["state"]), (count, state))
        self.assertEqual(self.size()["why"], ["6 slices wait for review"])

    def test_a_team_repository_counts_the_pull_requests_that_wait_for_a_person(self):
        def seen(*bases, **read):
            writes.record_state(self.connection, "heartbeat", key=pr_attention.SEEN_KEY, timestamp=NOW,
                                body={"seen": list(bases), "complete": True, "unread": [], **read})

        def waits(count, repo="Example/example"):
            return [f"waiting_on_reviewers https://github.com/{repo}/pull/{number}" for number in range(1, count + 1)]

        seen(*waits(4))
        self.assertEqual((self.size()["pulls"], self.size()["state"]), ([], "fine"), "the lane lands this repository")
        repos.set_declaration(self.connection, self.checkout, "policy", {"mode": "org"})
        for count, state in ((1, "fine"), (2, "big"), (3, "big"), (4, "too_big")):
            with self.subTest(count=count):
                seen(*waits(count), *waits(9, "example/example-two"), "ready https://github.com/example/example/pull/77", "nonsense")
                found = self.size()
                self.assertEqual((found["pulls"], found["state"]), ([f"example/example#{n}" for n in range(1, count + 1)], state))
        self.assertEqual(found["why"], ["4 pull requests wait for a reviewer"])
        for read in ({"complete": False}, {"unread": ["waiting_on_reviewers"]}, {"complete": None}):
            with self.subTest(read=read):
                seen(*waits(4), **read)  # sd:16439: a cut read keeps the pull requests an earlier one saw, reviewed since or not
                found = self.size()
                self.assertEqual((found["pulls"], found["state"], found["unread"]),
                                 ([], "unknown", ["pull requests: the last GitHub sync did not read them all"]))
        self.connection.execute("DELETE FROM state")
        self.assertEqual(self.size()["state"], "unknown", "no sync read them yet")
        seen()
        self.assertEqual(self.size()["state"], "fine")
        self.connection.execute("UPDATE state SET body = '[]' WHERE key = ?", (pr_attention.SEEN_KEY,))
        self.assertEqual(self.size()["state"], "unknown")

    def test_what_git_does_not_track_yet_counts_and_a_side_branch_counts_once(self):
        work = self.open_run("one", 5)
        (work / "new").write_text("a\nb\n")
        self.assertEqual((self.size()["lines"], self.size()["paths"]), (7, 2))
        side = self.tree("side", 10, base="one")
        held = self.run_of(self.train, "side", created=NOW, work=side)
        self.connection.execute("INSERT INTO note (item, timestamp, kind, body) VALUES (?, ?, 'comment', ?)", (
            self.train, NOW, f"Teammate run run-{held} started by operator: worktree /w, branch side, budget 60 min; merges into one"))
        self.run_of(self.train, "one", created=NOW, work=work)  # two sessions in one worktree
        found = self.size()
        self.assertEqual((found["lines"], found["paths"], found["commits"]), (17, 3, 2))

    def test_a_worktree_that_does_not_read_is_unknown_never_fine(self):
        self.run_of(self.train, "gone", created=NOW, work="/nowhere/gone")
        plain = Path(self.tmp.name) / "plain"
        plain.mkdir()
        self.run_of(self.train, "plain", created=NOW, work=plain)
        found = self.size()
        self.assertEqual((found["state"], found["advice"]), ("unknown", ""))
        self.assertEqual(found["unread"][0], "gone: its worktree is not on this machine")
        self.assertTrue(found["unread"][1].startswith("plain: "), found["unread"])
        [row] = self.rows()
        self.assertEqual((row["band"], row["what"]), ("queued", f"Preview #{self.train} size not read: A large change"))
        self.waits(6)
        self.assertEqual(self.size()["state"], "too_big", "what did read is enough to recommend")

    def test_the_last_gates_time_is_the_newest_landing_and_has_no_threshold(self):
        self.entry("a", "merged", item=self.train, branch="one", started_at="2026-01-02T00:00:00Z", finished_at="2026-01-02T09:00:00Z")
        self.entry("b", "merged", item=self.train, branch="two", started_at="2026-01-03T00:00:00Z", finished_at="2026-01-03T00:14:00Z")
        self.assertEqual((self.size()["gate_seconds"], self.size()["state"]), (840, "fine"))

    def test_today_draws_the_row_only_with_the_switch_on_and_only_when_not_fine(self):
        self.waits(2)
        self.assertEqual(self.rows(), [])
        self.waits(3, 2)
        [row] = self.rows()
        self.assertEqual((row["id"], row["kind"], row["item"], row["band"], row["state"]),
                         (f"preview:{self.train}", "item", self.train, "look", "getting big"))
        self.assertEqual((row["what"], row["detail"]),
                         (f"Preview #{self.train} is getting big: A large change", f"3 slices wait for review. {self.LAND}"))
        self.assertTrue(row["seen"])
        with mock.patch.dict(os.environ, {"SD_PREVIEW": str(self.train)}), \
                mock.patch.object(preview, "_size", side_effect=AssertionError("measured with the switch off")):
            self.assertEqual(self.rows(), [])
        self.waits(6, 3)
        [row] = self.rows()
        self.assertEqual((row["state"], row["what"]), ("too big", f"Preview #{self.train} is too big: A large change"))
        self.connection.execute("UPDATE item SET status = 'done' WHERE id = ?", (self.train,))
        self.assertEqual(self.rows(), [])

    def test_a_snoozed_row_shows_again_when_its_state_changes(self):
        self.waits(3)
        [row] = self.rows()
        until = (datetime.fromisoformat(NOW) + timedelta(days=7)).isoformat()
        writes.snooze(self.connection, f"today:{row['id']}", until, seen=row["seen"], now=NOW)
        self.waits(4, 3)
        self.assertEqual(self.rows(), [])
        self.waits(6, 4)
        self.assertEqual([row["state"] for row in self.rows()], ["too big"])

    def test_a_switch_names_an_item_no_declaration_does_and_an_id_no_item_has_is_none(self):
        self.run_of(self.plain, "one", created="2026-01-01T00:00:00+00:00", released=NOW, outcome="done")
        self.assertEqual(self.rows(), [])
        self.switch(f"{self.plain},999999,{'9' * 40}")
        self.assertEqual([row["item"] for row in self.rows()], [self.plain])

    def test_a_read_that_failed_is_a_dark_row_never_none(self):
        with mock.patch.object(preview, "size_rows", side_effect=sqlite3.OperationalError("database is locked")):
            self.assertEqual([(row["id"], row["band"], row["detail"]) for row in self.rows()],
                             [("dark:preview", "broken", "database is locked")])
        store = Path(self.tmp.name) / ".local/share/sd/sd.db"
        store.parent.mkdir(parents=True)
        store.write_bytes(b"this is no database" * 100)
        with mock.patch.dict(os.environ, {"SD_PREVIEW": ""}):
            [row] = self.rows()
        self.assertEqual(row["id"], "dark:preview")
        self.assertIn("the workflow database did not open", row["detail"])


if __name__ == "__main__":
    unittest.main()
