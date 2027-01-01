"""The v2 Settings page (sd:3438): the theme control, moved from the rail, and the sections width (sd:3445).

What this slice promises: `/settings` holds the one theme control (the rail draws none now), and its width control sets,
shows and resets the width through `shell.railWidth`. `settings.js` runs under JavaScriptCore (osascript) against the
stand-in page `test_v2_tasks` uses, with a stand-in `shell.railWidth`.

The Fleet section (sd:3989): `/api/settings` lists the fleet keys as `sd config list sd` does, and
`POST /api/settings/fleet` writes one as `sd config set` does, each through the pack's own function in the server's process
(sd:15112). `pack_home` gives each test a home, config and workflow database of its own, and an `sd` that fails the test
when a handler runs it.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from importlib.machinery import EXTENSION_SUFFIXES
from pathlib import Path
from unittest import mock

from sd_dashboard import (
    adversarial,
    health_screen,
    issues,
    pack_library,
    pack_module,
    places,
    setting_rows,
    settings_screen,
    v2,
)
from sd_db import connect, initialise, upsert_repo, writes
from sd_db.database import local_path
from support import built_ins_off, with_built_ins  # type: ignore[import-not-found]
from test_v2_registry import GROUPS, Registers
from test_v2_tasks import FETCH_JS, STAND_IN, parsed_text
from test_v2_today import OSASCRIPT
from test_workflow_actions import BrowserSession, ScreenCase

V2 = Path(v2.__file__).resolve().parent
HTML = (V2 / "settings.html").read_text(encoding="utf-8") if (V2 / "settings.html").exists() else ""
SHELL_JS = (V2 / "static" / "shell.js").read_text(encoding="utf-8")
PAGE_JS = (V2 / "static" / "settings.js").read_text(encoding="utf-8") if (V2 / "static" / "settings.js").exists() else ""
MARKUP_JS = (V2 / "static" / "markup.js").read_text(encoding="utf-8")
PAGE_CSS = (V2 / "static" / "settings.css").read_text(encoding="utf-8")


def pack_home(case) -> Path:
    """A home, config and workflow database of `case`'s own, and first on PATH an `sd` no handler may run (sd:15112)."""
    tmp = Path(case.enterContext(tempfile.TemporaryDirectory())).resolve()
    (tmp / "bin").mkdir()
    sd = tmp / "bin" / "sd"
    sd.write_text(f'#!/bin/sh\necho "$*" >> "{tmp / "ran"}"\nexit 97\n', encoding="utf-8")
    sd.chmod(0o755)
    case.enterContext(mock.patch.dict(os.environ, {"PATH": f"{sd.parent}:{os.environ['PATH']}", "HOME": str(tmp / "home"),
                                                   "XDG_CONFIG_HOME": str(tmp / "config")}))
    initialise(home=tmp / "home")
    case.addCleanup(lambda: case.assertEqual((tmp / "ran").read_text() if (tmp / "ran").exists() else "", "",
                                             "a handler ran the sd command"))
    return tmp


def real_sd(*args: str) -> None:
    done = subprocess.run([sys.executable, str(pack_library().parent / "bin" / "sd"), *args], capture_output=True, text=True)
    if done.returncode:
        raise AssertionError(done.stderr)


def setting(home: Path, name: str, value: str | None = None) -> str | None:
    """The setting row `name` in `home`'s database, written first when a value is given."""
    with contextlib.closing(connect(home=home)) as connection:
        if value is not None:
            writes.set_setting(connection, name, value)
        return writes.read_settings(connection, [name]).get(name)


class TheSettingsHelp(unittest.TestCase):
    """sd:11306: Settings' help is plain: no item ids, no tool names, and the realm named where it is."""

    def test_the_lists_module_cites_no_item(self):
        text = Path(setting_rows.__file__).read_text(encoding="utf-8")
        self.assertEqual(re.findall(r"sd:[0-9]", text), [])

    def test_each_help_says_no_tool_name_and_names_where_it_shows(self):
        helps = " ".join(setting_rows.LISTS.values())
        for word in ("cswap", "usage_sources.py", "pack ", "system "):
            self.assertNotIn(word, helps)
        self.assertIn("A realm is", setting_rows.LISTS["dashboard.realms"])
        self.assertIn("Personal", setting_rows.LISTS["dashboard.realms"])


class TheRegistration(Registers, unittest.TestCase):
    # sd:15772: /api/settings/plugins/preview is the install gate's read, before Install or Update runs.
    page, section, route, api = "settings", "Settings", "/settings", ("/api/settings", "/api/settings/fleet", "/api/settings/plugin", "/api/settings/plugins", "/api/settings/plugins/preview", "/api/settings/restart", "/api/settings/row", "/api/settings/list",
        # sd:16361: the core's machine and repository routes, `fleet_routes.APIS`, which Settings hosts.
        "/api/health/summary", "/api/health/cleanup", "/api/management", "/api/management/research",
        "/api/repos/land/preview", "/api/repos/land", "/api/repos/standard/preview", "/api/repos/standard",
        # sd:16363: the core's GitHub routes, `github_routes.APIS`, which Settings hosts.
        "/api/today/github", "/api/github/sync", "/api/github/dependabot", "/api/github/tracked", "/api/github/protection",
        "/api/today/github/copilot-review", "/api/today/github/merge/preview", "/api/today/github/merge",
        "/api/today/github/close/preview", "/api/today/github/close",
        "/api/contributions/page", "/api/contributions/task", "/api/contributions/dismiss", "/api/contributions/view",
        "/api/shadow/sync", "/api/shadow/state")


class TheUnsetHint(unittest.TestCase):
    """An empty value names `--shared` for the row the page shows and `--local` for this machine's line (sd:13217):
    a plain unset with no line here cleared the shared row, so the hint named a local removal that was not one."""

    def test_an_empty_value_names_the_shared_unset_and_the_local_unset(self):
        for ask, key in ((settings_screen.request, "sd.copilot_review"), (settings_screen.request_plugin, "pp.folder")):
            with self.assertRaises(ValueError) as said:
                ask({"key": key.removeprefix("sd."), "value": " ", "before": None} if key.startswith("sd.") else {"key": key, "value": ""})
            self.assertIn(f"sd config unset --shared {key}", str(said.exception))
            self.assertIn(f"sd config unset --local {key} removes this machine's line", str(said.exception))
            self.assertNotIn(f"sd config unset {key}", str(said.exception))


class TheFleetRead(unittest.TestCase):
    """sd:3989: the Fleet section reads what `sd config list sd` does; a failed read names its reason and lists nothing."""

    def setUp(self):
        self.home = pack_home(self) / "home"

    def test_the_fleet_keys_are_the_packs(self):
        source = (pack_library().parent / "lib" / "sd_pack" / "sd_lib.py").read_text(encoding="utf-8")
        [keys] = re.findall(r"^FLEET_KEYS = \(([^)]*)\)", source, re.M)
        self.assertEqual(settings_screen.FLEET, tuple(re.findall(r'"(\w+)"', keys)))

    def test_each_fleet_key_has_its_value_source_description_and_control(self):
        setting(self.home, "sd.copilot_review", "never")
        doc = settings_screen.document(now="2026-10-14T12:00:00+00:00")
        self.assertEqual(doc["reason"], "")
        choices = {"copilot_review": ["deep", "never", "always"], "review_tool_changes": ["keep", "strict"],
                   "ticket_guard": ["on", "off"]}
        self.assertEqual([(k["key"], k["value"], k["source"], sorted(k["choices"] or [])) for k in doc["fleet"]],
                         [(key, "never" if key == "copilot_review" else None, "database", sorted(choices.get(key, [])))
                          for key in settings_screen.FLEET])
        declared = pack_module("sd_lib").CORE_CONFIG
        self.assertEqual([k["description"] for k in doc["fleet"]], [declared[key]["description"] for key in settings_screen.FLEET])
        self.assertEqual((doc["plugins"], doc["plugins_reason"]), ([], ""))

    def test_the_preview_switch_is_one_fleet_row(self):
        """sd:15925: Settings lists `sd.preview`, a text value."""
        setting(self.home, "sd.preview", "15925")
        rows = settings_screen.document(now="2026-10-14T12:00:00+00:00")["fleet"]
        self.assertEqual([(k["value"], k["choices"]) for k in rows if k["key"] == "preview"], [("15925", None)])

    def test_a_failed_list_is_named_and_lists_nothing(self):
        local_path(self.home).write_text("no database\n", encoding="utf-8")
        doc = settings_screen.document(now="2026-10-14T12:00:00+00:00")
        self.assertIsNone(doc["fleet"])
        self.assertIn("the workflow database did not open", doc["reason"])

    def test_a_config_that_does_not_read_names_the_plugins_reason(self):
        config = pack_module("sd_lib").machine_config_path()
        config.parent.mkdir(parents=True)
        config.write_text("{", encoding="utf-8")
        doc = settings_screen.document(now="2026-10-14T12:00:00+00:00")
        self.assertIsNone(doc["plugins"])
        self.assertIn("is not valid JSON", doc["plugins_reason"])


class TheFleetSet(BrowserSession):
    """sd:3989: POST /api/settings/fleet {key, value, before} writes as `sd config set sd.<key> <value>` does and answers the value
    it replaced. A refusal is a 400 with the pack's reason."""

    def setUp(self):
        super().setUp()
        self.home = pack_home(self) / "home"

    def test_a_set_writes_the_row_and_answers_the_replaced_value(self):
        setting(self.home, "sd.copilot_review", "deep")
        status, _, answer = self.post("/api/settings/fleet", {"key": "copilot_review", "value": "never", "before": "deep"})
        self.assertEqual(status, 200, answer)
        self.assertEqual(answer, {"key": "copilot_review", "value": "never", "was": "deep", "database": True})
        self.assertEqual(setting(self.home, "sd.copilot_review"), "never")

    def test_an_unset_key_reads_back_as_none(self):
        status, _, answer = self.post("/api/settings/fleet", {"key": "fleet_owners", "value": " example-org,other ", "before": None})
        self.assertEqual((status, answer.get("was"), answer.get("value")), (200, None, "example-org,other"), answer)

    def test_a_value_or_old_value_holding_an_arrow_reads_back_whole(self):
        """sd:12382: the reply line split at the last ' -> ', so a value holding one came back cut."""
        setting(self.home, "sd.status_companions", "~/old -> one=~/b")
        status, _, answer = self.post("/api/settings/fleet", {"key": "status_companions", "value": "~/new -> two=~/b", "before": "~/old -> one=~/b"})
        self.assertEqual((status, answer.get("value"), answer.get("was")), (200, "~/new -> two=~/b", "~/old -> one=~/b"), answer)

    def test_a_refusal_is_a_400_with_the_packs_reason_and_nothing_written(self):
        status, _, answer = self.post("/api/settings/fleet", {"key": "copilot_review", "value": "sometimes", "before": None})
        self.assertEqual(status, 400)
        self.assertRegex(answer["error"], r"sd config set sd\.copilot_review refused: 'sometimes' does not match")
        self.assertIsNone(setting(self.home, "sd.copilot_review"))

    def test_a_write_the_database_refuses_is_a_400_that_says_nothing_was_written(self):
        with mock.patch("sd_db.writes.set_setting", side_effect=sqlite3.OperationalError("database is locked")):
            status, _, answer = self.post("/api/settings/fleet", {"key": "copilot_review", "value": "always", "before": None})
        self.assertEqual(status, 400, answer)
        self.assertIn("was not written to the workflow database: OperationalError: database is locked", answer["error"])
        self.assertIsNone(setting(self.home, "sd.copilot_review"))

    def test_a_value_that_changed_since_the_page_read_it_is_a_409_and_stays(self):
        """sd:15942: a companions tick sends the whole value, and one built on an older read replaced a change that landed
        since. The post names the value it was built on, and the row holds another."""
        setting(self.home, "sd.status_companions", "~/a=~/b")
        for before in ("~/a=~/c", None):
            status, _, answer = self.post("/api/settings/fleet", {"key": "status_companions", "value": "~/a=~/d", "before": before})
            self.assertEqual((status, answer.get("reload")), (409, True), answer)
            self.assertIn("sd.status_companions", answer["error"])
        self.assertEqual(setting(self.home, "sd.status_companions"), "~/a=~/b")
        setting(self.home, "sd.copilot_review", "deep")  # another key's value is no word on this one
        status, _, answer = self.post("/api/settings/fleet", {"key": "status_companions", "value": "~/a=~/d", "before": "deep"})
        self.assertEqual((status, setting(self.home, "sd.status_companions")), (409, "~/a=~/b"), answer)

    def test_another_key_an_option_value_or_another_shape_is_refused_before_a_write(self):
        for payload in ({"key": "gate_slots", "value": "4", "before": None}, {"key": "fleet_owners", "value": "-h", "before": None},
                        {"key": "fleet_owners", "value": "  ", "before": None}, {"key": "fleet_owners", "before": None},
                        {"key": "fleet_owners", "value": 3, "before": None}, {"key": "fleet_owners", "value": "example-org"},
                        {"key": "fleet_owners", "value": "example-org", "before": 3}):
            status, _, answer = self.post("/api/settings/fleet", payload)
            self.assertEqual(status, 400, (payload, answer))
        self.assertIsNone(setting(self.home, "sd.fleet_owners"))


class TheMachineSwitch(BrowserSession):
    """sd:16666: Settings turns this machine's builder sandbox on and off, in its `config.json`, which the next build reads."""

    def setUp(self):
        super().setUp()
        self.home = pack_home(self) / "home"
        self.lib = pack_module("sd_lib")
        self.config = self.lib.machine_config_path()

    def hold(self, value):
        self.config.parent.mkdir(parents=True, exist_ok=True)
        self.config.write_text(json.dumps({"config": {"sd": {"builder_sandbox": value, "gate_slots": "4"}}}), encoding="utf-8")

    def read(self):
        return settings_screen.document(now="2026-12-31T12:00:00+00:00")["machine"][0]

    def switch(self, value, before):
        status, _, answer = self.post("/api/settings/fleet", {"key": "builder_sandbox", "value": value, "before": before})
        return status, answer

    def test_it_turns_on_and_off_in_this_machines_file_and_in_no_shared_row(self):
        row = self.read()
        self.assertEqual((row["key"], row["value"], row["source"], row["choices"]), ("builder_sandbox", None, "default", ["on", "off"]))
        self.assertEqual(row["description"], self.lib.CORE_CONFIG["builder_sandbox"]["description"])
        for value, before in (("on", None), ("off", "on")):
            status, answer = self.switch(value, before)
            self.assertEqual((status, answer), (200, {"key": "builder_sandbox", "value": value, "was": before, "database": False}))
            self.assertEqual(self.lib.core_setting("builder_sandbox"), value)
            self.assertEqual((self.read()["value"], self.read()["source"]), (value, "file"))
        self.assertIsNone(setting(self.home, "sd.builder_sandbox"))

    def test_the_exempt_repositories_are_the_next_row_and_save_beside_the_switch(self):
        """sd:16741: the builders of a listed repository run unsandboxed while the switch stays on."""
        self.hold("on")
        rows = settings_screen.document(now="2026-12-31T12:00:00+00:00")["machine"]
        self.assertEqual([row["key"] for row in rows], ["builder_sandbox", "builder_sandbox_exempt"])
        self.assertEqual((rows[1]["value"], rows[1]["source"], rows[1]["choices"]), (None, "default", None))
        for value, before, status in (("~/repos/example-game", None, 200), ("example-game", "~/repos/example-game", 400),
                                      ("~/repos/other", None, 409)):
            answered, _, answer = self.post("/api/settings/fleet", {"key": "builder_sandbox_exempt", "value": value, "before": before})
            self.assertEqual(answered, status, answer)
            self.assertEqual(self.lib.core_setting("builder_sandbox_exempt"), "~/repos/example-game")
        self.assertEqual(self.lib.core_setting("builder_sandbox"), "on")
        self.assertIsNone(setting(self.home, "sd.builder_sandbox_exempt"))

    def test_it_names_this_machine_what_unset_reads_as_and_when_a_change_applies(self):
        with mock.patch.object(settings_screen, "this_host", return_value="alpha-mac", create=True):
            self.assertEqual(settings_screen.document(now="2026-12-31T12:00:00+00:00").get("host"), "alpha-mac")
        self.assertEqual(self.read().get("default"), "off")
        self.assertIn("A change applies to each builder started after it, a build's next fix round too; "
                      "a running builder keeps what it started with.", self.read()["description"])

    def test_a_write_without_the_pages_sign_in_is_refused(self):
        """A sandboxed builder reaches the dashboard's port: it must not turn its own sandbox off."""
        self.hold("on")
        for headers in ({"Cookie": ""}, {"X-SD-CSRF": ""}, {"X-SD-CSRF": "0" * 64}):
            status, _, answer = self.post("/api/settings/fleet", {"key": "builder_sandbox", "value": "off", "before": "on"}, **headers)
            self.assertEqual(status, 403, (headers, answer))
        self.assertEqual(self.lib.core_setting("builder_sandbox"), "on")

    def test_a_switch_changed_since_the_page_read_it_is_a_409_and_stays(self):
        self.hold("on")
        for before in (None, "off"):
            status, answer = self.switch("off", before)
            self.assertEqual((status, answer.get("reload")), (409, True), answer)
            self.assertIn("sd.builder_sandbox changed since it was read", answer["error"])
        self.assertEqual(self.lib.core_setting("builder_sandbox"), "on")

    def test_a_stored_value_that_is_neither_shows_and_the_switch_repairs_it(self):
        for stored, shown in (("yes", "yes"), (True, None)):
            self.hold(stored)
            self.assertEqual(self.read()["value"], shown)
            status, answer = self.switch("on", shown)
            self.assertEqual((status, self.lib.core_setting("builder_sandbox")), (200, "on"), answer)
            self.assertEqual(self.lib.core_setting("gate_slots"), "4", "another key of the file was dropped")

    def test_another_value_or_another_machine_key_is_refused_and_writes_nothing(self):
        for key, value in (("builder_sandbox", "maybe"), ("builder_sandbox", ""), ("builder_sandbox", "on\noff"), ("secrets_file", "~/keys.sh")):
            status, _, answer = self.post("/api/settings/fleet", {"key": key, "value": value, "before": None})
            self.assertEqual(status, 400, (key, value, answer))
            self.assertNotIn("--shared", answer["error"])
        self.assertFalse(self.config.exists())


#: The fixture alpha plugin's description (sd:15418); beta declares none.
ALPHA_SAYS = "Adds alpha's rows. For an operator who tries plugins."


def fixture_plugins(case) -> Path:
    """`pack_home` with two registered plugins, alpha (`aa`) and beta (`bb`), each declaring two keys; alpha also a
    description. Answers its folder."""
    tmp = pack_home(case)
    built_ins_off()
    for name, prefix in (("alpha", "aa"), ("beta", "bb")):
        root = tmp / name
        root.mkdir()
        (root / "sd-plugin.json").write_text(json.dumps({"prefix": prefix, "interface": pack_module("sd_main_base").INTERFACE, **({"description": ALPHA_SAYS} if prefix == "aa" else {}), "config": {
            "folder": {"description": f"Where {name} writes.", "pattern": "[a-z]+"},
            "mode": {"description": "How it runs.", "pattern": "fast|slow"}}}), encoding="utf-8")
        real_sd("plugin", "add", str(root))
    return tmp


