"""What a plugin page declares beyond its routes (sd:13737): journal commands, upload bounds and settings rows.

Two fixture plugins take the place of the core HOA and Home pages, as sd:11260 leaves the core: no page of its own at
those addresses, and no `hoa_screen`, `hoa_download`, `hoa_attach`, `home_map` or `home_koi` module to import.
"""

from __future__ import annotations

import ast
import io
import json
import re
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

import sd_dashboard
from sd_dashboard import (
    command_journal,
    places,
    setting_rows,
    settings_screen,
    source_intake,
    v2,
)
from sd_dashboard.v2 import plugins
from sd_db import runner_exec, votes, writes

from .test_workflow_actions import BrowserSession

GONE = ("hoa_screen", "hoa_download", "hoa_attach", "hoa_phone", "home_map", "home_koi")

HOA = '''from sd_dashboard.command_journal import Command, Settle
from sd_dashboard.v2.pages import Api, Page, Setting, Upload, place_views

RUN = {"end": None}


def _download(payload, principal):
    return lambda connection: (202, {"started": "2026-12-15T08:00:00+00:00"})


def _vote(payload, principal):
    def write(connection):
        from sd_dashboard.places import checkout
        from sd_db import votes

        return {"vote": votes.add(connection, checkout(connection)[0], payload["key"], payload["fields"])}

    return write


def _votes(read):
    from sd_dashboard.places import checkout
    from sd_db import votes

    return {"rows": votes.rows(read.connection, repo=checkout(read.connection)[0])}


def _look(handle):
    if isinstance(RUN["end"], Exception):
        raise RUN["end"]
    return RUN["end"]


def _levels(text):
    return [f"line {n}: not a level" for n, line in enumerate(text.splitlines(), 1) if line.count("|") != 2]


PAGE = Page(
    section="HOA", routes=("/hoa",), html="hoa.html", item="sd:13737",
    api=(Api("/api/hoa/download", write=_download), Api("/api/hoa/vote", write=_vote), Api("/api/hoa/votes", _votes),
         *place_views("hoa", ("tasks",))),
    commands=(Command(r"/api/hoa/download", "Download", lambda match, payload: str(payload.get("source") or ""),
                      run=Settle(lambda answer, record: {"started": answer["started"], "source": record["target"]}, _look)),),
    uploads=(Upload("/api/hoa/attach/file", (".heic",), 64),),
    settings=(Setting("dashboard.hoa_thresholds", "The problem lines.", lines=True, problems=_levels),),
)
'''

HOME = '''from sd_dashboard.v2.pages import Page, Setting


PAGE = Page(
    section="Home", routes=("/home",), html="home.html", item="sd:13737",
    settings=(Setting("dashboard.home_map_extent", "The area.", problems=lambda text: [] if text.count(",") == 3 else ["four edges"]),
              Setting("home.drive_folder", "The folder.", pattern=r"[A-Z-]{5,20}")),
)
'''


