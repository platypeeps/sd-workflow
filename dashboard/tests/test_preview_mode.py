"""Preview mode in the dashboard (sd:15925): what `Page.preview` hides, what `SD_PREVIEW` makes of a server, and what a
preview's one POST door refuses."""

from __future__ import annotations

import io
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sd_dashboard import (
    command_journal,
    pack_module,
    preview,
    routes,
    runtime,
    server,
    v2,
)
from sd_dashboard.v2 import pages, plugins
from support import with_built_ins  # type: ignore[import-not-found]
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
    "/api/contributions/view", "/api/decisions/answer", "/api/decisions/reverse", "/api/designs/view",
    "/api/documents/view", "/api/github/issues/categories", "/api/github/issues/view", "/api/items", "/api/items/1",
    "/api/items/1/cancel", "/api/items/1/cancel-task", "/api/items/1/notes", "/api/items/1/status",
    "/api/messages/read", "/api/notes/1/answer", "/api/notes/1/resolve", "/api/reports/1/acknowledge",
    "/api/reports/1/reopen", "/api/review/rule", "/api/review/withdraw", "/api/snooze", "/api/triage/decline",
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
        self.built_in = v2.registry.PAGES[len(v2.CORE):]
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


if __name__ == "__main__":
    unittest.main()