class ThePluginSettings(BrowserSession):
    """sd:12087: the Plugins section lists each registered plugin's declared keys, against two fixture plugins in a
    temporary config; a set is `sd config set <prefix>.<key>`, which checks the manifest's pattern."""

    def setUp(self):
        super().setUp()
        self.tmp = fixture_plugins(self)

    def read(self):
        status, _, body = self.request("/api/settings", headers={"Cookie": self.cookie})
        self.assertEqual(status, 200)
        return json.loads(body)

    def test_both_plugins_list_their_declared_keys(self):
        doc = self.read()
        self.assertEqual(doc["plugins_reason"], "")
        self.assertEqual([(k["key"], k["prefix"], k["value"], k["source"], k["choices"]) for k in doc["plugins"]],
                         [("aa.folder", "aa", None, "database", None), ("aa.mode", "aa", None, "database", ["fast", "slow"]),
                          ("bb.folder", "bb", None, "database", None), ("bb.mode", "bb", None, "database", ["fast", "slow"])])
        self.assertEqual(doc["plugins"][0]["description"], "Where alpha writes.")

    def test_an_eight_letter_prefix_names_a_plugin_key(self):
        """sd:15114: `sd plugin add` takes two to eight letters, so Settings sends `research.<key>` on to sd."""
        from sd_dashboard import settings_screen

        self.assertTrue(callable(settings_screen.request_plugin({"key": "research.folder", "value": "x"})))
        with self.assertRaisesRegex(ValueError, "Expected"):
            settings_screen.request_plugin({"key": "ninechars.folder", "value": "x"})

    def test_one_plugins_stale_value_leaves_the_other_plugins_keys(self):
        """Lead review of sd:12211: a stored value a plugin's updated manifest refuses blanked every plugin's keys."""
        status, _, answer = self.post("/api/settings/plugin", {"key": "aa.mode", "value": "fast"})
        self.assertEqual(status, 200, answer)
        root = self.tmp / "alpha"
        manifest = json.loads((root / "sd-plugin.json").read_text())
        manifest["config"]["mode"]["pattern"] = "quick|slow"
        (root / "sd-plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
        doc = self.read()
        self.assertEqual(sorted({k["prefix"] for k in doc["plugins"] or []}), ["bb"])
        self.assertIn("aa:", doc["plugins_reason"])

    def test_a_value_the_pattern_refuses_is_a_400_and_a_good_one_reads_back(self):
        status, _, answer = self.post("/api/settings/plugin", {"key": "aa.folder", "value": "Not-Lower"})
        self.assertEqual(status, 400, answer)
        self.assertIn("does not match '[a-z]+'", answer["error"])
        status, _, answer = self.post("/api/settings/plugin", {"key": "bb.folder", "value": "drafts"})
        self.assertEqual(status, 200, answer)
        self.assertEqual(answer, {"key": "bb.folder", "value": "drafts", "was": None, "database": True})
        self.assertEqual(next(k for k in self.read()["plugins"] if k["key"] == "bb.folder")["value"], "drafts")

    def test_an_sd_key_another_shape_or_an_option_value_is_refused_before_sd_runs(self):
        for payload in ({"key": "sd.copilot_review", "value": "never"}, {"key": "aa", "value": "x"},
                        {"key": "aa.folder", "value": "-h"}, {"key": "aa.folder"}, {"key": "aa.folder", "value": 3}):
            status, _, answer = self.post("/api/settings/plugin", payload)
            self.assertEqual(status, 400, (payload, answer))
            self.assertIn("Expected" if payload.get("value") != "-h" else "takes a value", answer["error"])


class ThePluginLifecycle(BrowserSession):
    """sd:15418: Settings lists each registered plugin with its description and the commit the dashboard loaded, offers
    the unregistered manifests in the repository checkouts to install, and runs `sd plugin add|update|remove`. A change
    waits for a restart: the restart route answers only when what is registered differs from what was loaded, and then
    stops the server for launchd to start again, as a changed build does."""

    def setUp(self):
        super().setUp()
        self.tmp = fixture_plugins(self)
        from sd_dashboard.v2 import plugins

        self.plugins = plugins
        # What the server read at its start: both fixture plugins, neither in git.
        self.enterContext(mock.patch.object(plugins, "LOADED", [
            {"prefix": "aa", "root": str(self.tmp / "alpha"), "head": None, "routes": []},
            {"prefix": "bb", "root": str(self.tmp / "beta"), "head": None, "routes": []}]))
        self.enterContext(mock.patch.object(plugins, "SKIPPED", []))
        self.enterContext(mock.patch.object(plugins, "PROBE", None))
        self.enterContext(mock.patch.object(plugins, "RESTART_AFTER", None))
        self.enterContext(mock.patch.object(plugins, "RESTART_SECONDS", 3600.0))

    def read(self):
        status, _, body = self.request("/api/settings", headers={"Cookie": self.cookie})
        self.assertEqual(status, 200)
        return json.loads(body)

    def checkout(self, *plugins):
        """A repository row whose checkout holds each `(folder, manifest)` one folder down; answers the checkout."""
        top = self.tmp / "home" / "repos" / "example-plugins"
        for folder, manifest in plugins:
            (top / folder).mkdir(parents=True)
            (top / folder / "sd-plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
        self.repo("~/repos/example-plugins")
        self.connection.commit()
        return top

    def test_each_registered_plugin_is_a_row_with_its_description_and_loaded_commit(self):
        doc = self.read()
        self.assertEqual([(p["prefix"], p["description"], p["loaded"]) for p in doc["installed"]],
                         [("aa", ALPHA_SAYS, True), ("bb", None, True)])
        self.assertEqual(doc["restart"], [])

    def test_the_install_list_holds_an_unregistered_manifest_leaves_out_registered_ones_and_marks_a_clash(self):
        top = self.checkout(("demo", {"prefix": "dm", "interface": 2, "description": "A demo page.", "dashboard": {"pages": "pages"},
                                      "config": {"greeting": {"description": "What it says."}}}),
                            ("clash", {"prefix": "aa", "interface": 2}), ("plain", {"prefix": "pl", "interface": 2}), ("newer", {"prefix": "nw", "interface": 99}))
        (top / "deeper" / "two").mkdir(parents=True)
        (top / "deeper" / "two" / "sd-plugin.json").write_text('{"prefix": "dp", "interface": 2}', encoding="utf-8")
        upsert_repo(self.connection, str(self.tmp / "alpha"), remote="git@example.invalid:alpha.git")
        self.connection.commit()
        offered = {Path(a["root"]).name: a for a in self.read()["available"]}
        self.assertEqual(sorted(offered), ["clash", "demo", "newer", "plain"])
        self.assertRegex(offered["newer"]["why"], r"^Not installable: the plugin is written for interface 99 .*Update the pack")
        self.assertEqual((offered["demo"]["prefix"], offered["demo"]["description"], offered["demo"]["pages"],
                          offered["demo"]["config"], offered["demo"]["why"]), ("dm", "A demo page.", True, ["greeting"], ""))
        self.assertIsNone(offered["plain"]["description"])
        self.assertEqual(offered["clash"]["why"], f"Not installable: prefix aa is held by {self.tmp / 'alpha'}")

    def test_install_runs_sd_plugin_add_and_the_restart_exits_for_relaunch_only_after_it(self):
        top = self.checkout(("demo", {"prefix": "dm", "interface": 2, "description": "A demo page."}))
        status, _, answer = self.post("/api/settings/restart", {})
        self.assertEqual(status, 409, answer)
        self.assertIn("Nothing to restart for", answer["error"])
        self.assertIsNone(self.plugins.RESTART_AFTER)
        status, _, answer = self.post("/api/settings/plugins", {"verb": "add", "name": str(top / "demo")})
        self.assertEqual(status, 200, answer)
        self.assertIn(f"registered dm from {top / 'demo'}", answer["said"])
        doc = self.read()
        self.assertEqual(doc["restart"], [{"name": "dm", "root": str(top / "demo"), "change": "added"}])
        self.assertEqual(doc["available"], [])
        self.assertEqual(next(p for p in doc["installed"] if p["prefix"] == "dm")["loaded"], False)
        status, _, answer = self.post("/api/settings/restart", {})
        self.assertEqual(status, 409, answer)
        self.assertIn("LaunchAgent", answer["error"])
        self.enterContext(mock.patch.object(self.plugins, "PROBE", lambda: ""))
        status, _, answer = self.post("/api/settings/restart", {})
        self.assertEqual(status, 202, answer)
        self.assertEqual((answer["restarting"], answer["pid"]), (True, os.getpid()))
        self.assertIsNotNone(self.plugins.RESTART_AFTER)

    def test_a_pending_change_with_a_failed_start_probe_keeps_serving_and_says_why(self):
        """Lead review of build/sd-4700: Restart exited without the start probe a changed build runs, so a merge that
        left the installed sd_db behind started a replacement that could not start, and launchd looped it."""
        status, _, answer = self.post("/api/settings/plugins", {"verb": "remove", "name": str(self.tmp / "beta")})
        self.assertEqual(status, 200, answer)
        behind = "sd_db 9.1 is installed; this build needs 9.2"
        self.enterContext(mock.patch.object(self.plugins, "PROBE", lambda: behind))
        status, _, answer = self.post("/api/settings/restart", {})
        self.assertEqual(status, 409, answer)
        self.assertIn(behind, answer["error"])
        self.assertIsNone(self.plugins.RESTART_AFTER)
        self.assertEqual(self.read()["restart"], [{"name": "bb", "root": str(self.tmp / "beta"), "change": "removed"}])

    def test_remove_names_the_change_and_a_refused_update_answers_sds_reason(self):
        status, _, answer = self.post("/api/settings/plugins", {"verb": "remove", "name": str(self.tmp / "beta")})
        self.assertEqual(status, 200, answer)
        self.assertEqual(self.read()["restart"], [{"name": "bb", "root": str(self.tmp / "beta"), "change": "removed"}])
        # sd:15772, the install gate: an update runs at the commit its preview named, and with none it is refused before sd.
        status, _, answer = self.post("/api/settings/plugins", {"verb": "update", "name": str(self.tmp / "alpha")})
        self.assertEqual(status, 400, answer)
        self.assertEqual(answer["error"], "Update takes the commit its preview named: read what changes first.")
        status, _, answer = self.post("/api/settings/plugins", {"verb": "update", "name": str(self.tmp / "alpha"), "commit": "0" * 40})
        self.assertEqual(status, 400, answer)
        self.assertIn("is not in a git checkout", answer["error"])

    def test_a_loaded_commit_the_checkout_left_is_an_update_pending(self):
        self.plugins.LOADED[0]["head"] = "0" * 40
        self.assertEqual(self.read()["restart"], [{"name": "aa", "root": str(self.tmp / "alpha"), "change": "updated"}])

    def test_a_row_names_its_plugin_by_folder_so_a_shared_prefix_reaches_the_one_chosen(self):
        """Review of build/sd-4697: a manifest edited after `add` can give two folders one prefix (sd:2540), and
        `sd plugin remove aa` takes the earlier one. Each row names its folder, and the route takes no prefix."""
        gamma = self.tmp / "gamma"
        gamma.mkdir()
        (gamma / "sd-plugin.json").write_text(json.dumps({"prefix": "gg", "interface": 2}), encoding="utf-8")
        real_sd("plugin", "add", str(gamma))
        (gamma / "sd-plugin.json").write_text(json.dumps({"prefix": "aa", "interface": 2}), encoding="utf-8")
        rows = self.read()["installed"]
        self.assertEqual([(p["prefix"], p["root"]) for p in rows if p["prefix"] == "aa"],
                         [("aa", str(self.tmp / "alpha")), ("aa", str(gamma))])
        status, _, answer = self.post("/api/settings/plugins", {"verb": "remove", "name": "aa"})
        self.assertEqual(status, 400, answer)
        self.assertIn("a plugin's folder", answer["error"])
        status, _, answer = self.post("/api/settings/plugins", {"verb": "remove", "name": str(gamma)})
        self.assertEqual(status, 200, answer)
        self.assertEqual([p["root"] for p in self.read()["installed"]], [str(self.tmp / "alpha"), str(self.tmp / "beta")])

    def test_a_plugin_folder_that_hangs_past_its_bound_is_one_unreadable_row(self):
        """Lead review of build/sd-4697: one plugin on a stalled volume ran the whole list past its 5 s, which emptied
        every row and failed Restart. A FIFO manifest stands in for the stalled open(): sd reads each folder on its own
        bound and lists alpha unreadable; beta's row, a Remove and the Restart it needs still work."""
        self.plugins.LOADED[0]["head"] = "0" * 40  # loaded from git: a head now unknown is no update
        manifest = self.tmp / "alpha" / "sd-plugin.json"
        manifest.unlink()
        os.mkfifo(manifest)
        doc = self.read()
        rows = {Path(p["root"]).name: p for p in doc["installed"] or []}
        self.assertEqual(sorted(rows), ["alpha", "beta"], doc["plugins_reason"])
        self.assertIn("did not answer within", rows["alpha"]["problem"])
        self.assertEqual((rows["beta"]["prefix"], rows["beta"]["problem"]), ("bb", ""))
        self.assertEqual(doc["restart"], [])
        status, _, answer = self.post("/api/settings/plugins", {"verb": "remove", "name": str(self.tmp / "beta")})
        self.assertEqual(status, 200, answer)
        self.enterContext(mock.patch.object(self.plugins, "PROBE", lambda: ""))
        status, _, answer = self.post("/api/settings/restart", {})
        self.assertEqual(status, 202, answer)
        self.assertEqual(answer["changes"], [{"name": "bb", "root": str(self.tmp / "beta"), "change": "removed"}])

    def test_ten_requests_against_a_stalled_plugin_folder_leave_one_thread_on_it(self):
        """sd:15541: each request left its blocked readers behind, so repeated ones could exhaust the server's threads."""
        manifest = self.tmp / "alpha" / "sd-plugin.json"
        manifest.unlink()
        os.mkfifo(manifest)
        self.addCleanup(lambda: os.close(os.open(manifest, os.O_RDWR | os.O_NONBLOCK)))
        plugin = pack_module("sd_main_plugin")
        self.enterContext(mock.patch.object(plugin, "root_read_seconds", lambda: 0.3))
        in_turn = plugin._read_in_turn  # beta reads before the wait starts, so load cannot make it miss the bound (sd:16249)
        self.enterContext(mock.patch.object(plugin, "_read_in_turn", lambda root, deadline, read: (
            in_turn(root, deadline, read) if Path(root).name == "alpha" else read())))
        for _ in range(10):
            rows = {Path(p["root"]).name: p for p in self.read()["installed"] or []}
            self.assertIn("did not answer within", rows["alpha"]["problem"])
            self.assertEqual((rows["beta"]["prefix"], rows["beta"]["problem"]), ("bb", ""))
        held = [thread.name for thread in threading.enumerate() if str(self.tmp / "alpha") in thread.name]
        self.assertEqual(len(held), 1, held)

    def test_a_checkout_that_hangs_past_its_bound_is_one_row_and_the_others_list(self):
        """The Install list reads each checkout on its own bound: a stalled one is a row that says so, the rest list."""
        top = self.checkout(("demo", {"prefix": "dm", "interface": 2}))
        stalled = self.tmp / "home" / "repos" / "stalled"
        (stalled / "late").mkdir(parents=True)
        (stalled / "late" / "sd-plugin.json").write_text('{"prefix": "lt", "interface": 2}', encoding="utf-8")
        self.repo("~/repos/stalled")
        self.connection.commit()
        release, glob = __import__("threading").Event(), Path.glob

        def hung(path, pattern):
            if path == stalled:
                release.wait(20)
            return glob(path, pattern)

        self.addCleanup(release.set)
        self.enterContext(mock.patch.object(settings_screen, "CHECKOUT_SECONDS", 0.5, create=True))
        with mock.patch.object(Path, "glob", hung):
            started = time.monotonic()
            offered = {a["root"]: a for a in self.read()["available"]}
            self.assertLess(time.monotonic() - started, 15)
        self.assertEqual(sorted(offered), [str(top / "demo"), str(stalled)])
        self.assertEqual(offered[str(stalled)]["why"], "Not installable: its checkout did not answer within 0.5s")
        self.assertEqual(offered[str(top / "demo")]["why"], "")

    def test_two_plugin_verbs_at_once_run_one_after_the_other(self):
        """Review of build/sd-4749: two Installs at once ran two sd processes, and one registration was lost."""
        both, met = threading.Barrier(2), []

        def ran(argv, **_):
            with contextlib.suppress(threading.BrokenBarrierError):
                both.wait(1)  # passes only while the other verb's sd runs too
                met.append(argv[-1])
            return subprocess.CompletedProcess(argv, 0, "", "")

        calls = [settings_screen.request_plugins({"verb": "add", "name": f"/example/{name}"}) for name in ("one", "two")]
        with mock.patch.object(settings_screen.subprocess, "run", ran), ThreadPoolExecutor(2) as pool:
            answers = list(pool.map(lambda call: call(None), calls))
        self.assertEqual([a["name"] for a in answers], ["/example/one", "/example/two"])
        self.assertEqual(met, [])

    def test_another_verb_or_a_name_that_is_not_a_folder_is_refused_before_sd_runs(self):
        for payload in ({"verb": "lock", "name": "aa"}, {"verb": "add", "name": "aa"}, {"verb": "add", "name": "-h"},
                        {"verb": "update", "name": "aa"}, {"verb": "remove", "name": "bb"},
                        {"verb": "add", "name": "relative/demo"}, {"verb": "remove", "name": "aa\nbb"},
                        {"verb": "remove"}, {"verb": "remove", "name": "aa", "more": 1}, {"verb": "update", "name": 3}):
            status, _, answer = self.post("/api/settings/plugins", payload)
            self.assertEqual(status, 400, (payload, answer))
        status, _, answer = self.post("/api/settings/restart", {"now": True})
        self.assertEqual(status, 400, answer)
        self.assertEqual(self.read()["restart"], [])


class TheBuiltIns(BrowserSession):
    """sd:16113: a plugin that ships in the pack's `plugins/` is on with no step. Settings lists it under Built in and
    turns it off and on; what is served moves at the restart. Messages stands for every one."""

    def setUp(self):
        super().setUp()
        self.tmp = pack_home(self)
        from sd_dashboard.v2 import plugins

        self.plugins = plugins
        self.root = str(pack_library().parent / "plugins" / "messages")
        self.addCleanup(plugins.install, [])
        plugins.install()

    def read(self):
        """Settings' read, its plugin lists without the other built-ins."""
        status, _, body = self.request("/api/settings", headers={"Cookie": self.cookie})
        self.assertEqual(status, 200)
        doc = json.loads(body)
        others = set(map(str, pack_module("sd_main_plugin").shipped().values())) - {self.root}
        return {**doc, **{key: [row for row in doc[key] if row["root"] not in others] for key in ("installed", "off", "restart")}}

    def statuses(self):
        return [self.request(path, headers={"Cookie": self.cookie})[0] for path in ("/messages", "/api/messages", "/ui/messages/messages.js")]

    def verb(self, verb):
        status, _, answer = self.post("/api/settings/plugins", {"verb": verb, "name": self.root})
        self.assertEqual(status, 200, answer)

    def test_messages_off_answers_404_and_leaves_the_sections_and_on_brings_it_back(self):
        def listed():
            body = self.request("/ui/sections.js", headers={"Cookie": self.cookie})[2]
            pages = json.loads(re.findall(r"^window\.SHELL_PAGES = (.*);$", body, re.M)[0])
            return "Messages" in pages, '"Messages"' in body

        self.assertEqual((self.statuses(), listed()), ([200, 200, 200], (True, True)))
        self.verb("remove")
        self.assertEqual(self.statuses(), [200, 200, 200], "the dashboard reads plugins once, at its start")
        self.plugins.install()
        self.assertEqual((self.statuses(), listed()), ([404, 404, 404], (False, False)))
        self.verb("add")
        self.plugins.install()
        self.assertEqual((self.statuses(), listed()), ([200, 200, 200], (True, True)))

    def test_a_built_in_turned_off_waits_for_a_restart(self):
        doc = self.read()
        self.assertEqual([(p["prefix"], p["name"], p["builtin"], p["loaded"], p["skipped"]) for p in doc["installed"]], [("messages", "Messages", True, True, "")])
        self.assertEqual((doc["off"], doc["restart"]), ([], []))
        self.verb("remove")
        doc = self.read()
        self.assertEqual((doc["installed"], doc["restart"]), ([], [{"name": "messages", "root": self.root, "change": "removed"}]))
        self.assertEqual([(p["prefix"], p["off"], p["why"], p["loaded"]) for p in doc["off"]], [("messages", True, "", True)])
        self.plugins.install()
        self.assertEqual((self.read()["restart"], self.read()["off"][0]["loaded"]), ([], False))
        self.verb("add")
        self.assertEqual(self.read()["restart"], [{"name": "messages", "root": self.root, "change": "added"}])

    def test_the_packs_own_new_commit_is_no_plugin_update(self):
        with mock.patch.object(pack_module("sd_main_plugin"), "checkout_of") as commit:
            self.assertEqual(self.read()["restart"], [])
        commit.assert_not_called()
        self.assertIn("messages, built in", health_screen._plugin_rows(self.plugins.LOADED, [])[0])

    def test_an_installed_plugin_with_the_prefix_keeps_it_and_the_built_in_says_who_holds_it(self):
        self.verb("remove")
        mine = self.tmp / "mine"
        mine.mkdir()
        (mine / "sd-plugin.json").write_text(json.dumps({"prefix": "messages", "interface": 2}), encoding="utf-8")
        real_sd("plugin", "add", str(mine))
        status, _, answer = self.post("/api/settings/plugins", {"verb": "add", "name": self.root})
        self.assertEqual(status, 400, answer)
        self.assertIn(str(mine), answer["error"])
        doc = self.read()
        self.assertEqual([p["root"] for p in doc["installed"]], [str(mine)])
        self.assertEqual([p["why"] for p in doc["off"]], [f"Not installable: prefix messages is held by {mine}"])

    def test_its_settings_stay_when_it_is_off_and_its_lists_are_its_own(self):
        rows = {row["key"]: row for row in self.read()["dashboard"]}
        self.assertEqual({rows[key]["plugin"] for key in ("dashboard.message_watchers", "dashboard.operator_mentions")}, {"slack"})
        writes.set_setting(self.connection, "dashboard.message_watchers", "proj-example-watch\n")
        self.connection.commit()
        self.verb("remove")
        self.plugins.install()
        self.assertEqual(writes.read_settings(self.connection, ["dashboard.message_watchers"]), {"dashboard.message_watchers": "proj-example-watch\n"})


def git(folder, *args) -> str:
    done = subprocess.run(["git", "-C", str(folder), "-c", "user.name=t", "-c", "user.email=t@example.test", "-c", "commit.gpgsign=false",
                           "-c", "tag.gpgsign=false", *args], capture_output=True, text=True, check=False)
    if done.returncode:
        raise AssertionError(done.stderr)
    return done.stdout.strip()


def plugin_verb(payload: dict):
    """A plugin verb as the server runs it: the request is checked, then its work runs with the write connection."""
    work = settings_screen.request_plugins(payload)
    if not callable(work):
        raise AssertionError(f"request_plugins gave no work: {work!r}")
    return work(None)


class TheInstallGateRead(unittest.TestCase):
    """sd:15772: `/api/settings/plugins/preview` says what Install or Update would bring in before it runs: the commit, the
    commits and files that change, which of them run, what the manifest declares, and the versions that may be picked.
    Against a real upstream and its clone under a temporary home; no test reaches a network."""

    MANIFEST = {"prefix": "dm", "interface": 2, "description": "A demo page.", "config": {"greeting": {"description": "What it says."}},
                "kinds": {"note": {}}, "dashboard": {"pages": "pages"},
                "channels": [{"send": ["bin/demo", "send"]}]}

    def setUp(self):
        self.tmp = pack_home(self)
        self.enterContext(mock.patch.dict(os.environ, {"XDG_DATA_HOME": str(self.tmp / "data")}))
        self.upstream = self.tmp / "upstream"
        (self.upstream / "pages").mkdir(parents=True)
        git(self.upstream, "init", "-q", "-b", "main")
        (self.upstream / "sd-plugin.json").write_text(json.dumps(self.MANIFEST), encoding="utf-8")
        (self.upstream / "pages" / "demo.py").write_text("PAGE = 1\n", encoding="utf-8")
        git(self.upstream, "add", "-A")
        git(self.upstream, "commit", "-q", "-m", "First")
        git(self.upstream, "tag", "v1.0.0")
        self.first = git(self.upstream, "rev-parse", "HEAD")
        self.clone = self.tmp / "clone"
        subprocess.run(["git", "clone", "-q", str(self.upstream), str(self.clone)], check=True, capture_output=True)
        self.top = git(self.clone, "rev-parse", "--show-toplevel")

    def move_upstream(self):
        """A second commit upstream, fetched into the clone: one page changed, one script and one document added."""
        (self.upstream / "bin").mkdir()
        (self.upstream / "bin" / "demo").write_text("#!/bin/sh\n", encoding="utf-8")
        (self.upstream / "pages" / "demo.py").write_text("PAGE = 2\n", encoding="utf-8")
        (self.upstream / "README.md").write_text("Demo.\n", encoding="utf-8")
        git(self.upstream, "add", "-A")
        git(self.upstream, "commit", "-q", "-m", "Second")
        git(self.clone, "fetch", "-q", "--tags")
        return git(self.upstream, "rev-parse", "HEAD")

    def preview(self, verb, name=None, **more):
        return settings_screen.preview({"verb": [verb], "name": [str(name or self.clone)], **{key: [value] for key, value in more.items()}})

    def test_an_update_names_the_commits_and_files_that_come_in_and_which_of_them_run(self):
        second = self.move_upstream()
        found = self.preview("update")
        self.assertEqual((found["verb"], found["name"], found["checkout"], found["why"]), ("update", str(self.clone), self.top, ""))
        self.assertEqual((found["from"], found["to"]), (self.first, second))
        self.assertEqual(found["commits"], [f"{second[:7]} Second"])
        self.assertEqual((found["more"], found["back"], found["dirty"]), (0, 0, False))
        # The files that run on this machine come first: a script under bin/, the pages' code; a document does not run.
        self.assertEqual(found["files"], [{"change": "A", "path": "bin/demo", "runs": True}, {"change": "M", "path": "pages/demo.py", "runs": True},
                                          {"change": "A", "path": "README.md", "runs": False}])
        self.assertEqual((found["files_total"], found["runs"]), (3, 2))
        json.dumps(found)  # the page reads it as JSON

    def test_a_path_that_is_not_ascii_is_read_whole_and_counted_as_code(self):
        """Lead review (sd:15862): git quotes a path that is not ASCII. The closing quote stayed on the path, the
        extension check failed, and the preview said a new page's code did not run."""
        (self.upstream / "pages" / "caf\u00e9.py").write_text("PAGE = 3\n", encoding="utf-8")
        git(self.upstream, "mv", "pages/demo.py", "pages/shown.py")
        git(self.upstream, "add", "-A")
        git(self.upstream, "commit", "-q", "-m", "Second")
        git(self.clone, "fetch", "-q", "--tags")
        found = self.preview("update")
        # A rename is its two paths; the one that comes in is shown.
        self.assertEqual([(f["change"], f["path"], f["runs"]) for f in found["files"]],
                         [("A", "pages/caf\u00e9.py", True), ("R", "pages/shown.py", True)])
        self.assertEqual((found["files_total"], found["runs"]), (2, 2))
        # A picked version's install reads the pages' code from the commit: the same quoting.
        declared = settings_screen._declares_at(self.top, found["to"], Path("."))
        self.assertEqual(declared["code"], ["pages/caf\u00e9.py", "pages/shown.py"])

    def test_an_update_names_what_the_commit_it_moves_to_declares(self):
        """Lead review (sd:15862): the preview filled `declares` for Install only. An Update to a commit whose manifest
        adds a channel showed no command, and the pack then runs that channel's `send` with each notice."""
        channels = [*self.MANIFEST["channels"], {"send": ["bin/demo", "page", "--loud"]}]
        (self.upstream / "sd-plugin.json").write_text(json.dumps({**self.MANIFEST, "channels": channels}), encoding="utf-8")
        git(self.upstream, "add", "-A")
        git(self.upstream, "commit", "-q", "-m", "Second")
        git(self.clone, "fetch", "-q", "--tags")
        found = self.preview("update")
        self.assertEqual((found["from"], found["why"]), (self.first, ""))
        self.assertEqual(found["declares"].get("commands"), ["bin/demo send", "bin/demo page --loud"])
        self.assertEqual(found["declares"].get("code"), ["pages/demo.py"])
        # At the commit the folder is at, nothing moves and the folder itself is read, as an Install reads it.
        self.assertEqual(self.preview("update", commit=self.first)["declares"].get("commands"), ["bin/demo send"])

    def test_a_manifest_that_is_a_link_or_not_json_stops_the_question(self):
        """Lead review (sd:15862): a commit can make `sd-plugin.json` a link to a file that holds a new command. The
        preview read the link's own text, found no JSON and showed no command; the install follows the link and the
        pack runs the command. A manifest the preview cannot read is a reason not to ask, never an empty answer."""
        why = (" is a link, is missing or is not a JSON object, so the commands it would run cannot be shown. Read it, then "
               "use `sd plugin add` or `sd plugin update` in a terminal.")
        loud = {**self.MANIFEST, "channels": [{"send": ["bin/demo", "page", "--loud"]}]}
        (self.upstream / "plugin.json").write_text(json.dumps(loud), encoding="utf-8")
        (self.upstream / "sd-plugin.json").unlink()
        os.symlink("plugin.json", self.upstream / "sd-plugin.json")
        git(self.upstream, "add", "-A")
        git(self.upstream, "commit", "-q", "-m", "Second")
        git(self.clone, "fetch", "-q", "--tags")
        second = git(self.upstream, "rev-parse", "HEAD")
        found = self.preview("update")
        self.assertEqual((found["to"], found["why"], found["declares"]),
                         (second, f"sd-plugin.json of this plugin, or of one that moves with it, at {second[:12]}{why}", {}))
        # Text that is no JSON at the commit is the same hole.
        (self.upstream / "sd-plugin.json").unlink()
        (self.upstream / "sd-plugin.json").write_text("{not json", encoding="utf-8")
        git(self.upstream, "add", "-A")
        git(self.upstream, "commit", "-q", "-m", "Third")
        git(self.clone, "fetch", "-q", "--tags")
        third = git(self.upstream, "rev-parse", "HEAD")
        self.assertEqual(self.preview("update")["why"], f"sd-plugin.json of this plugin, or of one that moves with it, at {third[:12]}{why}")
        # A link on disk, where no commit moves: an Install reads the folder, and the folder's manifest is a link.
        (self.clone / "plugin.json").write_text(json.dumps(loud), encoding="utf-8")
        (self.clone / "sd-plugin.json").unlink()
        os.symlink("plugin.json", self.clone / "sd-plugin.json")
        found = self.preview("add", commit=self.first)
        self.assertEqual((found["why"], found["declares"]), (f"sd-plugin.json of this plugin, or of one that moves with it, in its folder{why}", {}))

    def test_a_pages_folder_that_is_a_link_inside_the_plugin_names_the_code_it_points_to(self):
        """sd:15933: `git ls-tree` lists a link and not what is behind it. The question said the plugin adds no dashboard
        code, while the pack takes a link that stays inside the plugin and the dashboard imports its folder."""
        (self.upstream / "src" / "ui" / "static").mkdir(parents=True)
        (self.upstream / "src" / "ui" / "linked.py").write_text("PAGE = 2\n", encoding="utf-8")
        (self.upstream / "src" / "ui" / "static" / "linked.js").write_text("1;\n", encoding="utf-8")
        os.symlink("src/ui", self.upstream / "shown")
        (self.upstream / "sd-plugin.json").write_text(json.dumps({**self.MANIFEST, "dashboard": {"pages": "shown/"}}), encoding="utf-8")
        git(self.upstream, "add", "-A")
        git(self.upstream, "commit", "-q", "-m", "Second")
        git(self.clone, "fetch", "-q", "--tags")
        code = ["shown/linked.py", "shown/static/linked.js"]
        found = self.preview("update")["declares"]
        self.assertEqual((found["code"], found["code_total"]), (code, 2))
        # The folder on disk, once it is there, says the same.
        git(self.clone, "merge", "-q", "--ff-only", "origin/main")
        self.assertEqual(self.preview("add")["declares"]["code"], code)

    def test_a_link_git_does_not_read_stops_the_question(self):
        """Review of the batch 3 branch (sd:15933): a link whose target git did not give was passed over, and the list
        named the files of the folder above it."""
        os.symlink("pages", self.upstream / "shown")
        real = settings_screen._git
        with mock.patch.object(settings_screen, "_git", lambda *a, **k: subprocess.CompletedProcess(a, 128, "", "") if a[:2] == ("cat-file", "blob") else real(*a, **k)):
            moved, _ = self.at_a_commit_and_on_disk("shown")
        self.assertEqual((moved["declares"], "git did not read the link 'shown'" in moved["why"]), ({}, True), moved["why"])

    def at_a_commit_and_on_disk(self, pages, plugin="", **dashboard):
        """The question on a plugin whose manifest names `pages`: read from the commit an Update moves to, then in its folder."""
        folder = self.upstream / plugin
        folder.mkdir(exist_ok=True)
        (folder / "sd-plugin.json").write_text(json.dumps({**self.MANIFEST, "dashboard": {"pages": pages, **dashboard}}), encoding="utf-8")
        git(self.upstream, "add", "-A")
        git(self.upstream, "commit", "-q", "--allow-empty", "-m", "Next")
        git(self.clone, "reset", "-q", "--hard", self.first)
        git(self.clone, "fetch", "-q", "--tags")
        (self.clone / plugin).mkdir(exist_ok=True)
        moved = self.preview("update", self.clone / plugin)
        git(self.clone, "merge", "-q", "--ff-only", "origin/main")
        return moved, self.preview("add", self.clone / plugin)

    def accepted(self, pages, plugin=""):
        """Whether the pack's own manifest check takes the folder, on the clone as it stands."""
        manifest = pack_module("sd_main_manifest")
        try:
            return manifest.validate_pages({"dashboard": {"pages": pages}}, self.clone / plugin) is not None
        except pack_module("sd_main_base").Refusal:
            return False

    def test_the_question_names_the_code_for_every_pages_value_the_manifest_check_takes(self):
        """Review of the batch 3 branch (sd:15933): `"pages": "."` passes the check, and git answers `missing` for
        `<commit>:.` and `dangling` for a link through a `.`: the question said the plugin adds no dashboard code."""
        for plugin in ("", "inner"):
            folder = self.upstream / plugin
            (folder / "pages").mkdir(parents=True, exist_ok=True)
            (folder / "pages" / "demo.py").write_text("PAGE = 1\n", encoding="utf-8")
            (folder / "top.py").write_text("PAGE = 1\n", encoding="utf-8")
            for link, target in (("whole", "."), ("dotted", "./pages/"), ("chain", "dotted"), ("back", f"../{plugin}/pages" if plugin else "pages/../pages")):
                os.symlink(target, folder / link)
        links = ["back", "chain", "dotted", "whole"]
        whole = ["pages/demo.py", "top.py", *(f"{link} (a link, not followed)" for link in links)]
        deep = [f"inner/{one}" for one in whole]
        for plugin in ("", "inner"):
            here = whole if plugin else whole + deep
            for pages, code in ((".", here), ("./", here), ("./.", here), ("whole", [f"whole/{one}" for one in here]),
                                *((value, ["pages/demo.py"]) for value in ("pages", "pages/", "./pages", "pages/.", ".//pages//")),
                                ("dotted", ["dotted/demo.py"]), ("chain", ["chain/demo.py"]), ("back", ["back/demo.py"]),
                                ("whole/pages", ["whole/pages/demo.py"])):
                with self.subTest(plugin=plugin, pages=pages):
                    moved, there = self.at_a_commit_and_on_disk(pages, plugin)
                    self.assertTrue(self.accepted(pages, plugin))
                    for found in (moved, there):
                        self.assertEqual((found["why"], found["declares"].get("code"), found["declares"].get("code_total")), ("", sorted(code), len(code)))

    def test_a_pages_folder_that_does_not_read_stops_the_question(self):
        """Review of the batch 3 branch (sd:15933): a folder the preview could not read had an empty code list, which
        the question says as `It adds no dashboard code.` A reason leaves nothing to press Install on."""
        (self.upstream / "notes.md").write_text("Notes.\n", encoding="utf-8")
        for link, target in (("loop", "loop"), ("gone", "nowhere"), ("out", "../.."), ("away", str(self.tmp))):
            os.symlink(target, self.upstream / link)
        for pages in ("missing", "notes.md", "loop", "gone", "out", "away", "pages/../pages", "..", "/", "", " ", None, 7):
            with self.subTest(pages=pages):
                moved, there = self.at_a_commit_and_on_disk(pages)
                self.assertFalse(self.accepted(pages))
                for found, at in ((moved, f"at {moved['to'][:12]}"), (there, "in its folder")):
                    self.assertEqual(found["declares"], {})
                    self.assertTrue(found["why"].startswith(
                        f"The dashboard.pages folder of this plugin, or of one that moves with it, could not be read {at}: "), found["why"])
        # A plugin in a folder of the checkout: a link to a folder beside it leaves the plugin.
        (self.upstream / "inner").mkdir()
        os.symlink("../pages", self.upstream / "inner" / "beside")
        for found in self.at_a_commit_and_on_disk("beside", "inner"):
            self.assertEqual((found["declares"], "'beside' leads outside the plugin" in found["why"]), ({}, True))
        self.assertFalse(self.accepted("beside", "inner"))
        # A folder that opens for no one is one the walk cannot read, not an empty one.
        self.at_a_commit_and_on_disk("pages")
        (self.clone / "pages").chmod(0)
        self.addCleanup((self.clone / "pages").chmod, 0o755)
        found = self.preview("add")
        self.assertEqual((found["declares"], "could not be read in its folder: " in found["why"]), ({}, True))

    def test_a_link_inside_the_pages_folder_is_named(self):
        """`pages.collect` imports a package folder that is a link; its files sit elsewhere, so the link is what is named."""
        (self.upstream / "src").mkdir()
        (self.upstream / "src" / "__init__.py").write_text("PAGE = 1\n", encoding="utf-8")
        os.symlink("../src", self.upstream / "pages" / "more")
        for found in self.at_a_commit_and_on_disk("pages"):
            self.assertEqual(found["declares"]["code"], ["pages/demo.py", "pages/more (a link, not followed)"])

    def test_compiled_code_python_would_import_is_named(self):
        """sd:16010: the list named .py and .js files only, and Python imports a tracked .pyc or extension module too, or
        runs a tracked `__pycache__` file in place of its source. A cache this machine wrote is not the plugin's."""
        pages = self.upstream / "pages"
        (pages / "__pycache__").mkdir()
        names = ["__pycache__/demo.cpython-315.pyc", "demo.py", *(f"native{suffix}" for suffix in EXTENSION_SUFFIXES),
                 "old.pyc", "windows.pyd"]
        for name in {*names, "notes.md"} - {"demo.py"}:
            (pages / name).write_bytes(b"\0")
        git(self.upstream, "add", "-f", "pages")
        (self.clone / "pages" / "__pycache__").mkdir()
        (self.clone / "pages" / "__pycache__" / "mine.cpython-315.pyc").write_bytes(b"\0")
        code = sorted(f"pages/{name}" for name in names)
        moved, there = self.at_a_commit_and_on_disk("pages")
        self.assertEqual((moved["declares"]["code"], there["declares"]["code"]), (code, code))
        # The files an Update brings in say the same of each.
        self.assertEqual({f["path"] for f in moved["files"] if f["runs"]}, {*code} - {"pages/demo.py"})

    def test_a_sibling_whose_pages_folder_is_the_root_or_does_not_read_is_asked_the_same_way(self):
        """The move takes a registered sibling along, and its pages run as the picked plugin's do."""
        for folder in ("alpha", "beta"):
            (self.upstream / folder).mkdir()
            (self.upstream / folder / "page.py").write_text("PAGE = 1\n", encoding="utf-8")
            (self.upstream / folder / "sd-plugin.json").write_text(json.dumps({"prefix": folder[:1] * 2, "interface": 2}), encoding="utf-8")
        git(self.upstream, "add", "-A")
        git(self.upstream, "commit", "-q", "-m", "Two")
        git(self.clone, "pull", "-q", "--ff-only")
        entries = [{"root": str(self.clone / folder), "checkout": self.top, "prefix": folder[:1] * 2} for folder in ("alpha", "beta")]
        for pages, code in ((".", ["bb: page.py"]), ("nowhere", None)):
            with self.subTest(pages=pages), mock.patch.object(settings_screen, "_entries", return_value=entries):
                (self.upstream / "beta" / "sd-plugin.json").write_text(json.dumps({"prefix": "bb", "interface": 2, "dashboard": {"pages": pages}}), encoding="utf-8")
                git(self.upstream, "commit", "-q", "-a", "-m", "Next")
                git(self.clone, "fetch", "-q")
                found = self.preview("update", self.clone / "alpha")
                self.assertEqual((found["moves"], found["declares"].get("code"), "could not be read at" in found["why"]), (["bb"], code, code is None))

    def test_the_versions_are_latest_then_the_tags_and_latest_follows(self):
        second = self.move_upstream()
        git(self.upstream, "tag", "-a", "v1.1.0", "-m", "v1.1.0")
        git(self.clone, "fetch", "-q", "--tags")
        found = self.preview("update")
        self.assertEqual(found["versions"], [{"label": "Latest", "commit": second, "follow": True},
                                             {"label": "v1.1.0", "commit": second, "follow": False},
                                             {"label": "v1.0.0", "commit": self.first, "follow": False}])
        # The clone is on origin's default branch, tracking it: it follows Latest. It is the operator's own, not one the page cloned.
        self.assertEqual((found["following"], found["managed"]), (True, False))
        git(self.clone, "checkout", "-q", "--detach")
        self.assertIs(self.preview("update")["following"], False)

    def test_a_picked_commit_is_the_one_compared_and_one_the_checkout_lacks_says_so(self):
        self.move_upstream()
        git(self.clone, "merge", "-q", "--ff-only", "origin/main")
        back = self.preview("update", commit=self.first)
        self.assertEqual((back["to"], back["commits"], back["back"]), (self.first, [], 1))
        missing = self.preview("update", commit="f" * 40)
        self.assertEqual(missing["why"], "This checkout holds no commit ffffffffffff.")

    def test_an_install_from_your_own_folder_stands_as_it_is_and_says_what_it_declares(self):
        found = self.preview("add")
        self.assertEqual((found["from"], found["to"], found["versions"], found["why"]), (self.first, self.first, [], ""))
        self.assertEqual(found["declares"], {"code": ["pages/demo.py"], "code_total": 1, "commands": ["bin/demo send"],
                                             "skills": [], "agents": [], "bin": [], "config": ["greeting"], "kinds": ["note"]})
        (self.clone / "pages" / "demo.py").write_text("PAGE = 3\n", encoding="utf-8")
        self.assertIs(self.preview("add")["dirty"], True)
        second = self.move_upstream()
        self.assertEqual(self.preview("add", commit=second)["why"],
                         "This folder is your own checkout, so it installs as it stands: move it yourself to install another version.")

    def test_the_preview_names_the_skills_agents_and_commands_the_next_install_brings(self):
        """sd:15862: `sd_install.py --user` copies a plugin's skills and agents for the operator's agents and links its `bin`
        on PATH, so the gate names them: a plugin with no page is not one that brings nothing, and a changed skill runs."""
        for path, text in (("skills/demo-review/SKILL.md", "Review.\n"), ("agents/demo-reader.md", "Read.\n"), ("bin/demo", "#!/bin/sh\n")):
            (self.upstream / path).parent.mkdir(parents=True, exist_ok=True)
            (self.upstream / path).write_text(text, encoding="utf-8")
        (self.upstream / "sd-plugin.json").write_text(json.dumps({
            "prefix": "dm", "interface": 2, "skills": ["demo-review"], "agents": ["demo-reader"], "bin": ["demo"]}), encoding="utf-8")
        git(self.upstream, "add", "-A")
        git(self.upstream, "commit", "-q", "-m", "Second")
        git(self.clone, "fetch", "-q")
        update = self.preview("update")
        self.assertEqual([(f["path"], f["runs"]) for f in update["files"]], [
            ("agents/demo-reader.md", True), ("bin/demo", True), ("sd-plugin.json", True), ("skills/demo-review/SKILL.md", True)])
        git(self.clone, "merge", "-q", "--ff-only", "origin/main")
        declares = self.preview("add")["declares"]
        self.assertEqual((declares["skills"], declares["agents"], declares["bin"]), (["demo-review"], ["demo-reader"], ["demo"]))
        # A version not checked out reads the same from its commit.
        git(self.clone, "checkout", "-q", "--detach", self.first)
        at = settings_screen._declares_at(self.top, git(self.upstream, "rev-parse", "HEAD"), Path("."))
        self.assertEqual((at["skills"], at["agents"], at["bin"]), (["demo-review"], ["demo-reader"], ["demo"]))

    def test_a_channel_whose_send_is_no_list_of_strings_is_a_line_that_says_so(self):
        """Lead review (sd:15862): `"channels": [{"send": 42}]` passes the offer, and the preview raised `TypeError`
        where the operator reads what the plugin would run."""
        loose = self.tmp / "loose"
        loose.mkdir()
        channels = [{"send": 42}, {"send": ["bin/ex", 7]}, {"send": ["bin/ex", "send"]}, {}]
        (loose / "sd-plugin.json").write_text(json.dumps({"prefix": "ex", "interface": 2, "channels": channels}), encoding="utf-8")
        problem = "no command: its send is not a list of strings"
        self.assertEqual(self.preview("add", loose)["declares"]["commands"], [problem, problem, "bin/ex send", ""])

    def test_a_folder_outside_git_installs_with_a_note_and_has_nothing_to_update(self):
        plain = self.tmp / "plain"
        plain.mkdir()
        (plain / "sd-plugin.json").write_text(json.dumps({"prefix": "pl", "interface": 2}), encoding="utf-8")
        with mock.patch.object(settings_screen, "_head", return_value=(None, None)):  # the temporary folder may sit inside a checkout
            add, update = self.preview("add", plain), self.preview("update", plain)
        self.assertEqual((add["from"], add["to"], add["why"]), (None, None, ""))
        self.assertEqual(add["note"], "This folder is not under git, so no commit pins what you install.")
        self.assertEqual(add["declares"], {"code": [], "code_total": 0, "commands": [], "skills": [], "agents": [], "bin": [],
                                           "config": [], "kinds": []})
        self.assertEqual(update["why"], f"{plain} is not in a git checkout, so it has nothing to update.")

    def test_a_latest_whose_manifest_does_not_read_still_names_the_versions(self):
        """sd:15933: the refusal carries the versions, and each tag's own preview reads, so one of them can be picked."""
        (self.upstream / "sd-plugin.json").unlink()
        git(self.upstream, "commit", "-q", "-am", "Second")
        latest = git(self.upstream, "rev-parse", "HEAD")
        git(self.clone, "fetch", "-q")
        found = self.preview("update")
        self.assertIn(f"at {latest[:12]} is a link, is missing", found["why"])
        self.assertEqual([(v["label"], v["commit"]) for v in found["versions"]], [("Latest", latest), ("v1.0.0", self.first)])
        self.assertEqual(self.preview("update", commit=self.first)["why"], "")

    def test_a_checkout_with_no_upstream_and_no_pick_has_nothing_to_update_to(self):
        git(self.clone, "checkout", "-q", "--detach")
        git(self.clone, "remote", "remove", "origin")
        self.assertEqual(self.preview("update")["why"], "Its checkout names no default branch on origin, so there is no Latest to move to.")

    def test_git_that_does_not_answer_is_a_reason_not_an_empty_preview(self):
        real = settings_screen._git

        def slow(*args, **kwargs):
            if args[0] == "status":
                raise subprocess.TimeoutExpired(["git", *args], 20)
            return real(*args, **kwargs)

        with mock.patch.object(settings_screen, "_git", slow):
            self.assertEqual(self.preview("update")["why"], "git did not answer: TimeoutExpired")

    def test_git_that_does_not_answer_for_the_commit_refuses_the_preview_and_the_install(self):
        """Outside review (sd:15862): a HEAD read that timed out or did not start read as a folder outside git. The
        preview said "not under git" and Install then ran with no commit: the install gate was skipped."""
        reads = {"preview": lambda: self.preview("add"),
                 "install": lambda: plugin_verb({"verb": "add", "name": str(self.clone)}),
                 "install at the commit": lambda: plugin_verb({"verb": "add", "name": str(self.clone), "commit": self.first})}
        for fault in (subprocess.TimeoutExpired(["git"], 20), FileNotFoundError("git")):
            for name, read in reads.items():
                with self.subTest(fault=type(fault).__name__, read=name), mock.patch.object(settings_screen, "_git", side_effect=fault), \
                        mock.patch.object(settings_screen, "_verb", return_value="sd plugin add ran"):
                    with self.assertRaises(ValueError) as said:
                        self.fail(f"not refused: {read()!r}"[:120])
                    self.assertEqual(str(said.exception), f"git did not answer for {self.clone}: read it again")

    def test_another_verb_a_name_that_is_no_folder_or_a_commit_that_is_no_id_is_refused(self):
        for parameters in ({"verb": ["remove"], "name": [str(self.clone)]}, {"verb": ["add"], "name": ["relative/demo"]},
                           {"verb": ["add"]}, {"name": [str(self.clone)]}, {"verb": ["update"], "name": [str(self.clone)], "commit": ["main"]},
                           {"verb": ["update"], "name": [str(self.clone)], "commit": ["A" * 40]}, {"verb": ["add"], "name": ["/" + "x" * 4096]}):
            with self.subTest(parameters=parameters), self.assertRaises(ValueError) as said:
                settings_screen.preview(parameters)
            self.assertIn("?verb=add|update&name=", str(said.exception))

    def test_an_install_at_another_commit_than_the_folders_is_refused_before_sd_runs(self):
        """The gate: the verb runs at the commit the preview showed. Your own folder that moved since is read again."""
        with mock.patch.object(settings_screen, "_verb", side_effect=AssertionError("sd must not run")):
            for payload in ({"verb": "add", "name": str(self.clone), "commit": "f" * 40}, {"verb": "add", "name": str(self.clone)},
                            {"verb": "add", "name": str(self.clone), "commit": "main"}):
                with self.subTest(payload=payload), self.assertRaises(ValueError) as said:
                    settings_screen.request_plugins(payload)
                self.assertEqual(str(said.exception), "Not installed: the folder is not at the commit the preview named. Read the preview again.")
        with mock.patch.object(settings_screen, "_verb", return_value={"said": []}) as ran:
            plugin_verb({"verb": "add", "name": str(self.clone), "commit": self.first})
            plugin_verb({"verb": "update", "name": str(self.clone), "commit": self.first})
        self.assertEqual([call.args for call in ran.call_args_list], [("add", str(self.clone)), ("update", str(self.clone), "--commit", self.first)])

    def test_an_update_that_follows_latest_runs_only_while_latest_is_the_commit_shown(self):
        second = self.move_upstream()
        with mock.patch.object(settings_screen, "_verb", return_value={"said": []}) as ran:
            plugin_verb({"verb": "update", "name": str(self.clone), "commit": second, "follow": True})
            with self.assertRaises(ValueError) as said:
                plugin_verb({"verb": "update", "name": str(self.clone), "commit": self.first, "follow": True})
            self.assertEqual(str(said.exception), "Not updated: the repository moved since you read the preview. Read it again.")
            # Your own checkout off the default branch is left to you: Latest refuses, a version pins.
            git(self.clone, "checkout", "-q", "--detach")
            with self.assertRaises(ValueError) as said:
                plugin_verb({"verb": "update", "name": str(self.clone), "commit": second, "follow": True})
            self.assertIn("is your own checkout and is not on origin's default branch", str(said.exception))
        # sd:15862: at the commit shown. A plain `sd plugin update` fetches and moves to whatever is newest by then.
        self.assertEqual([call.args for call in ran.call_args_list], [("update", str(self.clone), "--commit", second)])


class TheInstallGateRun(unittest.TestCase):
    """sd:15862: the verb runs at the commit the preview showed, and a refused Install or Update leaves the clone where it
    was. The real `sd plugin` verbs, against an upstream that holds two plugins, alpha and beta, and its clone under a
    temporary home; no test reaches a network."""

    def setUp(self):
        self.tmp = pack_home(self)
        built_ins_off()
        self.enterContext(mock.patch.dict(os.environ, {"XDG_DATA_HOME": str(self.tmp / "data")}))
        self.upstream = self.tmp / "upstream"
        self.upstream.mkdir()
        git(self.upstream, "init", "-q", "-b", "main")
        self.first = self.commit("First", **{"alpha/sd-plugin.json": json.dumps({"prefix": "aa", "interface": 2}),
                                             "beta/sd-plugin.json": json.dumps({"prefix": "bb", "interface": 2})})

    def commit(self, message, **files):
        """One commit upstream that writes `files`; answers its id."""
        for path, text in files.items():
            (self.upstream / path).parent.mkdir(parents=True, exist_ok=True)
            (self.upstream / path).write_text(text, encoding="utf-8")
        git(self.upstream, "add", "-A")
        git(self.upstream, "commit", "-q", "-m", message)
        return git(self.upstream, "rev-parse", "HEAD")

    def clone(self, *, managed=False):
        """A clone with alpha registered: the operator's own, or one under the folder the dashboard clones into."""
        target = settings_screen.clones_folder() / "example-plugins" if managed else self.tmp / "clone"
        target.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "clone", "-q", str(self.upstream), str(target)], check=True, capture_output=True)
        real_sd("plugin", "add", str(target / "alpha"))
        return target

    def where(self, clone):
        """The clone's commit and the branch it is on, "" when detached."""
        on = subprocess.run(["git", "-C", str(clone), "symbolic-ref", "-q", "--short", "HEAD"], capture_output=True, text=True)
        return git(clone, "rev-parse", "HEAD"), on.stdout.strip()

    def test_an_update_on_latest_stops_at_the_commit_shown_when_upstream_moved_since(self):
        clone = self.clone()
        second = self.commit("Second", **{"alpha/README.md": "Two.\n"})
        git(clone, "fetch", "-q")  # what the preview read
        self.commit("Third", **{"alpha/README.md": "Three.\n"})  # pushed after the operator read the preview
        said = plugin_verb({"verb": "update", "name": str(clone / "alpha"), "commit": second, "follow": True})
        self.assertEqual(self.where(clone), (second, "main"))
        self.assertEqual(git(clone, "rev-parse", "--abbrev-ref", "@{upstream}"), "origin/main")  # it still follows Latest
        self.assertEqual(said["said"][-1], "following Latest")

    def test_an_update_on_latest_refuses_a_branch_that_does_not_fast_forward_to_the_commit_shown(self):
        clone = self.clone()
        second = self.commit("Second", **{"alpha/README.md": "Two.\n"})
        git(clone, "fetch", "-q")
        (clone / "alpha" / "NOTES.md").write_text("Mine.\n", encoding="utf-8")
        git(clone, "add", "-A")
        git(clone, "commit", "-q", "-m", "Local work")
        mine = git(clone, "rev-parse", "HEAD")
        with self.assertRaises(ValueError) as said:
            plugin_verb({"verb": "update", "name": str(clone / "alpha"), "commit": second, "follow": True})
        self.assertEqual(str(said.exception), f"Not updated: main in {clone} does not fast-forward to {second[:12]}. Merge or "
                                              "reset it by hand, or pick a version.")
        self.assertEqual(self.where(clone), (mine, "main"))

    def test_a_refused_install_puts_the_clone_and_its_other_plugins_back_where_they_were(self):
        """Installing beta at a picked version moves the clone, and alpha with it, before `sd plugin add` reads beta."""
        clone = self.clone(managed=True)
        second = self.commit("Second", **{"alpha/README.md": "Two.\n", "beta/sd-plugin.json": json.dumps({"prefix": "bb", "interface": 2, "configg": {}})})
        git(clone, "fetch", "-q")
        with self.assertRaises(ValueError) as said:
            plugin_verb({"verb": "add", "name": str(clone / "beta"), "commit": second})
        self.assertEqual(self.where(clone), (self.first, "main"))
        self.assertIn("outside the closed vocabulary: configg", str(said.exception))
        self.assertTrue(str(said.exception).endswith(f". {clone} is back at {self.first[:12]}."), str(said.exception))
        # An Install that sd takes leaves the clone at the version picked, with both plugins registered.
        third = self.commit("Third", **{"beta/sd-plugin.json": json.dumps({"prefix": "bb", "interface": 2})})
        git(clone, "fetch", "-q")
        plugin_verb({"verb": "add", "name": str(clone / "beta"), "commit": third})
        self.assertEqual(self.where(clone), (third, ""))
        self.assertEqual(sorted(e["prefix"] for e in settings_screen._entries()), ["aa", "bb"])

    def test_a_refused_install_into_a_clone_with_no_plugin_yet_goes_back_too(self):
        target = settings_screen.clones_folder() / "example-fresh"
        target.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "clone", "-q", str(self.upstream), str(target)], check=True, capture_output=True)
        second = self.commit("Second", **{"beta/sd-plugin.json": json.dumps({"prefix": "sd", "interface": 2})})
        git(target, "fetch", "-q")
        with self.assertRaises(ValueError) as said:
            plugin_verb({"verb": "add", "name": str(target / "beta"), "commit": second})
        self.assertEqual(self.where(target), (self.first, "main"))
        self.assertIn("reserved by the backbone", str(said.exception))

    class Killed(BaseException):
        """The dashboard's process ends here: no `except` or answer of its own runs."""

    def stopped(self, at, payload):
        """Run a verb whose process ends as the step `at` starts, by the first word `_verb` or `_git` gets there."""
        verb, real = settings_screen._verb, settings_screen._git

        def end(step):
            def run(*args, **kwargs):
                if args[0] == at:
                    raise self.Killed()
                return step(*args, **kwargs)
            return run

        with mock.patch.object(settings_screen, "_verb", end(verb)), mock.patch.object(settings_screen, "_git", end(real)), \
                self.assertRaises(self.Killed):
            plugin_verb(payload)

    def test_an_install_stopped_after_the_move_goes_back_when_its_retry_is_refused(self):
        """sd:15894: the clone moves, then the plugin is registered. A process that ended between the two left the clone at
        the picked commit, and the retry took that commit for where the clone had been. The move names the way back in
        git's own log of HEAD."""
        clone, fresh = self.clone(managed=True), self.fresh(settings_screen.clones_folder() / "example  fresh")
        pinned = self.fresh(settings_screen.clones_folder() / "example-pinned")
        git(pinned, "checkout", "-q", "--detach")
        second = self.commit("Second", **{"alpha/README.md": "Two.\n", "beta/sd-plugin.json": json.dumps({"prefix": "bb", "interface": 2, "configg": {}})})
        for folder, on, follow in ((clone, "main", {}), (clone, "main", {"follow": True}), (fresh, "main", {}),
                                   (fresh, "main", {"follow": True}), (pinned, "", {"follow": True})):
            with self.subTest(folder=folder.name, follow=bool(follow)):
                git(folder, "fetch", "-q")
                install = {"verb": "add", "name": str(folder / "beta"), "commit": second, **follow}
                if follow:
                    self.stopped("branch", install)  # on the branch, before it tracks origin
                self.stopped("add", install)  # and the retry can end one step on
                self.assertEqual(self.where(folder), (second, "main" if follow else ""))
                with self.assertRaises(ValueError) as said:
                    plugin_verb(install)
                self.assertIn("outside the closed vocabulary: configg", str(said.exception))
                self.assertTrue(str(said.exception).endswith(f". {folder} is back at {self.first[:12]}."), str(said.exception))
                self.assertEqual(self.where(folder), (self.first, on))

    def test_an_install_that_ended_or_a_clone_moved_since_is_not_taken_back(self):
        """sd:15894, the other side: the way back is one stopped Install's. It is not used once that Install registered its
        plugin, once a newer move is in the log, or where the branch holds a commit made since."""
        clone = self.clone(managed=True)
        second = self.commit("Second", **{"gamma/sd-plugin.json": json.dumps({"prefix": "sd", "interface": 2})})
        git(clone, "fetch", "-q")
        beta, gamma = ({"verb": "add", "name": str(clone / name), "commit": second} for name in ("beta", "gamma"))

        def refused():
            with self.assertRaises(ValueError) as said:
                plugin_verb(gamma)
            self.assertIn("reserved by the backbone", str(said.exception))
            return self.where(clone)

        self.stopped("reflog", beta)  # registered, and the process ended before the log said so
        self.assertEqual(sorted(e["prefix"] for e in settings_screen._entries()), ["aa", "bb"])
        self.assertEqual(refused(), (second, ""))
        real_sd("plugin", "remove", str(clone / "beta"))
        git(clone, "checkout", "-q", "main")
        plugin_verb(beta)
        real_sd("plugin", "remove", str(clone / "beta"))  # an Install that ended, then a Remove: nothing was stopped
        self.assertEqual(refused(), (second, ""))
        git(clone, "checkout", "-q", "main")
        self.stopped("add", beta)
        git(clone, "checkout", "-q", "main")
        git(clone, "checkout", "-q", "--detach", second)  # moved by hand since
        self.assertEqual(refused(), (second, ""))
        git(clone, "checkout", "-q", "main")
        self.stopped("add", beta)
        mine = git(clone, "commit-tree", "-p", self.first, "-m", "Mine", "main^{tree}")
        git(clone, "branch", "-f", "main", mine)
        self.assertEqual((refused(), git(clone, "rev-parse", "main")), ((second, ""), mine))

    def test_the_question_names_what_a_sibling_the_move_takes_along_declares(self):
        """Lead review (sd:15929): a move takes every registered plugin of the checkout to the commit, and the
        question read the picked plugin's manifest only. A command the commit adds to a sibling was not in it, and
        the pack runs that command with each notice. A sibling's entry names the sibling."""
        clone = self.clone(managed=True)
        second = self.commit("Second", **{f"{folder}/sd-plugin.json": json.dumps({"prefix": prefix, "interface": 2, "channels": [{"send": [f"bin/{folder}", "notify"]}]})
                                          for folder, prefix in (("alpha", "aa"), ("beta", "bb"))})
        git(clone, "fetch", "-q")
        def ask(verb, folder, **more):
            return settings_screen.preview({"verb": [verb], "name": [str(clone / folder)], **more})

        shown = {}
        # Installing another version of beta moves alpha, which is registered, with it.
        found = ask("add", "beta", commit=[second])
        shown["add"] = (found["to"], found["moves"], found["declares"]["commands"])
        # With beta registered too, an update of alpha moves beta.
        real_sd("plugin", "add", str(clone / "beta"))
        found = ask("update", "alpha")
        shown["update"] = (found["to"], found["moves"], found["declares"]["commands"])
        self.assertEqual(shown, {"add": (second, ["aa"], ["bin/beta notify", "aa: bin/alpha notify"]),
                                 "update": (second, ["bb"], ["bin/alpha notify", "bb: bin/beta notify"])})
        # At the commit the checkout is at nothing moves, so no sibling is read: the folder's own manifest, as before.
        found = ask("update", "alpha", commit=[self.first])
        self.assertEqual((found["moves"], found["declares"]["commands"]), ([], []))

    def test_a_sibling_whose_manifest_is_a_link_at_the_commit_stops_the_question(self):
        """Lead review (sd:15862): the move takes the sibling to the commit too, and its linked manifest reads as no
        command just as the picked plugin's would."""
        clone = self.clone(managed=True)
        real_sd("plugin", "add", str(clone / "beta"))
        (self.upstream / "beta" / "plugin.json").write_text(json.dumps({"prefix": "bb", "interface": 2, "channels": [{"send": ["bin/beta", "notify"]}]}), encoding="utf-8")
        (self.upstream / "beta" / "sd-plugin.json").unlink()
        os.symlink("plugin.json", self.upstream / "beta" / "sd-plugin.json")
        second = self.commit("Second")
        git(clone, "fetch", "-q")
        def ask():
            return settings_screen.preview({"verb": ["update"], "name": [str(clone / "alpha")]})

        found = ask()
        self.assertEqual((found["to"], found["moves"], found["declares"]), (second, ["bb"], {}))
        self.assertTrue(found["why"].startswith(f"sd-plugin.json of this plugin, or of one that moves with it, at {second[:12]} is a link"), found["why"])

    def fresh(self, folder):
        """A clone of upstream with no plugin registered, on main."""
        folder.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "clone", "-q", str(self.upstream), str(folder)], check=True, capture_output=True)
        return folder

    def test_a_version_at_the_clone_s_commit_pins_a_clone_that_follows_latest(self):
        """Outside review (sd:15862): a tag at the clone's current commit took the plain add, HEAD had nowhere to move,
        and the clone stayed on main, where the nightly refresh moves it. The operator picked a pin."""
        fresh = self.fresh(settings_screen.clones_folder() / "example-fresh")
        plugin_verb({"verb": "add", "name": str(fresh / "beta"), "commit": self.first})
        self.assertEqual(self.where(fresh), (self.first, ""))
        self.assertEqual([e["prefix"] for e in settings_screen._entries()], ["bb"])

    def test_a_version_at_the_clone_s_commit_pins_a_clone_that_holds_a_plugin_too(self):
        clone = self.clone(managed=True)
        plugin_verb({"verb": "add", "name": str(clone / "beta"), "commit": self.first})
        self.assertEqual(self.where(clone), (self.first, ""))
        self.assertEqual(sorted(e["prefix"] for e in settings_screen._entries()), ["aa", "bb"])

    def test_latest_at_the_clone_s_commit_and_a_folder_of_your_own_stay_on_their_branch(self):
        fresh = self.fresh(settings_screen.clones_folder() / "example-fresh")
        plugin_verb({"verb": "add", "name": str(fresh / "alpha"), "commit": self.first, "follow": True})
        self.assertEqual(self.where(fresh), (self.first, "main"))
        own = self.fresh(self.tmp / "own")
        plugin_verb({"verb": "add", "name": str(own / "beta"), "commit": self.first})
        self.assertEqual(self.where(own), (self.first, "main"))
        self.assertEqual(sorted(e["prefix"] for e in settings_screen._entries()), ["aa", "bb"])

    def test_latest_keeps_a_default_branch_that_holds_a_commit_the_target_lacks(self):
        """Lead review (sd:15862): Latest put a pinned clone back on its default branch with `checkout -B`. A commit
        made on that branch before the pin was then under no ref. Update and Install refuse and say how many it holds."""
        clone, fresh = self.clone(managed=True), self.fresh(settings_screen.clones_folder() / "example-fresh")
        mine = {}
        for folder in (clone, fresh):
            (folder / "alpha" / "NOTES.md").write_text("Mine.\n", encoding="utf-8")
            git(folder, "add", "-A")
            git(folder, "commit", "-q", "-m", "Local work")
            mine[folder] = git(folder, "rev-parse", "HEAD")
            git(folder, "checkout", "-q", "--detach", self.first)  # pinned, as a version leaves it
        second = self.commit("Second", **{"alpha/README.md": "Two.\n"})
        for folder, verb, plugin, back in ((clone, "update", "alpha", f" {clone} is back at {self.first[:12]}."), (fresh, "add", "beta", "")):
            git(folder, "fetch", "-q")
            with self.assertRaises(ValueError) as said:
                plugin_verb({"verb": verb, "name": str(folder / plugin), "commit": second, "follow": True})
            self.assertEqual(str(said.exception), f"Not moved: main in {folder} holds 1 commit that {second[:12]} does not. "
                                                  f"Merge or reset it by hand, or pick a version.{back}")
            self.assertEqual((git(folder, "rev-parse", "main"), self.where(folder)), (mine[folder], (self.first, "")), verb)
        self.assertEqual([e["prefix"] for e in settings_screen._entries()], ["aa"])

    def asked(self, verb, root):
        """What the page reads before it asks."""
        return settings_screen.preview({"verb": [verb], "name": [str(root)]})

    def test_latest_is_the_default_branch_s_head_for_a_clone_that_sits_on_another_branch(self):
        """sd:15917: Latest was the upstream of the branch the clone sat on, and the default branch then moved to that
        branch's commit. Latest is origin's default branch, whatever the clone is on."""
        git(self.upstream, "checkout", "-q", "-b", "feature")
        feature = self.commit("Feature", **{"alpha/README.md": "Feature.\n"})
        git(self.upstream, "checkout", "-q", "main")
        second = self.commit("Second", **{"beta/README.md": "Two.\n"})
        clone, fresh = self.clone(managed=True), self.fresh(settings_screen.clones_folder() / "example-fresh")
        for folder, verb, plugin in ((clone, "update", "alpha"), (fresh, "add", "beta")):
            with self.subTest(verb=verb):
                git(folder, "checkout", "-q", "feature")
                self.assertEqual((self.where(folder), git(folder, "rev-parse", "--abbrev-ref", "@{upstream}")), ((feature, "feature"), "origin/feature"))
                found = self.asked(verb, folder / plugin)
                self.assertEqual((found["to"], found["versions"]), (second, [{"label": "Latest", "commit": second, "follow": True}]))
                plugin_verb({"verb": verb, "name": str(folder / plugin), "commit": found["to"], "follow": True})
                self.assertEqual((self.where(folder), git(folder, "rev-parse", "feature")), ((second, "main"), feature))

    def test_an_update_that_cannot_follow_latest_goes_back_and_says_not_updated(self):
        """The update moved the checkout, then git refused to put it on the branch: the page says the update failed."""
        clone = self.clone(managed=True)
        git(clone, "checkout", "-q", "--detach")  # pinned, as a version leaves it
        second = self.commit("Second", **{"alpha/README.md": "Two.\n"})
        git(clone, "fetch", "-q")
        with mock.patch.object(settings_screen, "_attach", side_effect=ValueError("git did not put it on main: no")), \
                self.assertRaises(ValueError) as said:
            plugin_verb({"verb": "update", "name": str(clone / "alpha"), "commit": second, "follow": True})
        self.assertEqual(self.where(clone), (self.first, ""))
        self.assertEqual(str(said.exception), f"git did not put it on main: no. {clone} is back at {self.first[:12]}.")
        # What git would not undo is named, and the first refusal still reaches the page.
        refused = subprocess.CompletedProcess([], 1, "", "error: your local changes would be overwritten\n")
        real = settings_screen._git
        with mock.patch.object(settings_screen, "_attach", side_effect=ValueError("git did not put it on main: no")), \
                mock.patch.object(settings_screen, "_git", lambda *a, **k: refused if a[:1] == ("checkout",) else real(*a, **k)), \
                self.assertRaises(ValueError) as said:
            plugin_verb({"verb": "update", "name": str(clone / "alpha"), "commit": second, "follow": True})
        self.assertEqual(str(said.exception), f"git did not put it on main: no. {clone} was not put back at {self.first[:12]}: "
                                              "error: your local changes would be overwritten")


