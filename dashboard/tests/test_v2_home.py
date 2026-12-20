"""Home's tile reader, `home_screen` (sd:2117), with live Home Assistant state (sd:3427).

The Home page is the home plugin's since sd:11260. The core keeps `home_screen`
for the two Home parts it still serves: the tile `sensor.read` action and the
`/home/assistant` link. What this slice promises: the tile list
`home-tiles.conf` names (the entity ids describe a house, so the public
checkout carries only `home-tiles.conf.example`) reads, names every line it
could not read, and gives each tile its live state and last change from one
`GET /api/states` (sd:3427), with the URL and token local-ha-mcp uses. A
failed read (not configured, down, refused, too slow, redirected) or an entity
Home Assistant does not list is a named error on the tile. `/home/assistant`
answers 302 to Home Assistant's web UI, or 503 naming why not.

The reader tests talk to a stub server on 127.0.0.1 with synthetic entity ids
and a synthetic token; every other test runs with no Home Assistant settings
(`setUpModule`), so no test reaches a real one.
"""

from __future__ import annotations

import json
import os
import socket
import sqlite3
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from sd_dashboard import home_screen
from sd_db import writes
from support import NOW, ScreenCase
from test_workflow_actions import BrowserSession

EXAMPLE = Path(home_screen.__file__).resolve().parents[1] / "home-tiles.conf.example"
#: A token value no page output may ever hold.
TOKEN = "tok-7f3a9c-never-shown"

#: A synthetic Home Assistant token, sent only to the stub.
HA_TOKEN = "ha-tok-5e1d-synthetic"


def setUpModule():
    """No test here reads this machine's Home Assistant settings: an empty config folder and no HA_* variables."""
    global _CONFIG, _ENV
    _CONFIG = tempfile.TemporaryDirectory()
    _ENV = mock.patch.dict("os.environ", {"SYSTEM_TOOLS_CONFIG": _CONFIG.name})
    _ENV.start()
    for name in ("HA_TOKEN", "HA_MCP_URL"):
        os.environ.pop(name, None)


def tearDownModule():
    _ENV.stop()
    _CONFIG.cleanup()


class Stub:
    """A Home Assistant stand-in on 127.0.0.1: records each request and answers as `answer(path)` says, or
    `answer(path, "POST")` for a service call, whose body it records too."""

    def __init__(self, answer):
        calls = self.calls = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                calls.append((self.path, self.headers.get("Authorization")))
                self.reply(*answer(self.path))

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                calls.append(("POST " + self.path, self.headers.get("Authorization"), json.loads(self.rfile.read(length) or b"null")))
                self.reply(*answer(self.path, "POST"))

            def reply(self, status, body, headers):
                data = body if isinstance(body, bytes) else json.dumps(body).encode()
                try:
                    self.send_response(status)
                    for key, value in headers.items():
                        self.send_header(key, value)
                    if "Content-Length" not in headers:
                        self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except OSError:
                    pass

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def entity(entity_id, state, changed="2026-09-06T11:58:00+00:00", **attributes):
    return {"entity_id": entity_id, "state": state, "last_changed": changed, "last_updated": changed,
            "attributes": {"friendly_name": entity_id, **attributes}}


BACKUP = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(timespec="seconds")

#: Synthetic states for the example's entities; binary_sensor.smoke_sensors is left out on purpose.
STATES = [
    entity("binary_sensor.problems_active", "off"),
    entity("alarm_control_panel.house", "armed_home", "2026-09-06T10:25:00+00:00"),
    entity("lock.front_door", "locked", "2026-09-06T11:40:00+00:00"),
    entity("binary_sensor.water_leak", "on", "2026-09-06T11:59:00+00:00", device_class="moisture"),
    entity("binary_sensor.wan_degraded", "unavailable"),
    # The page judges a backup's age by the browser's clock, so this one is an hour before the run, not before NOW.
    entity("sensor.backup_last_successful_automatic_backup", BACKUP, BACKUP, device_class="timestamp"),
    entity("input_boolean.guest_mode", "off"),
    entity("binary_sensor.virtual_porch_light", "on", entity_picture="/api/camera_proxy/x?token=pic-secret"),
    entity("sensor.unlisted", "12"),
]


