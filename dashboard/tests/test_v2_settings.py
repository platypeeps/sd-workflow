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
import unittest
from pathlib import Path
from unittest import mock

from sd_dashboard import (
    adversarial,
    issues,
    pack_library,
    pack_module,
    places,
    realm_sweep,
    setting_rows,
    settings_screen,
    v2,
)
from sd_db import connect, initialise, writes
from sd_db.database import local_path
from test_v2_registry import GROUPS, Registers
from test_v2_tasks import FETCH_JS, STAND_IN, parsed_text
from test_v2_today import OSASCRIPT
from test_workflow_actions import BrowserSession

V2 = Path(v2.__file__).resolve().parent
HTML = (V2 / "settings.html").read_text(encoding="utf-8") if (V2 / "settings.html").exists() else ""
SHELL_JS = (V2 / "static" / "shell.js").read_text(encoding="utf-8")
PAGE_JS = (V2 / "static" / "settings.js").read_text(encoding="utf-8") if (V2 / "static" / "settings.js").exists() else ""
MARKUP_JS = (V2 / "static" / "markup.js").read_text(encoding="utf-8")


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
    """sd:11306: Settings' help is plain: no item ids, no tool names, and the realm and the Disk area named where they are."""

    def test_the_lists_module_cites_no_item(self):
        text = Path(setting_rows.__file__).read_text(encoding="utf-8")
        self.assertEqual(re.findall(r"sd:[0-9]", text), [])

    def test_each_help_says_no_tool_name_and_names_where_it_shows(self):
        helps = " ".join(setting_rows.LISTS.values())
        for word in ("cswap", "usage_sources.py", "pack ", "system "):
            self.assertNotIn(word, helps)
        self.assertIn("Health > Machine", setting_rows.LISTS["dashboard.disk_storage"])
        self.assertIn("A realm is", setting_rows.LISTS["dashboard.realms"])
        self.assertIn("Personal", setting_rows.LISTS["dashboard.realms"])


class TheRegistration(Registers, unittest.TestCase):
    page, section, route, api = "settings", "Settings", "/settings", ("/api/settings", "/api/settings/fleet", "/api/settings/plugin", "/api/settings/row", "/api/settings/list")


