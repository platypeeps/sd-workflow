"""The v2 Settings page (sd:3438): the theme control, moved from the rail, and the sections width (sd:3445).

What this slice promises: `/settings` holds the one theme control (the rail draws none now), and its width control sets,
shows and resets the width through `shell.railWidth`. `settings.js` runs under JavaScriptCore (osascript) against the
stand-in page `test_v2_tasks` uses, with a stand-in `shell.railWidth`.

The Fleet section (sd:3989): `/api/settings` lists the fleet keys from `sd config list sd --json`, and
`POST /api/settings/fleet` runs `sd config set`. Each test puts a stub `sd` first on PATH, which keeps its one value per key
in a temporary folder, so no test runs the real `sd` or reads this machine's config.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from sd_dashboard import (
    adversarial,
    issues,
    pack_library,
    places,
    realm_sweep,
    setting_rows,
    settings_screen,
    v2,
)
from sd_db import upsert_repo, writes
from test_v2_registry import GROUPS, Registers
from test_v2_tasks import FETCH_JS, STAND_IN, parsed_text
from test_v2_today import OSASCRIPT
from test_workflow_actions import BrowserSession, ScreenCase

V2 = Path(v2.__file__).resolve().parent
HTML = (V2 / "settings.html").read_text(encoding="utf-8") if (V2 / "settings.html").exists() else ""
SHELL_JS = (V2 / "static" / "shell.js").read_text(encoding="utf-8")
PAGE_JS = (V2 / "static" / "settings.js").read_text(encoding="utf-8") if (V2 / "static" / "settings.js").exists() else ""
MARKUP_JS = (V2 / "static" / "markup.js").read_text(encoding="utf-8")

#: A stand-in `sd`: `config list sd --json` prints the fleet keys and one machine key, each fleet value read from
#: $SD_STUB/<key> (`database`), else unset (`default`); `config set` writes $SD_STUB/<key>, prints what sd prints, then
#: does what $SD_STUB/mode says: `refuse` exits 1 before writing.
STUB = r"""#!/bin/sh
echo "$*" >> "$SD_STUB/calls"
mode=$(cat "$SD_STUB/mode" 2>/dev/null)
case "$1 $2" in
  "config list")
    [ "$mode" = down ] && { echo "sd: the workflow database cannot be read: hub refused" >&2; exit 1; }
    value() { if [ -f "$SD_STUB/$1" ]; then printf '"%s", "source": "database"' "$(cat "$SD_STUB/$1")"; else printf 'null, "source": "default"'; fi; }
    printf '{"copilot_review": {"description": "When sd-ship requests a Copilot review.", "pattern": "deep|never|always", "value": %s},\n' "$(value copilot_review)"
    printf ' "fleet_owners": {"description": "Comma-separated GitHub logins.", "pattern": "[A-Za-z0-9](-?[A-Za-z0-9])*(,[A-Za-z0-9](-?[A-Za-z0-9])*)*", "value": %s},\n' "$(value fleet_owners)"
    printf ' "review_tool_changes": {"description": "What a review-tool change does to a review.", "pattern": "keep|strict", "value": %s},\n' "$(value review_tool_changes)"
    printf ' "hub_name": {"description": "The hub node name.", "pattern": "", "value": %s},\n' "$(value hub_name)"
    printf ' "status_companions": {"description": "Repositories sd-status lists beside its own.", "pattern": "[~/].*", "value": %s},\n' "$(value status_companions)"
    for key in notion_private_folder notion_team_folder notion_experiments notion_experiment_tasks; do
      printf ' "%s": {"description": "A Notion id.", "pattern": "", "value": %s},\n' "$key" "$(value $key)"
    done
    printf ' "gate_slots": {"description": "Gates at once.", "pattern": "[0-9]+", "value": null, "source": "default"}}\n'
    exit 0 ;;
  "config set")
    [ "$mode" = refuse ] && { echo "sd: '$4' does not match 'deep|never|always'" >&2; exit 1; }
    key=${3#sd.}
    was=$(cat "$SD_STUB/$key" 2>/dev/null || echo "(unset)")
    printf '%s' "$4" > "$SD_STUB/$key"
    echo "$3: $was -> $4 (workflow database)"
    exit 0 ;;
esac
exit 2
"""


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


class StubSd:
    """Puts the stand-in `sd` first on PATH for one test, with its state folder; `mode` and `held` set and read it."""

    def __init__(self, case):
        self.dir = Path(case.enterContext(tempfile.TemporaryDirectory()))
        (self.dir / "bin").mkdir()
        (self.dir / "bin" / "sd").write_text(STUB, encoding="utf-8")
        (self.dir / "bin" / "sd").chmod(0o755)
        case.enterContext(mock.patch.dict(os.environ, {"PATH": f"{self.dir / 'bin'}:{os.environ['PATH']}", "SD_STUB": str(self.dir)}))

    def mode(self, word):
        (self.dir / "mode").write_text(word, encoding="utf-8")

    def held(self, key):
        path = self.dir / key
        return path.read_text(encoding="utf-8") if path.exists() else None

    def calls(self):
        path = self.dir / "calls"
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


class TheRegistration(Registers, unittest.TestCase):
    page, section, route, api = "settings", "Settings", "/settings", ("/api/settings", "/api/settings/fleet", "/api/settings/plugin", "/api/settings/plugins", "/api/settings/restart", "/api/settings/row", "/api/settings/list")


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
    """sd:3989: the Fleet section reads `sd config list sd --json`; a failed read names its reason and lists nothing."""

    def setUp(self):
        self.sd = StubSd(self)

    def test_the_fleet_keys_are_the_packs(self):
        source = (pack_library().parent / "lib" / "sd_pack" / "sd_lib.py").read_text(encoding="utf-8")
        keys = re.search(r"^FLEET_KEYS = \(([^)]*)\)", source, re.M).group(1)
        self.assertEqual(settings_screen.FLEET, tuple(re.findall(r'"(\w+)"', keys)))

    def test_each_fleet_key_has_its_value_source_description_and_control(self):
        (self.sd.dir / "copilot_review").write_text("never", encoding="utf-8")
        doc = settings_screen.document(now="2026-10-14T12:00:00+00:00")
        self.assertEqual(doc["reason"], "")
        self.assertEqual([(k["key"], k["value"], k["source"], k["choices"]) for k in doc["fleet"]],
                         [("fleet_owners", None, "default", None), ("copilot_review", "never", "database", ["deep", "never", "always"]),
                          ("review_tool_changes", None, "default", ["keep", "strict"]), ("hub_name", None, "default", None), ("status_companions", None, "default", None),
                          ("notion_private_folder", None, "default", None), ("notion_team_folder", None, "default", None),
                          ("notion_experiments", None, "default", None), ("notion_experiment_tasks", None, "default", None)])
        self.assertEqual(doc["fleet"][1]["description"], "When sd-ship requests a Copilot review.")
        self.assertEqual(self.sd.calls(), ["config list sd --json", "plugin list --json"])
        self.assertIsNone(doc["plugins"], "the stub lists no plugins: its read is named, not empty")
        self.assertEqual(doc["plugins_reason"], "sd plugin list exited 2")

    def test_a_failed_list_is_named_and_lists_nothing(self):
        self.sd.mode("down")
        doc = settings_screen.document(now="2026-10-14T12:00:00+00:00")
        self.assertIsNone(doc["fleet"])
        self.assertEqual(doc["reason"], "sd config list sd exited 1: sd: the workflow database cannot be read: hub refused")

    def test_a_list_without_a_fleet_key_or_past_its_bound_is_named(self):
        with mock.patch.object(settings_screen, "FLEET", ("fleet_owners", "external_reviews")):
            self.assertIn("sd.external_reviews", settings_screen.document(now="x")["reason"])
        with mock.patch.object(settings_screen, "SD_SECONDS", 0.001):
            self.assertIn("ran past", settings_screen.document(now="x")["reason"])


class TheFleetSet(BrowserSession):
    """sd:3989: POST /api/settings/fleet {key, value} runs `sd config set sd.<key> <value>` and answers the value it replaced.
    A refusal is a 400 with sd's reason; a run past the bound is an unknown outcome (504), and the next read shows the value."""

    def setUp(self):
        super().setUp()
        self.sd = StubSd(self)

    def test_a_set_runs_sd_config_set_and_answers_the_replaced_value(self):
        (self.sd.dir / "copilot_review").write_text("deep", encoding="utf-8")
        status, _, answer = self.post("/api/settings/fleet", {"key": "copilot_review", "value": "never"})
        self.assertEqual(status, 200, answer)
        self.assertEqual(answer, {"key": "copilot_review", "value": "never", "was": "deep", "database": True})
        self.assertEqual(self.sd.calls(), ["config set sd.copilot_review never"])
        self.assertEqual(self.sd.held("copilot_review"), "never")

    def test_an_unset_key_reads_back_as_none(self):
        status, _, answer = self.post("/api/settings/fleet", {"key": "fleet_owners", "value": " example-org,other "})
        self.assertEqual((status, answer["was"], answer["value"]), (200, None, "example-org,other"))

    def test_a_value_or_old_value_holding_an_arrow_reads_back_whole(self):
        """sd:12382: the reply line split at the last ' -> ', so a value holding one came back cut."""
        (self.sd.dir / "hub_name").write_text("old -> one", encoding="utf-8")
        status, _, answer = self.post("/api/settings/fleet", {"key": "hub_name", "value": "new -> two"})
        self.assertEqual((status, answer.get("value"), answer.get("was")), (200, "new -> two", "old -> one"), answer)

    def test_a_refusal_is_a_400_with_sds_reason_and_nothing_written(self):
        self.sd.mode("refuse")
        status, _, answer = self.post("/api/settings/fleet", {"key": "copilot_review", "value": "sometimes"})
        self.assertEqual(status, 400)
        self.assertIn("does not match 'deep|never|always'", answer["error"])
        self.assertIsNone(self.sd.held("copilot_review"))

    def test_a_run_past_the_bound_is_unknown_and_the_next_read_shows_the_value(self):
        # sd:6809: the set finishes, then the bound is spent; no real clock races the stub's write under load.
        ran = settings_screen._sd

        def past_the_bound(*args):
            ran(*args)
            raise subprocess.TimeoutExpired(["sd", *args], settings_screen.SD_SECONDS)
        with mock.patch.object(settings_screen, "_sd", past_the_bound):
            status, _, answer = self.post("/api/settings/fleet", {"key": "copilot_review", "value": "always"})
        self.assertEqual(status, 504, answer)
        self.assertTrue(answer["unknown"])
        self.assertIn("unknown", answer["error"])
        status, _, body = self.request("/api/settings", headers={"Cookie": self.cookie})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["fleet"][1]["value"], "always")

    def test_another_key_an_option_value_or_another_shape_is_refused_before_sd_runs(self):
        for payload in ({"key": "gate_slots", "value": "4"}, {"key": "fleet_owners", "value": "-h"},
                        {"key": "fleet_owners", "value": "  "}, {"key": "fleet_owners"}, {"key": "fleet_owners", "value": 3}):
            status, _, answer = self.post("/api/settings/fleet", payload)
            self.assertEqual(status, 400, (payload, answer))
        self.assertEqual(self.sd.calls(), [])