#: Home's commands (sd:4966): one per service the server's allowlist names, on its domain, and the sensor's copy-only read.
#: id, object type, label, key, risk.
class TheDocument(ScreenCase):
    """`home_screen.document` reads the tile list; with no Home Assistant settings it names that and calls nothing."""

    def setUp(self):
        super().setUp()
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def conf(self, text):
        path = self.dir / "home-tiles.conf"
        path.write_text(text, encoding="utf-8")
        return path

    def test_no_config_is_named_and_lists_nothing(self):
        doc = home_screen.document(self.connection, now=NOW, config=self.dir / "home-tiles.conf")
        self.assertEqual({key: doc["config"][key] for key in ("state", "source", "problems")},
                         {"state": "missing", "source": "<config>/project-dashboard/home-tiles.conf", "problems": []})
        self.assertEqual((doc["headline"], doc["groups"], doc["read"]), (None, [], NOW))
        self.assertEqual(doc["reader"], {"available": False, "reason": home_screen.NO_TILES})

    def test_the_example_reads_as_a_headline_and_groups_in_file_order(self):
        doc = home_screen.document(self.connection, now=NOW, config=EXAMPLE)
        self.assertEqual((doc["config"]["state"], doc["config"]["problems"]), ("read", []))
        self.assertEqual(doc["headline"], {"id": "binary_sensor.problems_active", "name": "Problems active", "domain": "binary_sensor", "type": None,
                                           "state": None, "error": "HA not configured"})
        self.assertEqual([g["name"] for g in doc["groups"]], ["Security", "Water & safety", "Network & backup", "Toggles"])
        self.assertEqual([t["id"] for t in doc["groups"][0]["tiles"]], ["alarm_control_panel.house", "lock.front_door"])
        # The optional fifth field types a tile the domain would not: a virtual switch is a toggle.
        self.assertEqual([(t["id"], t["type"]) for t in doc["groups"][3]["tiles"]],
                         [("input_boolean.guest_mode", None), ("binary_sensor.virtual_porch_light", "toggle")])
        self.assertFalse(doc["reader"]["available"])

    def test_a_line_it_cannot_read_is_named_and_the_rest_still_count(self):
        doc = home_screen.document(self.connection, now=NOW, config=self.conf("\n".join([
            "# a comment",
            "tile|Security|lock.front_door|Front door",
            "tile|Security|Not An Id|Bad",
            "tile|Security|lock.back_door",
            "bogus|lock.side_door|Side",
            "tile|Security|lock.front_door|Again",
            "headline|binary_sensor.problems_active|Problems",
            "headline|binary_sensor.other|Second",
            "tile||lock.gate|Gate",
            "tile|Security|lock.shed|Shed|door",
            "tile|Security|switch.fan|Fan|toggle",
        ])))
        self.assertEqual(doc["config"]["state"], "partial")
        self.assertEqual([p.split(":", 1)[0] for p in doc["config"]["problems"]],
                         ["line 3", "line 4", "line 5", "line 6", "line 8", "line 9", "line 10"])
        self.assertIn("type 'door' is not one of alarm, lock, toggle, sensor", doc["config"]["problems"][6])
        self.assertIn("is listed twice", doc["config"]["problems"][3])
        self.assertIn("a second headline", doc["config"]["problems"][4])
        unread = {"state": None, "error": "HA not configured"}
        self.assertEqual(doc["groups"], [{"name": "Security", "tiles": [
            {"id": "lock.front_door", "name": "Front door", "domain": "lock", "type": None, **unread},
            {"id": "switch.fan", "name": "Fan", "domain": "switch", "type": "toggle", **unread}]}])
        self.assertEqual(doc["headline"]["id"], "binary_sensor.problems_active")