class TheUnsetHint(unittest.TestCase):
    """An empty value names `--shared` for the row the page shows and `--local` for this machine's line (sd:13217):
    a plain unset with no line here cleared the shared row, so the hint named a local removal that was not one."""

    def test_an_empty_value_names_the_shared_unset_and_the_local_unset(self):
        for ask, key in ((settings_screen.request, "sd.copilot_review"), (settings_screen.request_plugin, "pp.folder")):
            with self.assertRaises(ValueError) as said:
                ask({"key": key.removeprefix("sd."), "value": " "} if key.startswith("sd.") else {"key": key, "value": ""})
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
        choices = {"copilot_review": ["deep", "never", "always"], "review_tool_changes": ["keep", "strict"]}
        self.assertEqual([(k["key"], k["value"], k["source"], sorted(k["choices"] or [])) for k in doc["fleet"]],
                         [(key, "never" if key == "copilot_review" else None, "database", sorted(choices.get(key, [])))
                          for key in settings_screen.FLEET])
        declared = pack_module("sd_lib").CORE_CONFIG
        self.assertEqual([k["description"] for k in doc["fleet"]], [declared[key]["description"] for key in settings_screen.FLEET])
        self.assertEqual((doc["plugins"], doc["plugins_reason"]), ([], ""))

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
    """sd:3989: POST /api/settings/fleet {key, value} writes as `sd config set sd.<key> <value>` does and answers the value
    it replaced. A refusal is a 400 with the pack's reason."""

    def setUp(self):
        super().setUp()
        self.home = pack_home(self) / "home"

    def test_a_set_writes_the_row_and_answers_the_replaced_value(self):
        setting(self.home, "sd.copilot_review", "deep")
        status, _, answer = self.post("/api/settings/fleet", {"key": "copilot_review", "value": "never"})
        self.assertEqual(status, 200, answer)
        self.assertEqual(answer, {"key": "copilot_review", "value": "never", "was": "deep", "database": True})
        self.assertEqual(setting(self.home, "sd.copilot_review"), "never")

    def test_an_unset_key_reads_back_as_none(self):
        status, _, answer = self.post("/api/settings/fleet", {"key": "fleet_owners", "value": " example-org,other "})
        self.assertEqual((status, answer.get("was"), answer.get("value")), (200, None, "example-org,other"), answer)

    def test_a_value_or_old_value_holding_an_arrow_reads_back_whole(self):
        """sd:12382: the reply line split at the last ' -> ', so a value holding one came back cut."""
        setting(self.home, "sd.status_companions", "~/old -> one=~/b")
        status, _, answer = self.post("/api/settings/fleet", {"key": "status_companions", "value": "~/new -> two=~/b"})
        self.assertEqual((status, answer.get("value"), answer.get("was")), (200, "~/new -> two=~/b", "~/old -> one=~/b"), answer)

    def test_a_refusal_is_a_400_with_the_packs_reason_and_nothing_written(self):
        status, _, answer = self.post("/api/settings/fleet", {"key": "copilot_review", "value": "sometimes"})
        self.assertEqual(status, 400)
        self.assertRegex(answer["error"], r"sd config set sd\.copilot_review refused: 'sometimes' does not match")
        self.assertIsNone(setting(self.home, "sd.copilot_review"))

    def test_a_write_the_database_refuses_is_a_400_that_says_nothing_was_written(self):
        with mock.patch("sd_db.writes.set_setting", side_effect=sqlite3.OperationalError("database is locked")):
            status, _, answer = self.post("/api/settings/fleet", {"key": "copilot_review", "value": "always"})
        self.assertEqual(status, 400, answer)
        self.assertIn("was not written to the workflow database: OperationalError: database is locked", answer["error"])
        self.assertIsNone(setting(self.home, "sd.copilot_review"))

    def test_another_key_an_option_value_or_another_shape_is_refused_before_a_write(self):
        for payload in ({"key": "gate_slots", "value": "4"}, {"key": "fleet_owners", "value": "-h"},
                        {"key": "fleet_owners", "value": "  "}, {"key": "fleet_owners"}, {"key": "fleet_owners", "value": 3}):
            status, _, answer = self.post("/api/settings/fleet", payload)
            self.assertEqual(status, 400, (payload, answer))
        self.assertIsNone(setting(self.home, "sd.fleet_owners"))


class ThePluginSettings(BrowserSession):
    """sd:12087: the Plugins section lists each registered plugin's declared keys, against two fixture plugins in a
    temporary config; a set is `sd config set <prefix>.<key>`, which checks the manifest's pattern."""

    def setUp(self):
        super().setUp()
        tmp = self.tmp = pack_home(self)
        for name, prefix in (("alpha", "aa"), ("beta", "bb")):
            root = tmp / name
            root.mkdir()
            (root / "sd-plugin.json").write_text(json.dumps({"prefix": prefix, "config": {
                "folder": {"description": f"Where {name} writes.", "pattern": "[a-z]+"},
                "mode": {"description": "How it runs.", "pattern": "fast|slow"}}}), encoding="utf-8")
            real_sd("plugin", "add", str(root))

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