#: The fixture alpha plugin's description (sd:15418); beta declares none.
ALPHA_SAYS = "Adds alpha's rows. For an operator who tries plugins."


def fixture_plugins(case) -> Path:
    """The real `sd` first on PATH with a temporary home and config, and two registered plugins, alpha (`aa`) and beta
    (`bb`), each declaring two keys; alpha also a description. Answers the temporary folder."""
    tmp = Path(case.enterContext(tempfile.TemporaryDirectory())).resolve()
    (tmp / "bin").mkdir()
    sd = pack_library().parent / "bin" / "sd"
    (tmp / "bin" / "sd").write_text(f'#!/bin/sh\nexec python3 "{sd}" "$@"\n', encoding="utf-8")
    (tmp / "bin" / "sd").chmod(0o755)
    case.enterContext(mock.patch.dict(os.environ, {"PATH": f"{tmp / 'bin'}:{os.environ['PATH']}",
                                                   "HOME": str(tmp / "home"), "XDG_CONFIG_HOME": str(tmp / "config")}))
    from sd_db import initialise
    initialise(home=tmp / "home")
    for name, prefix in (("alpha", "aa"), ("beta", "bb")):
        root = tmp / name
        root.mkdir()
        (root / "sd-plugin.json").write_text(json.dumps({"prefix": prefix, **({"description": ALPHA_SAYS} if prefix == "aa" else {}), "config": {
            "folder": {"description": f"Where {name} writes.", "pattern": "[a-z]+"},
            "mode": {"description": "How it runs.", "pattern": "fast|slow"}}}), encoding="utf-8")
        added = subprocess.run(["sd", "plugin", "add", str(root)], capture_output=True, text=True)
        case.assertEqual(added.returncode, 0, added.stderr)
    return tmp