class Hooks(BrowserSession):
    def setUp(self):
        super().setUp()
        self.addCleanup(plugins.install, [])  # first in, last out: the core's own pages are back when it runs
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        for name in GONE:
            if hasattr(sd_dashboard, name):
                held = getattr(sd_dashboard, name)
                self.addCleanup(setattr, sd_dashboard, name, held)
                delattr(sd_dashboard, name)
        self.enterContext(mock.patch.dict(sys.modules, {f"sd_dashboard.{name}": None for name in GONE}))
        self.enterContext(mock.patch.object(v2, "CORE", tuple(p for p in v2.CORE if p.routes[0] not in ("/hoa", "/home"))))
        self.enterContext(mock.patch.object(source_intake, "_state", lambda: self.tmp / "intake"))
        self.enterContext(mock.patch.object(command_journal, "POLL_SECONDS", 0.05))
        self.install()
        self.assertEqual(plugins.SKIPPED, [])

    def install(self, hoa=HOA, home=HOME, entries=None):
        for prefix, text in (("hoa", hoa), ("home", home)):
            folder = self.tmp / prefix / "pages"
            folder.mkdir(parents=True, exist_ok=True)
            (folder / f"{prefix}.py").write_text(text, encoding="utf-8")
            (folder / f"{prefix}.html").write_text(f"<!doctype html><title>{prefix}</title>", encoding="utf-8")
        plugins.install([{"prefix": prefix, "root": str(self.tmp / prefix), "readable": True, "head": None,
                          "pages": str(self.tmp / prefix / "pages"), **(entries or {}).get(prefix, {})} for prefix in ("hoa", "home")])

    def raw(self, path, data, name):
        request = urllib.request.Request(self.base + path, data=data, method="POST", headers={
            "Cookie": self.cookie, "Content-Type": "application/octet-stream", "Origin": self.base,
            "X-SD-CSRF": self.csrf, "Sec-Fetch-Site": "same-origin", "X-SD-File-Name": name})
        try:
            answer = urllib.request.urlopen(request, timeout=30)
        except urllib.error.HTTPError as error:
            answer = error
        with answer:
            return answer.status, json.loads(answer.read())

    def notes(self):
        return [dict(row) for row in self.connection.execute("SELECT * FROM note WHERE kind='exec' ORDER BY id")]

    def ended(self, seconds=20):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            [note] = self.notes()
            if note["ended"]:
                return note
            time.sleep(0.05)
        raise AssertionError("the record did not end")

    def run_end(self, end):
        sys.modules["sd_plugin_pages_hoa.hoa"].RUN["end"] = end

    def download(self):
        status, _, body = self.post("/api/hoa/download", {"source": "mission"})
        self.assertEqual(status, 202, body)