class TheLiveRead(ScreenCase):
    """sd:3427: one GET /api/states, with local-ha-mcp's URL and token; every failure is a named error and the tiles still list."""

    def setUp(self):
        super().setUp()
        self.config = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def stub(self, answer=None):
        stub = Stub(answer or (lambda path: (200, STATES, {})))
        self.addCleanup(stub.close)
        return stub

    def env(self, url, token=HA_TOKEN, **more):
        return {"SYSTEM_TOOLS_CONFIG": str(self.config), "HA_TOKEN": token, "HA_MCP_URL": f"{url}/mcp_server/sse", **more}

    def doc(self, environ, timeout=2.0):
        return home_screen.document(self.connection, now=NOW, config=EXAMPLE, environ=environ, timeout=timeout)

    def tile(self, doc, entity_id):
        tiles = [doc["headline"]] + [t for g in doc["groups"] for t in g["tiles"]]
        return next(t for t in tiles if t["id"] == entity_id)

    def test_each_tile_carries_its_state_and_last_change_from_one_read(self):
        stub = self.stub()
        doc = self.doc(self.env(stub.url))
        self.assertEqual(stub.calls, [("/api/states", f"Bearer {HA_TOKEN}")])
        self.assertEqual(doc["reader"]["available"], True)
        self.assertEqual(self.tile(doc, "lock.front_door")["state"],
                         {"value": "locked", "changed": "2026-09-06T11:40:00+00:00", "device_class": None, "unit": None})
        self.assertEqual(self.tile(doc, "binary_sensor.water_leak")["state"]["device_class"], "moisture")
        self.assertIsNone(self.tile(doc, "lock.front_door")["error"])
        self.assertEqual(self.tile(doc, "binary_sensor.problems_active")["state"]["value"], "off")
        # An entity Home Assistant does not list is named on its tile; the others still read.
        self.assertEqual((self.tile(doc, "binary_sensor.smoke_sensors")["state"], self.tile(doc, "binary_sensor.smoke_sensors")["error"]),
                         (None, home_screen.NOT_LISTED))
        text = json.dumps(doc)
        for secret in (HA_TOKEN, "pic-secret", "127.0.0.1", "sensor.unlisted"):
            self.assertNotIn(secret, text)

    def test_a_script_or_automation_tile_carries_its_last_run(self):
        """sd:5727: a script's or automation's last run is Home Assistant's last_triggered; a tile of another domain has none."""
        config = self.config / "home-tiles.conf"
        config.write_text("headline|binary_sensor.problems_active|Problems\ntile|Routines|script.good_night|Good night\ntile|Routines|automation.good_night|Good night rule\n"
                          "tile|Routines|script.never_ran|Never ran\ntile|Security|lock.front_door|Front door\n", encoding="utf-8")
        states = STATES + [entity("script.good_night", "off", "2026-10-22T04:39:30+00:00", last_triggered="2026-10-22T04:39:00+00:00"),
                           entity("automation.good_night", "on", last_triggered="2026-09-19T04:35:00+00:00"),
                           entity("script.never_ran", "off", last_triggered=None)]
        stub = self.stub(lambda path: (200, states, {}))
        doc = home_screen.document(self.connection, now=NOW, config=config, environ=self.env(stub.url))
        self.assertEqual(self.tile(doc, "script.good_night")["state"]["ran"], "2026-10-22T04:39:00+00:00")
        self.assertEqual(self.tile(doc, "automation.good_night")["state"]["ran"], "2026-09-19T04:35:00+00:00")
        self.assertIsNone(self.tile(doc, "script.never_ran")["state"]["ran"])
        self.assertNotIn("ran", self.tile(doc, "lock.front_door")["state"])

    def test_the_settings_are_local_ha_mcps_and_the_environment_wins(self):
        stub = self.stub()
        (self.config / "ha-mcp").mkdir()
        (self.config / "ha-mcp" / ".env").write_text(f"HA_TOKEN=from-file\nHA_MCP_URL={stub.url}/mcp_server/sse\n", encoding="utf-8")
        self.doc({"SYSTEM_TOOLS_CONFIG": str(self.config)})
        self.doc({"SYSTEM_TOOLS_CONFIG": str(self.config), "HA_TOKEN": "from-env"})
        self.assertEqual(stub.calls, [("/api/states", "Bearer from-file"), ("/api/states", "Bearer from-env")])

    def test_an_exported_empty_token_beats_the_file(self):
        """sd:3964: ha-mcp.sh keeps an exported empty value (st_source_env), so the file's token is not sent."""
        stub = self.stub()
        (self.config / "ha-mcp").mkdir()
        (self.config / "ha-mcp" / ".env").write_text(f"HA_TOKEN=from-file\nHA_MCP_URL={stub.url}/mcp_server/sse\n", encoding="utf-8")
        doc = self.doc({"SYSTEM_TOOLS_CONFIG": str(self.config), "HA_TOKEN": ""})
        self.assertEqual(stub.calls, [])
        self.assertIn("HA_TOKEN not set", doc["reader"]["reason"])

    def test_unset_settings_are_named_and_nothing_is_called(self):
        (self.config / "ha-mcp").mkdir()
        (self.config / "ha-mcp" / ".env").write_text("HA_TOKEN=change-me\nHA_MCP_URL=http://change-me:8123/mcp_server/sse\n", encoding="utf-8")
        doc = self.doc({"SYSTEM_TOOLS_CONFIG": str(self.config)})
        self.assertFalse(doc["reader"]["available"])
        self.assertIn("HA_TOKEN", doc["reader"]["reason"])
        self.assertIn("HA_MCP_URL", doc["reader"]["reason"])
        self.assertIn("<config>/ha-mcp/.env", doc["reader"]["reason"])
        self.assertEqual(self.tile(doc, "lock.front_door")["error"], "HA not configured")
        self.assertEqual(len(doc["groups"]), 4, "a reader failure dropped the tiles")

    def test_a_line_the_env_reader_refuses_is_named_and_the_tiles_still_list(self):
        """sd:10424: the `.env` reader refuses a line `.` reads past; the page names it, never the token."""
        (self.config / "ha-mcp").mkdir()
        (self.config / "ha-mcp" / ".env").write_text("HA_TOKEN=s3cr3t>t0k\n", encoding="utf-8")
        doc = self.doc({"SYSTEM_TOOLS_CONFIG": str(self.config)})
        self.assertFalse(doc["reader"]["available"])
        self.assertIn("EnvFileError", doc["reader"]["reason"])
        self.assertNotIn("s3cr3t", json.dumps(doc))
        self.assertEqual(self.tile(doc, "lock.front_door")["error"], "HA not configured")

    def test_a_stalled_secret_lookup_stops_at_the_read_timeout(self):
        """Review of sd:11642: a lookup that never answers held the page past `timeout`."""
        (self.config / "system/lib").mkdir(parents=True)
        (self.config / "system/lib/config.sh").write_text("st_secret() { sleep 30; }\n")
        (self.config / "ha-mcp").mkdir()
        (self.config / "ha-mcp" / ".env").write_text("HA_TOKEN=@secret:ha-token\nHA_MCP_URL=http://127.0.0.1:9/mcp_server/sse\n")
        started = time.monotonic()
        doc = self.doc({"PATH": os.environ["PATH"], "SYSTEM_TOOLS_CONFIG": str(self.config),
                        "SYSTEM_TOOLS_ROOT": str(self.config / "system")}, timeout=0.5)
        self.assertLess(time.monotonic() - started, 5)
        self.assertFalse(doc["reader"]["available"])
        self.assertIn("HA_TOKEN", doc["reader"]["reason"])
        self.assertIn("0.5 s", doc["reader"]["reason"])
    def test_a_token_secret_that_fails_is_named_and_the_tiles_still_list(self):
        """Bundle 2573 review: a failed `@secret` raises when its key is read, so the page names it."""
        from sd_db import config as sd_config
        (self.config / "ha-mcp").mkdir()
        (self.config / "ha-mcp" / ".env").write_text("HA_TOKEN=@secret:ha-token\nHA_MCP_URL=http://192.0.2.1:8123/mcp_server/sse\n", encoding="utf-8")
        with mock.patch.object(sd_config, "secret", side_effect=sd_config.SecretError("HA_TOKEN: locked")):
            doc = self.doc({"SYSTEM_TOOLS_CONFIG": str(self.config)})
        self.assertFalse(doc["reader"]["available"])
        self.assertIn("SecretError", doc["reader"]["reason"])
        self.assertIn("HA_TOKEN", doc["reader"]["reason"])
        self.assertEqual(self.tile(doc, "lock.front_door")["error"], "HA not configured")

    def test_a_locked_token_does_not_block_the_web_link(self):
        """Bundle 2573 review round 2: WEB needs only the URL, so a locked HA_TOKEN store leaves it working."""
        from sd_dashboard import home_screen
        from sd_db import config as sd_config
        (self.config / "ha-mcp").mkdir()
        (self.config / "ha-mcp" / ".env").write_text("HA_TOKEN=@secret:ha-token\nHA_MCP_URL=http://192.0.2.1:8123/mcp_server/sse\n", encoding="utf-8")
        with mock.patch.object(sd_config, "secret", side_effect=sd_config.SecretError("HA_TOKEN: locked")):
            self.assertEqual(home_screen.web({"SYSTEM_TOOLS_CONFIG": str(self.config)}), ("http://192.0.2.1:8123/", ""))

    def test_a_refused_token_is_named_on_every_tile(self):
        stub = self.stub(lambda path: (401, {"message": "Unauthorized"}, {}))
        doc = self.doc(self.env(stub.url))
        self.assertFalse(doc["reader"]["available"])
        self.assertIn("HTTP 401", doc["reader"]["reason"])
        self.assertEqual({t["error"] for g in doc["groups"] for t in g["tiles"]}, {"HA refused the token"})
        self.assertTrue(all(t["state"] is None for g in doc["groups"] for t in g["tiles"]))

    def test_home_assistant_down_is_named(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        doc = self.doc(self.env(f"http://127.0.0.1:{port}"))
        self.assertFalse(doc["reader"]["available"])
        self.assertEqual(self.tile(doc, "lock.front_door")["error"], "HA did not answer")
        self.assertNotIn(str(port), json.dumps(doc))

    def test_a_slow_answer_is_cut_at_the_timeout(self):
        # The answer comes after 6 s; cut at 0.3 s, the rest is slack for a loaded gate (sd:6468).
        stub = self.stub(lambda path: (time.sleep(6), (200, STATES, {}))[1])
        started = time.monotonic()
        doc = self.doc(self.env(stub.url), timeout=0.3)
        self.assertLess(time.monotonic() - started, 4)
        self.assertFalse(doc["reader"]["available"])
        self.assertIn("0.3 s", doc["reader"]["reason"])
        self.assertEqual(self.tile(doc, "lock.front_door")["error"], "HA timed out")

    def test_a_redirect_is_not_followed_so_the_token_goes_nowhere_else(self):
        stub = self.stub(lambda path: (302, b"", {"Location": "/elsewhere"}) if path == "/api/states" else (200, STATES, {}))
        doc = self.doc(self.env(stub.url))
        self.assertEqual([path for path, _ in stub.calls], ["/api/states"])
        self.assertFalse(doc["reader"]["available"])
        self.assertIn("HTTP 302", doc["reader"]["reason"])

    def test_an_answer_that_is_not_a_state_list_is_named(self):
        for body in (b"<html>", {"entity_id": "lock.front_door"}, [{"entity_id": 3}]):
            with self.subTest(body=body):
                stub = self.stub(lambda path, body=body: (200, body, {}))
                doc = self.doc(self.env(stub.url))
                self.assertFalse(doc["reader"]["available"])
                self.assertEqual(self.tile(doc, "lock.front_door")["error"], "HA answer not read")

    def test_a_cut_answer_or_an_unusable_url_is_named(self):
        stub = self.stub(lambda path: (200, b'[{"entity_id": "lock.front_door"', {"Content-Length": "4096"}))
        doc = self.doc(self.env(stub.url))
        self.assertFalse(doc["reader"]["available"])
        self.assertEqual(self.tile(doc, "lock.front_door")["error"], "HA answer not read")
        doc = self.doc(self.env("http://127.0.0.1:notaport"))
        self.assertEqual((doc["reader"]["available"], self.tile(doc, "lock.front_door")["error"]), (False, "HA not configured"))

    def test_no_tile_list_makes_no_call(self):
        stub = self.stub()
        doc = home_screen.document(self.connection, now=NOW, config=self.config / "home-tiles.conf", environ=self.env(stub.url))
        self.assertEqual((stub.calls, doc["groups"]), ([], []))

    def test_writes_follow_the_read_and_carry_the_allowlist(self):
        stub = self.stub()
        self.assertEqual(self.doc(self.env(stub.url))["writes"], {"available": True, "reason": "", "services": home_screen.SERVICES})
        refused = self.doc(self.env(self.stub(lambda path: (401, {"message": "Unauthorized"}, {})).url))
        self.assertEqual(refused["writes"], {"available": False, "reason": refused["reader"]["reason"], "services": home_screen.SERVICES})


class TheRow(ScreenCase):
    """sd:3987: the tile list is the setting row `dashboard.home_tiles`. The row wins over the file; with no row the file
    answers; and a failed row read is unknown: it is named, the file is not read in its place, and Home Assistant is not called."""

    ROW = "headline|binary_sensor.problems_active|Problems\ntile|Security|lock.front_door|Front door\n"

    def setUp(self):
        super().setUp()
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.file = self.dir / "home-tiles.conf"

    def doc(self, **more):
        return home_screen.document(self.connection, now=NOW, config=self.file, **more)

    def test_the_row_wins_over_the_file_and_the_editor_opens_on_it(self):
        self.file.write_text("tile|Water|binary_sensor.water_leak|Leak\n", encoding="utf-8")
        writes.set_setting(self.connection, home_screen.KEY, self.ROW)
        doc = self.doc()
        self.assertEqual([t["id"] for g in doc["groups"] for t in g["tiles"]], ["lock.front_door"])
        self.assertEqual(doc["headline"]["id"], "binary_sensor.problems_active")
        self.assertEqual((doc["config"]["state"], doc["config"]["source"]), ("read", home_screen.ROW_SOURCE))
        self.assertEqual((doc["config"]["editor"]["from"], doc["config"]["editor"]["text"]), ("database", self.ROW))

    def test_with_no_row_the_file_answers_and_the_editor_opens_on_it(self):
        self.file.write_text("tile|Water|binary_sensor.water_leak|Leak\n", encoding="utf-8")
        doc = self.doc()
        self.assertEqual(doc["config"]["source"], "<config>/project-dashboard/home-tiles.conf")
        self.assertEqual([t["id"] for g in doc["groups"] for t in g["tiles"]], ["binary_sensor.water_leak"])
        self.assertEqual(doc["config"]["editor"]["from"], "file")
        self.assertEqual(doc["config"]["editor"]["text"], "tile|Water|binary_sensor.water_leak|Leak\n")

    def test_with_neither_the_editor_opens_on_the_example(self):
        doc = self.doc()
        self.assertEqual(doc["config"]["state"], "missing")
        self.assertEqual(doc["config"]["editor"]["from"], "example")
        self.assertEqual(doc["config"]["editor"]["text"], EXAMPLE.read_text(encoding="utf-8"))

    def test_the_same_entries_draw_from_the_row_as_from_the_file(self):
        text = EXAMPLE.read_text(encoding="utf-8")
        self.file.write_text(text, encoding="utf-8")
        before = self.doc()
        writes.set_setting(self.connection, home_screen.KEY, text)
        self.file.unlink()
        after = self.doc()
        self.assertEqual((after["headline"], after["groups"]), (before["headline"], before["groups"]))
        self.assertEqual(sum(len(g["tiles"]) for g in after["groups"]) + 1, 9)

    def test_a_failed_row_read_is_named_and_neither_the_file_nor_home_assistant_is_read(self):
        self.file.write_text(EXAMPLE.read_text(encoding="utf-8"), encoding="utf-8")
        stub = Stub(lambda path: (200, STATES, {}))
        self.addCleanup(stub.close)
        environ = {"SYSTEM_TOOLS_CONFIG": os.environ["SYSTEM_TOOLS_CONFIG"], "HA_TOKEN": HA_TOKEN, "HA_MCP_URL": f"{stub.url}/mcp_server/sse"}
        with mock.patch.object(writes, "read_settings", side_effect=sqlite3.OperationalError("database is locked")):
            doc = self.doc(environ=environ)
        self.assertEqual(stub.calls, [], "a failed row read called Home Assistant")
        self.assertEqual((doc["headline"], doc["groups"], doc["config"]["state"]), (None, [], "error"))
        self.assertEqual(doc["config"]["problems"], ["tile list not read: OperationalError: database is locked"])
        self.assertEqual(doc["reader"], {"available": False, "reason": "tile list not read: OperationalError: database is locked"})
        self.assertIsNone(doc["config"]["editor"], "a page that could not read the row offered an editor")

    def test_no_connection_is_a_failed_read_not_an_empty_one(self):
        self.file.write_text(EXAMPLE.read_text(encoding="utf-8"), encoding="utf-8")
        doc = home_screen.document(None, now=NOW, config=self.file)
        self.assertEqual(doc["config"]["state"], "error")
        self.assertTrue(doc["config"]["problems"][0].startswith("tile list not read: "))


class TheWebUI(BrowserSession):
    """sd:6163: a tile opens Home Assistant's web UI. The page links to `home_screen.WEB`; the server answers 302 to the
    REST base local-ha-mcp's settings name, so no document holds the host."""

    ENV = {"HA_TOKEN": HA_TOKEN, "HA_MCP_URL": "https://ha.example.test:8123/mcp_server/sse"}

    def follow(self, path, cookie=True):
        """The answer to one GET, its redirect not followed: status, Location, body."""
        import http.client

        host, port = self.base.removeprefix("http://").rsplit(":", 1)
        connection = http.client.HTTPConnection(host, int(port), timeout=30)
        self.addCleanup(connection.close)
        connection.request("GET", path, headers={"Cookie": self.cookie} if cookie else {})
        answer = connection.getresponse()
        return answer.status, answer.getheader("Location"), answer.read().decode("utf-8")

    def test_the_document_says_whether_the_web_ui_opens_and_never_holds_its_host(self):
        doc = home_screen.document(self.connection, now=NOW, config=EXAMPLE)
        self.assertEqual((doc["web"]["path"], doc["web"]["available"]), ("/home/assistant", False))
        self.assertIn("HA_MCP_URL", doc["web"]["reason"])
        # No tile list, so Home Assistant itself is not called.
        with mock.patch.dict("os.environ", self.ENV):
            doc = home_screen.document(self.connection, now=NOW, config=Path(_CONFIG.name) / "none.conf")
        self.assertEqual(doc["web"], {"path": "/home/assistant", "available": True, "reason": ""})
        self.assertNotIn("ha.example.test", json.dumps(doc))

    def test_the_link_answers_302_to_home_assistant_with_a_session_only(self):
        with mock.patch.dict("os.environ", self.ENV):
            self.assertEqual(self.follow("/home/assistant")[:2], (302, "https://ha.example.test:8123/"))
            status, location, _ = self.follow("/home/assistant", cookie=False)
        self.assertEqual((status, location), (403, None))

    def test_without_settings_the_link_names_why_and_goes_nowhere(self):
        status, location, body = self.follow("/home/assistant")
        self.assertEqual((status, location), (503, None))
        self.assertIn("HA_MCP_URL", body)


if __name__ == "__main__":
    unittest.main()