class ThePluginSettings(BrowserSession):
    """sd:12087: the Plugins section lists each registered plugin's declared keys through the real `sd`, against two
    fixture plugins in a temporary config; a set runs `sd config set <prefix>.<key>`, which checks the manifest's pattern."""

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
        subprocess.run(["sd", "plugin", "update", str(root)], capture_output=True, text=True)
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
        top = self.checkout(("demo", {"prefix": "dm", "description": "A demo page.", "dashboard": {"pages": "pages"},
                                      "config": {"greeting": {"description": "What it says."}}}),
                            ("clash", {"prefix": "aa"}), ("plain", {"prefix": "pl"}))
        (top / "deeper" / "two").mkdir(parents=True)
        (top / "deeper" / "two" / "sd-plugin.json").write_text('{"prefix": "dp"}', encoding="utf-8")
        upsert_repo(self.connection, str(self.tmp / "alpha"), remote="git@example.invalid:alpha.git")
        self.connection.commit()
        offered = {Path(a["root"]).name: a for a in self.read()["available"]}
        self.assertEqual(sorted(offered), ["clash", "demo", "plain"])
        self.assertEqual((offered["demo"]["prefix"], offered["demo"]["description"], offered["demo"]["pages"],
                          offered["demo"]["config"], offered["demo"]["why"]), ("dm", "A demo page.", True, ["greeting"], ""))
        self.assertIsNone(offered["plain"]["description"])
        self.assertEqual(offered["clash"]["why"], f"Not installable: prefix aa is held by {self.tmp / 'alpha'}")

    def test_install_runs_sd_plugin_add_and_the_restart_exits_for_relaunch_only_after_it(self):
        top = self.checkout(("demo", {"prefix": "dm", "description": "A demo page."}))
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
        status, _, answer = self.post("/api/settings/plugins", {"verb": "update", "name": str(self.tmp / "alpha")})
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
        (gamma / "sd-plugin.json").write_text(json.dumps({"prefix": "gg"}), encoding="utf-8")
        self.assertEqual(subprocess.run(["sd", "plugin", "add", str(gamma)], capture_output=True).returncode, 0)
        (gamma / "sd-plugin.json").write_text(json.dumps({"prefix": "aa"}), encoding="utf-8")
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

    def test_a_checkout_that_hangs_past_its_bound_is_one_row_and_the_others_list(self):
        """The Install list reads each checkout on its own bound: a stalled one is a row that says so, the rest list."""
        top = self.checkout(("demo", {"prefix": "dm"}))
        stalled = self.tmp / "home" / "repos" / "stalled"
        (stalled / "late").mkdir(parents=True)
        (stalled / "late" / "sd-plugin.json").write_text('{"prefix": "lt"}', encoding="utf-8")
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