class ThePluginHooks(Hooks):
    def test_a_started_run_is_journalled_and_ends_by_the_page_s_reader(self):
        self.download()
        [note] = self.notes()
        self.assertIsNone(note["ended"])
        self.assertEqual(json.loads(note["body"])["command"], "Download · mission")
        self.run_end((3, "mission download unavailable"))
        self.assertEqual(self.ended()["exit_code"], 3)
        self.assertIn("mission download unavailable", runner_exec.read_execution(self.connection, note["id"])["output"])

    def test_a_run_left_open_ends_after_a_restart(self):
        with mock.patch.object(command_journal, "watch", lambda *a, **k: None):
            self.download()
        [note] = self.notes()
        # A record an older core wrote names its reader by kind; the route finds the page's reader for it too.
        body = json.loads(note["body"])
        body["run"]["kind"] = "download"
        self.connection.execute("UPDATE note SET body=? WHERE id=?", (json.dumps(body), note["id"]))
        self.connection.commit()
        self.install()
        self.run_end((0, "done"))
        command_journal.resume(self.path)
        self.assertEqual(self.ended()["exit_code"], 0)

    def test_a_record_whose_plugin_is_gone_stays_open(self):
        with mock.patch.object(command_journal, "watch", lambda *a, **k: None):
            self.download()
            plugins.install([])
            said = io.StringIO()
            with redirect_stderr(said):
                command_journal.resume(self.path)
        [note] = self.notes()
        self.assertIn("no page declares a reader for /api/hoa/download", said.getvalue())
        said = io.StringIO()
        with redirect_stderr(said):
            self.assertFalse(command_journal.settle(self.connection, note["id"]))
        self.assertEqual((said.getvalue(), self.notes()[0]["ended"]), ("", None), "the poll does not repeat it")

    def test_a_reader_that_fails_leaves_the_record_open(self):
        with mock.patch.object(command_journal, "watch", lambda *a, **k: None):
            self.download()
        [note] = self.notes()
        for end in (AttributeError("a page's bug"), "done", (0,), (True, "done"), (0, None), ("0", "done")):
            with self.subTest(end=end), redirect_stderr(io.StringIO()) as said:
                self.run_end(end)
                self.assertFalse(command_journal.settle(self.connection, note["id"]))
                self.assertIn("stays open", said.getvalue())
                self.assertIsNone(self.notes()[0]["ended"])

    def test_a_page_hook_that_raises_never_fails_the_command(self):
        for old, new in (('str(payload.get("source") or "")', "payload.nothing"),
                         ('{"started": answer["started"], "source": record["target"]}', "answer.nothing"),
                         ('"Download", lambda', '"Download", runs=lambda payload: payload.nothing, what=lambda')):
            with self.subTest(new=new):
                self.assertIn(old, HOA)
                self.install(HOA.replace(old, new))
                self.assertEqual(plugins.SKIPPED, [])
                with redirect_stderr(io.StringIO()) as said:
                    self.download()
                self.assertIn("/api/hoa/download ran unrecorded", said.getvalue())

    def test_an_upload_stages_within_the_page_s_bounds(self):
        status, body = self.raw("/api/hoa/attach/file", b"\xff\xd8 bytes", "IMG%201.HEIC")
        self.assertEqual((status, body.get("name")), (200, "IMG-1.heic"), body)
        self.assertEqual((self.tmp / "intake" / "staged" / body["sha256"]).read_bytes(), b"\xff\xd8 bytes")
        for data, name in ((b"x", "a.pdf"), (b"x" * 65, "a.heic")):
            self.assertEqual(self.raw("/api/hoa/attach/file", data, name)[0], 400, name)
        self.assertEqual(self.raw("/api/home/attach/file", b"x", "a.heic")[0], 415, "a page with no upload takes no raw bytes")
        self.assertEqual(len(list((self.tmp / "intake" / "staged").iterdir())), 1)

    def test_settings_rows_list_save_and_refuse(self):
        held = {row["key"]: row for row in settings_screen.rows(self.connection)["dashboard"]}
        self.assertEqual((held["dashboard.hoa_thresholds"]["lines"], held["dashboard.hoa_thresholds"]["description"]), (True, "The problem lines."))
        self.assertNotIn("dashboard.koi_water", held, "no page here declares it")
        row, lines = "/api/settings/row", "/api/settings/list"
        key = "dashboard.home_map_extent"
        self.assertEqual(self.post(row, {"key": key, "value": "1,2", "before": None})[0], 400)
        self.assertEqual(self.post(row, {"key": key, "value": "1,2,3,4", "before": None})[0], 200)
        self.assertEqual(self.post(row, {"key": key, "value": "5,6,7,8", "before": None})[0], 409)
        self.assertEqual(self.post(row, {"key": "home.drive_folder", "value": "no", "before": None})[0], 400)
        self.assertEqual(self.post(row, {"key": "dashboard.hoa_thresholds", "value": "x", "before": None})[0], 400, "a list is no row")
        digest = held["dashboard.hoa_thresholds"]["digest"]
        status, _, body = self.post(lines, {"key": "dashboard.hoa_thresholds", "text": "tank", "before": digest})
        self.assertEqual((status, "line 1: not a level" in body["error"]), (400, True), body)
        self.assertEqual(self.post(lines, {"key": "dashboard.hoa_thresholds", "text": "tank|below|12", "before": digest})[0], 200)
        self.assertEqual(writes.read_settings(self.connection, [key, "dashboard.hoa_thresholds", "home.drive_folder"]),
                         {key: "1,2,3,4", "dashboard.hoa_thresholds": "tank|below|12"})

    def test_the_checkout_the_votes_and_the_place_views_need_no_hoa_module(self):
        self.assertIn("no repo named hoa", places.tasks(self.connection, "hoa", now="2026-12-15T08:00:00Z")["reason"])
        self.repo("/repos/hoa")
        item = self.item("Valve", repo="/repos/hoa")
        status, _, body = self.request("/api/hoa/tasks", headers={"Cookie": self.cookie})
        self.assertEqual((status, [row["id"] for row in json.loads(body)["rows"]]), (200, [item]), body)
        status, _, body = self.post("/api/hoa/vote", {"key": "CI-9", "fields": {"topic": "Réserve <b>"}})
        self.assertEqual(status, 200, body)
        status, _, body = self.request("/api/hoa/votes", headers={"Cookie": self.cookie})
        self.assertEqual([row["topic"] for row in json.loads(body)["rows"]], ["Réserve <b>"])
        self.assertEqual(len(votes.rows(self.connection, repo="/repos/hoa")), 1)
        for path in ("/api/tasks", "/api/queue", "/api/settings"):
            status, _, body = self.request(path, headers={"Cookie": self.cookie})
            self.assertEqual(status, 200, (path, body[:300]))

    def test_a_bad_declaration_skips_that_plugin_and_names_why(self):
        command, upload, setting = 'Command(r"/api/hoa/download"', 'Upload("/api/hoa/attach/file", (".heic",), 64)', 'Setting("dashboard.hoa_thresholds", "The problem lines."'
        cases = (
            (command, 'Command(r"/api/tasks/build"', "command /api/tasks/build is outside /api/hoa/"),
            (command, 'Command(r"/api/hoa/downlaod"', "command /api/hoa/downlaod matches no POST route of its page"),
            ("run=Settle(lambda answer, record: {\"started\": answer[\"started\"], \"source\": record[\"target\"]}, _look)", 'run="downlod"',
             "command /api/hoa/download names the run reader 'downlod', which the core does not have"),
            (upload, 'Upload("/api/tasks/file", (".heic",), 64)', "upload /api/tasks/file is outside /api/hoa/"),
            (upload, 'Upload("/api/hoa/attach/file", ".heic", 64)', "upload /api/hoa/attach/file takes a tuple of lower-case suffixes"),
            (upload, 'Upload("/api/hoa/attach/file", (".HEIC",), 64)', "upload /api/hoa/attach/file takes a tuple of lower-case suffixes"),
            (upload, 'Upload("/api/hoa/attach/file", (".heic",), 0)', "upload /api/hoa/attach/file takes a limit in bytes"),
            (upload, 'Upload("/api/hoa/attach/file", (".heic",), True)', "upload /api/hoa/attach/file takes a limit in bytes"),
            (setting, 'Setting("dashboard.realms", "Mine."', "setting dashboard.realms is another page's"),
            (setting, 'Setting("adversarial.model", "Mine."', "setting adversarial.model is not a hoa.<name> or dashboard.<name> key"),
            (setting, 'Setting("dashboard.hoa thresholds", "x"', "setting dashboard.hoa thresholds is not a hoa.<name> or dashboard.<name> key"),
            (setting, 'Setting("dashboard.hoa_x", "x", pattern="["', "a page did not check: "),
            ("settings=(Setting(", 'settings=("dashboard.x", Setting(', "a setting is a str, not a Setting"),
            ("(Upload(\"/api/hoa/attach/file\", (\".heic\",), 64),)", "Upload(\"/api/hoa/attach/file\", (\".heic\",), 64)", "a page did not check: TypeError"),
        )
        for old, new, why in cases:
            with self.subTest(new=new):
                self.assertEqual(HOA.count(old), 1, old)
                self.install(HOA.replace(old, new))
                [skipped] = plugins.SKIPPED
                self.assertEqual(skipped["prefix"], "hoa")
                self.assertIn(why, skipped["why"])
                self.assertEqual([row["prefix"] for row in plugins.LOADED], ["home"], "the other plugin serves")
                self.assertIsNone(v2.upload("/api/hoa/attach/file"))
                self.assertIsNone(command_journal.command("/api/hoa/download"))

    def test_two_plugins_cannot_hold_one_setting(self):
        self.install(home=HOME.replace('"dashboard.home_map_extent"', '"dashboard.hoa_thresholds"'))
        self.assertEqual([(row["prefix"], row["why"]) for row in plugins.SKIPPED], [("home", "setting dashboard.hoa_thresholds is another page's")])
        self.install()
        self.assertEqual(plugins.SKIPPED, [], "a second read does not meet its own keys")

    def skipped(self, **files):
        self.install(**files)
        return [(row["prefix"], row["why"]) for row in plugins.SKIPPED]

    def test_a_setting_takes_no_row_the_core_holds_off_the_settings_page(self):
        """Review of build/sd-3953: only the rows Settings itself lists were held, so a page's setting could save over
        Home's tiles, or the shared upload link's hash, past the checks of the code that owns the row."""
        for key in ("dashboard.home_tiles", "dashboard.shared_upload_link"):
            with self.subTest(key=key):
                writes.set_setting(self.connection, key, "the owner's")
                self.assertEqual(self.skipped(hoa=HOA.replace("dashboard.hoa_thresholds", key)), [("hoa", f"setting {key} is another page's")])
                self.post("/api/settings/list", {"key": key, "text": "a|b|c", "before": setting_rows.digest("database", "the owner's")})
                self.assertEqual(writes.read_settings(self.connection, [key]), {key: "the owner's"})

    def test_every_dashboard_row_the_core_names_is_held(self):
        """From the code, so a row the core adds later is held or fails here."""
        pack = Path(sd_dashboard.__file__).resolve().parents[2]
        named = set()
        for folder in ("dashboard/sd_dashboard", "lib/sd_db", "lib/sd_pack"):
            for path in (pack / folder).rglob("*.py"):
                for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                    if isinstance(node, ast.Constant) and isinstance(node.value, str) and re.fullmatch(r"dashboard\.(?!(?:sh|js|css|html|py)$)[a-z][a-z0-9_]*", node.value):
                        named.add(node.value)
        self.assertIn("dashboard.realms", named)
        declared = {entry.key for page in v2.registry.collect(v2.registry.__path__, v2.registry.__name__) for entry in page.settings}
        self.assertEqual(sorted(named - settings_screen.core_keys() - declared), [])

    def test_a_setting_takes_no_key_a_manifest_declares(self):
        """`sd config set` holds a manifest's key to its `pattern`; the Dashboard section's save would pass it by."""
        why = "setting home.drive_folder is a key of the manifest's config: Settings lists it under Plugins"
        self.assertEqual(self.skipped(home=HOME), [])
        self.assertEqual(self.skipped(entries={"home": {"config": ["drive_folder"]}}), [("home", why)])
        self.assertEqual(self.post("/api/settings/row", {"key": "home.drive_folder", "value": "ABCDE", "before": None})[0], 400)

    def test_an_upload_takes_no_address_another_post_answers(self):
        """The server stages an upload before it looks for an action, so one at a POST's address would end that POST."""
        upload = '"/api/hoa/attach/file"'
        self.assertEqual(self.skipped(hoa=HOA.replace(upload, '"/api/hoa/vote"')), [("hoa", "upload /api/hoa/vote is another POST's address")])
        core = (*v2.CORE, v2.registry.Page("Core", ("/core",), "today.html", "sd:13737", api=(v2.registry.Api("/api/hoa/core", write=print),)))
        with mock.patch.object(v2, "CORE", core):
            self.assertEqual(self.skipped(hoa=HOA.replace(upload, '"/api/hoa/core"')), [("hoa", "upload /api/hoa/core is another POST's address")])
        twice = HOA.replace("uploads=(", 'uploads=(Upload("/api/hoa/attach/file", (".pdf",), 1), ')
        self.assertEqual(self.skipped(hoa=twice), [("hoa", "upload /api/hoa/attach/file is another POST's address")])


class TheCutover(unittest.TestCase):
    """sd:11260: the core serves no HOA or Home page and ships none of their code; the plugins serve both."""

    def test_the_core_serves_no_hoa_or_home_page_and_ships_none_of_their_code(self):
        self.assertEqual({route for page in v2.CORE for route in page.routes} & {"/hoa", "/home"}, set())
        self.assertEqual(sorted(name for name in v2.ASSETS if re.match(r"(hoa|home)[.-]", name)), [])
        here = Path(sd_dashboard.__file__).parent
        self.assertEqual([name for name in GONE if (here / f"{name}.py").exists()], [])
        self.assertEqual([name for name in ("hoa.html", "home.html") if (here / "v2" / name).exists()], [])