class TheSweepSettings(BrowserSession):
    """sd:5109: the Sweeps section reads and writes the sweep settings as workflow database rows, never a config file.
    A set names the value shown; a row changed since refuses with 409; an empty value unsets; another key is a 400."""

    def setUp(self):
        super().setUp()
        pack_home(self)

    def read(self):
        status, _, body = self.request("/api/settings", headers={"Cookie": self.cookie})
        self.assertEqual(status, 200)
        return json.loads(body)

    def test_the_read_lists_every_sweep_setting_with_its_row(self):
        writes.set_setting(self.connection, "sweep.work.jira_scope", "project in (ABC)")
        doc = self.read()
        self.assertEqual(doc["sweeps_reason"], "")
        self.assertEqual([k["key"] for k in doc["sweeps"]], list(realm_sweep.SETTINGS))
        held = {k["key"]: (k["value"], k["source"]) for k in doc["sweeps"]}
        self.assertEqual(held["sweep.work.jira_scope"], ("project in (ABC)", "database"))
        self.assertEqual(held["sweep.personal.mail_query"], (None, "unset"))

    def test_a_set_writes_the_row_and_an_empty_value_unsets_it(self):
        status, _, answer = self.post("/api/settings/row", {"key": "sweep.work.mail_query", "value": " in:inbox ", "before": None})
        self.assertEqual((status, answer), (200, {"key": "sweep.work.mail_query", "value": "in:inbox", "was": None}))
        rows = writes.read_settings(self.connection, ["sweep.work.mail_query"])
        self.assertEqual(rows, {"sweep.work.mail_query": "in:inbox"})
        status, _, answer = self.post("/api/settings/row", {"key": "sweep.work.mail_query", "value": "", "before": "in:inbox"})
        self.assertEqual((status, answer["value"], answer["was"]), (200, None, "in:inbox"))
        self.assertEqual(writes.read_settings(self.connection, ["sweep.work.mail_query"]), {"sweep.work.mail_query": None})

    def test_a_row_changed_since_the_read_refuses_with_409_and_keeps_its_value(self):
        writes.set_setting(self.connection, "sweep.personal.drive_exclude", "Example Drive")
        status, _, answer = self.post("/api/settings/row", {"key": "sweep.personal.drive_exclude", "value": "Other", "before": None})
        self.assertEqual(status, 409, answer)
        self.assertIn("changed since it was read", answer["error"])
        self.assertEqual(writes.read_settings(self.connection, ["sweep.personal.drive_exclude"]),
                         {"sweep.personal.drive_exclude": "Example Drive"})

    def test_another_key_or_shape_is_refused_and_writes_nothing(self):
        for payload in ({"key": "sd.copilot_review", "value": "never", "before": None},
                        {"key": "sweep.work.mail_query", "value": "x"},
                        {"key": "sweep.work.mail_query", "value": 3, "before": None},
                        {"key": "sweep.work.mail_query", "value": "x", "before": 3}):
            status, _, answer = self.post("/api/settings/row", payload)
            self.assertEqual(status, 400, (payload, answer))
        self.assertEqual(writes.read_settings(self.connection, list(realm_sweep.SETTINGS)), {})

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
        self.assertEqual(list(held), list(setting_rows.LISTS) + [issues.CATEGORIES_SETTING, "display.timezone", "dashboard.queue_advisories", "dashboard.metrics_bill_split", "contributions.automation_logins"]
                         + list(adversarial.SETTINGS) + list(adversarial.DEEP))
        self.assertEqual((held["dashboard.realms"]["value"], held["dashboard.realms"]["source"]),
                         ("realm|work|Work|/repos/example-work/*\n", "database"))
        self.assertEqual(held["dashboard.report_families"]["source"], "unset")
        self.assertTrue(all(held[key]["lines"] for key in setting_rows.LISTS))
        self.assertEqual((held["adversarial.model"]["value"], held["adversarial.effort"]["value"]), ("gpt-fixture", None))

    def test_a_text_with_a_problem_is_refused_and_writes_nothing(self):
        shown = self.read()["dashboard.report_families"]
        status, _, answer = self.save("dashboard.report_families", "family|x\n", shown["digest"])
        self.assertEqual(status, 400, answer)
        self.assertIn("line 1", answer["error"])
        self.assertEqual(writes.read_settings(self.connection, ["dashboard.report_families"]), {})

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

    def test_the_storage_folders_save_as_a_row_and_a_line_that_is_not_one_is_refused(self):
        # sd:5109: Health's storage folders are a list row too, in disk.conf's storage|<path> grammar.
        shown = self.read()["dashboard.disk_storage"]
        status, _, answer = self.save("dashboard.disk_storage", "volume|/nowhere", shown["digest"])
        self.assertEqual(status, 400, answer)
        self.assertIn("line 1", answer["error"])
        status, _, answer = self.save("dashboard.disk_storage", "storage|~/store", shown["digest"])
        self.assertEqual((status, answer["value"]), (200, "storage|~/store"), answer)
        self.assertEqual(writes.read_settings(self.connection, ["dashboard.disk_storage"]), {"dashboard.disk_storage": "storage|~/store"})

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