class ThePluginRepositoryVerbs(unittest.TestCase):
    """sd:15772: Add repository clones a git address into the dashboard's own folder, and Remove moves that clone aside,
    into `.removed` there; it deletes nothing. The folder is the list: there is no other store. A clone runs nothing
    until a plugin in it is installed."""

    def setUp(self):
        self.tmp = pack_home(self)
        self.enterContext(mock.patch.dict(os.environ, {"XDG_DATA_HOME": str(self.tmp / "data")}))
        self.folder = self.tmp / "data" / "sd-ai-command-pack" / "plugin-repos"
        self.source = self.tmp / "source"
        (self.source / "zeta").mkdir(parents=True)
        (self.source / "zeta" / "sd-plugin.json").write_text(json.dumps({"prefix": "zt", "interface": 2}), encoding="utf-8")
        git(self.source, "init", "-q", "-b", "main")
        git(self.source, "add", "-A")
        git(self.source, "commit", "-q", "-m", "First")
        self.assertTrue(settings_screen.clones_folder().is_relative_to(self.tmp), "every Remove here moves under the test's own folder")
        self.real = settings_screen._git
        self.cloned, self.asked = [], []

    def fake_git(self, *args, **kwargs):
        """`git clone` of an address and `git ls-remote`, answered from the local source: the test reaches no network."""
        if args[0] == "ls-remote":  # the real `_git` allows https and ssh only: the local remote is a path
            self.asked.append(args)
            return subprocess.run(["git", *args], cwd=kwargs["cwd"], capture_output=True, text=True, check=False)
        if args[0] != "clone":
            return self.real(*args, **kwargs)
        self.cloned.append(args)
        return subprocess.run(["git", "clone", "-q", str(self.source), args[-1]], capture_output=True, text=True, check=False)

    def add(self, url="https://example.test/example/extras.git"):
        with mock.patch.object(settings_screen, "_git", self.fake_git):
            return plugin_verb({"verb": "clone", "name": url})

    def test_the_folder_is_under_the_data_home_and_lists_only_checkouts(self):
        self.assertEqual(settings_screen.clones_folder(), self.folder)
        self.assertEqual((settings_screen.clones(), settings_screen.repositories()), ([], []))
        (self.folder / "not-a-clone").mkdir(parents=True)
        (self.folder / ".clone-left" / ".git").mkdir(parents=True)
        self.assertEqual(settings_screen.clones(), [])

    def test_add_clones_under_the_owner_and_repo_name_and_lists_it_with_its_address(self):
        answer = self.add()
        target = self.folder / "example-extras"
        self.assertEqual(answer, {"verb": "clone", "name": str(target), "said": ["added example-extras: 1 plugins"]})
        self.assertEqual([args[:3] for args in self.cloned], [("clone", "--quiet", "--")])
        self.assertEqual(self.cloned[0][3], "https://example.test/example/extras.git")
        self.assertTrue((target / "zeta" / "sd-plugin.json").is_file())
        self.assertEqual([(row["root"], row["name"]) for row in settings_screen.repositories()], [(str(target), "example-extras")])
        self.assertEqual([p.name for p in self.folder.iterdir()], ["example-extras"], "the temporary clone is gone")
        with self.assertRaises(ValueError) as said:
            self.add()
        self.assertEqual(str(said.exception), f"example-extras is already added, at {target}")

    def test_a_repository_with_no_manifest_or_a_clone_that_fails_adds_nothing(self):
        (self.source / "zeta" / "sd-plugin.json").unlink()
        git(self.source, "commit", "-q", "-am", "No plugin")
        with self.assertRaises(ValueError) as said:
            self.add()
        self.assertEqual(str(said.exception), "https://example.test/example/extras.git holds no sd-plugin.json at its top or one folder below; nothing was added")
        self.assertEqual(list(self.folder.iterdir()), [])
        failed = subprocess.CompletedProcess([], 128, "", "Cloning…\nfatal: repository not found\n")
        with mock.patch.object(settings_screen, "_git", return_value=failed), self.assertRaises(ValueError) as said:
            plugin_verb({"verb": "clone", "name": "git@example.test:example/gone"})
        self.assertEqual(str(said.exception), "git clone of git@example.test:example/gone failed: fatal: repository not found")
        with mock.patch.object(settings_screen, "_git", side_effect=subprocess.TimeoutExpired(["git"], 120)), self.assertRaises(ValueError) as said:
            plugin_verb({"verb": "clone", "name": "git@example.test:example/slow"})
        self.assertEqual(str(said.exception), "git clone of git@example.test:example/slow ran past 120 seconds; nothing was added")
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_only_an_https_or_ssh_address_with_no_login_is_cloned(self):
        """`ext::` runs a command and file:// reads this machine: the address is checked before git sees it."""
        with mock.patch.object(settings_screen, "_git", side_effect=AssertionError("git must not run")):
            for url in ("ext::sh -c id", "file:///etc", "/local/path", "http://example.test/o/r", "https://user:secret@example.test/o/r",
                        "https://example.test/o/r --upload-pack=x", "-u", "https://example.test/", "git@example.test:../r", "x" * 501):
                with self.subTest(url=url), self.assertRaises(ValueError) as said:
                    settings_screen.request_plugins({"verb": "clone", "name": url})
                self.assertIn("Add takes a git address", str(said.exception))
        for url in ("https://example.test/owner/repo", "https://example.test:8443/owner/repo.git", "git@example.test:owner/repo.git",
                    "ssh://git@example.test/owner/repo", "https://example.test/group/sub/repo/"):
            self.assertIsNotNone(settings_screen.REPO_URL.fullmatch(url), url)

    def test_git_takes_only_https_and_ssh_and_never_prompts(self):
        seen: dict = {}
        with mock.patch.object(settings_screen.subprocess, "run", lambda argv, **kwargs: seen.update(argv=argv, **kwargs) or subprocess.CompletedProcess(argv, 0, "", "")):
            settings_screen._git("fetch", cwd="/example")
        self.assertEqual((seen["env"]["GIT_ALLOW_PROTOCOL"], seen["env"]["GIT_TERMINAL_PROMPT"], seen["stdin"]), ("https:ssh", "0", subprocess.DEVNULL))
        self.assertEqual((seen["argv"], seen["timeout"]), (["git", "fetch"], 20.0))

    SAID = ": nothing was deleted; delete that folder by hand when you no longer need it"

    def aside(self, answer, target):
        """Remove's answer names where the clone went, under `.removed` beside the clones, and the clone is not listed."""
        said = answer["said"][0]
        self.assertTrue(said.startswith(f"moved {target} to {self.folder / '.removed' / target.name}-") and said.endswith(self.SAID), said)
        self.assertFalse(target.exists())
        self.assertNotIn(target, settings_screen.clones())

    def test_remove_moves_the_clone_aside_and_deletes_nothing(self):
        """Lead ruling (sd:15862): each review found one more thing in a clone that Remove's reads do not see, last a
        hand-written hook under `.git/hooks`, and Remove deleted it with the clone. Remove now moves the clone, whole,
        into `.removed` beside the clones, and deletes nothing."""
        target = Path(self.add()["name"])
        forget = {"verb": "forget", "name": str(target)}
        hook = target / ".git" / "hooks" / "pre-commit"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text("#!/bin/sh\necho mine\n", encoding="utf-8")
        hook.chmod(0o755)
        answer = plugin_verb(forget)
        kept = sorted(self.folder.glob(".removed/example-extras-*/.git/hooks/pre-commit"))
        self.assertEqual([(p.read_text(encoding="utf-8"), os.access(p, os.X_OK)) for p in kept], [("#!/bin/sh\necho mine\n", True)])
        self.aside(answer, target)
        # `.removed` is no added repository: nothing lists it or what it holds.
        self.assertEqual((settings_screen.clones(), settings_screen.repositories()), ([], []))
        # The same repository is added again. A Remove that finds its folder under `.removed` taken moves nothing over
        # it or into it: the clone stays where it is.
        with mock.patch("time.strftime", return_value="20261226T120000Z"):
            self.assertEqual(self.add()["name"], str(target))
            first = self.folder / ".removed" / "example-extras-20261226T120000Z"
            self.assertEqual(plugin_verb(forget)["said"], [f"moved {target} to {first}{self.SAID}"])
            self.add()
            (target / ".git" / "hooks" / "mark").write_text("second\n", encoding="utf-8")
            with self.assertRaises(ValueError) as said:
                plugin_verb(forget)
            self.assertEqual(str(said.exception), f"example-extras was not moved, and is where it was: {first} exists")
            self.assertEqual(((target / ".git" / "hooks" / "mark").is_file(), (first / ".git" / "hooks" / "mark").exists()), (True, False))
        with mock.patch("time.strftime", return_value="20261226T120001Z"):
            self.aside(plugin_verb(forget), target)
        self.assertEqual(len(list((self.folder / ".removed").iterdir())), 3)
        self.assertEqual(len(kept), 1)
        self.assertTrue(kept[0].is_file())

    def test_remove_takes_a_clean_clone_and_nothing_that_is_not_one(self):
        target = Path(self.add()["name"])
        for other in (str(self.source), str(self.folder), "/", str(target / "zeta")):
            with self.subTest(other=other), self.assertRaises(ValueError) as said:
                plugin_verb({"verb": "forget", "name": other})
            self.assertEqual(str(said.exception), f"{other} is not an added repository")
        self.assertTrue(self.source.is_dir())
        answer = plugin_verb({"verb": "forget", "name": str(target)})
        self.assertEqual((answer["verb"], answer["name"], len(answer["said"])), ("forget", str(target), 1))
        self.aside(answer, target)

    def test_remove_keeps_a_clone_with_an_installed_plugin_a_changed_file_or_an_unpushed_commit(self):
        target = Path(self.add()["name"])
        forget = {"verb": "forget", "name": str(target)}
        (target / "note.txt").write_text("mine\n", encoding="utf-8")
        with self.assertRaises(ValueError) as said:
            plugin_verb(forget)
        self.assertEqual(str(said.exception), f"example-extras has changed files, or git could not say: {target}")
        git(target, "add", "-A")
        git(target, "commit", "-q", "-m", "Mine")
        with self.assertRaises(ValueError) as said:
            plugin_verb(forget)
        self.assertEqual(str(said.exception), f"example-extras has unpushed commits, or git could not say: {target}")
        git(target, "reset", "-q", "--hard", "origin/main")
        real_sd("plugin", "add", str(target / "zeta"))
        with self.assertRaises(ValueError) as said:
            plugin_verb(forget)
        self.assertEqual(str(said.exception), "example-extras still has installed plugins: zt. Remove them first.")
        self.assertTrue((target / "zeta" / "sd-plugin.json").is_file())

    def test_remove_keeps_a_clone_with_a_stash_or_an_ignored_file_of_its_own(self):
        """Outside review (sd:15862): `git status --porcelain` lists no ignored file, and the unpushed commits hold no
        stash. Each can be the only copy of someone's work, and Remove deleted the clone with it."""
        target = Path(self.add()["name"])
        forget = {"verb": "forget", "name": str(target)}
        manifest = target / "zeta" / "sd-plugin.json"
        manifest.write_text(manifest.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        git(target, "stash", "-q")
        with self.assertRaises(ValueError) as said:
            plugin_verb(forget)
        self.assertEqual(str(said.exception), f"example-extras has stashed work, or git could not say: {target}")
        git(target, "stash", "drop", "-q")
        (target / ".git" / "info" / "exclude").write_text("local.env\n__pycache__/\n*.pyc\n", encoding="utf-8")
        (target / "zeta" / "local.env").write_text("mine\n", encoding="utf-8")
        with self.assertRaises(ValueError) as said:
            plugin_verb(forget)
        self.assertEqual(str(said.exception), "example-extras holds zeta/local.env, a file git ignores and no remote keeps: "
                                              f"move it, or move the clone aside by hand: {target}")
        self.assertTrue((target / "zeta" / "local.env").is_file())
        (target / "zeta" / "local.env").unlink()
        # The dashboard writes these itself when it loads a plugin's pages: they are no one's work.
        (target / "zeta" / "__pycache__").mkdir()
        (target / "zeta" / "__pycache__" / "pages.cpython-314.pyc").write_bytes(b"x")
        self.aside(plugin_verb(forget), target)
        self.assertFalse(target.exists())

    def test_remove_keeps_a_clone_whose_only_extra_commit_is_under_a_local_tag(self):
        """Closing review (sd:15862): the unpushed read asked HEAD and the branches. A commit only a local tag reaches
        is under neither, and Remove deleted the clone with its tags."""
        target = Path(self.add()["name"])
        forget = {"verb": "forget", "name": str(target)}
        (target / "note.txt").write_text("mine\n", encoding="utf-8")
        git(target, "add", "-A")
        git(target, "commit", "-q", "-m", "Mine")
        git(target, "tag", "kept")
        git(target, "reset", "-q", "--hard", "origin/main")
        git(target, "reflog", "expire", "--expire=now", "--all")  # the tag alone names it: the reflog read would refuse too
        with self.assertRaises(ValueError) as said:
            plugin_verb(forget)
        self.assertEqual(str(said.exception), f"example-extras has unpushed commits, or git could not say: {target}")
        self.assertTrue((target / ".git").is_dir())
        # A tag on a commit origin's branch reaches is no work of the clone's.
        git(target, "tag", "-d", "kept")
        git(target, "tag", "seen", "origin/main")
        # No annotated tag (second review): no remote is asked, so one that is not there changes nothing.
        git(target, "remote", "set-url", "origin", str(self.tmp / "gone"))
        self.aside(plugin_verb(forget), target)

    def test_remove_keeps_a_clone_whose_commit_only_a_reflog_reaches(self):
        """Lead review (sd:15862): a commit made on a pinned clone's detached HEAD is under no ref once another version
        is picked. The unpushed read asked HEAD, the branches and the tags, and Remove deleted the only copy."""
        target = Path(self.add()["name"])
        forget = {"verb": "forget", "name": str(target)}
        git(target, "checkout", "-q", "--detach")  # pinned, as a version leaves it
        (target / "note.txt").write_text("mine\n", encoding="utf-8")
        git(target, "add", "-A")
        git(target, "commit", "-q", "-m", "Mine")
        mine = git(target, "rev-parse", "HEAD")
        git(target, "checkout", "-q", "--detach", "origin/main")  # another version: the commit is in HEAD's reflog only
        refusal = ("example-extras has a commit that no branch or tag holds, only git's log of the clone (git reflog): made here, "
                   f"or since rewritten on the remote. Or git could not say: {target}")
        with self.assertRaises(ValueError) as said:
            plugin_verb(forget)
        self.assertEqual(str(said.exception), refusal)
        self.assertEqual(git(target, "log", "--format=%s", "-1", mine), "Mine")
        # The entry that made it can expire first: the next one, that leaves it, names it as the commit it was at.
        log = target / ".git" / "logs" / "HEAD"
        log.write_text(log.read_text(encoding="utf-8").splitlines(keepends=True)[-1], encoding="utf-8")
        self.assertNotIn(mine, git(target, "log", "-g", "--format=%H"))
        with self.assertRaises(ValueError) as said:
            plugin_verb(forget)
        self.assertEqual(str(said.exception), refusal)
        # The log a branch had names it too, when HEAD's does not.
        git(target, "reflog", "expire", "--expire=now", "--all")
        git(target, "branch", "draft", mine)
        git(target, "branch", "-f", "draft", "origin/main")
        with self.assertRaises(ValueError) as said:
            plugin_verb(forget)
        self.assertEqual(str(said.exception), refusal)
        # A clone that keeps no such log file is asked for every log git itself has.
        log.unlink()
        with mock.patch.object(settings_screen, "_git", side_effect=self.real) as ran, self.assertRaises(ValueError) as said:
            plugin_verb(forget)
        self.assertEqual((str(said.exception), any("--reflog" in call.args for call in ran.call_args_list)), (refusal, True))
        # Once no reflog names it, the commit is no one's to keep.
        git(target, "reflog", "expire", "--expire=now", "--all")
        self.aside(plugin_verb(forget), target)

    def test_remove_takes_a_clone_that_fetched_a_branch_its_remote_rewrote_since(self):
        """sd:15921: the read asked every reflog, a remote-tracking ref's too. The old tip of a branch the remote rewrote
        stays in that one, and Remove refused a clone with no work in it until the entry expired."""
        git(self.source, "checkout", "-q", "-b", "topic")
        git(self.source, "commit", "-q", "--allow-empty", "-m", "Draft")
        target = Path(self.add()["name"])
        git(target, "checkout", "-q", "--detach", "origin/main")
        git(target, "branch", "-D", "topic")
        git(target, "reflog", "expire", "--expire=now", "--all")
        old = git(self.source, "rev-parse", "topic")
        git(self.source, "commit", "-q", "--amend", "--allow-empty", "-m", "Final")
        git(target, "fetch", "-q", "origin")
        self.assertIn(old, (target / ".git/logs/refs/remotes/origin/topic").read_text(encoding="utf-8"))
        # The clone's own branch at that old tip is work the remote no longer holds: Remove keeps it.
        git(target, "branch", "mine", old)
        with self.assertRaises(ValueError) as said:
            plugin_verb({"verb": "forget", "name": str(target)})
        self.assertEqual(str(said.exception), f"example-extras has unpushed commits, or git could not say: {target}")
        git(target, "branch", "-D", "mine")
        self.aside(plugin_verb({"verb": "forget", "name": str(target)}), target)

    def test_remove_keeps_a_clone_whose_commit_only_a_ref_of_its_own_reaches(self):
        """Lead review (sd:15862): the same read knew `refs/heads` and `refs/tags` only. A commit under another ref, a
        checkpoint or a note, is someone's too."""
        target = Path(self.add()["name"])
        kept = git(target, "commit-tree", "-p", "HEAD", "-m", "Checkpoint", "HEAD^{tree}")  # no reflog names it
        git(target, "update-ref", "refs/checkpoints/one", kept)
        with self.assertRaises(ValueError) as said:
            plugin_verb({"verb": "forget", "name": str(target)})
        self.assertEqual(str(said.exception), f"example-extras has unpushed commits, or git could not say: {target}")
        self.assertEqual(git(target, "rev-parse", "refs/checkpoints/one"), kept)

    def test_remove_keeps_a_clone_with_an_initialized_submodule(self):
        """Lead review (sd:15862): a submodule keeps its commits, stash and branches under the clone's `.git/modules`,
        where none of Remove's reads looks. A stash inside one went with the clone."""
        library = self.tmp / "library"
        library.mkdir()
        git(library, "init", "-q", "-b", "main")
        (library / "lib.txt").write_text("one\n", encoding="utf-8")
        git(library, "add", "-A")
        git(library, "commit", "-q", "-m", "Library")
        local = ("-c", "protocol.file.allow=always")  # git takes a submodule from a path only when told to
        git(self.source, *local, "submodule", "add", "-q", str(library), "lib")
        git(self.source, "commit", "-q", "-m", "Add lib")
        target = Path(self.add()["name"])
        git(target, *local, "submodule", "update", "-q", "--init")
        (target / "lib" / "lib.txt").write_text("mine\n", encoding="utf-8")
        git(target / "lib", "stash", "-q")
        with self.assertRaises(ValueError) as said:
            plugin_verb({"verb": "forget", "name": str(target)})
        self.assertEqual(str(said.exception), "example-extras has an initialized submodule, lib: its work is not read, "
                                              f"so move the clone aside by hand: {target}")
        self.assertIn("stash@{0}", git(target / "lib", "stash", "list"))
        # A submodule `.gitmodules` names and nobody initialized holds nothing of its own: the clone goes.
        other = Path(self.add("https://example.test/example/other.git")["name"])
        self.assertTrue((other / ".gitmodules").is_file())
        self.aside(plugin_verb({"verb": "forget", "name": str(other)}), other)

    def test_remove_keeps_a_clone_whose_ignored_file_under_pycache_is_not_compiled(self):
        """Lead review (sd:15862): every ignored path under a `__pycache__` folder was taken for the dashboard's own,
        so a draft kept there went with the clone. Only a compiled file there is the dashboard's."""
        target = Path(self.add()["name"])
        forget = {"verb": "forget", "name": str(target)}
        (target / ".git" / "info" / "exclude").write_text("__pycache__/\n", encoding="utf-8")
        (target / "__pycache__").mkdir()
        (target / "__pycache__" / "draft.txt").write_text("mine\n", encoding="utf-8")
        (target / "__pycache__" / "mod.cpython-312.pyc").write_bytes(b"x")
        with self.assertRaises(ValueError) as said:
            plugin_verb(forget)
        self.assertEqual(str(said.exception), "example-extras holds __pycache__/draft.txt, a file git ignores and no remote "
                                              f"keeps: move it, or move the clone aside by hand: {target}")
        self.assertEqual((target / "__pycache__" / "draft.txt").read_text(encoding="utf-8"), "mine\n")
        # With the compiled file alone, the folder holds nothing of anyone's.
        (target / "__pycache__" / "draft.txt").unlink()
        self.aside(plugin_verb(forget), target)

    def test_remove_keeps_a_clone_with_a_file_an_index_flag_hides(self):
        """Lead review (sd:15862): `git status` trusts the index, so an edit to a file marked skip-worktree or
        assume-unchanged is in no read of Remove's, and the only copy went with the clone. The flag alone refuses."""
        for flag, repo in (("skip-worktree", "skipped"), ("assume-unchanged", "assumed")):
            with self.subTest(flag=flag):
                target = Path(self.add(f"https://example.test/example/{repo}.git")["name"])
                forget = {"verb": "forget", "name": str(target)}
                manifest = target / "zeta" / "sd-plugin.json"
                git(target, "update-index", f"--{flag}", "zeta/sd-plugin.json")
                manifest.write_text(json.dumps({"prefix": "zt", "interface": 2, "mine": True}), encoding="utf-8")
                with self.assertRaises(ValueError) as said:
                    plugin_verb(forget)
                self.assertEqual(str(said.exception), f"example-{repo} hides zeta/sd-plugin.json from git status (skip-worktree or "
                                                      f"assume-unchanged), so an edit to it is not seen: clear the flag, or move "
                                                      f"the clone aside by hand: {target}")
                self.assertIn("mine", manifest.read_text(encoding="utf-8"))
                # With no flag git shows the edit; with the edit gone too, the clone holds nothing of anyone's.
                git(target, "update-index", f"--no-{flag}", "zeta/sd-plugin.json")
                git(target, "checkout", "--", "zeta/sd-plugin.json")
                self.aside(plugin_verb(forget), target)

    def test_remove_keeps_a_clone_whose_untracked_file_its_git_config_hides(self):
        """Lead review (sd:15862): with `status.showUntrackedFiles=no` the status read named no untracked file, and
        Remove deleted a draft no commit holds."""
        target = Path(self.add()["name"])
        git(target, "config", "status.showUntrackedFiles", "no")
        (target / "draft.txt").write_text("mine\n", encoding="utf-8")
        with self.assertRaises(ValueError) as said:
            plugin_verb({"verb": "forget", "name": str(target)})
        self.assertEqual(str(said.exception), f"example-extras has changed files, or git could not say: {target}")
        self.assertEqual((target / "draft.txt").read_text(encoding="utf-8"), "mine\n")

    def test_remove_keeps_a_clone_that_has_a_linked_worktree(self):
        """Lead review (sd:15862): a linked worktree's commits and records are in the clone's git directory, and the
        reads saw the clone's own HEAD, branches, tags and stash only. Remove deleted them under the worktree."""
        target = Path(self.add()["name"])
        forget = {"verb": "forget", "name": str(target)}
        other = (self.tmp / "experiment").resolve()
        git(target, "worktree", "add", "-q", "--detach", str(other))
        (other / "note.txt").write_text("mine\n", encoding="utf-8")
        git(other, "add", "-A")
        git(other, "commit", "-q", "-m", "Mine")
        with self.assertRaises(ValueError) as said:
            plugin_verb(forget)
        self.assertEqual(str(said.exception), f"example-extras has a linked worktree, {other}: remove it first "
                                              f"(git worktree remove): {target}")
        self.assertEqual(git(other, "log", "--format=%s", "-1"), "Mine")
        git(target, "worktree", "remove", "--force", str(other))
        self.aside(plugin_verb(forget), target)

    def test_remove_keeps_a_clone_with_an_annotated_tag_its_remote_does_not_hold(self):
        """Second review (sd:15862): an annotated tag on a pushed commit passed the unpushed read, and Remove deleted
        the only copy of the tag object, its message and signature. Git records no fetch of a tag: the remote says."""
        target = Path(self.add()["name"])
        forget = {"verb": "forget", "name": str(target)}
        git(target, "tag", "-a", "-m", "Mine", "v1", "origin/main")
        with mock.patch.object(settings_screen, "_git", self.fake_git):
            with self.assertRaises(ValueError) as said:
                plugin_verb(forget)
            self.assertEqual(str(said.exception), "example-extras holds the tag v1, which its remote does not: "
                                                  f"push it, or move the clone aside by hand: {target}")
            # A remote that does not answer has not said it holds the tag.
            git(target, "remote", "set-url", "origin", str(self.tmp / "gone"))
            with self.assertRaises(ValueError) as said:
                plugin_verb(forget)
            unchecked = f"example-extras may hold an annotated tag of its own: its tags could not be checked: {target}"
            self.assertEqual(str(said.exception), unchecked)
        slow = lambda *args, **kwargs: self.real(*args, **kwargs) if args[0] != "ls-remote" else self.late(args)  # noqa: E731
        with mock.patch.object(settings_screen, "_git", slow), self.assertRaises(ValueError) as said:
            plugin_verb(forget)
        self.assertEqual(str(said.exception), unchecked)
        self.assertTrue((target / ".git").is_dir())
        # The same tag once pushed is the remote's too: one question, and the clone goes.
        git(target, "remote", "set-url", "origin", str(self.source))
        git(target, "push", "-q", "origin", "v1")
        with mock.patch.object(settings_screen, "_git", self.fake_git):
            self.aside(plugin_verb(forget), target)
        self.assertEqual([args[:4] for args in self.asked], [("ls-remote", "--tags", "--refs", "origin")] * 3)

    def late(self, args):
        raise subprocess.TimeoutExpired(["git", *args], 30)

    def test_the_settings_read_lists_the_repositories(self):
        self.add()
        doc = settings_screen.document(now="2026-12-24T12:00:00+00:00")
        self.assertEqual([row["name"] for row in doc["repos"]], ["example-extras"])


class TheRestartTick(ScreenCase):
    """sd:15418: once the restart route set its deadline, the server's next tick stops it as a changed build does, so
    launchd's KeepAlive starts it again with the plugins read anew; before that, a tick serves on."""

    def test_a_due_restart_raises_code_changed_and_none_serves_on(self):
        from sd_dashboard import server
        from sd_dashboard.v2 import plugins

        built = server.build(self.path, port=0)
        self.addCleanup(built.server_close)
        # A LaunchAgent start, its build checked just now: the tick has nothing else to do.
        built.restart_probe, built.build_checked = ["true"], time.monotonic()
        with mock.patch.object(plugins, "RESTART_AFTER", None):
            built.service_actions()
        with mock.patch.object(plugins, "RESTART_AFTER", 0.0), self.assertRaises(server.CodeChanged):
            built.service_actions()


class TheSettingRows(BrowserSession):
    """sd:5109: a single value is a workflow database row, never a config file. A set names the value shown; a row
    changed since refuses with 409; an empty value unsets; another key is a 400."""

    KEY = "adversarial.model"

    def setUp(self):
        super().setUp()
        pack_home(self)

    def test_the_mail_sweeps_settings_are_the_mail_plugins(self):
        """sd:16368: the core lists none of them and writes none, so no value is edited where no sweep reads it."""
        status, _, body = self.request("/api/settings", headers={"Cookie": self.cookie})
        self.assertEqual(status, 200)
        listed = [k["key"] for part in json.loads(body).values() if isinstance(part, list) for k in part if "key" in k]
        self.assertEqual([key for key in listed if key.startswith("sweep.")], [])
        status, _, answer = self.post("/api/settings/row", {"key": "sweep.work.mail_query", "value": "in:inbox", "before": None})
        self.assertEqual(status, 400, answer)
        self.assertEqual(writes.setting_keys(self.connection, "sweep."), [])
        self.assertEqual([key for key in settings_screen.core_keys() if key.startswith("sweep.")], [])

    def test_a_set_writes_the_row_and_an_empty_value_unsets_it(self):
        status, _, answer = self.post("/api/settings/row", {"key": self.KEY, "value": " gpt-fixture ", "before": None})
        self.assertEqual((status, answer), (200, {"key": self.KEY, "value": "gpt-fixture", "was": None}))
        self.assertEqual(writes.read_settings(self.connection, [self.KEY]), {self.KEY: "gpt-fixture"})
        status, _, answer = self.post("/api/settings/row", {"key": self.KEY, "value": "", "before": "gpt-fixture"})
        self.assertEqual((status, answer["value"], answer["was"]), (200, None, "gpt-fixture"))
        self.assertEqual(writes.read_settings(self.connection, [self.KEY]), {self.KEY: None})

    def test_a_row_changed_since_the_read_refuses_with_409_and_keeps_its_value(self):
        writes.set_setting(self.connection, self.KEY, "gpt-fixture")
        status, _, answer = self.post("/api/settings/row", {"key": self.KEY, "value": "gpt-other", "before": None})
        self.assertEqual(status, 409, answer)
        self.assertIn("changed since it was read", answer["error"])
        self.assertEqual(writes.read_settings(self.connection, [self.KEY]), {self.KEY: "gpt-fixture"})

    def test_another_key_or_shape_is_refused_and_writes_nothing(self):
        for payload in ({"key": "sd.copilot_review", "value": "never", "before": None},
                        {"key": self.KEY, "value": "x"},
                        {"key": self.KEY, "value": 3, "before": None},
                        {"key": self.KEY, "value": "x", "before": 3}):
            status, _, answer = self.post("/api/settings/row", payload)
            self.assertEqual(status, 400, (payload, answer))
        self.assertEqual(writes.read_settings(self.connection, [self.KEY]), {})

    def test_the_queue_advisories_row_takes_on_or_unset_and_nothing_else(self):
        # sd:10915: Queue's Advisories toggle writes this row; unset hides advisory items.
        key = "dashboard.queue_advisories"
        status, _, answer = self.post("/api/settings/row", {"key": key, "value": "yes", "before": None})
        self.assertEqual(status, 400, answer)
        status, _, answer = self.post("/api/settings/row", {"key": key, "value": "on", "before": None})
        self.assertEqual((status, answer), (200, {"key": key, "value": "on", "was": None}))
        status, _, answer = self.post("/api/settings/row", {"key": key, "value": "", "before": "on"})
        self.assertEqual((status, answer["value"]), (200, None))

    def test_the_display_zone_row_takes_an_iana_zone_and_nothing_else(self):
        # sd:11406: Today's timeline shows times in this zone.
        key = "display.timezone"
        for value in ("Mountain", "../etc/passwd", "Pacific/Honolulu\nx", "<b>UTC</b>"):
            status, _, answer = self.post("/api/settings/row", {"key": key, "value": value, "before": None})
            self.assertEqual(status, 400, (value, answer))
        status, _, answer = self.post("/api/settings/row", {"key": key, "value": "Pacific/Honolulu", "before": None})
        self.assertEqual((status, answer), (200, {"key": key, "value": "Pacific/Honolulu", "was": None}))


class TheOwnerPresets(BrowserSession):
    """sd:11412, ruling note #98662: Settings lists each owner preset row as a Dashboard field, and an edit writes it
    through the policy reader's own check, as `sd db repo declare owner:LOGIN policy` does."""

    KEY = "policy.owner.example_org"
    PRESET = '{"commit_convention": {"types": ["feat", "fix", "doc"]}}'

    def read(self):
        status, _, body = self.request("/api/settings", headers={"Cookie": self.cookie})
        self.assertEqual(status, 200)
        return json.loads(body)

    def test_each_owner_row_is_a_dashboard_field_that_saves_and_unsets(self):
        writes.set_setting(self.connection, self.KEY, self.PRESET)
        [row] = [k for k in self.read()["dashboard"] if k["key"] == self.KEY]
        self.assertEqual((row["value"], row["source"]), (self.PRESET, "database"))
        self.assertIn("example_org", row["description"])
        edited = '{"commit_convention": {"types": ["feat", "fix"]}}'
        status, _, answer = self.post("/api/settings/row", {"key": self.KEY, "value": edited, "before": self.PRESET})
        self.assertEqual((status, answer), (200, {"key": self.KEY, "value": edited, "was": self.PRESET}))
        status, _, answer = self.post("/api/settings/row", {"key": self.KEY, "value": "", "before": edited})
        self.assertEqual((status, answer["value"]), (200, None))
        self.assertEqual([k for k in self.read()["dashboard"] if k["key"] == self.KEY], [])

    def test_the_page_takes_the_keys_the_policy_reader_names_and_no_other(self):
        """Last class pass of sd:11412: the page's key pattern is a copy of sd_repo_policy.owner_key, so each login's
        key passes it, and a login the reader gives no row passes under no spelling."""
        from sd_dashboard import pack_module, settings_screen

        policy = pack_module("sd_lib").sibling("sd_repo_policy", "sd_repo_policy.py")
        for login in ("", "1password", "Example-Org", "a_b", "a.b", "ex ample", "\u00c9cole", "a" * 40, "-x", "X", "x\n", "9"):
            with self.subTest(login=login):
                key = policy.owner_key(login)
                spelled = "policy.owner." + login.lower().replace("-", "_")
                self.assertEqual(bool(settings_screen.OWNER_KEY.fullmatch(spelled)), key is not None)
                if key is not None:
                    self.assertEqual(key, spelled)

    def test_a_preset_the_reader_refuses_writes_nothing(self):
        writes.set_setting(self.connection, self.KEY, self.PRESET)
        for value in ('{"merge": "auto"}', "[]", "{}", "not json", '{"commit_convention": {"body": "sometimes"}}',
                      '{"commit_convention": ' * 2000 + "1" + "}" * 2000):
            status, _, answer = self.post("/api/settings/row", {"key": self.KEY, "value": value, "before": self.PRESET})
            self.assertEqual(status, 400, (value[:40], answer))
        for key in ("policy.owner.", "policy.owner.1password", "policy.owner.Example"):
            status, _, answer = self.post("/api/settings/row", {"key": key, "value": self.PRESET, "before": None})
            self.assertEqual(status, 400, (key, answer))
        self.assertEqual(writes.read_settings(self.connection, [self.KEY]), {self.KEY: self.PRESET})


class TheDashboardSettings(BrowserSession):
    """sd:5109: the Dashboard section lists the dashboard lists and the adversarial review's model and effort as rows.
    A list saves with the digest of the source and text shown, parsed first."""

    def setUp(self):
        super().setUp()
        pack_home(self)
        with_built_ins(self, "issues", "jira")  # Tickets, for its categories row, and the Jira issues it groups (sd:16365)

    def read(self):
        status, _, body = self.request("/api/settings", headers={"Cookie": self.cookie})
        self.assertEqual(status, 200)
        doc = json.loads(body)
        self.assertEqual(doc["dashboard_reason"], "")
        return {k["key"]: k for k in doc["dashboard"]}

    def save(self, key, text, before):
        return self.post("/api/settings/list", {"key": key, "text": text, "before": before})

    def test_the_read_lists_each_list_with_its_source_and_the_review_keys(self):
        writes.set_setting(self.connection, "dashboard.realms", "realm|work|Work|/repos/example-work/*\n")
        writes.set_setting(self.connection, "adversarial.model", "gpt-fixture")
        held = self.read()
        self.assertEqual(list(held), list(setting_rows.LISTS) + [issues.CATEGORIES_SETTING, "display.timezone", "dashboard.queue_advisories", "contributions.automation_logins"]
                         + list(adversarial.SETTINGS) + list(adversarial.DEEP))
        self.assertEqual((held["dashboard.realms"]["value"], held["dashboard.realms"]["source"]),
                         ("realm|work|Work|/repos/example-work/*\n", "database"))
        self.assertEqual(held["dashboard.report_families"]["source"], "unset")
        self.assertTrue(all(held[key]["lines"] for key in setting_rows.LISTS))
        self.assertEqual((held["adversarial.model"]["value"], held["adversarial.effort"]["value"]), ("gpt-fixture", None))

    def test_the_sidebar_order_saves_as_a_list_and_the_rail_reads_it(self):
        """sd:15772: Settings > Sidebar saves `order|<group>|<entry>, <entry>` lines to dashboard.rail_order, and
        /ui/sections.js hands them to every page as SHELL_ORDER."""
        from sd_dashboard import v2

        self.assertEqual(v2.rail_order(self.connection), {})
        shown = self.read()["dashboard.rail_order"]
        self.assertEqual((shown["source"], shown["lines"]), ("unset", True))
        text = "order|Work|Tickets, Queue , Tasks\norder|Activity|Brief Cadence, Reports\n"
        status, _, answer = self.save("dashboard.rail_order", text, shown["digest"])
        self.assertEqual(status, 200, answer)
        order = {"Work": ["Tickets", "Queue", "Tasks"], "Activity": ["Brief Cadence", "Reports"]}
        self.assertEqual(v2.rail_order(self.connection), order)
        self.assertIn(f"window.SHELL_ORDER = {json.dumps(order)};", v2.sections(order=v2.rail_order(self.connection)).decode())
        # The page's reset saves the empty text: the row is unset and the rail has its default order again.
        status, _, answer = self.save("dashboard.rail_order", "", self.read()["dashboard.rail_order"]["digest"])
        self.assertEqual((status, answer["value"]), (200, None), answer)
        self.assertEqual(v2.rail_order(self.connection), {})
        self.assertIn("window.SHELL_ORDER = {};", v2.sections().decode())

    def test_a_sidebar_order_line_that_names_no_group_or_no_entry_is_refused(self):
        from sd_dashboard import v2

        shown = self.read()["dashboard.rail_order"]
        for text, said in (("order|Work\n", "line 1: not order|<group>|<entry>, <entry>: order|Work"),
                           ("order|Work|Queue\nrail|Work|Queue\n", "line 2: not order|<group>|<entry>, <entry>: rail|Work|Queue"),
                           ("order||Queue\n", "line 1"), ("order|Work|\n", "line 1")):
            with self.subTest(text=text):
                status, _, answer = self.save("dashboard.rail_order", text, shown["digest"])
                self.assertEqual(status, 400, answer)
                self.assertIn(said, answer["error"])
        self.assertEqual(writes.read_settings(self.connection, ["dashboard.rail_order"]), {})
        # A row written past the page: the line that does not read is skipped, and the rest still orders the rail.
        writes.set_setting(self.connection, "dashboard.rail_order", "order|Work|Queue\norder|Work\n")
        self.assertEqual(v2.rail_order(self.connection), {"Work": ["Queue"]})

    def test_a_row_a_plugins_page_declares_names_its_plugin_and_a_core_row_names_none(self):
        """sd:15772: Settings shows a row a plugin's page declares on that plugin's own view, by its route's prefix. The
        GitHub rows keep their core keys and sit on the GitHub plugin's view while it is installed."""
        from sd_dashboard import v2
        from sd_dashboard.v2.pages import Page, Setting

        def page(route, *keys):
            return Page("A", (route,), "", "sd:15772", settings=tuple(Setting(key, "") for key in keys))

        core = list(v2.registry.PAGES[:len(v2.CORE)])
        with mock.patch.object(v2.registry, "PAGES", [*core, page("/aa/board", "alpha.watchers")]):
            self.assertEqual(settings_screen._owner("alpha.watchers"), {"plugin": "aa"})
            for key in ("dashboard.realms", "contributions.automation_logins", "policy.owner.example"):
                self.assertEqual(settings_screen._owner(key), {}, key)
        with mock.patch.object(v2.registry, "PAGES", [*core, page("/aa/board"), page("/github")]):
            self.assertEqual(settings_screen._owner("contributions.automation_logins"), {"plugin": "github"})
            self.assertEqual(settings_screen._owner("policy.owner.example"), {"plugin": "github"})
            self.assertEqual(settings_screen._owner("dashboard.realms"), {})
        # The read carries it: Tickets is the one plugin page here, and its categories (sd:16363) the one row that names one.
        self.assertEqual({key: row["plugin"] for key, row in self.read().items() if "plugin" in row}, {issues.CATEGORIES_SETTING: "issues"})

    def test_a_text_with_a_problem_is_refused_and_writes_nothing(self):
        shown = self.read()["dashboard.report_families"]
        status, _, answer = self.save("dashboard.report_families", "family|x\n", shown["digest"])
        self.assertEqual(status, 400, answer)
        self.assertIn("line 1", answer["error"])
        self.assertEqual(writes.read_settings(self.connection, ["dashboard.report_families"]), {})

    def test_a_plugin_budget_saves_and_a_line_that_does_not_parse_leaves_it(self):
        """sd:15847: one `<prefix> <usd>` line per plugin. A core list, so it saves here with every plugin off (sd:16362)."""
        key = "dashboard.plugin_budgets"
        shown = self.read()[key]
        self.assertEqual((shown["source"], shown["lines"]), ("unset", True))
        status, _, answer = self.save(key, "hoa 10\n", shown["digest"])
        self.assertEqual((status, answer["value"]), (200, "hoa 10"), answer)
        status, _, answer = self.save(key, "hoa ten", answer["digest"])
        self.assertEqual(status, 400, answer)
        self.assertIn("line 1", answer["error"])
        self.assertEqual(writes.read_settings(self.connection, [key]), {key: "hoa 10"})

    def test_a_stale_digest_refuses_with_409(self):
        shown = self.read()["dashboard.realms"]
        writes.set_setting(self.connection, "dashboard.realms", "realm|work|Work|/repos/a\n")
        status, _, answer = self.save("dashboard.realms", "realm|work|Work|/repos/b\n", shown["digest"])
        self.assertEqual(status, 409, answer)
        self.assertEqual(writes.read_settings(self.connection, ["dashboard.realms"]), {"dashboard.realms": "realm|work|Work|/repos/a\n"})

    def test_a_clear_since_the_read_refuses_with_409(self):
        # A cleared row holds None, as no row does: the digest tells the two apart, so an old tab cannot bring a value back.
        writes.set_setting(self.connection, "dashboard.realms", "realm|work|Work|/repos/a\n")
        shown = self.read()["dashboard.realms"]
        writes.set_setting(self.connection, "dashboard.realms", None)
        self.assertEqual(self.save("dashboard.realms", shown["value"], shown["digest"])[0], 409)
        self.assertEqual(writes.read_settings(self.connection, ["dashboard.realms"]), {"dashboard.realms": None})

    def test_an_empty_save_clears_the_row(self):
        writes.set_setting(self.connection, "dashboard.realms", "realm|work|Work|/repos/a\n")
        shown = self.read()["dashboard.realms"]
        status, _, answer = self.save("dashboard.realms", "  ", shown["digest"])
        self.assertEqual((status, answer["value"]), (200, None), answer)
        self.assertEqual(places.realms(self.connection)["state"], "missing")

    def test_a_failed_read_writes_nothing(self):
        shown = self.read()["dashboard.realms"]

        def refuse(connection, keys):
            raise sqlite3.OperationalError("database is locked")

        with mock.patch.object(writes, "read_settings", refuse):
            status, _, answer = self.save("dashboard.realms", "realm|work|Work|/repos/a", shown["digest"])
        self.assertEqual(status, 503, answer)
        self.assertEqual(writes.read_settings(self.connection, ["dashboard.realms"]), {})

    def test_the_storage_folder_is_no_shared_row(self):
        """sd:16073: one row for every machine named the hub's folder; each machine reads its own sd.bulk_storage_root."""
        self.assertNotIn("dashboard.disk_storage", self.read())
        self.assertEqual(self.save("dashboard.disk_storage", "storage|~/store", "")[0], 400)
        self.assertEqual(writes.read_settings(self.connection, ["dashboard.disk_storage"]), {})

    def categorize(self, names):
        issues.categories({"categories": names, "before": issues.listed(writes.views(self.connection))})(self.connection)
        self.connection.commit()

    def test_issue_categories_show_one_a_line_and_a_saved_line_adds_a_group_on_issues(self):
        """sd:11204: the Issues page's categories are a lines row here, in the one store Issues reads."""
        self.categorize(["Alerts", "Ingest"])
        shown = self.read()[issues.CATEGORIES_SETTING]
        self.assertEqual((shown["value"], shown["lines"], shown["source"]), ("Alerts\nIngest", True, "database"))
        status, _, answer = self.save(issues.CATEGORIES_SETTING, "Alerts\nIngest\nPaging\n", shown["digest"])
        self.assertEqual((status, answer["value"], answer["was"]), (200, "Alerts\nIngest\nPaging", "Alerts\nIngest"), answer)
        self.assertEqual(issues.with_views({"issues": []}, self.connection)["categories"], ["Alerts", "Ingest", "Paging"])
        self.assertEqual(self.read()[issues.CATEGORIES_SETTING]["digest"], answer["digest"])

    def test_a_removed_line_leaves_its_issues_uncategorized_as_remove_does(self):
        self.categorize(["Alerts", "Ingest"])
        writes.set_view(self.connection, issues.view_key("jira:EXAMPLE-8"), tags=["Alerts"])
        self.connection.commit()
        shown = self.read()[issues.CATEGORIES_SETTING]
        self.assertEqual(self.save(issues.CATEGORIES_SETTING, "Ingest", shown["digest"])[0], 200)
        found = issues.with_views({"issues": [{"key": "jira:EXAMPLE-8", "tracker": "Jira"}]}, self.connection)
        self.assertEqual((found["categories"], found["issues"][0]["category"]), (["Ingest"], None))
        shown = self.read()[issues.CATEGORIES_SETTING]
        status, _, answer = self.save(issues.CATEGORIES_SETTING, "  ", shown["digest"])
        self.assertEqual((status, answer["value"], answer["was"]), (200, None, "Ingest"), answer)
        self.assertEqual(issues.listed(writes.views(self.connection)), [])

    def test_a_blank_or_repeated_line_or_a_stale_list_is_refused_and_writes_nothing(self):
        self.categorize(["Alerts"])
        shown = self.read()[issues.CATEGORIES_SETTING]
        for text, said in (("Alerts\n\nIngest", "line 2 is blank"), ("Alerts\nIngest\nalerts", "line 3 repeats Alerts"),
                           ("Alerts\nUncategorized", "Uncategorized")):
            status, _, answer = self.save(issues.CATEGORIES_SETTING, text, shown["digest"])
            self.assertEqual(status, 400, answer)
            self.assertIn(said, answer["error"])
        self.categorize(["Alerts", "Ingest"])
        status, _, answer = self.save(issues.CATEGORIES_SETTING, "Paging", shown["digest"])
        self.assertEqual(status, 409, answer)
        self.assertEqual(issues.listed(writes.views(self.connection)), ["Alerts", "Ingest"])

    def test_a_name_holding_a_line_break_is_never_split_by_the_lines_box(self):
        """Review of build/sd-2461: a name with a line break showed as two lines, so saving the box unchanged split
        it and left its issues uncategorized. Each break `splitlines` reads is one instance."""
        for brk in ("\n", "\r", "\x0b", "\x0c", "\x1c", "\x85", "\u2028", "\u2029"):
            with self.subTest(brk=repr(brk)):
                name = f"Alerts{brk}Ingest"
                writes.set_view(self.connection, issues.CATEGORIES_KEY, tags=[name])
                writes.set_view(self.connection, issues.view_key("jira:EXAMPLE-8"), tags=[name])
                self.connection.commit()
                shown = self.read()[issues.CATEGORIES_SETTING]
                self.assertIn("line break", shown["problem"])
                self.assertNotEqual(shown["digest"], issues.lines_digest(["Alerts", "Ingest"]))
                status, _, answer = self.save(issues.CATEGORIES_SETTING, shown["value"] or "", shown["digest"])
                self.assertEqual(status, 409, answer)
                self.assertEqual(issues.listed(writes.views(self.connection)), [name])
                self.assertEqual(writes.views(self.connection)[issues.view_key("jira:EXAMPLE-8")]["tags"], [name])

    def test_the_digest_tells_one_name_with_a_break_from_two_names(self):
        self.assertNotEqual(issues.lines_digest(["Alerts\nIngest"]), issues.lines_digest(["Alerts", "Ingest"]))

    LEGACY = "Alerts\nIngest"

    def legacy(self):
        """A category whose name holds a line break, with one issue in it."""
        writes.set_view(self.connection, issues.CATEGORIES_KEY, tags=[self.LEGACY, "Paging"])
        writes.set_view(self.connection, issues.view_key("jira:EXAMPLE-8"), tags=[self.LEGACY])
        self.connection.commit()

    def category(self):
        found = issues.with_views({"issues": [{"key": "jira:EXAMPLE-8", "tracker": "Jira"}]}, self.connection)
        return found["categories"], found["issues"][0]["category"]

    def test_removing_a_name_with_a_break_on_issues_and_its_undo_restore_its_issues(self):
        """Review of build/sd-2461, round 2: the line-break refusal sat in the shared validator, so Remove passed
        and its Undo, which lists the name again, was refused: the issues stayed uncategorized."""
        self.legacy()
        removed = issues.categories({"categories": ["Paging"], "before": [self.LEGACY, "Paging"]})(self.connection)
        self.assertEqual(self.category(), (["Paging"], None))
        issues.categories({"categories": [self.LEGACY, "Paging"], "before": removed["categories"]})(self.connection)
        self.assertEqual(self.category(), ([self.LEGACY, "Paging"], self.LEGACY))

    def test_renaming_a_name_with_a_break_away_and_its_undo_keep_its_issues(self):
        self.legacy()
        renamed = issues.categories({"rename": self.LEGACY, "to": "Alerts", "before": [self.LEGACY, "Paging"]})(self.connection)
        self.assertEqual((renamed["moved"], self.category()), (1, (["Alerts", "Paging"], "Alerts")))
        back = issues.categories({"rename": "Alerts", "to": self.LEGACY, "before": renamed["categories"]})(self.connection)
        self.assertEqual((back["moved"], self.category()), (1, ([self.LEGACY, "Paging"], self.LEGACY)))

    def test_a_second_name_with_a_break_does_not_stop_a_rename_of_the_first(self):
        writes.set_view(self.connection, issues.CATEGORIES_KEY, tags=["A\nB", "C\nD"])
        self.connection.commit()
        out = issues.categories({"rename": "A\nB", "to": "Alerts", "before": ["A\nB", "C\nD"]})(self.connection)
        self.assertEqual(out["categories"], ["Alerts", "C\nD"])

    def test_settings_saves_again_once_the_name_with_a_break_is_renamed_on_issues(self):
        self.legacy()
        shown = self.read()[issues.CATEGORIES_SETTING]
        self.assertEqual(self.save(issues.CATEGORIES_SETTING, "Paging", shown["digest"])[0], 409)
        issues.categories({"rename": self.LEGACY, "to": "Alerts", "before": [self.LEGACY, "Paging"]})(self.connection)
        self.connection.commit()
        shown = self.read()[issues.CATEGORIES_SETTING]
        self.assertEqual((shown["problem"], shown["value"]), ("", "Alerts\nPaging"))
        status, _, answer = self.save(issues.CATEGORIES_SETTING, "Paging\nAlerts", shown["digest"])
        self.assertEqual((status, self.category()), (200, (["Paging", "Alerts"], "Alerts")), answer)

    def test_another_key_or_shape_is_refused(self):
        for payload in ({"key": "dashboard.home_tiles", "text": "x", "before": "d"},
                        {"key": "dashboard.realms", "text": "x"},
                        {"key": "dashboard.realms", "text": 3, "before": "d"}):
            self.assertEqual(self.post("/api/settings/list", payload)[0], 400, payload)

    def test_the_review_keys_set_through_the_row_post_and_refuse_a_value_that_is_not_one_word(self):
        status, _, answer = self.post("/api/settings/row", {"key": "adversarial.model", "value": "gpt-fixture", "before": None})
        self.assertEqual((status, answer), (200, {"key": "adversarial.model", "value": "gpt-fixture", "was": None}))
        self.assertEqual(adversarial.settings(self.connection), ("gpt-fixture", adversarial.EFFORT))
        status, _, answer = self.post("/api/settings/row", {"key": "adversarial.effort", "value": "very high", "before": None})
        self.assertEqual(status, 400, answer)
        self.assertEqual(writes.read_settings(self.connection, ["adversarial.effort"]), {})

    def test_the_deep_review_keys_are_global_rows_that_check_their_pattern(self):
        """sd:5784: the Deep review's settings moved from a Management dialog to this section; effort is a select."""
        writes.set_setting(self.connection, "adversarial.deep.agents", "4")
        held = self.read()
        self.assertEqual((held["adversarial.deep.agents"]["value"], held["adversarial.deep.agents"]["source"]), ("4", "database"))
        self.assertEqual(held["adversarial.deep.effort"]["choices"], ["low", "medium", "high", "xhigh", "max"])
        self.assertIn("Unset is opus.", held["adversarial.deep.model"]["description"])
        status, _, answer = self.post("/api/settings/row", {"key": "adversarial.deep.bound_minutes", "value": "120", "before": None})
        self.assertEqual((status, answer["was"]), (200, None))
        self.assertEqual(adversarial.deep_settings(self.connection)["adversarial.deep.bound_minutes"], {"value": "120", "from": "database"})
        status, _, answer = self.post("/api/settings/row", {"key": "adversarial.deep.agents", "value": "40", "before": "4"})
        self.assertEqual(status, 400, answer)
        self.assertIn("from 1 to 16", answer["error"])


    def test_the_automation_logins_are_a_row_this_page_sets_and_checks(self):
        """pack sd:8148, ruling #49297: the list of accounts whose comments are no maintainer comments."""
        key = "contributions.automation_logins"
        self.assertEqual(self.read()[key]["source"], "unset")
        status, _, answer = self.post("/api/settings/row", {"key": key, "value": "scan-account,other-account", "before": None})
        self.assertEqual((status, answer["was"]), (200, None), answer)
        self.assertEqual(writes.read_settings(self.connection, [key])[key], "scan-account,other-account")
        for bad in ("scan account", "scan-account,", "-scan", "a/b"):
            status, _, answer = self.post("/api/settings/row", {"key": key, "value": bad, "before": "scan-account,other-account"})
            self.assertEqual(status, 400, (bad, answer))


def cut(pattern: str, text: str) -> str:
    """The first match of `pattern` in `text`, over lines; a miss fails the test and names the pattern."""
    found = re.search(pattern, text, re.S)
    if found is None:
        raise AssertionError(f"not found: {pattern}")
    return found.group(0)


#: Every id settings.html holds. The stand-in page answers getElementById for these and for an id the script's own markup
#: drew; any other id is null, as in a browser: settings.js asks for a plugin's own list to learn whether it has a view.
PAGE_IDS = sorted(set(re.findall(r'\bid="([\w.-]+)"', HTML)))
#: sd:15772: the page's rows sit in several lists (General's sections, each plugin's view), so settings.js listens on <main>.
#: `fire` is an event that reached <main>: every listener there hears it, as in a browser. `H1` is the page's heading.
PAGE = ("var H1 = El('h1');\n{ const known = new Set(" + json.dumps(PAGE_IDS) + "), made = document.getElementById, one = document.querySelector;\n"
        "  const drawn = id => Object.values(ELS).some(e => String(e.html || '').includes(`id=\"${id}\"`));\n"
        "  document.getElementById = id => known.has(id) || drawn(id) ? made(id) : null;\n"
        "  // `#a li, #b li`: whether one of the lists holds a row.\n"
        "  document.querySelector = sel => { const lists = [...sel.matchAll(/#([\\w.-]+) li/g)].map(m => m[1]); if (sel === 'h1') return H1;\n"
        "    return lists.length ? (lists.some(id => /<li[ >]/.test(String((ELS[id] || {}).html || ''))) ? {} : null) : one(sel); }; }\n"
        "const fire = (type, target) => document.getElementById('main').listeners[type].forEach(f => f({ target }));\n"
        "const press = (attr, data) => fire('click', { closest: s => s === `[data-${attr}]` ? { dataset: data } : null });\n")
#: The two plugins of PLUGINS_DOC as /ui/sections.js names them (SHELL_INSTALLED): each gets a view of its own.
INSTALLED = "window.SHELL_INSTALLED = [{ id: 'bb', label: 'Beta' }, { id: 'aa', label: 'Alpha' }];\n"


class TheThemeMoved(unittest.TestCase):
    def test_settings_holds_the_one_theme_control_and_the_rail_draws_none(self):
        self.assertEqual(re.findall(r'data-theme-choice="(\w+)"', HTML), ["dark", "light", "system"])
        self.assertNotIn("data-theme-choice", SHELL_JS)
        self.assertIn("Settings", GROUPS)


class TheWidthControl(unittest.TestCase):
    """Operator 2026-12-24: the widths are dragged at the panels' edges (shell.js), so the page has no preset control. Its
    Panel widths row says the two kept widths and resets both; a change says Saved (foundation patterns.md § Forms)."""

    def run_page(self, body, rail="null", pane="null"):
        script = (STAND_IN + MARKUP_JS + FETCH_JS + PAGE + f"\nvar KEPT = {{ rail: {rail}, pane: {pane} }}, CALLS = [];\n"
                  "ANSWER = () => [200, { fleet: [], reason: '' }];\n"
                  "const width = (which, low, high) => (...a) => { CALLS.push([which, ...a]);"
                  " if (a.length) KEPT[which] = a[0] === null ? null : Math.min(high, Math.max(low, Math.round(+a[0]))); return KEPT[which]; };\n"
                  "window.shell = { post, getJSON, railWidth: width('rail', 176, 384), paneWidth: width('pane', 320, 720) };\n"
                  + PAGE_JS + "\n(DOC_LISTENERS.DOMContentLoaded || []).forEach(f => f());\nvar R = {};\n" + body
                  + "\nfunction run() { R.calls = CALLS; R.out = ELS['widths-out'].textContent; R.theme = (ELS['theme-saved'] || {}).textContent || '';"
                  " R.att = window.PAGE_ATTENTION; return JSON.stringify(R); }\n")
        result = subprocess.run([OSASCRIPT, "-l", "JavaScript", "-e", script], capture_output=True, text=True, timeout=60, check=False)
        if result.returncode:
            raise AssertionError(result.stderr)
        return json.loads(result.stdout)

    def test_the_page_has_one_reset_and_no_slider_or_preset(self):
        self.assertNotIn('type="range"', HTML)
        self.assertNotIn('name="rail-width"', HTML)
        row = cut(r'<li>\s*<div class="what"><h2 id="width-h">Panel widths</h2>.*?</li>', HTML)
        self.assertIn("Drag the right edge of the sections, or the left edge of the panel on the right", row)
        self.assertIn('<button class="btn quiet" type="button" id="widths-reset">Reset both widths</button>', row)
        self.assertIn('<span class="saved" id="widths-out" role="status"></span>', row)
        # The row is General's, under This browser: each browser keeps its own widths.
        general = cut(r'<div id="view-general">.*?<div id="view-sidebar"', HTML)
        self.assertIn(row, general)
        self.assertLess(general.index('id="browser-h"'), general.index(row))

    def test_the_row_says_both_kept_widths_or_default(self):
        out = self.run_page("", rail="288", pane="480")
        self.assertEqual(out["out"], "Sections 288 px, panel 480 px")
        out = self.run_page("")
        self.assertEqual((out["out"], out["calls"]), ("Sections default, panel default", [["rail"], ["pane"]]))
        self.assertEqual(out["att"]["state"], "ok")
        self.assertEqual(self.run_page("", pane="512")["out"], "Sections default, panel 512 px")

    def test_reset_puts_both_widths_back_and_says_saved(self):
        out = self.run_page("ELS['widths-reset'].listeners.click[0]({});", rail="300", pane="640")
        self.assertEqual(out["calls"], [["rail"], ["pane"], ["rail", None], ["pane", None], ["rail"], ["pane"]])
        self.assertEqual(out["out"], "Sections default, panel default · Saved")

    def test_a_width_dragged_at_either_edge_shows_here(self):
        # The shell says shell:rail-width or shell:pane-width once a dragged width is kept.
        out = self.run_page("KEPT.rail = 263; (DOC_LISTENERS['shell:rail-width'] || [])[0]({ detail: 263 });")
        self.assertEqual(out["out"], "Sections 263 px, panel default · Saved")
        out = self.run_page("KEPT.pane = 400; (DOC_LISTENERS['shell:pane-width'] || [])[0]({ detail: 400 });", rail="200")
        self.assertEqual(out["out"], "Sections 200 px, panel 400 px · Saved")

    def test_a_theme_choice_says_saved(self):
        out = self.run_page("ELS['theme'].listeners.click[0]({ target: { closest: s => s === '[data-theme-choice]' ? {} : null } });")
        self.assertEqual(out["theme"], "Saved")
        self.assertEqual(self.run_page("ELS['theme'].listeners.click[0]({ target: { closest: () => null } });")["theme"], "")


#: The document /api/settings answers in the script tests: one key unset by default, one held in the database.
FLEET_DOC = {"read": "2026-10-14T12:00:00+00:00", "reason": "", "fleet": [
    {"key": "fleet_owners", "value": None, "source": "default", "description": "Comma-separated GitHub logins.", "choices": None},
    {"key": "copilot_review", "value": "deep", "source": "database", "description": "When sd-ship requests a Copilot review.",
     "choices": ["deep", "never", "always"]}]}


class TheFleetSection(unittest.TestCase):
    """sd:3989: settings.js draws one row per fleet key with its source, saves a change at once and says what came of it."""

    def run_page(self, body, answer):
        script = (STAND_IN + MARKUP_JS + FETCH_JS + PAGE + f"\nANSWER = {answer};\n"
                  "window.shell = { post, getJSON, railWidth: () => null, paneWidth: () => null };\n" + PAGE_JS
                  + "\nconst flush = async () => { for (let i = 0; i < 200; i++) await null; };\nvar R = {};\n"
                  "(async () => { try { (DOC_LISTENERS.DOMContentLoaded || []).forEach(f => f()); await flush();\n" + body
                  + "\n} catch (e) { OUT.error = String(e) + ' ' + e.stack; } })();\n"
                  "function run() { OUT.R = R; OUT.list = ELS.fleet.html; OUT.note = ELS['fleet-note'].textContent; return JSON.stringify(OUT); }\n")
        result = subprocess.run([OSASCRIPT, "-l", "JavaScript", "-e", script], capture_output=True, text=True, timeout=60, check=False)
        if result.returncode:
            raise AssertionError(result.stderr)
        out = json.loads(result.stdout)
        self.assertIsNone(out["error"])
        return out

    def answer(self, post, doc=FLEET_DOC):
        return f"(path, body) => path === '/api/settings' ? [200, {json.dumps(doc)}] : {post}"

    CHANGE = "fire('change', { dataset: { key: 'copilot_review' }, value: 'never' }); await flush();"

    def test_each_key_draws_its_value_source_and_control(self):
        out = self.run_page("", self.answer("[500, {}]"))
        self.assertEqual(out["gets"], ["/api/settings"])
        self.assertIn('<h3 id="f-fleet_owners-h">sd.fleet_owners</h3>', out["list"])
        self.assertIn('<input class="fld" id="f-fleet_owners" data-key="fleet_owners" type="text" value="" placeholder="unset"', out["list"])
        self.assertIn('<option value="deep" selected>deep</option><option value="never">never</option>', out["list"])
        self.assertIn("unset · default applies", out["list"])
        self.assertIn("workflow database", out["list"])
        self.assertEqual(out["note"], "One value serves every machine. A change saves at once.")

    def test_a_change_posts_the_key_and_value_reads_again_and_says_saved(self):
        out = self.run_page(self.CHANGE + " R.out = ELS['f-copilot_review-out'].textContent;",
                            self.answer("[200, { key: 'copilot_review', value: 'never', was: 'deep', database: true }]"))
        self.assertEqual(out["posts"], [["/api/settings/fleet", {"key": "copilot_review", "value": "never", "before": "deep"}, 64]])
        self.assertEqual(out["gets"], ["/api/settings"] * 2)
        self.assertEqual(out["R"]["out"], "Saved")

    def test_this_machines_switch_is_a_section_of_its_own_and_saves_as_a_fleet_key_does(self):
        """sd:16666: a stored value that is neither choice is shown as it is, not as the first choice, which reads as on.
        Unset shows the value it reads as, off; a stored value that is no text is not unset, so it shows no choice."""
        both = '<option value="on">on</option><option value="off">off</option>'
        for value, source, options in ((None, "default", '<option value="on">on</option><option value="off" selected>off</option>'),
                                       (None, "file", f'<option value="" selected disabled>unset</option>{both}'),
                                       ("yes", "file", f'<option value="" selected disabled>yes</option>{both}')):
            row = {"key": "builder_sandbox", "value": value, "source": source, "description": "Sandbox.", "choices": ["on", "off"], "default": "off"}
            out = self.run_page("R.list = ELS.machine.html; R.note = ELS['machine-note'].textContent;"
                                " fire('change', { dataset: { key: 'builder_sandbox' }, value: 'on' }); await flush();"
                                " R.out = ELS['f-builder_sandbox-out'].textContent;",
                                self.answer(f"[200, {{ key: 'builder_sandbox', value: 'on', was: {json.dumps(value)}, database: false }}]",
                                            {**FLEET_DOC, "host": "alpha-mac", "machine": [row]}))
            self.assertIn(f">{options}</select>", out["R"]["list"])
            self.assertIn("sd.builder_sandbox", out["R"]["list"])
            self.assertNotIn("builder_sandbox", out["list"])
            self.assertEqual(out["posts"], [["/api/settings/fleet", {"key": "builder_sandbox", "value": "on", "before": value}, 64]])
            self.assertEqual(out["R"]["out"], "Saved")
        self.assertEqual(out["R"]["note"], "For alpha-mac, the machine this dashboard runs on; each other machine keeps its own. A change saves at once.")

    def test_a_replaced_value_that_differs_from_the_shown_one_is_named(self):
        out = self.run_page(self.CHANGE + " R.out = ELS['f-copilot_review-out'].textContent;",
                            self.answer("[200, { key: 'copilot_review', value: 'never', was: 'always', database: true }]"))
        self.assertEqual(out["R"]["out"], "Saved · it held always, not deep as shown")

    def test_a_refusal_keeps_the_typed_value_and_says_why(self):
        out = self.run_page(self.CHANGE + " R.out = ELS['f-copilot_review-out'].textContent;",
                            self.answer("[400, { error: 'sd config set sd.copilot_review refused: no' }]"))
        self.assertEqual(out["R"]["out"], "Not saved: sd config set sd.copilot_review refused: no")
        self.assertEqual(out["gets"], ["/api/settings"], "a refusal read again and dropped what was typed")

    def test_an_unknown_outcome_says_so_and_reads_again(self):
        out = self.run_page(self.CHANGE + " R.out = ELS['f-copilot_review-out'].textContent;",
                            self.answer("[504, { error: 'sd config set ran past its 5 seconds', unknown: true }]"))
        self.assertEqual(out["R"]["out"], "Outcome unknown: sd config set ran past its 5 seconds. The value shown is the one read after.")
        self.assertEqual(out["gets"], ["/api/settings"] * 2)

    def test_a_row_change_posts_the_value_shown_and_a_409_reads_again(self):
        """sd:5109: the Dashboard rows draw from the same read; a set names the value shown, and a stale row reads again."""
        doc = {**FLEET_DOC, "dashboard": [{"key": "adversarial.model", "value": "gpt-fixture", "source": "database",
                                           "description": "The review's model.", "choices": None}], "dashboard_reason": ""}
        change = ("fire('change', { dataset: { key: 'adversarial.model' }, value: 'gpt-other' });"
                  " await flush(); R.out = ELS['f-adversarial.model-out'].textContent; R.rows = ELS.dashboard.html;")
        out = self.run_page(change, self.answer("[409, { error: 'adversarial.model changed since it was read; read it again', reload: true }]", doc))
        self.assertIn('<h3 id="f-adversarial.model-h">adversarial.model</h3>', out["R"]["rows"])
        self.assertEqual(out["posts"], [["/api/settings/row", {"key": "adversarial.model", "value": "gpt-other", "before": "gpt-fixture"}, 64]])
        self.assertEqual(out["gets"], ["/api/settings"] * 2)
        self.assertEqual(out["R"]["out"], "Not saved: adversarial.model changed since it was read; read it again. The value shown is the one read now.")

    LIST = {"key": "dashboard.realms", "value": "realm|work|Work|/repos/example-work/*\n", "lines": True, "source": "database",
            "problem": "", "digest": "d" * 64, "description": "Tasks' realm views.", "choices": None}

    def test_a_list_draws_a_text_area_and_save_posts_its_text_with_the_digest_shown(self):
        """sd:5109: a dashboard list saves on Save, not on change, with the digest of the source and text the page read."""
        doc = {**FLEET_DOC, "dashboard": [self.LIST], "dashboard_reason": ""}
        save = ("R.list = ELS.dashboard.html; document.getElementById('f-dashboard.realms').value = 'realm|lab|Lab|/repos/lab';"
                " fire('change', { dataset: {} }); await flush(); R.after_change = OUT.posts.length;"
                " press('save', { save: 'dashboard.realms' });"
                " await flush(); R.out = ELS['f-dashboard.realms-out'].textContent;")
        out = self.run_page(save, self.answer("[200, { key: 'dashboard.realms', value: 'realm|lab|Lab|/repos/lab', was: 'realm|work|Work|/repos/example-work/*\\n', digest: 'e' }]", doc))
        self.assertIn('<textarea class="fld" id="f-dashboard.realms" data-list="dashboard.realms"', out["R"]["list"])
        self.assertIn(">workflow database</span>", out["R"]["list"])
        self.assertEqual(out["R"]["after_change"], 0, "a list saved on change")
        self.assertEqual(out["posts"], [["/api/settings/list", {"key": "dashboard.realms", "text": "realm|lab|Lab|/repos/lab", "before": "d" * 64}, 64]])
        self.assertEqual(out["R"]["out"], "Saved")

    def test_a_list_keeps_a_leading_line_feed(self):
        """sd:12298: the parser drops a LF right after <textarea>, so a list that opens with one lost it."""
        doc = {**FLEET_DOC, "dashboard": [{**self.LIST, "value": "\nrealm|work|Work|/repos/example-work/*\n"}], "dashboard_reason": ""}
        out = self.run_page("R.list = ELS.dashboard.html;", self.answer("[200, {}]", doc))
        self.assertEqual(parsed_text(out["R"]["list"], "textarea"), ["\nrealm|work|Work|/repos/example-work/*\n"])

    def test_a_list_save_refused_keeps_the_text_and_names_the_problem(self):
        doc = {**FLEET_DOC, "dashboard": [self.LIST], "dashboard_reason": ""}
        save = ("press('save', { save: 'dashboard.realms' });"
                " await flush(); R.out = ELS['f-dashboard.realms-out'].textContent;")
        out = self.run_page(save, self.answer("[400, { error: 'dashboard.realms was not saved: line 1: not realm|<id>|<label>|<glob>: x.' }]", doc))
        self.assertEqual(out["R"]["out"], "Not saved: dashboard.realms was not saved: line 1: not realm|<id>|<label>|<glob>: x.")
        self.assertEqual(out["gets"], ["/api/settings"])

    def test_a_list_kept_through_another_settings_save_still_posts_the_digest_it_was_drawn_with(self):
        """A kept text saved with the digest of a newer read would write over a change it never showed."""
        doc = {**FLEET_DOC, "dashboard": [self.LIST], "dashboard_reason": ""}
        newer = {**doc, "dashboard": [{**self.LIST, "value": "changed elsewhere", "digest": "e" * 64}]}
        body = ("document.getElementById('f-dashboard.realms').value = 'typed'; " + self.CHANGE
                + " press('save', { save: 'dashboard.realms' }); await flush();")
        out = self.run_page(body, f"(path, body) => path === '/api/settings' ? [200, OUT.gets.length < 2 ? {json.dumps(doc)} : {json.dumps(newer)}]"
                                  " : path === '/api/settings/list' ? [409, { error: 'changed' }] : [200, { was: 'deep' }]")
        self.assertEqual(out["posts"][1], ["/api/settings/list", {"key": "dashboard.realms", "text": "typed", "before": "d" * 64}, 64])

    def test_a_failed_read_names_its_reason_and_draws_no_row(self):
        out = self.run_page("", self.answer("[500, {}]", {"read": "x", "fleet": None, "reason": "sd config list sd exited 1: hub refused"}))
        self.assertEqual(out["note"], "Not read: sd config list sd exited 1: hub refused.")
        self.assertEqual(out["list"], "")


#: sd:15913: what the companions picker draws from. The registry holds alpha, beta and gamma; the stored value holds a
#: line of `gone`, a repository the registry does not hold, and a line of alpha that names `lost`, another one.
EX = "~/repos/example/"
REGISTERED = [EX + "alpha", EX + "beta", EX + "gamma"]
STORED = f"{EX}gone={EX}alpha;{EX}alpha={EX}beta,{EX}lost"
COMPANIONS = {"key": "status_companions", "source": "database", "choices": None,
              "description": "Repos the status report shows beside the one it runs in."}
PICK_ALPHA = f"fire('change', {{ dataset: {{ companions: 'repo' }}, value: '{EX}alpha' }});"
BOXES = r'<input type="checkbox" data-companion="([^"]*)"( checked)?>'


def tick(name: str, checked: bool = True) -> str:
    """The page script of a tick, or an untick, of `name`'s box under the repository picked; the box is T."""
    return (f"var T = {{ dataset: {{ companion: '{EX}{name}' }}, checked: {json.dumps(checked)} }}; fire('change', T); await flush();"
            " R.out = ELS['f-status_companions-out'].textContent; R.checked = T.checked;")


class TheRegisteredRepositories(unittest.TestCase):
    """sd:15913: /api/settings names each registered repository as the `repo` table spells it, the spelling
    `sd.status_companions` holds; a read with no connection is None, never an empty registry."""

    def setUp(self):
        self.home = pack_home(self) / "home"

    def test_the_read_lists_each_registered_path_in_path_order(self):
        with contextlib.closing(connect(home=self.home)) as connection:
            for path in (EX + "beta", EX + "alpha"):
                upsert_repo(connection, path)
            connection.commit()
            doc = settings_screen.document(now="2026-12-26T12:00:00+00:00", connection=connection)
        self.assertEqual(doc["registered"], [EX + "alpha", EX + "beta"])

    def test_a_read_with_no_connection_is_none(self):
        self.assertIsNone(settings_screen.document(now="2026-12-26T12:00:00+00:00")["registered"])


class TheCompanionsPicker(unittest.TestCase):
    """sd:15913: the Fleet row of sd.status_companions is a picker: a repository, then a box per other repository, ticked
    for each companion. A tick saves the whole value at once with the picked repository's line changed and no other."""

    def run_page(self, body, answer):
        return TheFleetSection("run_page").run_page(body, answer)

    def answer(self, value=STORED, refuse=None, registered=REGISTERED, reads=None, elsewhere=None,
               down="[500, { error: 'the hub is down' }]", rows=(), lost=None):
        """The read answers the stored value, which a fleet post replaces unless `refuse` names the 400 it answers or the
        post names another value as the one it was built on (409).
        Only the first `reads` reads answer it; a later one answers `down`, as read number `lost` and every other post do. `elsewhere` is
        the value another session stores right after the page's first read. `rows` are the Fleet rows before the
        picker's; a post of one of them answers and leaves the stored value."""
        doc = json.dumps({**FLEET_DOC, "fleet": [], "registered": registered})
        post = (f"return [400, {{ error: {json.dumps(refuse)} }}];" if refuse
                else "const was = held; held = body.value; return [200, { key: body.key, value: held, was, database: true }];")
        return (f"(() => {{ let held = {json.dumps(value)}; const down = {down}; return (path, body) => {{"
                f" if (path === '/api/settings') {{ if (OUT.gets.length > {'Infinity' if reads is None else reads} || OUT.gets.length === {json.dumps(lost)}) return down;"
                f" const read = [200, {{ ...{doc}, fleet: [...{json.dumps(list(rows))}, {{ ...{json.dumps(COMPANIONS)}, value: held }}] }}];"
                f" if (OUT.gets.length === 1) held = {json.dumps(elsewhere)} ?? held; return read; }}"
                f" if (path !== '/api/settings/fleet') return down;"
                f" if (body.key !== 'status_companions') return [200, {{ key: body.key, value: body.value, was: null, database: true }}];"
                f" if (body.before !== held) return [409, {{ error: 'sd.status_companions changed since it was read', reload: true }}];"
                f" {post} }}; }})()")

    def posted(self, out):
        self.assertEqual([(path, body["key"]) for path, body, _ in out["posts"]], [("/api/settings/fleet", "status_companions")] * len(out["posts"]))
        return [body["value"] for _, body, _ in out["posts"]]

    def test_the_picker_draws_each_repository_and_the_picked_ones_companions_first(self):
        out = self.run_page("", self.answer())
        self.assertIn('<h3 id="f-status_companions-h">sd.status_companions</h3><p>Repos the status report shows', out["list"])
        self.assertIn('<label for="f-status_companions">Repository</label>', out["list"])
        self.assertIn('<select class="fld" id="f-status_companions" data-companions="repo">', out["list"])
        self.assertNotIn('data-key="status_companions" type="text"', out["list"], "the raw line is still a field")
        # The repositories with a line first, as the value orders them, then the rest; the first one is picked.
        self.assertEqual(re.findall(r'<optgroup label="([^"]*)">', out["list"]), ["With companions", "No companions"])
        self.assertEqual(re.findall(r'<option value="([^"]*)"( selected)?>([^<]*)</option>', out["list"]),
                         [(EX + "gone", " selected", EX + "gone (not registered)"), (EX + "alpha", "", EX + "alpha"),
                          (EX + "beta", "", EX + "beta"), (EX + "gamma", "", EX + "gamma"), (EX + "lost", "", EX + "lost (not registered)")])
        self.assertEqual(re.findall(BOXES, out["list"]),
                         [(EX + "alpha", " checked"), (EX + "beta", ""), (EX + "gamma", ""), (EX + "lost", "")])
        self.assertIn('<label class="sr" for="f-status_companions-q">Filter repositories</label>', out["list"])
        self.assertIn(">workflow database</span>", out["list"])
        self.assertIn('<span class="saved" id="f-status_companions-out" role="status"></span>', out["list"])
        self.assertEqual(out["posts"], [])

    def test_picking_a_repository_draws_its_companions_and_the_filter_narrows_them(self):
        body = (PICK_ALPHA + " R.boxes = ELS['f-status_companions-list'].html;"
                " fire('input', { dataset: { companions: 'filter' }, value: ' GAM' }); R.some = ELS['f-status_companions-list'].html;"
                " fire('input', { dataset: { companions: 'filter' }, value: 'zzz' }); R.none = ELS['f-status_companions-list'].html;")
        out = self.run_page(body, self.answer())
        self.assertEqual(re.findall(BOXES, out["R"]["boxes"]),
                         [(EX + "beta", " checked"), (EX + "lost", " checked"), (EX + "gamma", ""), (EX + "gone", "")])
        self.assertIn(f'<span>{EX}lost</span> <small>not registered</small>', out["R"]["boxes"])
        self.assertNotIn(f'<span>{EX}beta</span> <small>', out["R"]["boxes"])
        self.assertEqual(re.findall(BOXES, out["R"]["some"]), [(EX + "gamma", "")])
        self.assertEqual(out["R"]["none"], '<p class="src">No repository matches the filter.</p>')
        self.assertEqual(out["posts"], [], "a pick or a filter saved")

    def test_a_tick_posts_the_picked_repositorys_line_and_leaves_the_others(self):
        out = self.run_page(PICK_ALPHA + tick("gamma"), self.answer())
        self.assertEqual(self.posted(out), [f"{EX}gone={EX}alpha;{EX}alpha={EX}beta,{EX}lost,{EX}gamma"])
        # Three reads: the page's, the tick's own before it builds the value, and the one after the save.
        self.assertEqual((out["R"]["out"], out["gets"]), ("Saved", ["/api/settings"] * 3))
        # The row drawn from the read after: alpha is still the repository picked, and gamma is ticked. No mirror line.
        self.assertIn(f'<option value="{EX}alpha" selected>', out["list"])
        self.assertEqual(re.findall(BOXES, out["list"]),
                         [(EX + "beta", " checked"), (EX + "lost", " checked"), (EX + "gamma", " checked"), (EX + "gone", "")])

    def test_unticking_the_last_companion_drops_that_repositorys_line(self):
        out = self.run_page(tick("alpha", False), self.answer())
        self.assertEqual(self.posted(out), [f"{EX}alpha={EX}beta,{EX}lost"])
        self.assertEqual(out["R"]["out"], "Saved")
        # gone had no row and now no line: the picker lists it no longer, and picks the first repository with a line.
        self.assertEqual(re.findall(r'<option value="([^"]*)"( selected)?>', out["list"]),
                         [(EX + "alpha", " selected"), (EX + "beta", ""), (EX + "gamma", ""), (EX + "lost", "")])

    def test_a_path_the_registry_does_not_hold_survives_a_save(self):
        out = self.run_page(PICK_ALPHA + tick("beta", False), self.answer())
        self.assertEqual(self.posted(out), [f"{EX}gone={EX}alpha;{EX}alpha={EX}lost"])

    def test_a_second_line_of_the_picked_repository_goes_with_the_first(self):
        """`companions` reads a repository's first line, so a later one left behind would become its companions."""
        out = self.run_page(PICK_ALPHA + tick("beta", False), self.answer(f"{EX}alpha={EX}beta;{EX}beta={EX}gamma;{EX}alpha={EX}gamma"))
        self.assertEqual(self.posted(out), [f"{EX}beta={EX}gamma"])

    def test_a_refused_save_puts_the_box_back_and_says_why(self):
        out = self.run_page(PICK_ALPHA + tick("gamma"), self.answer(refuse="sd config set sd.status_companions refused: no"))
        self.assertEqual(self.posted(out), [f"{EX}gone={EX}alpha;{EX}alpha={EX}beta,{EX}lost,{EX}gamma"])
        self.assertEqual(out["R"]["out"], "Not saved: sd config set sd.status_companions refused: no")
        self.assertIs(out["R"]["checked"], False, "the box still shows a tick that was not saved")
        self.assertEqual(out["gets"], ["/api/settings"] * 2, "a refusal read again after it and dropped the row's reason")

    def test_the_last_companion_of_all_posts_an_empty_value_which_the_row_refuses_as_the_field_did(self):
        hint = "sd.status_companions takes a value; unset the shared row with sd config unset --shared sd.status_companions"
        out = self.run_page(tick("beta", False), self.answer(f"{EX}alpha={EX}beta", refuse=hint))
        self.assertEqual(self.posted(out), [""])
        self.assertEqual((out["R"]["out"], out["R"]["checked"]), (f"Not saved: {hint}", True))

    def test_two_ticks_in_a_row_save_one_after_the_other_each_on_the_value_the_last_left(self):
        body = (PICK_ALPHA + f" fire('change', {{ dataset: {{ companion: '{EX}gamma' }}, checked: true }});"
                f" fire('change', {{ dataset: {{ companion: '{EX}beta' }}, checked: false }}); await flush();")
        out = self.run_page(body, self.answer())
        self.assertEqual(self.posted(out), [f"{EX}gone={EX}alpha;{EX}alpha={EX}beta,{EX}lost,{EX}gamma",
                                            f"{EX}gone={EX}alpha;{EX}alpha={EX}lost,{EX}gamma"])

    def test_a_tick_saves_under_the_repository_picked_when_it_was_made(self):
        body = (PICK_ALPHA + f" fire('change', {{ dataset: {{ companion: '{EX}gamma' }}, checked: true }});"
                f" fire('change', {{ dataset: {{ companions: 'repo' }}, value: '{EX}beta' }}); await flush();")
        out = self.run_page(body, self.answer())
        self.assertEqual(self.posted(out), [f"{EX}gone={EX}alpha;{EX}alpha={EX}beta,{EX}lost,{EX}gamma"])

    def test_a_registry_that_did_not_read_or_holds_nothing_keeps_the_plain_field(self):
        registries: tuple[list[str] | None, ...] = (None, [])
        for registered in registries:
            out = self.run_page("", self.answer(registered=registered))
            self.assertIn(f'<input class="fld" id="f-status_companions" data-key="status_companions" type="text" value="{STORED}"', out["list"])
            self.assertNotIn("data-companion", out["list"])

    #: Four registered repositories, two of them with a line.
    FOUR = [EX + name for name in ("alpha", "beta", "gamma", "delta")]
    TWO = f"{EX}alpha={EX}beta;{EX}gamma={EX}delta"

    def test_the_repository_shown_stays_picked_once_its_last_companion_goes(self):
        """Review of sd:15913: nothing was picked until the select changed, so the picker moved on to the next
        repository with a line, and the next tick wrote under that one."""
        out = self.run_page(tick("beta", False) + tick("beta"), self.answer(self.TWO, registered=self.FOUR))
        self.assertEqual(self.posted(out), [f"{EX}gamma={EX}delta", f"{EX}gamma={EX}delta;{EX}alpha={EX}beta"])
        self.assertIn(f'<option value="{EX}alpha" selected>', out["list"])

    def test_a_plugin_refresh_that_fails_leaves_the_picker_its_registry(self):
        """Review of sd:15913: a plugin action reads again for the Plugins part alone. A read that failed cleared the
        registry under the Fleet row still drawn, and the next filter, pick or tick threw."""
        body = ("document.getElementById('repo-url').value = 'https://example.test/example/extras.git'; ELS['repo-add'].listeners.click[0]({});"
                " await flush(); R.plugins = ELS['plugins-out'].textContent;"
                " fire('input', { dataset: { companions: 'filter' }, value: 'gam' }); R.some = ELS['f-status_companions-list'].html;"
                " fire('input', { dataset: { companions: 'filter' }, value: '' }); " + PICK_ALPHA
                + " R.boxes = ELS['f-status_companions-list'].html;")
        out = self.run_page(body, self.answer(reads=1))
        self.assertEqual((out["R"]["plugins"], out["gets"]), ("Outcome unknown: the hub is down", ["/api/settings"] * 2))
        self.assertIn('data-companions="repo"', out["list"], "the Fleet row is no longer the picker")
        self.assertEqual(re.findall(BOXES, out["R"]["some"]), [(EX + "gamma", "")])
        self.assertEqual(re.findall(BOXES, out["R"]["boxes"]),
                         [(EX + "beta", " checked"), (EX + "lost", " checked"), (EX + "gamma", ""), (EX + "gone", "")])

    def test_a_tick_builds_on_the_value_read_now_not_the_one_the_page_drew(self):
        """Review of sd:15913: the page built the whole value from its read at load, so a line another session had
        changed since went back to what the page first saw."""
        out = self.run_page(tick("delta"), self.answer(self.TWO, registered=self.FOUR, elsewhere=f"{EX}alpha={EX}beta;{EX}gamma={EX}alpha"))
        self.assertEqual(self.posted(out), [f"{EX}alpha={EX}beta,{EX}delta;{EX}gamma={EX}alpha"])
        self.assertEqual((out["R"]["out"], out["gets"]), ("Saved", ["/api/settings"] * 3))
        # The row drawn after shows the other session's line too: gamma now lists alpha.
        self.assertEqual(re.findall(r'<optgroup label="With companions">(.*?)</optgroup>', out["list"])[0].count("<option"), 2)

    def test_a_tick_on_a_value_that_changes_before_its_post_saves_nothing_and_says_so(self):
        """sd:15942: the value changes between the tick's own read and its post. The page reads again and shows the change."""
        changed = f"{EX}alpha={EX}gamma"
        answer = self.answer().replace("if (OUT.gets.length === 1) held = null ?? held;", f"if (OUT.gets.length === 2) held = '{changed}';")
        self.assertIn(changed, answer)
        out = self.run_page(PICK_ALPHA + tick("beta", False), answer)
        self.assertEqual([body["before"] for _, body, _ in out["posts"]], [STORED])
        self.assertEqual((out["R"]["out"], out["R"]["checked"]),
                         ("Not saved: sd.status_companions changed since it was read. The value shown is the one read now.", False))
        self.assertEqual([name for name, on in re.findall(BOXES, out["list"]) if on], [EX + "gamma"])

    def test_a_tick_whose_read_fails_posts_nothing_puts_the_box_back_and_says_why(self):
        unread = "[200, { fleet: null, reason: 'sd config list sd exited 1' }]"
        for down, why in ((None, "the hub is down"), (unread, "sd config list sd exited 1")):
            answer = self.answer(reads=1) if down is None else self.answer(reads=1, down=down)
            out = self.run_page(PICK_ALPHA + tick("gamma"), answer)
            self.assertEqual(out["posts"], [], "a tick saved a value built from what the page drew")
            self.assertEqual((out["R"]["out"], out["R"]["checked"], out["gets"]),
                             (f"Not saved: the value was not read again first: {why}", False, ["/api/settings"] * 2))

    #: A browser's focus over the Fleet list, which the stand-in page does not hold: each draw makes the owners field and
    #: the boxes anew, an element a draw removed holds the focus no longer, and focusing one element blurs the one that
    #: held it. OWNERS() is the fleet_owners field, unset in these tests, BOX(name) a companion's box, and PART(kind) the
    #: picker's repository select ('repo') or its filter field ('filter'), which keeps the selection it was given.
    FOCUS = ("let DRAWN = []; const drew = ELS.fleet.replaceChildren;\n"
             "const focusOn = e => { const was = document.activeElement; document.activeElement = e;"
             " if (was && was !== e) (was.listeners.blur || []).splice(0).forEach(f => f()); };\n"
             "ELS.fleet.replaceChildren = f => { drew(f); if (DRAWN.includes(document.activeElement)) document.activeElement = null;\n"
             "  for (const e of DRAWN) e.isConnected = false;\n"
             "  const owners = ELS['f-fleet_owners'] = El('f-fleet_owners'); owners.defaultValue = '';\n"
             "  owners.dispatchEvent = ev => fire(ev.type, { dataset: { key: 'fleet_owners' }, value: owners.value });\n"
             "  DRAWN = [owners, ...[...f.parsed.matchAll(/data-companion=\"([^\"]*)\"/g)].map(m => Object.assign(El('box'), { dataset: { companion: m[1] } }))];\n"
             "  for (const [id, kind] of [['f-status_companions', 'repo'], ['f-status_companions-q', 'filter']]) {\n"
             "    const e = ELS[id] = Object.assign(El(id), { id, dataset: { companions: kind }, value: ELS[id]?.value ?? '' });\n"
             "    if (kind === 'filter') e.setSelectionRange = (a, b) => { e.selectionStart = a; e.selectionEnd = b; };\n"
             "    DRAWN.push(e); }\n"
             "  for (const e of DRAWN) { e.isConnected = true; e.focus = () => focusOn(e); } };\n"
             "ELS.fleet.replaceChildren({ parsed: ELS.fleet.html });\n"
             "document.querySelectorAll = sel => sel === '#f-status_companions-list input' ? DRAWN.filter(e => e.dataset.companion) : [];\n"
             "const PART = kind => DRAWN.find(e => e.dataset.companions === kind);\n"
             f"const OWNERS = () => ELS['f-fleet_owners'], BOX = name => DRAWN.find(e => e.dataset.companion === '{EX}' + name);\n")

    def test_a_field_typed_in_while_a_tick_saves_keeps_the_focus_and_sends_nothing(self):
        """Lane review of sd:15913: a tick remembered that its box held the focus and took it back after the save's
        draw. The owners field the operator had moved to lost it, and a field left sends what it holds: half a login."""
        body = (self.FOCUS + "BOX('beta').focus(); fire('change', Object.assign(BOX('beta'), { checked: true }));"
                " OWNERS().focus(); OWNERS().value = 'exa'; await flush();"
                " R.focus = document.activeElement === OWNERS(); R.value = OWNERS().value; R.said = ELS['f-fleet_owners-out'].textContent;")
        out = self.run_page(body, self.answer(rows=[FLEET_DOC["fleet"][0]]))
        self.assertEqual([sent for _, sent, _ in out["posts"]],
                         [{"key": "status_companions", "value": f"{EX}gone={EX}alpha,{EX}beta;{EX}alpha={EX}beta,{EX}lost", "before": STORED}],
                         "the box took the focus back, and the field sent a value nobody finished")
        self.assertEqual((out["R"]["focus"], out["R"]["value"], out["R"]["said"]), (True, "exa", "Not saved yet"))

    def test_a_box_that_holds_the_focus_as_the_row_draws_again_gets_it_back(self):
        body = (self.FOCUS + "const ticked = BOX('beta'); ticked.focus(); fire('change', Object.assign(ticked, { checked: true }));"
                " await flush(); R.focus = document.activeElement === BOX('beta'); R.drawn = BOX('beta') !== ticked;")
        out = self.run_page(body, self.answer(rows=[FLEET_DOC["fleet"][0]]))
        self.assertEqual((out["R"]["focus"], out["R"]["drawn"]), (True, True))

    def test_the_filter_or_select_that_holds_the_focus_as_the_row_draws_again_gets_it_back(self):
        """sd:15957: the draw after a save replaced the filter and gave the focus back to a box only, so the next key typed
        went to the shell's shortcuts."""
        body = (self.FOCUS + "fire('change', Object.assign(BOX('beta'), { checked: true })); const was = PART('KIND'); was.focus();"
                " was.setSelectionRange?.(1, 2); await flush(); const now = document.activeElement;"
                " R.focus = now === PART('KIND'); R.drawn = now !== was; R.caret = [now?.selectionStart ?? null, now?.selectionEnd ?? null];")
        for kind, caret in (("filter", [1, 2]), ("repo", [None, None])):
            with self.subTest(kind=kind):
                out = self.run_page(body.replace("KIND", kind), self.answer(rows=[FLEET_DOC["fleet"][0]]))
                self.assertEqual(out["R"], {"focus": True, "drawn": True, "caret": caret})

    def test_a_refusal_stays_in_sight_after_the_ticks_queued_behind_it(self):
        """sd:15957: a tick queued behind a refused one said Saved in its place, so nobody saw which change failed."""
        beta, hint = f"{EX}alpha={EX}beta", "sd.status_companions takes a value"
        answer = self.answer(beta).replace("const was = held;", f"if (!body.value) return [400, {{ error: '{hint}' }}]; const was = held;")
        self.assertIn(hint, answer)
        said = " R.out = ELS['f-status_companions-out'].textContent;"
        two = (f"fire('change', {{ dataset: {{ companion: '{EX}beta' }}, checked: false }});"
               f" fire('change', {{ dataset: {{ companion: '{EX}gamma' }}, checked: true }}); await flush();" + said)
        out = self.run_page(two, answer)
        self.assertEqual(self.posted(out), ["", f"{beta},{EX}gamma"])
        self.assertEqual(out["R"]["out"], f"Saved. Earlier, {EX}beta under {EX}alpha: Not saved: {hint}")
        # A tick made once the queue is done starts over: the operator has seen it.
        self.assertEqual(self.run_page(two + tick("gone"), answer)["R"]["out"], "Saved")

    #: Two ticks made in a row under alpha, the second one queued behind the first one's save.
    TWO_TICKS = (PICK_ALPHA + f" fire('change', {{ dataset: {{ companion: '{EX}gamma' }}, checked: true }});"
                 f" fire('change', {{ dataset: {{ companion: '{EX}gone' }}, checked: true }}); await flush();")
    UNREAD = "[200, { fleet: null, reason: 'sd config list sd exited 1' }]"

    def test_a_tick_queued_behind_a_read_that_brought_no_rows_still_saves(self):
        """Lane review of sd:15913: the read after the first save brought no Fleet rows, so the page drew none, and the
        tick queued behind it stopped at the missing row: no read, no post and no word."""
        out = self.run_page(self.TWO_TICKS + " R.out = ELS['f-status_companions-out'].textContent;", self.answer(lost=3, down=self.UNREAD))
        self.assertEqual(self.posted(out), [f"{EX}gone={EX}alpha;{EX}alpha={EX}beta,{EX}lost,{EX}gamma",
                                            f"{EX}gone={EX}alpha;{EX}alpha={EX}beta,{EX}lost,{EX}gamma,{EX}gone"])
        # The second tick's own read and the read after its save brought the rows again: the row says Saved.
        self.assertEqual((out["R"]["out"], out["gets"]), ("Saved", ["/api/settings"] * 5))
        self.assertEqual(re.findall(BOXES, out["list"]), [(EX + name, " checked") for name in ("beta", "lost", "gamma", "gone")])

    def test_an_answer_for_a_row_no_longer_drawn_follows_the_sections_note(self):
        """The row's status left with the row, so the answer goes where no draw removes it: after the section's note."""
        out = self.run_page(self.TWO_TICKS, self.answer(reads=2, down=self.UNREAD))
        self.assertEqual(self.posted(out), [f"{EX}gone={EX}alpha;{EX}alpha={EX}beta,{EX}lost,{EX}gamma"])
        self.assertEqual((out["list"], out["gets"]), ("", ["/api/settings"] * 4))
        self.assertEqual(out["note"], "Not read: sd config list sd exited 1. sd.status_companions: Saved."
                                      " sd.status_companions: Not saved: the value was not read again first: sd config list sd exited 1.")


#: The /api/settings document the plugin script tests draw (sd:15418): two registered plugins, one with a description and
#: one without, and an Install list of one installable manifest and one whose prefix another plugin holds.
PLUGINS_DOC: dict = {**FLEET_DOC, "plugins": [], "plugins_reason": "", "restart": [], "installed": [
    {"prefix": "aa", "root": "/example/alpha", "description": "Adds alpha's rows.",
     "loaded": True, "loaded_head": "a" * 40, "skipped": "", "problem": ""},
    {"prefix": "bb", "root": "/example/beta", "description": None, "loaded": True,
     "loaded_head": None, "skipped": "", "problem": ""}], "available": [
    {"root": "/example/plugins/demo", "prefix": "dm", "description": "A demo page.", "pages": True, "kinds": [],
     "config": ["greeting"], "why": "", "repo": "/example/plugins"},
    {"root": "/example/plugins/clash", "prefix": "aa", "description": None, "pages": False, "kinds": [], "config": [],
     "why": "Not installable: prefix aa is held by /example/alpha", "repo": "/example/plugins"}], "repos": []}
OLD, NEW, TAG = "a" * 40, "b" * 40, "c" * 40
#: What /api/settings/plugins/preview answers in the script tests (sd:15772): a checkout that moves from OLD to NEW by one
#: commit and one file that runs. The answer names the verb and the folder the page asked for.
PREVIEW: dict = {"checkout": "/example", "from": OLD, "to": NEW, "commits": ["bbbbbbb Fix the rows"], "more": 0, "back": 0,
           "files": [{"change": "M", "path": "pages/alpha.py", "runs": True}, {"change": "A", "path": "README.md", "runs": False}],
           "files_total": 2, "runs": 1, "dirty": False, "declares": {}, "versions": [], "moves": [], "following": False,
           "managed": False, "why": "", "note": ""}
PREVIEW_PATH = "/api/settings/plugins/preview"


def previews(preview=None) -> str:
    """The script's answer to a preview read: `preview`, or a JS expression of the path, with the verb and name asked for."""
    found = json.dumps(PREVIEW) if preview is None else preview if isinstance(preview, str) else json.dumps(preview)
    return ("(path => { const q = new URLSearchParams(path.split('?')[1]); OUT.previews.push([q.get('verb'), q.get('name'), q.get('commit')]);"
            f" const found = (p => typeof p === 'function' ? p(q) : p)({found});"
            " return Array.isArray(found) ? found : [200, { verb: q.get('verb'), name: q.get('name'), ...found }]; })(path)")


class PluginsPage(unittest.TestCase):
    """settings.js over the stand-in page with two registered plugins: the harness of the classes below."""

    def run_page(self, body, answer, *, confirm="true", values="{}", before=""):
        script = (STAND_IN + MARKUP_JS + FETCH_JS + PAGE + INSTALLED + before + f"\nOUT.asks = []; OUT.previews = []; var ASK_VALUES = {values};\nANSWER = {answer};\n"
                  "window.shell = { post, getJSON, railWidth: () => null, paneWidth: () => null, view: { show: id => { OUT.shown = id; } },\n"
                  f"  confirm: a => {{ OUT.confirms.push(a.title); return Promise.resolve({confirm}); }},\n"
                  # shell.ask: the dialog's body is drawn from its fields' values, and it answers with them.
                  "  ask: a => { OUT.asks.push({ title: a.title, ok: a.ok, danger: a.danger, fields: a.fields, body: a.body(ASK_VALUES) });\n"
                  f"    return Promise.resolve({{ yes: {confirm}, values: ASK_VALUES }}); }} }};\n"
                  "location.reload = () => { OUT.reloaded = true; };\n" + PAGE_JS
                  + "\nconst flush = async () => { for (let i = 0; i < 400; i++) await null; };\nvar R = {};\n"
                  "(async () => { try { (DOC_LISTENERS.DOMContentLoaded || []).forEach(f => f()); await flush();\n"
                  "R.list = ELS['plugin-list'].html; R.install = ELS['plugin-install'].html; R.restart = ELS['plugin-restart'].html;\n" + body
                  + "\n} catch (e) { OUT.error = String(e) + ' ' + e.stack; } })();\n"
                  "function run() { OUT.R = R; OUT.out = (ELS['plugins-out'] || {}).textContent; return JSON.stringify(OUT); }\n")
        result = subprocess.run([OSASCRIPT, "-l", "JavaScript", "-e", script], capture_output=True, text=True, timeout=60, check=False)
        if result.returncode:
            raise AssertionError(result.stderr)
        out = json.loads(result.stdout)
        self.assertIsNone(out["error"])
        # The reads of the page's own document; the install gate's preview reads are out["previews"].
        out["reads"] = [path for path in out["gets"] if not path.startswith(PREVIEW_PATH)]
        return out

    def answer(self, post, doc=PLUGINS_DOC, preview=None):
        return (f"(path, body) => path === '/api/settings' ? [200, {json.dumps(doc)}] : path === '/health' ? [200, {{ pid: 2 }}]"
                f" : path.startsWith('{PREVIEW_PATH}') ? {previews(preview)} : {post}")

    @staticmethod
    def click(list_id, data):
        """A click on a control inside `list_id`: that element's listeners hear it, then <main>'s, as the event bubbles."""
        return (f"{{ const target = {{ closest: s => s === '[data-{next(iter(data))}]' ? {{ dataset: {json.dumps(data)} }} : null }};"
                f" for (const id of ['{list_id}', 'main']) for (const f of (document.getElementById(id).listeners.click || [])) f({{ target }}); }}"
                " await flush();")


class ThePluginControls(PluginsPage):
    """sd:15418: settings.js draws each registered plugin with its description, or No description, and the commit the
    dashboard loaded; Install, Update and Remove post their verb; a pending change shows the note and a Restart control,
    which asks first, posts the restart, waits for a new process on /health and reloads the page.
    sd:15772: Install and Update first read what comes in and ask with it (TheInstallGate)."""

    def test_each_plugin_shows_its_description_or_no_description_and_its_loaded_commit(self):
        out = self.run_page("", self.answer("[500, {}]"))
        self.assertIn("<p>Adds alpha&#39;s rows.</p>", out["R"]["list"])
        self.assertIn("<p>No description</p>", out["R"]["list"])
        self.assertIn("Loaded at aaaaaaaaaaaa", out["R"]["list"])
        self.assertIn('data-update="/example/alpha"', out["R"]["list"])
        self.assertIn('data-remove="/example/beta" data-label="bb"', out["R"]["list"])
        self.assertEqual(out["R"]["restart"], "")
        # sd:15772: one entry per plugin, by its name, which opens the plugin's own view.
        self.assertEqual(re.findall(r'<h3><a href="#view=p-(\w+)">(\w+)</a></h3>', out["R"]["list"]), [("aa", "Alpha"), ("bb", "Beta")])

    #: Messages as /api/settings lists it (sd:16113), on.
    BUILT_IN: dict = {"prefix": "messages", "root": "/example/pack/plugins/messages", "name": "Messages", "builtin": True,
                "description": "What the watchers flagged.", "loaded": True, "loaded_head": None, "skipped": "", "problem": ""}

    def built_in(self, body="", post="[200, {}]", **changed):
        row = {**self.BUILT_IN, **changed}
        doc = {**PLUGINS_DOC, **({"off": [row]} if row.get("off") else {"installed": [*PLUGINS_DOC["installed"], row]})}
        return self.run_page("R.own = ELS['plugin-builtin'].html;" + body, self.answer(post, doc))

    def test_settings_lists_messages_under_built_in_with_turn_off(self):
        out = self.built_in(self.click("plugin-builtin", {"turn": "off", "root": self.BUILT_IN["root"], "label": "Messages"}))
        self.assertIn("<h3>Messages</h3><p>What the watchers flagged.</p>", out["R"]["own"])
        self.assertRegex(out["R"]["own"], r'data-turn="off" data-root="/example/pack/plugins/messages" data-label="Messages">Turn off</button>')
        self.assertIn('<p class="src">Loaded</p>', out["R"]["own"])
        self.assertNotRegex(out["R"]["own"], "data-update|data-remove")
        self.assertNotIn("Messages", out["R"]["list"], "the installed list holds the installed ones alone")
        self.assertEqual(out["posts"], [["/api/settings/plugins", {"verb": "remove", "name": self.BUILT_IN["root"]}, 64]])
        self.assertEqual((out["out"], out["asks"], out["confirms"], out["previews"]), ("Turned off Messages.", [], [], []))
        self.assertIn('id="plugin-builtin"', HTML)

    def test_a_built_in_that_is_off_offers_turn_on_and_one_whose_prefix_is_held_says_who_holds_it(self):
        out = self.built_in(self.click("plugin-builtin", {"turn": "on", "root": self.BUILT_IN["root"], "label": "Messages"}), off=True, why="", loaded=False)
        self.assertIn('<p class="src">Off</p>', out["R"]["own"])
        self.assertIn('data-turn="on"', out["R"]["own"])
        self.assertEqual(out["posts"], [["/api/settings/plugins", {"verb": "add", "name": self.BUILT_IN["root"]}, 64]])
        self.assertIn('<p class="src">Off after the next restart</p>', self.built_in(off=True, why="")["R"]["own"])
        held = "Not installable: prefix messages is held by /example/mine"
        out = self.built_in(off=True, why=held, loaded=False)["R"]["own"]
        self.assertIn(held, out)
        self.assertNotIn("data-turn", out)

    def test_a_turn_off_that_is_refused_or_has_no_answer_says_so(self):
        turn = self.click("plugin-builtin", {"turn": "off", "root": self.BUILT_IN["root"], "label": "Messages"})
        self.assertEqual(self.built_in(turn, "[400, { error: 'the config is not readable' }]")["out"], "Not turned off: the config is not readable")
        self.assertRegex(self.built_in(turn, "[500, { error: 'boom' }]")["out"], "^Outcome unknown: ")

    def test_the_install_list_shows_each_description_and_marks_a_clash_with_no_install(self):
        out = self.run_page("", self.answer("[500, {}]"))
        self.assertIn("<p>A demo page.</p>", out["R"]["install"])
        self.assertIn('data-install="/example/plugins/demo"', out["R"]["install"])
        self.assertIn("Not installable: prefix aa is held by /example/alpha", out["R"]["install"])
        self.assertNotIn('data-install="/example/plugins/clash"', out["R"]["install"])
        self.assertIn("pages, settings: greeting", out["R"]["install"])

    def test_install_posts_add_reads_again_and_shows_the_pending_note_and_restart(self):
        doc = {**PLUGINS_DOC, "restart": [{"name": "dm", "root": "/example/plugins/demo", "change": "added"}]}
        out = self.run_page(self.click("plugin-install", {"install": "/example/plugins/demo"}) + " R.after = ELS['plugin-restart'].html;",
                            self.answer("[200, { verb: 'add', name: '/example/plugins/demo', said: ['registered dm'] }]", doc,
                                        preview={**PREVIEW, "from": OLD, "to": OLD}))
        # The install runs at the commit its preview named (sd:15772).
        self.assertEqual(out["posts"], [["/api/settings/plugins", {"verb": "add", "name": "/example/plugins/demo", "commit": OLD}, 64]])
        self.assertEqual(out["reads"], ["/api/settings"] * 2)
        self.assertIn("Restart pending: dm added.", out["R"]["after"])
        self.assertIn("data-restart", out["R"]["after"])
        self.assertEqual(out["out"], "Installed /example/plugins/demo.")  # the pending note names the restart, when one is due

    def test_update_posts_its_verb_and_a_refusal_says_why(self):
        out = self.run_page(self.click("plugin-list", {"update": "/example/alpha", "label": "aa"}),
                            self.answer("[400, { error: 'sd plugin update aa refused: not in a git checkout' }]"))
        self.assertEqual(out["posts"], [["/api/settings/plugins", {"verb": "update", "name": "/example/alpha", "commit": NEW}, 64]])
        self.assertEqual(out["out"], "Not updated: sd plugin update aa refused: not in a git checkout")

    def test_a_plugin_action_redraws_the_plugin_sections_only_so_an_unsaved_list_edit_stays(self):
        """Review of build/sd-4700: a plugin action read the page again and redrew every section, so a Dashboard list
        typed and not saved was lost, even when the action failed. It redraws the plugin parts alone now."""
        doc = {**PLUGINS_DOC, "dashboard": [{"key": "dashboard.realms", "value": "", "lines": True, "source": "unset",
                                             "description": "Realms.", "digest": "d"}], "dashboard_reason": ""}
        body = ("ELS.dashboard.html = 'UNSAVED EDIT'; ELS.fleet.html = 'FLEET AS SHOWN'; ELS['plugins-aa'].html = 'OLD KEYS';"
                + self.click("plugin-list", {"update": "/example/alpha", "label": "aa"})
                + " R.dashboard = ELS.dashboard.html; R.fleet = ELS.fleet.html; R.keys = ELS['plugins-aa'].html;")
        out = self.run_page(body, self.answer("[400, { error: 'sd plugin update aa refused: not in a git checkout' }]", doc))
        self.assertEqual(out["out"], "Not updated: sd plugin update aa refused: not in a git checkout")
        self.assertEqual((out["R"]["dashboard"], out["R"]["fleet"]), ("UNSAVED EDIT", "FLEET AS SHOWN"))
        self.assertNotEqual(out["R"]["keys"], "OLD KEYS")
        self.assertEqual(out["reads"], ["/api/settings"] * 2)

    def redraw(self, body, answers, *, folder="old"):
        """The page over one plugin field, `aa.folder`, whose element is a new one on each draw, as in a browser: a draw
        reads each field's id and value from the markup. `answers` is the script's answer to every call but the first read
        and the install gate's preview. The field sits in alpha's own list, on alpha's view (sd:15772)."""
        doc = {**PLUGINS_DOC, "plugins": [{"key": "aa.folder", "prefix": "aa", "value": folder, "source": "database",
                                           "description": "Where alpha writes.", "choices": None}]}
        fields = ("{ const list = ELS['plugins-aa'] = El('plugins-aa'); list.replaceChildren = f => { list.html = f.parsed;\n"
                  "  for (const id of Object.keys(ELS)) if (id.startsWith('f-aa.')) delete ELS[id];\n"
                  "  for (const [, id, value] of f.parsed.matchAll(/<input class=\"fld\" id=\"([^\"]+)\".*? value=\"([^\"]*)\"/g)) {\n"
                  "    const e = ELS[id] = El(id); e.value = e.defaultValue = value; e.focus = () => { document.activeElement = e; };\n"
                  "    e.setSelectionRange = (a, b) => { e.caret = [a, b]; };\n"
                  "    e.dispatchEvent = ev => fire(ev.type, { dataset: { key: 'aa.folder' }, value: e.value }); } }; }\n"
                  "const FIELD = () => ELS['f-aa.folder'], SAID = () => document.getElementById('f-aa.folder-out')?.textContent;\n"
                  "const type = text => { FIELD().value = text; };\n"
                  "const change = async () => { fire('change', { dataset: { key: 'aa.folder' }, value: FIELD().value }); await flush(); };\n")
        answer = (f"(path, body) => {{ const DOC = {json.dumps(doc)}; if (path === '/api/settings' && OUT.gets.length < 2) return [200, DOC];\n"
                  f"if (path.startsWith('{PREVIEW_PATH}')) return {previews()};\n{answers} }}")
        return self.run_page(body + " R.value = FIELD()?.value ?? null; R.said = SAID() ?? null;", answer, before=fields)

    UPDATE_REFUSED = "if (path === '/api/settings/plugins') return [400, { error: 'not in a git checkout' }];\n"
    SET_REFUSED = "if (path === '/api/settings/plugin') return [400, { error: 'New1 does not match [a-z]+' }];\n"

    def update(self):
        return self.click("plugin-list", {"update": "/example/beta", "label": "bb"})

    def test_a_refused_plugin_setting_keeps_its_text_and_its_reason_when_an_update_fails(self):
        """Review of build/sd-4749: a plugin action drew the plugin settings again, so a value sd had refused, still
        in its field, went back to the stored one, even when the action failed."""
        out = self.redraw("type('New1'); await change();" + self.update(), self.UPDATE_REFUSED + self.SET_REFUSED + "return [200, DOC];")
        self.assertEqual(out["out"], "Not updated: not in a git checkout")
        self.assertEqual(out["reads"], ["/api/settings"] * 2)
        self.assertEqual((out["R"]["value"], out["R"]["said"]), ("New1", "Not saved: New1 does not match [a-z]+"))

    def test_a_plugin_setting_typed_while_an_update_runs_keeps_its_text_and_focus_and_saves_on_leaving(self):
        """No change event follows a value the script put back, so leaving the field posts it, once."""
        body = ("type('typed'); FIELD().selectionStart = FIELD().selectionEnd = 3; FIELD().focus();" + self.update()
                + " R.held = FIELD().value; R.mark = SAID(); R.focus = document.activeElement === FIELD(); R.caret = FIELD().caret;"
                + " FIELD().listeners.blur.forEach(f => f()); await flush();")
        out = self.redraw(body, self.UPDATE_REFUSED + "if (path === '/api/settings/plugin') return [200, { key: body.key, value: body.value, was: 'old' }];\n"
                          "return [200, { ...DOC, plugins: [{ ...DOC.plugins[0], value: OUT.posts.length > 1 ? 'typed' : 'old' }] }];")
        self.assertEqual((out["R"]["held"], out["R"]["mark"], out["R"]["focus"], out["R"]["caret"]), ("typed", "Not saved yet", True, [3, 3]))
        self.assertEqual([p[:2] for p in out["posts"]][1:], [["/api/settings/plugin", {"key": "aa.folder", "value": "typed"}]])
        self.assertEqual((out["R"]["value"], out["R"]["said"]), ("typed", "Saved"))

    def test_a_refused_value_still_focused_keeps_its_reason_and_is_not_sent_again_on_leaving(self):
        body = ("type('New1'); FIELD().focus(); await change();" + self.update()
                + " (FIELD().listeners.blur || []).forEach(f => f()); await flush();")
        out = self.redraw(body, self.UPDATE_REFUSED + self.SET_REFUSED + "return [200, DOC];")
        self.assertEqual([p[0] for p in out["posts"]], ["/api/settings/plugin", "/api/settings/plugins"])
        self.assertEqual((out["R"]["value"], out["R"]["said"]), ("New1", "Not saved: New1 does not match [a-z]+"))

    def test_a_save_that_ends_after_a_redraw_writes_its_answer_in_the_row_shown(self):
        """Leaving a field for Update starts its save; the redraw replaced the status the save then wrote to."""
        body = ("type('New1'); fire('change', { dataset: { key: 'aa.folder' }, value: 'New1' });"
                + self.update() + " R.during = SAID() ?? null; LATER([400, { error: 'no' }]); await flush();")
        out = self.redraw(body, self.UPDATE_REFUSED + "if (path === '/api/settings/plugin') return new Promise(r => { globalThis.LATER = r; });\nreturn [200, DOC];")
        self.assertEqual((out["R"]["during"], out["R"]["value"], out["R"]["said"]), ("Saving…", "New1", "Not saved: no"))

    def test_an_unsaved_plugin_setting_stays_when_the_read_after_an_action_fails(self):
        for read in ("[500, {}]", "[200, { ...DOC, plugins: [], plugins_reason: 'aa: did not answer' }]"):
            with self.subTest(read=read):
                out = self.redraw("type('New1'); await change();" + self.update(), self.UPDATE_REFUSED + self.SET_REFUSED + f"return {read};")
                self.assertEqual((out["R"]["value"], out["R"]["said"]), ("New1", "Not saved: New1 does not match [a-z]+"))

    def test_a_kept_field_still_names_a_value_changed_elsewhere_and_a_saved_one_shows_the_new_value(self):
        """The kept row holds the value it was drawn with, so the save after it says what it replaced."""
        answers = (self.UPDATE_REFUSED + "if (path === '/api/settings/plugin') return body.value === 'New1' ? [400, { error: 'no' }] : [200, { value: 'new', was: 'other' }];\n"
                   "return [200, { ...DOC, plugins: [{ ...DOC.plugins[0], value: OUT.posts.length > 2 ? 'new' : 'other' }] }];")
        out = self.redraw("type('New1'); await change();" + self.update() + " type('new'); await change();", answers)
        self.assertEqual((out["R"]["value"], out["R"]["said"]), ("new", "Saved · it held other, not old as shown"))

    def test_an_unedited_plugin_setting_shows_the_value_read_after_an_action(self):
        out = self.redraw(self.update(), self.UPDATE_REFUSED + "return [200, { ...DOC, plugins: [{ ...DOC.plugins[0], value: 'other' }] }];")
        self.assertEqual((out["R"]["value"], out["R"]["said"]), ("other", None))

    def test_remove_asks_first_and_a_no_posts_nothing(self):
        out = self.run_page(self.click("plugin-list", {"remove": "/example/beta", "label": "bb"}), self.answer("[200, {}]"), confirm="false")
        self.assertEqual(out["confirms"], ["Remove bb?"])
        self.assertEqual(out["posts"], [])

    def test_restart_asks_posts_waits_for_a_new_process_and_reloads(self):
        doc = {**PLUGINS_DOC, "restart": [{"name": "bb", "root": "/example/beta", "change": "removed"}]}
        out = self.run_page(self.click("plugin-restart", {"restart": ""}),
                            self.answer("[202, { restarting: true, pid: 1, changes: [] }]", doc))
        self.assertEqual(out["confirms"], ["Restart the dashboard?"])
        self.assertEqual(out["posts"], [["/api/settings/restart", {}, 64]])
        self.assertIn("/health", out["gets"])
        self.assertTrue(out.get("reloaded"))

    def restart_with(self, before, health="[200, { pid: 2 }]"):
        """A Restart click while a Dashboard list's text is what `before` left: `LIST`, drawn as `drawn`."""
        doc = {**PLUGINS_DOC, "restart": [{"name": "bb", "root": "/example/beta", "change": "removed"}],
               "dashboard": [{"key": "dashboard.realms", "value": "drawn", "lines": True, "source": "database",
                              "description": "Realms.", "digest": "d"}], "dashboard_reason": ""}
        fields = ("globalThis.LIST = { id: 'f-dashboard.realms', value: 'drawn', defaultValue: 'drawn' };\n"
                  "document.querySelectorAll = s => s.includes('[data-list]') ? [LIST] : [];\n"
                  "document.getElementById('f-dashboard.realms-h').textContent = 'dashboard.realms';\n")
        answer = (f"(path, body) => path === '/api/settings' ? [200, {json.dumps(doc)}] : path === '/health' ? {health}"
                  " : [202, { restarting: true, pid: 1, changes: [] }]")
        return self.run_page(fields + before + self.click("plugin-restart", {"restart": ""}), answer)

    def test_restart_waits_for_an_unsaved_list_edit_and_posts_nothing(self):
        """Review of build/sd-4716: the restart's reload dropped a list typed and not saved. The new process also
        refuses this page's token, so the edit has to be saved before the restart, not after."""
        out = self.restart_with("LIST.value = 'typed';\n")
        self.assertEqual((out["posts"], out["confirms"], out.get("reloaded")), ([], [], None))
        self.assertEqual(out["out"], "Not restarted: dashboard.realms holds an unsaved edit. Save it, or reload the page to drop it.")

    def test_an_edit_typed_while_the_dashboard_restarts_stops_the_reload(self):
        out = self.restart_with("", health="(LIST.value = 'typed', [200, { pid: 2 }])")
        self.assertEqual(len(out["posts"]), 1)
        self.assertIsNone(out.get("reloaded"))
        self.assertEqual(out["out"], "Restarted. dashboard.realms holds an unsaved edit: copy it, then reload the page to save.")

    def test_restart_reloads_when_every_field_holds_its_drawn_value(self):
        self.assertTrue(self.restart_with("").get("reloaded"))

    def test_a_plugin_write_with_no_answer_or_a_server_error_is_an_unknown_outcome(self):
        """A dropped connection read as `Not updated`, though sd may have run."""
        for answer in ("[200, new Error('cut off')]", "[500, { error: 'cut off' }]"):
            for click, path in ((self.click("plugin-list", {"update": "/example/alpha", "label": "aa"}), "plugins"),
                                (self.click("plugin-restart", {"restart": ""}), "restart")):
                with self.subTest(answer=answer, path=path):
                    out = self.run_page(click, self.answer(answer))
                    self.assertEqual(out["posts"][0][0], f"/api/settings/{path}")
                    self.assertRegex(out["out"], "^Outcome unknown: ")
                    self.assertFalse(out.get("reloaded"))

    def test_a_refused_restart_says_why_and_does_not_reload(self):
        doc = {**PLUGINS_DOC, "restart": [{"name": "bb", "root": "/example/beta", "change": "removed"}]}
        out = self.run_page(self.click("plugin-restart", {"restart": ""}),
                            self.answer("[409, { error: 'This dashboard did not start from its LaunchAgent' }]", doc))
        self.assertEqual(out["out"], "Not restarted: This dashboard did not start from its LaunchAgent")
        self.assertNotIn("/health", out["gets"])
        self.assertFalse(out.get("reloaded"))


class TheInstallGate(PluginsPage):
    """sd:15772: a plugin's code runs inside the dashboard, so Install and Update first read what comes in
    (/api/settings/plugins/preview), ask with it, and post the commit the dialog showed. Version picks what comes in:
    Latest, which follows new commits, or a tag, which pins."""

    UPDATE = PluginsPage.click("plugin-list", {"update": "/example/alpha", "label": "aa"})
    INSTALL = PluginsPage.click("plugin-install", {"install": "/example/plugins/demo"})
    DONE = "[200, { said: [] }]"
    #: A checkout the dashboard cloned: Latest at NEW, one tag at TAG.
    VERSIONS = [{"label": "Latest", "commit": NEW, "follow": True}, {"label": "v1.2.0", "commit": TAG, "follow": False}]

    def test_update_reads_the_preview_first_and_asks_with_what_comes_in(self):
        out = self.run_page(self.UPDATE, self.answer(self.DONE))
        self.assertEqual(out["previews"], [["update", "/example/alpha", None]])
        self.assertLess(out["gets"].index(f"{PREVIEW_PATH}?verb=update&name=%2Fexample%2Falpha"), len(out["gets"]) - 1,
                        "the preview is read before the page reads its document again")
        [ask] = out["asks"]
        self.assertEqual((ask["title"], ask["ok"], ask["danger"], ask["fields"]), ("Update aa?", "Update", False, []))
        self.assertEqual(ask["body"].split("\n"), [
            "A plugin's code runs inside the dashboard, with your rights. Read what comes in.", "",
            "Commit aaaaaaaaaaaa to bbbbbbbbbbbb: 1 commit, 2 files, 1 of them runs.",
            "  bbbbbbb Fix the rows", "Files that run:", "  M pages/alpha.py",
            "Its checkout is then pinned at this commit until you update it here."])
        self.assertEqual(out["posts"], [["/api/settings/plugins", {"verb": "update", "name": "/example/alpha", "commit": NEW}, 64]])
        self.assertEqual(out["out"], "Updated aa.")

    def test_a_no_in_the_dialog_posts_nothing_and_clears_the_line(self):
        for click in (self.UPDATE, self.INSTALL):
            out = self.run_page(click, self.answer(self.DONE), confirm="false")
            self.assertEqual((len(out["asks"]), out["posts"], out["out"], out["reads"]), (1, [], "", ["/api/settings"]))

    def test_a_preview_that_says_why_not_asks_nothing_and_says_it(self):
        why = "/example/alpha is not in a git checkout, so it has nothing to update."
        out = self.run_page(self.UPDATE, self.answer(self.DONE, preview={**PREVIEW, "why": why}))
        self.assertEqual((out["asks"], out["posts"]), ([], []))
        self.assertEqual(out["out"], f"Not updated: {why}")

    def test_a_preview_that_was_not_read_stops_the_verb(self):
        # The line names the read's reason. (It opens "Outcome unknown" for a refused read too: shell.getJSON's error
        # carries no status. Nothing ran; the prefix is not pinned here.)
        for preview, said in (("[400, { error: 'Expected ?verb=add|update' }]", "Expected ?verb=add|update"),
                              ("[500, { error: 'cut off' }]", "cut off")):
            with self.subTest(preview=preview):
                out = self.run_page(self.INSTALL, self.answer(self.DONE, preview=preview))
                self.assertEqual((out["asks"], out["posts"], out["reads"]), ([], [], ["/api/settings"]))
                self.assertTrue(out["out"].endswith(f": {said}"), out["out"])

    def test_install_names_the_commit_the_code_and_the_commands_the_plugin_brings(self):
        declares = {"code": ["pages/demo.py", "pages/static/demo.js"], "code_total": 2, "commands": ["bin/demo sync"], "config": [], "kinds": []}
        out = self.run_page(self.INSTALL, self.answer(self.DONE, preview={**PREVIEW, "to": OLD, "commits": [], "files": [], "declares": declares}))
        [ask] = out["asks"]
        self.assertEqual((ask["title"], ask["ok"]), ("Install /example/plugins/demo?", "Install"))
        self.assertEqual(ask["body"].split("\n")[2:], [
            "Commit aaaaaaaaaaaa.", "Code the dashboard runs (2 files):", "  pages/demo.py", "  pages/static/demo.js",
            "Commands it may run:", "  bin/demo sync", "The dashboard loads it at the next restart, as the folder stands."])
        self.assertEqual(out["posts"][0][1], {"verb": "add", "name": "/example/plugins/demo", "commit": OLD})

    def test_install_names_the_skills_agents_and_path_commands_the_plugin_brings(self):
        """sd:15862: a plugin with no page still brings what the next install copies for the agents and links on PATH."""
        declares = {"code": [], "code_total": 0, "commands": [], "skills": ["demo-review"], "agents": ["demo-reader"], "bin": ["demo"],
                    "config": [], "kinds": []}
        out = self.run_page(self.INSTALL, self.answer(self.DONE, preview={**PREVIEW, "to": OLD, "commits": [], "files": [], "declares": declares}))
        self.assertEqual(out["asks"][0]["body"].split("\n")[2:], [
            "Commit aaaaaaaaaaaa.", "It adds no dashboard code.", "Skills it installs for your agents:", "  demo-review",
            "Agents it installs:", "  demo-reader", "Commands it puts on your PATH:", "  demo",
            "The dashboard loads it at the next restart, as the folder stands."])

    def test_the_dialog_says_a_folder_outside_git_uncommitted_changes_and_what_else_moves(self):
        outside = {**PREVIEW, "from": None, "to": None, "commits": [], "files": [], "note": "This folder is not under git, so no commit pins what you install."}
        body = self.run_page(self.INSTALL, self.answer(self.DONE, preview=outside))["asks"][0]["body"].split("\n")
        self.assertEqual(body[2:], ["Commit none.", "It adds no dashboard code.", outside["note"],
                                    "The dashboard loads it at the next restart, as the folder stands."])
        dirty = self.run_page(self.INSTALL, self.answer(self.DONE, preview={**PREVIEW, "to": OLD, "dirty": True}))["asks"][0]["body"]
        self.assertIn("Commit aaaaaaaaaaaa, with changes not committed.", dirty)
        shared = self.run_page(self.UPDATE, self.answer(self.DONE, preview={**PREVIEW, "moves": ["bb", "cc"], "back": 2}))["asks"][0]["body"]
        self.assertIn("1 commit, and 2 taken back, 2 files", shared)
        self.assertIn("Also moves bb, cc: they share this checkout.", shared)

    def test_a_long_preview_lists_its_first_lines_and_counts_the_rest(self):
        long = {**PREVIEW, "commits": [f"c{n} Change {n}" for n in range(10)], "more": 5,
                "files": [{"change": "M", "path": f"bin/tool{n:02}", "runs": True} for n in range(14)], "files_total": 14, "runs": 14}
        body = self.run_page(self.UPDATE, self.answer(self.DONE, preview=long))["asks"][0]["body"].split("\n")
        self.assertIn("Commit aaaaaaaaaaaa to bbbbbbbbbbbb: 15 commits, 14 files, 14 of them run.", body)
        self.assertEqual(body[3:12], [f"  c{n} Change {n}" for n in range(8)] + ["  … 7 more"])
        self.assertEqual(body[13:26], [f"  M bin/tool{n:02}" for n in range(12)] + ["  … 2 more"])

    def test_the_question_shows_every_command_skill_and_agent_the_plugin_brings(self):
        """sd:15928: the lists stopped at eight, so a plugin with nine channels hid one command behind "… 1 more", though
        the pack runs each. The dialog's body scrolls."""
        brings = {key: [f"{key}-{n}" for n in range(12)] for key in ("commands", "skills", "agents", "bin")}
        for click in (self.INSTALL, self.UPDATE):
            body = self.run_page(click, self.answer(self.DONE, preview={**PREVIEW, "declares": brings}))["asks"][0]["body"].split("\n")
            self.assertEqual([line for line in body if re.match(r"  (commands|skills|agents|bin)-", line)],
                             [f"  {name}" for names in brings.values() for name in names])
            self.assertFalse([line for line in body if "more" in line])
        shell = (V2 / "static" / "shell.css").read_text(encoding="utf-8")
        self.assertRegex(shell, r"#confirm-said \{[^}]*max-height: [^}]*overflow-y: auto")

    def test_two_versions_are_a_version_field_and_each_is_previewed_before_the_dialog(self):
        by_commit = f"q => ({{ ...{json.dumps({**PREVIEW, 'versions': self.VERSIONS})}, to: q.get('commit') || '{NEW}', commits: [q.get('commit') ? 'ccccccc Tag v1.2.0' : 'bbbbbbb Fix the rows'] }})"
        out = self.run_page(self.UPDATE, self.answer(self.DONE, preview=by_commit))
        self.assertEqual(out["previews"], [["update", "/example/alpha", None], ["update", "/example/alpha", TAG]])
        [ask] = out["asks"]
        self.assertEqual(ask["fields"], [{"name": "version", "label": "Version", "value": f"follow:{NEW}", "options": [
            {"value": f"follow:{NEW}", "label": "Latest · bbbbbbbbbbbb · follows new commits"},
            {"value": f"pin:{TAG}", "label": "v1.2.0 · cccccccccccc · pinned"}]}])
        # With no pick the dialog shows Latest, the first version, and Update follows it.
        self.assertIn("  bbbbbbb Fix the rows", ask["body"])
        self.assertTrue(ask["body"].endswith("It then follows Latest: the hub's refresh job moves it to each new commit without asking. Pick a version to pin it."))
        self.assertEqual(out["posts"][0][1], {"verb": "update", "name": "/example/alpha", "commit": NEW, "follow": True})

    def test_a_picked_tag_shows_its_own_preview_and_posts_its_commit_pinned(self):
        by_commit = f"q => ({{ ...{json.dumps({**PREVIEW, 'versions': self.VERSIONS})}, to: q.get('commit') || '{NEW}', commits: [q.get('commit') ? 'ccccccc Tag v1.2.0' : 'bbbbbbb Fix the rows'] }})"
        out = self.run_page(self.UPDATE, self.answer(self.DONE, preview=by_commit), values=json.dumps({"version": f"pin:{TAG}"}))
        body = out["asks"][0]["body"]
        self.assertIn("Commit aaaaaaaaaaaa to cccccccccccc", body)
        self.assertIn("  ccccccc Tag v1.2.0", body)
        self.assertTrue(body.endswith("Its checkout is then pinned at this commit until you update it here."))
        self.assertEqual(out["posts"][0][1], {"verb": "update", "name": "/example/alpha", "commit": TAG})

    def test_a_version_whose_preview_did_not_read_is_not_offered(self):
        only_latest = f"q => q.get('commit') ? [500, {{ error: 'git did not answer' }}] : {json.dumps({**PREVIEW, 'versions': self.VERSIONS})}"
        ask = self.run_page(self.UPDATE, self.answer(self.DONE, preview=only_latest))["asks"][0]
        self.assertEqual(ask["fields"], [], "one version left is no choice")
        refused = f"q => q.get('commit') ? {{ why: 'This checkout holds no commit cccccccccccc.' }} : {json.dumps({**PREVIEW, 'versions': self.VERSIONS})}"
        self.assertEqual(self.run_page(self.UPDATE, self.answer(self.DONE, preview=refused))["asks"][0]["fields"], [])

    def test_a_latest_that_does_not_read_offers_the_other_versions_and_says_why(self):
        """sd:15933: the page stopped at Latest's refusal, so a valid tagged release could not be picked. The tag is the one
        version offered: the field shows it although it is one, as the operator asked for Latest."""
        why = "sd-plugin.json at bbbbbbbbbbbb is missing."
        by_commit = (f"q => ({{ ...{json.dumps({**PREVIEW, 'versions': self.VERSIONS})}, to: q.get('commit') || '{NEW}',"
                     f" why: q.get('commit') === '{TAG}' ? '' : '{why}' }})")
        for click, verb, name in ((self.UPDATE, "update", "/example/alpha"), (self.INSTALL, "add", "/example/plugins/demo")):
            out = self.run_page(click, self.answer(self.DONE, preview=by_commit))
            [ask] = out["asks"]
            self.assertEqual(ask["fields"], [{"name": "version", "label": "Version", "value": f"pin:{TAG}", "options": [
                {"value": f"pin:{TAG}", "label": "v1.2.0 · cccccccccccc · pinned"}]}])
            self.assertEqual(ask["body"].split("\n")[:2], [f"Latest is not offered: {why}", ""])
            self.assertIn("Commit aaaaaaaaaaaa to cccccccccccc", ask["body"])
            self.assertEqual(out["posts"][0][1], {"verb": verb, "name": name, "commit": TAG})
        # With no version that reads, nothing is asked: the refusal is the answer.
        none = self.run_page(self.UPDATE, self.answer(self.DONE, preview={**PREVIEW, "versions": self.VERSIONS, "why": why}))
        self.assertEqual((none["asks"], none["posts"], none["out"]), ([], [], f"Not updated: {why}"))

    def test_the_version_the_checkout_is_at_is_marked_and_an_update_to_it_posts_nothing(self):
        at = {**PREVIEW, "from": TAG, "to": NEW, "following": False, "versions": self.VERSIONS}
        by_commit = f"q => ({{ ...{json.dumps(at)}, to: q.get('commit') || '{NEW}' }})"
        out = self.run_page(self.UPDATE, self.answer(self.DONE, preview=by_commit), values=json.dumps({"version": f"pin:{TAG}"}))
        self.assertEqual(out["asks"][0]["fields"][0]["options"][1]["label"], "v1.2.0 · cccccccccccc · pinned · as now")
        self.assertEqual(out["posts"], [])
        self.assertEqual(out["out"], "aa is at cccccccccccc already, pinned.")
        following = {**PREVIEW, "from": NEW, "to": NEW, "following": True, "versions": self.VERSIONS}
        out = self.run_page(self.UPDATE, self.answer(self.DONE, preview=f"q => ({{ ...{json.dumps(following)}, to: q.get('commit') || '{NEW}' }})"))
        self.assertEqual((out["posts"], out["out"]), ([], "aa is at bbbbbbbbbbbb already, and follows Latest."))

    def test_a_folder_typed_in_installs_through_the_same_gate(self):
        out = self.run_page("document.getElementById('plugin-path').value = '  /example/own/plugin  ';"
                            " ELS['plugin-path-add'].listeners.click[0]({}); await flush();",
                            self.answer(self.DONE, preview={**PREVIEW, "to": OLD}))
        self.assertEqual(out["previews"], [["add", "/example/own/plugin", None]])
        self.assertEqual(out["posts"][0][1], {"verb": "add", "name": "/example/own/plugin", "commit": OLD})
        empty = self.run_page("document.getElementById('plugin-path').value = '   '; ELS['plugin-path-add'].listeners.click[0]({}); await flush();",
                              self.answer(self.DONE))
        self.assertEqual((empty["previews"], empty["posts"]), ([], []))


class ThePluginRepositories(PluginsPage):
    """sd:15772: Plugin repositories lists each repository the dashboard cloned. Add clones one, and its plugins join the
    Install list under its name; Remove asks first and deletes the clone."""

    DOC = {**PLUGINS_DOC, "repos": [{"root": "/data/plugin-repos/example-extras", "name": "example-extras", "url": "https://example.test/example/extras"}],
           "available": [*PLUGINS_DOC["available"],
                         {"root": "/data/plugin-repos/example-extras/zeta", "prefix": "zt", "description": "Zeta.", "pages": False, "kinds": ["note"],
                          "config": [], "why": "", "repo": "/data/plugin-repos/example-extras"},
                         {"root": "/data/plugin-repos/example-extras/eta", "prefix": "et", "description": None, "pages": False, "kinds": [],
                          "config": [], "why": "", "repo": "/data/plugin-repos/example-extras"}]}

    def test_each_added_repository_is_a_row_with_its_address_and_a_remove(self):
        out = self.run_page("R.repos = ELS['plugin-repos'].html;", self.answer("[500, {}]", self.DOC))
        self.assertIn("<h3>example-extras</h3><p class=\"src\">https://example.test/example/extras</p>", out["R"]["repos"])
        self.assertIn('<button class="btn quiet" type="button" data-forget="/data/plugin-repos/example-extras" data-label="example-extras">Remove</button>',
                      out["R"]["repos"])
        self.assertEqual(self.run_page("R.repos = ELS['plugin-repos'].html;", self.answer("[500, {}]"))["R"]["repos"], "")

    def test_the_install_list_groups_its_plugins_by_repository_each_by_name(self):
        out = self.run_page("", self.answer("[500, {}]", self.DOC))
        self.assertEqual(re.findall(r'<h3 class="repo">([^<]+)</h3>', out["R"]["install"]), ["example-extras", "plugins"])
        self.assertEqual(re.findall(r'<div class="what"><h3>([^<]+)</h3>', out["R"]["install"]), ["et", "zt", "aa", "dm"])
        self.assertIn("Declares kinds: note", out["R"]["install"])
        self.assertIn("Declares no pages, kinds or settings", out["R"]["install"])

    def test_add_posts_clone_with_the_address_typed_and_empties_the_field(self):
        body = ("document.getElementById('repo-url').value = ' https://example.test/example/extras '; ELS['repo-add'].listeners.click[0]({});"
                " await flush(); R.field = document.getElementById('repo-url').value;")
        out = self.run_page(body, self.answer("[200, { verb: 'clone', said: ['added example-extras: 2 plugins'] }]"))
        self.assertEqual(out["posts"], [["/api/settings/plugins", {"verb": "clone", "name": "https://example.test/example/extras"}, 64]])
        self.assertEqual((out["asks"], out["previews"]), ([], []), "nothing in a clone runs, so Add has no gate")
        self.assertEqual((out["out"], out["R"]["field"]), ("Added https://example.test/example/extras.", ""))
        self.assertEqual(out["reads"], ["/api/settings"] * 2)

    def test_a_refused_add_keeps_the_address_and_says_why_and_an_empty_one_posts_nothing(self):
        body = ("document.getElementById('repo-url').value = 'ext::sh -c id'; ELS['repo-add'].listeners.click[0]({});"
                " await flush(); R.field = document.getElementById('repo-url').value;")
        out = self.run_page(body, self.answer("[400, { error: 'Add takes a git address' }]"))
        self.assertEqual((out["out"], out["R"]["field"]), ("Not added: Add takes a git address", "ext::sh -c id"))
        empty = self.run_page("document.getElementById('repo-url').value = '  '; ELS['repo-add'].listeners.click[0]({}); await flush();",
                              self.answer("[200, {}]"))
        self.assertEqual(empty["posts"], [])

    def test_remove_asks_first_with_what_stays_and_posts_forget_with_the_folder(self):
        forget = self.click("plugin-repos", {"forget": "/data/plugin-repos/example-extras", "label": "example-extras"})
        out = self.run_page(forget, self.answer("[200, { verb: 'forget', said: [] }]", self.DOC))
        self.assertEqual(out["confirms"], ["Remove the repository example-extras?"])
        self.assertEqual(out["posts"], [["/api/settings/plugins", {"verb": "forget", "name": "/data/plugin-repos/example-extras"}, 64]])
        self.assertEqual(out["out"], "Removed example-extras.")
        no = self.run_page(forget, self.answer("[200, {}]", self.DOC), confirm="false")
        self.assertEqual((no["confirms"], no["posts"]), (["Remove the repository example-extras?"], []))
        # The clone is moved aside, not deleted (sd:15862): the page says where the answer put it.
        said = "moved /data/plugin-repos/example-extras to /data/plugin-repos/.removed/example-extras-20261226T120000Z: nothing was deleted"
        moved = self.run_page(forget, self.answer(f"[200, {{ verb: 'forget', said: ['{said}'] }}]", self.DOC))
        self.assertEqual(moved["out"], f"Removed example-extras: {said}")


class TheViews(PluginsPage):
    """sd:15772: Settings has the views General, Sidebar and Plugins, and under Plugins one view per registered plugin
    (SHELL_INSTALLED), which holds that plugin's entry, its declared keys and the rows its pages declare."""

    def test_the_page_declares_general_sidebar_plugins_and_one_view_per_plugin_by_name(self):
        out = self.run_page("R.views = window.PAGE_VIEWS; R.panels = ELS['plugin-views'].html;", self.answer("[500, {}]"))
        self.assertEqual(out["R"]["views"], [{"id": "general", "label": "General"}, {"id": "sidebar", "label": "Sidebar"},
                                             {"id": "plugins", "label": "Plugins"},
                                             {"id": "p-aa", "label": "Alpha", "key": "1", "under": "plugins"},
                                             {"id": "p-bb", "label": "Beta", "key": "2", "under": "plugins"}])
        self.assertEqual(re.findall(r'<div id="(view-p-\w+)" hidden>', out["R"]["panels"]), ["view-p-aa", "view-p-bb"])
        for own in ('<ul class="settings" id="about-aa"></ul>', '<ul class="settings" id="plugins-aa"></ul><ul class="settings" id="dashboard-aa"></ul>',
                    '<section class="group" aria-labelledby="keys-bb-h"><h2 class="label" id="keys-bb-h">Settings</h2>'):
            self.assertIn(own, out["R"]["panels"])

    def test_a_registered_id_that_is_no_prefix_gets_no_view(self):
        """A view's id goes into markup and an address: only a plugin prefix, two to eight lower-case letters, makes one."""
        odd = "window.SHELL_INSTALLED = [{ id: 'ok', label: 'Fine' }, { id: 'A\"><b', label: 'Odd' }, { id: 'x', label: 'Short' }, { id: 'toolongid', label: 'Long' }];\n"
        out = self.run_page("R.views = window.PAGE_VIEWS.map(v => v.id); R.panels = ELS['plugin-views'].html;", self.answer("[500, {}]"), before=odd)
        self.assertEqual(out["R"]["views"], ["general", "sidebar", "plugins", "p-ok"])
        self.assertEqual(re.findall(r'<div id="([^"]+)" hidden>', out["R"]["panels"]), ["view-p-ok"])
        none = self.run_page("R.views = window.PAGE_VIEWS.map(v => v.id);", self.answer("[500, {}]"), before="window.SHELL_INSTALLED = undefined;\n")
        self.assertEqual(none["R"]["views"], ["general", "sidebar", "plugins"])

    def test_the_document_holds_a_panel_per_core_view_and_the_plugins_host(self):
        self.assertEqual(re.findall(r'<div id="(view-[a-z]+)"( hidden)?>', HTML), [("view-general", ""), ("view-sidebar", " hidden"), ("view-plugins", " hidden")])
        self.assertIn('<div id="plugin-views"></div>', HTML)
        general = cut(r'<div id="view-general">.*?<div id="view-sidebar"', HTML)
        self.assertEqual(re.findall(r'<h2 class="label" id="([a-z]+)-h">', general), ["fleet", "machine", "dashboard", "browser"])
        plugins = cut(r'<div id="view-plugins" hidden>.*?<div id="plugin-views">', HTML)
        self.assertEqual(re.findall(r'<h2 class="label" id="[a-z]+-h">([^<]+)</h2>', plugins), ["Installed", "Built in", "Available", "Plugin repositories"])
        # The restart note and the plugin verbs' status line sit above the views: each view shows them.
        self.assertLess(HTML.index('id="plugins-out"'), HTML.index('id="view-general"'))
        self.assertLess(HTML.index('id="plugin-restart"'), HTML.index('id="view-general"'))

    def test_the_heading_names_the_view_shown(self):
        show = "const show = id => { DOC_LISTENERS['shell:view'].forEach(f => f({ detail: { id } })); return [H1.textContent, ELS.subhead.textContent]; };\n"
        out = self.run_page(show + "R.said = ['general', 'sidebar', 'plugins', 'p-bb'].map(show);", self.answer("[500, {}]"))
        self.assertEqual(out["R"]["said"], [
            ["General settings", "Fleet and Dashboard settings serve every machine. This machine's and this browser's stay on each."],
            ["Sidebar settings", None], ["Plugins", "What extends the framework: install, update and remove."],
            ["Beta settings", "The bb plugin."]])

    def test_a_plugins_view_holds_its_entry_its_keys_and_the_rows_its_pages_declare(self):
        doc = {**PLUGINS_DOC, "plugins": [{"key": "aa.folder", "prefix": "aa", "value": "x", "source": "database", "description": "Where alpha writes.", "choices": None}],
               "dashboard": [{"key": "dashboard.realms", "value": "", "lines": True, "source": "unset", "description": "Realms.", "digest": "d"},
                             {"key": "alpha.watchers", "value": "", "lines": True, "source": "unset", "description": "Alpha's watchers.", "digest": "e", "plugin": "aa"}],
               "dashboard_reason": ""}
        out = self.run_page("R.about = ['aa', 'bb'].map(id => ELS[`about-${id}`].html); R.keys = ELS['plugins-aa'].html; R.rows = ELS['dashboard-aa'].html;"
                            " R.core = ELS.dashboard.html; R.notes = ['aa', 'bb'].map(id => ELS[`keys-${id}-note`].textContent);"
                            " R.beta = [ELS['plugins-bb'].html, ELS['dashboard-bb'].html];", self.answer("[500, {}]", doc))
        alpha, beta = out["R"]["about"]
        # The plugin's own entry: no name (the heading says it), its folder, what loaded, and its Update and Remove.
        self.assertNotIn("<h3>", alpha)
        for said in ("<p>Adds alpha&#39;s rows.</p>", '<p class="src">/example/alpha</p>', '<p class="src">Loaded at aaaaaaaaaaaa</p>',
                     'data-update="/example/alpha" data-label="aa"', 'data-remove="/example/alpha" data-label="aa"'):
            self.assertIn(said, alpha)
        self.assertIn('<p class="src">Loaded, from a folder outside git</p>', beta)
        self.assertIn('<h3 id="f-aa.folder-h">aa.folder</h3>', out["R"]["keys"])
        self.assertIn('<h3 id="f-alpha.watchers-h">alpha.watchers</h3>', out["R"]["rows"])
        self.assertNotIn("alpha.watchers", out["R"]["core"])
        self.assertIn('<h3 id="f-dashboard.realms-h">dashboard.realms</h3>', out["R"]["core"])
        self.assertEqual(out["R"]["notes"], ["A field saves at once; a list saves on Save.", "This plugin declares no settings."])
        self.assertEqual(out["R"]["beta"], ["", ""])

    def test_a_plugin_row_saves_from_its_own_view_as_a_general_one_does(self):
        doc = {**PLUGINS_DOC, "plugins": [{"key": "aa.folder", "prefix": "aa", "value": "x", "source": "database", "description": "Where alpha writes.", "choices": None}],
               "dashboard": [{"key": "alpha.watchers", "value": "one", "lines": True, "source": "database", "description": "Alpha's watchers.", "digest": "e" * 64, "plugin": "aa"}],
               "dashboard_reason": ""}
        body = ("fire('change', { dataset: { key: 'aa.folder' }, value: 'y' }); await flush(); R.key = document.getElementById('f-aa.folder-out').textContent;"
                " document.getElementById('f-alpha.watchers').value = 'one\\ntwo'; press('save', { save: 'alpha.watchers' }); await flush();"
                " R.list = document.getElementById('f-alpha.watchers-out').textContent;")
        out = self.run_page(body, self.answer("path === '/api/settings/plugin' ? [200, { was: 'x' }] : [200, { was: 'one' }]", doc))
        self.assertEqual(out["posts"], [["/api/settings/plugin", {"key": "aa.folder", "value": "y"}, 64],
                                        ["/api/settings/list", {"key": "alpha.watchers", "text": "one\ntwo", "before": "e" * 64}, 64]])
        self.assertEqual((out["R"]["key"], out["R"]["list"]), ("Saved", "Saved"))

    def test_a_removed_plugins_view_says_it_leaves_at_the_next_restart(self):
        doc = {**PLUGINS_DOC, "installed": PLUGINS_DOC["installed"][:1]}
        out = self.run_page("R.gone = ELS['about-bb'].html; R.kept = ELS['about-aa'].html;", self.answer("[500, {}]", doc))
        self.assertEqual(out["R"]["gone"], "<li><p>Removed. It leaves the sidebar at the next restart.</p></li>")
        self.assertIn("data-update", out["R"]["kept"])

    def test_a_plugin_on_an_older_interface_shows_the_warning_and_is_loaded(self):
        """sd:15848: from `sd plugin list`'s entry, by `installed`, to the drawn row."""
        from sd_dashboard import settings_screen
        from sd_dashboard.v2 import plugins

        entry = {"root": "/example/alpha", "prefix": "aa", "readable": True, "interface": 1, "interfaceWarning": "written for interface 1"}
        with mock.patch.object(plugins, "LOADED", [{"prefix": "aa", "root": "/example/alpha", "head": "a" * 40}]), \
                mock.patch.object(plugins, "SKIPPED", []):
            rows = settings_screen.installed([entry])
        out = self.run_page("", self.answer("[500, {}]", {**PLUGINS_DOC, "installed": rows}))
        self.assertIn('<p class="src">Loaded at aaaaaaaaaaaa</p><p class="src">written for interface 1</p>', out["R"]["list"])

    def test_a_skipped_or_not_yet_loaded_plugin_says_so_in_its_entry(self):
        doc = {**PLUGINS_DOC, "installed": [{**PLUGINS_DOC["installed"][0], "skipped": "route /aa collides with a core page", "problem": "its manifest changed"},
                                            {**PLUGINS_DOC["installed"][1], "loaded": False}]}
        out = self.run_page("", self.answer("[500, {}]", doc))
        self.assertIn('<p class="src">Not served: route /aa collides with a core page</p><p class="src">its manifest changed</p>', out["R"]["list"])
        self.assertIn('<p class="src">Not loaded yet</p>', out["R"]["list"])

    def test_install_a_plugin_goes_to_the_available_list(self):
        self.assertIn('<p><button class="btn" type="button" id="plugin-get">Install a plugin</button></p>', HTML)
        body = ("ELS['install-h'].scrollIntoView = () => { R.scrolled = true; }; const one = document.querySelector;"
                " document.querySelector = sel => sel === '#plugin-install button, #plugin-path' ? { focus: o => { R.focus = o; } } : one(sel);"
                " ELS['plugin-get'].listeners.click[0]({});")
        out = self.run_page("document.getElementById('install-h');" + body, self.answer("[500, {}]"))
        self.assertEqual((out["R"]["scrolled"], out["R"]["focus"]), (True, {"preventScroll": True}))


#: The rail as shell.js draws it, for the Sidebar view: `#sections > div`, each a group with its label and its entries; an
#: entry's sub-entries are its `ul.subnav` lists named "<entry> pages", and the shown page's own views are one named
#: "<page> views". `RAIL([[group, [entry | [entry, [sub, ...]], ...]], ...])` builds it; `rail()` reads it back.
RAIL_DOM = r"""
const Node = (tag, a = {}, kids = []) => { const n = { tag, a, kids: [], dataset: a.dataset || {}, textContent: a.text,
  get children() { return n.kids; }, getAttribute: k => a[k] ?? null,
  querySelectorAll(sel) { const m = /^:scope > (\w+)?(?:\.([\w-]+))?(\[data-section\])?$/.exec(sel); if (!m) throw new Error('rail stand-in: ' + sel);
    return n.kids.filter(k => (!m[1] || k.tag === m[1]) && (!m[2] || k.a.cls === m[2]) && (!m[3] || 'section' in k.dataset)); },
  querySelector: sel => n.querySelectorAll(sel)[0] || null,
  get previousElementSibling() { return n.up.kids[n.up.kids.indexOf(n) - 1] || null; },
  get nextElementSibling() { return n.up.kids[n.up.kids.indexOf(n) + 1] || null; },
  before(x) { x.up.kids.splice(x.up.kids.indexOf(x), 1); n.up.kids.splice(n.up.kids.indexOf(n), 0, x); },
  after(x) { x.up.kids.splice(x.up.kids.indexOf(x), 1); n.up.kids.splice(n.up.kids.indexOf(n) + 1, 0, x); } };
  for (const k of kids) { k.up = n; n.kids.push(k); } return n; };
const entry = e => { const [name, subs = [], views = []] = [].concat(e);
  return Node('li', {}, [Node('a', { dataset: { section: name } }),
    ...(subs.length ? [Node('ul', { cls: 'subnav', 'aria-label': `${name} pages` }, subs.map(entry))] : []),
    ...(views.length ? [Node('ul', { cls: 'subnav', 'aria-label': `${name} views` }, views.map(v => Node('li', {}, [Node('a', { dataset: { view: v } })])))] : [])]); };
var GROUPS_DRAWN = [];
const RAIL = groups => { GROUPS_DRAWN = groups.map(([g, entries]) => Node('div', {}, [...(g ? [Node('span', { cls: 'label', text: g })] : []), Node('ul', {}, entries.map(entry))])); };
const named = li => li.querySelector(':scope > a[data-section]').dataset.section;
const rail = () => GROUPS_DRAWN.map(d => [d.querySelector(':scope > .label')?.textContent ?? '',
  d.querySelector(':scope > ul').kids.map(li => { const subs = li.querySelectorAll(':scope > ul.subnav').filter(u => / pages$/.test(u.a['aria-label'])).flatMap(u => u.kids.map(named));
    return subs.length ? [named(li), subs] : named(li); })]);
{ const all = document.querySelectorAll, made = document.createElement;
  document.querySelectorAll = sel => sel === '#sections > div' ? GROUPS_DRAWN : all(sel);
  document.createElement = tag => tag === 'li' ? Node('li') : made(tag); }
// The Sidebar view's rows, as drawn: [heading | [name, class, up, down]], and its buttons for the script's focus.
const BOX = document.getElementById('order');
const buttons = () => [...String(BOX.html).matchAll(/<button class="btn quiet" type="button" data-move="(up|down)" data-group="([^"]*)" data-name="([^"]*)"(?: data-sub="([^"]*)")? aria-label="([^"]*)"( disabled)?>/g)]
  .map(m => ({ dataset: { move: m[1], group: m[2], name: m[3], sub: m[4] }, label: m[5], disabled: !!m[6], focus() { OUT.focus = [m[1], m[3]]; } }));
BOX.querySelectorAll = () => buttons();
const drawn = () => [...String(BOX.html).matchAll(/<h3 class="repo">([^<]*)<\/h3>|<li( class="[^"]*")?>\s*<div class="what"><h3>([^<]*)<\/h3>/g)]
  .map(m => m[1] !== undefined ? m[1] : (m[2] ? m[2].slice(8, -1) + ':' : '') + m[3]);
const move = async (dir, group, name, sub) => { BOX.listeners.click[0]({ target: { closest: s => s === 'button[data-move]' ? { dataset: { move: dir, group, name, sub } } : null } }); await flush(); };
"""


class TheSidebarOrder(unittest.TestCase):
    """sd:15772, operator 2026-12-24: Settings > Sidebar lists each rail group's dashboards in the order shown, with Up and
    Down. A sub-entry sits indented under its dashboard, and a plugin dashboard's views one step deeper. A move shows in
    the rail at once and saves that list's line to dashboard.rail_order, beside the lines the row held (sd:15785); the
    reset saves none and reloads."""

    GROUPS = [["Now", ["Today", "Calendar"]], ["Work", ["Queue", "Tasks", "Tickets"]],
              ["Knowledge", [["Activity", ["Brief Cadence", "Ponytail Board", "Reports"]], ["Files", ["Designs"]], "Help topics"]],
              ["", ["Settings", "Help"]]]
    DIGEST = "d" * 64

    def run_page(self, body, groups=None, answer=None, before="", row=""):
        """`row` is the text dashboard.rail_order holds when the page loads. The answers are the save route's own
        (settings_screen.save_list): a read gives the row's text and digest, and a save whose `before` is not the row's
        digest is refused with 409 and writes nothing; one that lands answers the new digest."""
        answer = answer or ("(path, body) => { if (path === '/api/settings') return [200, { dashboard: [{ key: 'dashboard.rail_order', value: ROW.text || null, digest: DIGEST + ROW.n }] }];\n"
                            "  if (body.before !== DIGEST + ROW.n) return [409, { error: 'dashboard.rail_order changed since this page read it; nothing was saved. Read it again.', reload: true }];\n"
                            "  ROW = { text: body.text, n: ROW.n + 1 }; return [200, { was: null, digest: DIGEST + ROW.n }]; }")
        groups = self.GROUPS if groups is None else groups
        default = {g: [e if isinstance(e, str) else e[0] for e in entries] for g, entries in groups if g}
        script = (STAND_IN + MARKUP_JS + FETCH_JS + PAGE + before + f"\nvar ROW = {{ text: {json.dumps(row)}, n: 0 }}; const DIGEST = '{self.DIGEST}';\nANSWER = {answer};\n"
                  # The rail as drawn here is the default order: each named group's top-level entries (shell.js `railDefault`).
                  f"window.shell = {{ post, getJSON, railWidth: () => null, paneWidth: () => null, railDefault: {json.dumps(default)} }};\n"
                  "location.reload = () => { OUT.reloaded = true; };\n"
                  + PAGE_JS + "\nconst flush = async () => { for (let i = 0; i < 400; i++) await null; };\nvar R = {};\n" + RAIL_DOM
                  + f"RAIL({json.dumps(groups)});\n"
                  "(async () => { try { (DOC_LISTENERS.DOMContentLoaded || []).forEach(f => f()); await flush();\n" + body
                  + "\n} catch (e) { OUT.error = String(e) + ' ' + e.stack; } })();\n"
                  "function run() { OUT.R = R; OUT.said = ELS['order-out'].textContent; OUT.rail = rail(); OUT.drawn = drawn(); return JSON.stringify(OUT); }\n")
        result = subprocess.run([OSASCRIPT, "-l", "JavaScript", "-e", script], capture_output=True, text=True, timeout=60, check=False)
        if result.returncode:
            raise AssertionError(result.stderr)
        out = json.loads(result.stdout)
        self.assertIsNone(out["error"])
        out["saved"] = [post[1] for post in out["posts"] if post[0] == "/api/settings/list"]
        return out

    def test_the_stand_in_rail_is_the_one_shell_js_draws(self):
        for drawn in ('<nav aria-label="Sections" id="sections">', '<div>${g ? html`<span class="label">${g}</span>` : \'\'}<ul>',
                      '<li><a href="${href}" data-section="${name}"', '<ul class="subnav" aria-label="${name} pages"',
                      "sub.className = 'subnav'; sub.setAttribute('aria-label', `${page} views`);"):
            self.assertIn(drawn, SHELL_JS)

    def test_each_named_group_lists_its_dashboards_in_the_rails_order_and_the_unnamed_one_is_not_listed(self):
        out = self.run_page("R.buttons = buttons().filter(b => b.dataset.group === 'Work').map(b => [b.label, b.disabled]);")
        self.assertEqual(out["drawn"], ["Now", "Today", "Calendar", "Work", "Queue", "Tasks", "Tickets", "Knowledge", "Activity",
                                        "sub:Brief Cadence", "sub:Ponytail Board", "sub:Reports", "Files", "Help topics"])
        # The first row has no Up and the last no Down; each button names what it moves.
        self.assertEqual(out["R"]["buttons"], [["Move Queue up", True], ["Move Queue down", False], ["Move Tasks up", False],
                                               ["Move Tasks down", False], ["Move Tickets up", False], ["Move Tickets down", True]])
        self.assertEqual((out["saved"], out.get("said")), ([], None), "drawing the view saves nothing")

    def test_sub_entries_sit_indented_under_their_dashboard_and_a_single_one_is_not_listed(self):
        out = self.run_page("R.subs = buttons().filter(b => b.dataset.sub).map(b => [b.dataset.group, b.dataset.name, b.dataset.sub, b.dataset.move, b.disabled]);")
        self.assertNotIn("sub:Designs", out["drawn"], "one sub-entry has no order to change")
        self.assertEqual(out["R"]["subs"], [["Activity", "Brief Cadence", "1", "up", True], ["Activity", "Brief Cadence", "1", "down", False],
                                            ["Activity", "Ponytail Board", "1", "up", False], ["Activity", "Ponytail Board", "1", "down", False],
                                            ["Activity", "Reports", "1", "up", False], ["Activity", "Reports", "1", "down", True]])
        self.assertRegex(PAGE_CSS, r"\.settings li\.sub \{ padding-left: var\(--space-xl\); \}")

    def test_a_move_shows_in_the_rail_at_once_and_saves_the_moved_groups_line_alone_with_the_digest_the_page_read(self):
        """sd:15785: a move saved a line for every group and every entry with sub-entries, so one move pinned every
        list: a view or a plugin that came later then sat last. Only the moved list's line is saved."""
        out = self.run_page("await move('down', 'Work', 'Queue');")
        self.assertEqual(out["rail"][1], ["Work", ["Tasks", "Queue", "Tickets"]])
        self.assertEqual(out["drawn"][3:7], ["Work", "Tasks", "Queue", "Tickets"])
        self.assertEqual(out["saved"], [{"key": "dashboard.rail_order", "before": self.DIGEST + "0", "text": "order|Work|Tasks, Queue, Tickets"}])
        self.assertEqual(out["gets"], ["/api/settings"], "the save sends the digest of the page's own read, and reads no newer one")
        self.assertEqual((out["said"], out["focus"]), ("Saved", ["down", "Queue"]))
        self.assertIsNone(out.get("reloaded"))

    def test_a_move_past_either_end_changes_nothing_in_the_rail(self):
        out = self.run_page("await move('up', 'Now', 'Today'); await move('down', 'Work', 'Tickets'); await move('up', 'Work', 'No such entry'); await move('up', 'No group', 'Today');")
        self.assertEqual(out["rail"], self.GROUPS)

    def test_the_moved_rows_other_button_takes_the_focus_at_an_end(self):
        out = self.run_page("await move('down', 'Work', 'Tasks');")
        self.assertEqual((out["rail"][1], out["focus"]), (["Work", ["Queue", "Tickets", "Tasks"]], ["up", "Tasks"]))

    def test_a_sub_entry_moves_under_its_own_dashboard_and_saves_as_that_dashboards_line(self):
        out = self.run_page("await move('up', 'Activity', 'Reports', '1');")
        self.assertEqual(out["rail"][2][1][0], ["Activity", ["Brief Cadence", "Reports", "Ponytail Board"]])
        self.assertEqual(out["drawn"][8:12], ["Activity", "sub:Brief Cadence", "sub:Reports", "sub:Ponytail Board"])
        self.assertEqual(out["saved"][0]["text"], "order|Activity|Brief Cadence, Reports, Ponytail Board")
        # A dashboard and a sub-entry of one name are two rows: the group's move leaves the sub-entries as they were.
        top = self.run_page("await move('down', 'Knowledge', 'Activity');")
        self.assertEqual(top["rail"][2], ["Knowledge", [["Files", ["Designs"]], ["Activity", ["Brief Cadence", "Ponytail Board", "Reports"]], "Help topics"]])
        self.assertEqual(top["saved"][0]["text"], "order|Knowledge|Files, Activity, Help topics")

    def test_a_move_keeps_the_lines_the_row_held_and_a_list_back_in_its_default_order_drops_its_line(self):
        """sd:15785: the row's other lines are saved as the page read them, a short one and a comment too; the moved
        list's line replaces its own, and a list moved back to the default order is no line, so it is not pinned.
        sd:15865: the lines are the row's text, not what the rail was drawn from: a comment was dropped by the first move."""
        row = "order|Now|Calendar\n# the board first\norder | Work | Tickets\norder|Activity|Reports, Brief Cadence"
        out = self.run_page("await move('down', 'Work', 'Queue'); await move('up', 'Work', 'Queue'); await move('down', 'Activity', 'Brief Cadence', '1');"
                            " await move('up', 'Activity', 'Brief Cadence', '1');", row=row)
        self.assertEqual([post["text"].split("\n") for post in out["saved"]], [
            ["order|Now|Calendar", "# the board first", "order|Work|Tasks, Queue, Tickets", "order|Activity|Reports, Brief Cadence"],
            ["order|Now|Calendar", "# the board first", "order|Activity|Reports, Brief Cadence"],
            ["order|Now|Calendar", "# the board first", "order|Activity|Ponytail Board, Brief Cadence, Reports"],
            ["order|Now|Calendar", "# the board first"]])
        self.assertEqual([post["before"] for post in out["saved"]], [self.DIGEST + str(n) for n in range(4)],
                         "each save sends the digest the save before it answered")
        self.assertEqual(out["gets"], ["/api/settings"])

    def test_a_move_after_a_save_elsewhere_is_refused_and_does_not_write_over_it(self):
        """sd:15865: the page read a fresh digest for each save and sent text built from its page-load copy, so the
        stale check never fired: with order|Now|Calendar saved from another tab after this page loaded, a move of Work
        saved Work's line alone and the server answered 200."""
        out = self.run_page("ROW = { text: 'order|Now|Calendar', n: 1 }; await move('down', 'Work', 'Queue'); R.row = ROW;")
        self.assertEqual(out["R"]["row"], {"text": "order|Now|Calendar", "n": 1}, "the order saved elsewhere stands")
        self.assertEqual([post["before"] for post in out["saved"]], [self.DIGEST + "0"], "the digest of the read the text was built from")
        self.assertEqual(out["said"], "Not saved: dashboard.rail_order changed since this page read it; nothing was saved. Read it again.")
        self.assertTrue(out.get("reloaded"), "the page reads the order again, as a list's Save does after a 409")

    def test_the_shown_pages_own_views_are_no_sub_entries(self):
        groups = [["Fleet", [["Settings", [], ["General", "Sidebar", "Plugins"]], ["Machines", ["Checkouts", "Repos"], ["Hosts", "Jobs"]]]]]
        out = self.run_page("", groups=groups)
        self.assertEqual(out["drawn"], ["Fleet", "Settings", "Machines", "sub:Checkouts", "sub:Repos"])

    PLUGINS = ("window.SHELL_PLUGINS = [{ label: 'Tickets', route: '/issues', views: ['Open', 'Mine', 'closed'] }, { label: 'Queue', route: '/q', views: ['Only'] },"
               " { label: 'Reports', route: '/r', views: ['Settled', 'All'] }];\n")

    def test_a_plugin_dashboards_views_are_listed_under_it_by_name_and_one_step_deeper_under_a_sub_entry(self):
        out = self.run_page("", before=self.PLUGINS)
        self.assertEqual(out["drawn"][3:10], ["Work", "Queue", "Tasks", "Tickets", "sub:closed", "sub:Mine", "sub:Open"], "one view is no list")
        self.assertEqual(out["drawn"][-5:], ["sub:Reports", "sub deep:All", "sub deep:Settled", "Files", "Help topics"])
        self.assertRegex(PAGE_CSS, r"\.settings li\.sub\.deep \{ padding-left: calc\(2 \* var\(--space-xl\)\); \}")

    def test_overview_leads_a_dashboards_views_and_that_order_is_the_default_one(self):
        """sd:16076: Settings lists the rail's order, and a list moved back to it is no line."""
        out = self.run_page("await move('up', 'Tickets', 'closed', 'view'); await move('down', 'Tickets', 'closed', 'view');",
                            before=self.PLUGINS.replace("'Open'", "'Overview'"))
        self.assertEqual(out["drawn"][6:10], ["Tickets", "sub:Overview", "sub:closed", "sub:Mine"])
        self.assertEqual([post["text"] for post in out["saved"]], ["order|Tickets|closed, Overview, Mine", ""])

    def test_the_operators_order_of_a_plugins_views_comes_first_then_the_rest_by_name(self):
        out = self.run_page("", before=self.PLUGINS + "window.SHELL_ORDER = { Tickets: ['Open', 'Gone since'], Work: ['Tickets'] };\n")
        self.assertEqual(out["drawn"][6:10], ["Tickets", "sub:Open", "sub:closed", "sub:Mine"])

    def test_a_view_moves_in_its_list_and_saves_after_the_dashboards_sub_entries_on_one_line(self):
        out = self.run_page("await move('up', 'Tickets', 'Open', 'view'); await move('down', 'Reports', 'All', 'view');", before=self.PLUGINS)
        self.assertEqual(out["drawn"][6:10], ["Tickets", "sub:closed", "sub:Open", "sub:Mine"])
        self.assertEqual(out["rail"], self.GROUPS, "a view is no rail entry")
        self.assertEqual([post["text"] for post in out["saved"]], ["order|Tickets|closed, Open, Mine", "order|Tickets|closed, Open, Mine\norder|Reports|Settled, All"])
        back = self.run_page("await move('up', 'Tickets', 'Open', 'view'); await move('down', 'Tickets', 'Open', 'view');", before=self.PLUGINS)
        self.assertEqual([post["text"] for post in back["saved"]], ["order|Tickets|closed, Open, Mine", ""], "the views by name are the default order")
        self.assertEqual([post["before"] for post in out["saved"]], [self.DIGEST + "0", self.DIGEST + "1"], "the second save sends the digest the first answered")
        end = self.run_page("await move('up', 'Tickets', 'closed', 'view'); await move('down', 'Tickets', 'No view', 'view');", before=self.PLUGINS)
        self.assertEqual(end["saved"], [])

    def test_a_save_that_fails_says_why_and_the_next_move_still_saves(self):
        """A failure that is no 409 says so and changes nothing else: no reload, and the next save sends the same digest
        with the list as it then shows."""
        refused = ("(path, body) => path === '/api/settings' ? [200, { dashboard: [{ key: 'dashboard.rail_order', digest: 'x' }] }]"
                   " : OUT.posts.length < 2 ? [400, { error: 'the list was not read' }] : [200, { digest: 'y' }]")
        out = self.run_page("await move('down', 'Work', 'Queue'); R.first = ELS['order-out'].textContent; await move('down', 'Work', 'Queue');", answer=refused)
        self.assertEqual((out["R"]["first"], out["said"], out.get("reloaded")), ("Not saved: the list was not read", "Saved", None))
        self.assertEqual(out["saved"], [{"key": "dashboard.rail_order", "before": "x", "text": "order|Work|Tasks, Queue, Tickets"},
                                        {"key": "dashboard.rail_order", "before": "x", "text": "order|Work|Tasks, Tickets, Queue"}])
        self.assertEqual(out["gets"], ["/api/settings"])
        unread = self.run_page("await move('down', 'Work', 'Queue');", answer="(path, body) => path === '/api/settings' ? [200, { dashboard: [] }] : [200, {}]")
        self.assertEqual((unread["said"], unread["saved"]), ("Not saved: the order setting was not read", []))

    def test_a_save_that_failed_leaves_the_row_as_read_for_the_next_move(self):
        """sd:15865: the view changed its copy of the row before the save answered, so a save that failed for a reason
        that is no 409 left the unsaved text with the old digest, and the next move saved it: a "Use the default order"
        refused with 503, then one move, dropped every other list's line and every comment of the row."""
        row = "order|Now|Calendar\n# the board first\norder|Activity|Reports, Brief Cadence"
        locked = ("const real = ANSWER; ANSWER = (path, body) => path !== '/api/settings' && OUT.posts.length < 2"
                  " ? [503, { error: 'the row is locked' }] : real(path, body);\n")
        out = self.run_page(locked + "ELS['order-reset'].listeners.click[0]({}); await flush(); R.first = ELS['order-out'].textContent;"
                            " await move('down', 'Work', 'Queue');", row=row)
        self.assertEqual((out["R"]["first"], out["said"], out.get("reloaded")), ("Not saved: the row is locked", "Saved", None))
        self.assertEqual(out["saved"][1], {"key": "dashboard.rail_order", "before": self.DIGEST + "0",
                                           "text": row + "\norder|Work|Tasks, Queue, Tickets"})
        # A move that failed stays out of the next list's save: that save holds its own edit only.
        moved = self.run_page(locked + "await move('down', 'Work', 'Queue'); await move('down', 'Now', 'Today');", row=row)
        self.assertEqual([post["text"] for post in moved["saved"]],
                         [row + "\norder|Work|Tasks, Queue, Tickets", row.replace("order|Now|Calendar", "order|Now|Calendar, Today")])

    def test_use_the_default_order_saves_no_order_and_reloads_only_when_it_saved(self):
        self.assertIn('<button class="linkbtn" type="button" id="order-reset">Use the default order</button> <span class="saved" id="order-out" role="status"></span>', HTML)
        out = self.run_page("ELS['order-reset'].listeners.click[0]({}); await flush();")
        self.assertEqual(out["saved"], [{"key": "dashboard.rail_order", "text": "", "before": self.DIGEST + "0"}])
        self.assertTrue(out.get("reloaded"))
        failed = self.run_page("ELS['order-reset'].listeners.click[0]({}); await flush();", answer="(path, body) => path === '/api/settings' ? [500, {}] : [200, {}]")
        self.assertEqual((failed["saved"], failed.get("reloaded")), ([], None))
        self.assertRegex(failed["said"], "^Not saved: ")


if __name__ == "__main__":
    unittest.main()