class TheSweepSettings(BrowserSession):
    """sd:5109: the Sweeps section reads and writes the sweep settings as workflow database rows, never a config file.
    A set names the value shown; a row changed since refuses with 409; an empty value unsets; another key is a 400."""

    def setUp(self):
        super().setUp()
        self.sd = StubSd(self)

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
        self.assertEqual(self.sd.calls(), [], "a sweep setting ran sd config")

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
        self.sd = StubSd(self)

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

    def test_a_list_kept_through_another_settings_save_still_posts_the_digest_it_was_drawn_with(self):
        """A kept text saved with the digest of a newer read would write over a change it never showed."""
        doc = {**FLEET_DOC, "dashboard": [self.LIST], "dashboard_reason": ""}
        newer = {**doc, "dashboard": [{**self.LIST, "value": "changed elsewhere", "digest": "e" * 64}]}
        body = ("document.getElementById('f-dashboard.realms').value = 'typed'; " + self.CHANGE
                + " await ELS.dashboard.listeners.click[0]({ target: { closest: () => ({ dataset: { save: 'dashboard.realms' } }) } }); await flush();")
        out = self.run_page(body, f"(path, body) => path === '/api/settings' ? [200, OUT.gets.length < 2 ? {json.dumps(doc)} : {json.dumps(newer)}]"
                                  " : path === '/api/settings/list' ? [409, { error: 'changed' }] : [200, { was: 'deep' }]")
        self.assertEqual(out["posts"][1], ["/api/settings/list", {"key": "dashboard.realms", "text": "typed", "before": "d" * 64}, 64])

    def test_a_failed_read_names_its_reason_and_draws_no_row(self):
        out = self.run_page("", self.answer("[500, {}]", {"read": "x", "fleet": None, "reason": "sd config list sd exited 1: hub refused"}))
        self.assertEqual(out["note"], "Not read: sd config list sd exited 1: hub refused.")
        self.assertEqual(out["list"], "")