class TheThemeMoved(unittest.TestCase):
    def test_settings_holds_the_one_theme_control_and_the_rail_draws_none(self):
        self.assertEqual(re.findall(r'data-theme-choice="(\w+)"', HTML), ["dark", "light", "system"])
        self.assertNotIn("data-theme-choice", SHELL_JS)
        self.assertIn("Settings", GROUPS)


class TheWidthControl(unittest.TestCase):
    """The width is the shell's .seg radio control (foundation patterns.md has no slider), and a change says Saved (§ Forms)."""

    def run_page(self, body, kept="null"):
        script = (STAND_IN + MARKUP_JS + FETCH_JS + "\nvar KEPT = " + kept + ", CALLS = [];\nANSWER = () => [200, { fleet: [], reason: '' }];\n"
                  "window.shell = { post, getJSON, railWidth: (...a) => { CALLS.push(a); if (a.length) KEPT = a[0] === null ? null : Math.min(384, Math.max(176, Math.round(+a[0]))); return KEPT; } };\n"
                  "var RADIOS = ['176', '', '288', '384'].map(v => ({ value: v, checked: false }));\n"
                  "document.getElementById('rail-width').querySelectorAll = () => RADIOS;\n"
                  + PAGE_JS + "\n(DOC_LISTENERS.DOMContentLoaded || []).forEach(f => f());\nvar R = {};\n" + body
                  + "\nfunction run() { R.calls = CALLS; R.checked = RADIOS.filter(r => r.checked).map(r => r.value);"
                  " R.out = ELS['rail-width-out'].textContent; R.theme = (ELS['theme-saved'] || {}).textContent || ''; R.att = window.PAGE_ATTENTION; return JSON.stringify(R); }\n")
        result = subprocess.run([OSASCRIPT, "-l", "JavaScript", "-e", script], capture_output=True, text=True, timeout=60, check=False)
        if result.returncode:
            raise AssertionError(result.stderr)
        return json.loads(result.stdout)

    def test_the_page_draws_a_seg_radio_control_and_no_slider(self):
        self.assertNotIn('type="range"', HTML)
        self.assertRegex(HTML, r'<fieldset class="seg" id="rail-width"')
        self.assertEqual(re.findall(r'name="rail-width" value="(\d*)"', HTML), ["176", "", "288", "384"])

    def test_the_control_checks_the_kept_width_or_default(self):
        out = self.run_page("", kept="288")
        self.assertEqual((out["checked"], out["out"]), (["288"], "288 px"))
        out = self.run_page("")
        self.assertEqual((out["checked"], out["out"], out["calls"]), ([""], "default, 216 px", [[]]))
        self.assertEqual(out["att"]["state"], "ok")

    def test_a_dragged_width_checks_no_preset(self):
        out = self.run_page("", kept="300")
        self.assertEqual((out["checked"], out["out"]), ([], "300 px"))

    def test_a_change_sets_the_width_and_says_saved(self):
        out = self.run_page("ELS['rail-width'].listeners.change[0]({ target: { value: '384' } }); R.wide = ELS['rail-width-out'].textContent;"
                            " ELS['rail-width'].listeners.change[0]({ target: { value: '' } });")
        self.assertEqual(out["wide"], "384 px · Saved")
        self.assertEqual(out["calls"], [[], ["384"], [None]])
        self.assertEqual((out["checked"], out["out"]), ([""], "default, 216 px · Saved"))

    def test_a_width_set_on_the_rail_edge_shows_here(self):
        out = self.run_page("(DOC_LISTENERS['shell:rail-width'] || [])[0]({ detail: 263 });")
        self.assertEqual((out["checked"], out["out"]), ([], "263 px · Saved"))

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
        script = (STAND_IN + MARKUP_JS + FETCH_JS + f"\nANSWER = {answer};\n"
                  "window.shell = { post, getJSON, railWidth: () => null };\n" + PAGE_JS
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

    CHANGE = "await ELS.fleet.listeners.change[0]({ target: { dataset: { key: 'copilot_review' }, value: 'never' } }); await flush();"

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
        self.assertEqual(out["posts"], [["/api/settings/fleet", {"key": "copilot_review", "value": "never"}, 64]])
        self.assertEqual(out["gets"], ["/api/settings"] * 2)
        self.assertEqual(out["R"]["out"], "Saved")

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

    def test_a_sweep_change_posts_the_value_shown_and_a_409_reads_again(self):
        """sd:5109: the Sweeps rows draw from the same read; a set names the value shown, and a stale row reads again."""
        doc = {**FLEET_DOC, "sweeps": [{"key": "sweep.work.mail_query", "value": "in:inbox", "row": "in:inbox", "source": "database",
                                        "description": "The Work sweep's Gmail search.", "choices": None}], "sweeps_reason": ""}
        change = ("await ELS.sweeps.listeners.change[0]({ target: { dataset: { key: 'sweep.work.mail_query' }, value: 'is:unread' } });"
                  " await flush(); R.out = ELS['f-sweep.work.mail_query-out'].textContent; R.sweeps = ELS.sweeps.html;")
        out = self.run_page(change, self.answer("[409, { error: 'sweep.work.mail_query changed since it was read; read it again', reload: true }]", doc))
        self.assertIn('<h3 id="f-sweep.work.mail_query-h">sweep.work.mail_query</h3>', out["R"]["sweeps"])
        self.assertEqual(out["posts"], [["/api/settings/row", {"key": "sweep.work.mail_query", "value": "is:unread", "before": "in:inbox"}, 64]])
        self.assertEqual(out["gets"], ["/api/settings"] * 2)
        self.assertEqual(out["R"]["out"], "Not saved: sweep.work.mail_query changed since it was read; read it again. The value shown is the one read now.")

    LIST = {"key": "dashboard.realms", "value": "realm|work|Work|/repos/example-work/*\n", "lines": True, "source": "database",
            "problem": "", "digest": "d" * 64, "description": "Tasks' realm views.", "choices": None}

    def test_a_list_draws_a_text_area_and_save_posts_its_text_with_the_digest_shown(self):
        """sd:5109: a dashboard list saves on Save, not on change, with the digest of the source and text the page read."""
        doc = {**FLEET_DOC, "dashboard": [self.LIST], "dashboard_reason": ""}
        save = ("R.list = ELS.dashboard.html; document.getElementById('f-dashboard.realms').value = 'realm|lab|Lab|/repos/lab';"
                " await ELS.dashboard.listeners.change[0]({ target: { dataset: {} } }); await flush(); R.after_change = OUT.posts.length;"
                " await ELS.dashboard.listeners.click[0]({ target: { closest: () => ({ dataset: { save: 'dashboard.realms' } }) } });"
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
        save = ("await ELS.dashboard.listeners.click[0]({ target: { closest: () => ({ dataset: { save: 'dashboard.realms' } }) } });"
                " await flush(); R.out = ELS['f-dashboard.realms-out'].textContent;")
        out = self.run_page(save, self.answer("[400, { error: 'dashboard.realms was not saved: line 1: not realm|<id>|<label>|<glob>: x.' }]", doc))
        self.assertEqual(out["R"]["out"], "Not saved: dashboard.realms was not saved: line 1: not realm|<id>|<label>|<glob>: x.")
        self.assertEqual(out["gets"], ["/api/settings"])

    def test_a_failed_read_names_its_reason_and_draws_no_row(self):
        out = self.run_page("", self.answer("[500, {}]", {"read": "x", "fleet": None, "reason": "sd config list sd exited 1: hub refused"}))
        self.assertEqual(out["note"], "Not read: sd config list sd exited 1: hub refused.")
        self.assertEqual(out["list"], "")


if __name__ == "__main__":
    unittest.main()