#: The /api/settings document the plugin script tests draw (sd:15418): two registered plugins, one with a description and
#: one without, and an Install list of one installable manifest and one whose prefix another plugin holds.
PLUGINS_DOC = {**FLEET_DOC, "plugins": [], "plugins_reason": "", "restart": [], "installed": [
    {"prefix": "aa", "root": "/example/alpha", "description": "Adds alpha's rows.",
     "loaded": True, "loaded_head": "a" * 40, "skipped": "", "problem": ""},
    {"prefix": "bb", "root": "/example/beta", "description": None, "loaded": True,
     "loaded_head": None, "skipped": "", "problem": ""}], "available": [
    {"root": "/example/plugins/demo", "prefix": "dm", "description": "A demo page.", "pages": True, "kinds": [],
     "config": ["greeting"], "why": ""},
    {"root": "/example/plugins/clash", "prefix": "aa", "description": None, "pages": False, "kinds": [], "config": [],
     "why": "Not installable: prefix aa is held by /example/alpha"}]}


class ThePluginControls(unittest.TestCase):
    """sd:15418: settings.js draws each registered plugin with its description, or No description, and the commit the
    dashboard loaded; Install, Update and Remove post their verb; a pending change shows the note and a Restart control,
    which asks first, posts the restart, waits for a new process on /health and reloads the page."""

    def run_page(self, body, answer, *, confirm="true"):
        script = (STAND_IN + MARKUP_JS + FETCH_JS + f"\nANSWER = {answer};\n"
                  f"window.shell = {{ post, getJSON, railWidth: () => null, confirm: a => {{ OUT.confirms.push(a.title); return Promise.resolve({confirm}); }} }};\n"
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
        return out

    def answer(self, post, doc=PLUGINS_DOC):
        return f"(path, body) => path === '/api/settings' ? [200, {json.dumps(doc)}] : path === '/health' ? [200, {{ pid: 2 }}] : {post}"

    @staticmethod
    def click(list_id, data):
        return (f"await ELS['{list_id}'].listeners.click[0]({{ target: {{ closest: s => s === '[data-{next(iter(data))}]' ? "
                f"{{ dataset: {json.dumps(data)} }} : null }} }}); await flush();")

    def test_each_plugin_shows_its_description_or_no_description_and_its_loaded_commit(self):
        out = self.run_page("", self.answer("[500, {}]"))
        self.assertIn("<p>Adds alpha&#39;s rows.</p>", out["R"]["list"])
        self.assertIn("<p>No description</p>", out["R"]["list"])
        self.assertIn("Loaded at aaaaaaaaaaaa", out["R"]["list"])
        self.assertIn('data-update="/example/alpha"', out["R"]["list"])
        self.assertIn('data-remove="/example/beta" data-label="bb"', out["R"]["list"])
        self.assertEqual(out["R"]["restart"], "")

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
                            self.answer("[200, { verb: 'add', name: '/example/plugins/demo', said: ['registered dm'] }]", doc))
        self.assertEqual(out["posts"], [["/api/settings/plugins", {"verb": "add", "name": "/example/plugins/demo"}, 64]])
        self.assertEqual(out["gets"], ["/api/settings"] * 2)
        self.assertIn("Restart pending: dm added.", out["R"]["after"])
        self.assertIn("data-restart", out["R"]["after"])
        self.assertEqual(out["out"], "Installed /example/plugins/demo.")  # the pending note names the restart, when one is due

    def test_update_posts_its_verb_and_a_refusal_says_why(self):
        out = self.run_page(self.click("plugin-list", {"update": "/example/alpha", "label": "aa"}),
                            self.answer("[400, { error: 'sd plugin update aa refused: not in a git checkout' }]"))
        self.assertEqual(out["posts"], [["/api/settings/plugins", {"verb": "update", "name": "/example/alpha"}, 64]])
        self.assertEqual(out["out"], "Not updated: sd plugin update aa refused: not in a git checkout")

    def test_a_plugin_action_redraws_the_plugin_sections_only_so_an_unsaved_list_edit_stays(self):
        """Review of build/sd-4700: a plugin action read the page again and redrew every section, so a Dashboard list
        typed and not saved was lost, even when the action failed. It redraws the plugin parts alone now."""
        doc = {**PLUGINS_DOC, "dashboard": [{"key": "dashboard.realms", "value": "", "lines": True, "source": "unset",
                                             "description": "Realms.", "digest": "d"}], "dashboard_reason": ""}
        body = ("ELS.dashboard.html = 'UNSAVED EDIT'; ELS.fleet.html = 'FLEET AS SHOWN'; ELS.plugins.html = 'OLD KEYS';"
                + self.click("plugin-list", {"update": "/example/alpha", "label": "aa"})
                + " R.dashboard = ELS.dashboard.html; R.fleet = ELS.fleet.html; R.keys = ELS.plugins.html;")
        out = self.run_page(body, self.answer("[400, { error: 'sd plugin update aa refused: not in a git checkout' }]", doc))
        self.assertEqual(out["out"], "Not updated: sd plugin update aa refused: not in a git checkout")
        self.assertEqual((out["R"]["dashboard"], out["R"]["fleet"]), ("UNSAVED EDIT", "FLEET AS SHOWN"))
        self.assertNotEqual(out["R"]["keys"], "OLD KEYS")
        self.assertEqual(out["gets"], ["/api/settings"] * 2)

    def redraw(self, body, answers, *, folder="old"):
        """The page over one plugin field, `aa.folder`, whose element is a new one on each draw, as in a browser: a draw
        reads each field's id and value from the markup. `answers` is the script's answer to every call but the first read."""
        doc = {**PLUGINS_DOC, "plugins": [{"key": "aa.folder", "prefix": "aa", "value": folder, "source": "database",
                                           "description": "Where alpha writes.", "choices": None}]}
        fields = ("ELS.plugins = El('plugins'); ELS.plugins.replaceChildren = f => { ELS.plugins.html = f.parsed;\n"
                  "  for (const id of Object.keys(ELS)) if (id.startsWith('f-aa.')) delete ELS[id];\n"
                  "  for (const [, id, value] of f.parsed.matchAll(/<input class=\"fld\" id=\"([^\"]+)\".*? value=\"([^\"]*)\"/g)) {\n"
                  "    const e = ELS[id] = El(id); e.value = e.defaultValue = value; e.focus = () => { document.activeElement = e; };\n"
                  "    e.setSelectionRange = (a, b) => { e.caret = [a, b]; };\n"
                  "    e.dispatchEvent = ev => ELS.plugins.listeners[ev.type].forEach(f => f({ target: { dataset: { key: 'aa.folder' }, value: e.value } })); } };\n"
                  "const FIELD = () => ELS['f-aa.folder'], SAID = () => document.getElementById('f-aa.folder-out').textContent;\n"
                  "const type = text => { FIELD().value = text; };\n"
                  "const change = async () => { ELS.plugins.listeners.change[0]({ target: { dataset: { key: 'aa.folder' }, value: FIELD().value } }); await flush(); };\n")
        answer = (f"(path, body) => {{ const DOC = {json.dumps(doc)}; if (path === '/api/settings' && OUT.gets.length < 2) return [200, DOC];\n{answers} }}")
        with mock.patch(f"{__name__}.PAGE_JS", fields + PAGE_JS):
            return self.run_page(body + " R.value = FIELD()?.value ?? null; R.said = SAID() ?? null;", answer)

    UPDATE_REFUSED = "if (path === '/api/settings/plugins') return [400, { error: 'not in a git checkout' }];\n"
    SET_REFUSED = "if (path === '/api/settings/plugin') return [400, { error: 'New1 does not match [a-z]+' }];\n"

    def update(self):
        return self.click("plugin-list", {"update": "/example/beta", "label": "bb"})

    def test_a_refused_plugin_setting_keeps_its_text_and_its_reason_when_an_update_fails(self):
        """Review of build/sd-4749: a plugin action drew the plugin settings again, so a value sd had refused, still
        in its field, went back to the stored one, even when the action failed."""
        out = self.redraw("type('New1'); await change();" + self.update(), self.UPDATE_REFUSED + self.SET_REFUSED + "return [200, DOC];")
        self.assertEqual(out["out"], "Not updated: not in a git checkout")
        self.assertEqual(out["gets"], ["/api/settings"] * 2)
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
        body = ("type('New1'); ELS.plugins.listeners.change[0]({ target: { dataset: { key: 'aa.folder' }, value: 'New1' } });"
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
        doc = {**PLUGINS_DOC, "restart": [{"name": "bb", "root": "/example/beta", "change": "removed"}]}
        fields = ("globalThis.LIST = { id: 'f-dashboard.realms', value: 'drawn', defaultValue: 'drawn' };\n"
                  "document.querySelectorAll = s => s.includes('[data-list]') ? [LIST] : [];\n"
                  "ELS['f-dashboard.realms-h'] = { textContent: 'dashboard.realms' };\n")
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


if __name__ == "__main__":
    unittest.main()
