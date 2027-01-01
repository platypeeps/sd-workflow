"""The v2 Notes page (sd:2120).

What this slice promises: `/notes` answers under the shared policy and loads
its script before `shell.js`; `/api/notes` carries the last seven days, each a
day in this machine's own zone, with its sd-ship merges, the items that
reached done, and the count opened. A source that raises is named and adds no
rows, so a failed read never looks like a quiet day. Each day carries its daily
note from a vault of the test's own (sd:3426), or a named state. The page
reads no mail and no runs (sd:5289); `notes_screen.workspace` stays for Draft
email and Today's mail tile, which the mail plugin serves (sd:13652).

Quick notes (sd:2549) are store items of a plugin's `quick-note` kind: `/api/notes/quick`
lists them through `sd store list`, and `/api/notes/quick/add` keeps one
through `sd store add`, after the server enforces the kind's rules. Each is
the pack's own function in the server's process (sd:15112), run here against a
fixture plugin and a workflow database of the test's own.

The zone is pinned per test (`TZ`), so a merge stamped 03:00 UTC falls on the
day before under a zone six hours behind UTC, whatever the test machine's zone.
`notes.js` runs under JavaScriptCore (osascript) against the stand-in page and
shell `test_v2_tasks` defines. The browser half -- the look at 375 px -- is a
manual check recorded on the pull request.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import sqlite3
import subprocess
import time
import unittest
from datetime import datetime
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from unittest import mock

from sd_dashboard import notes_screen, pack_library, server, v2
from sd_dashboard.v2 import plugins
from sd_db import add_note, connect, reads, records, transition, workflow
from sd_db.database import local_path
from sd_db.ship import note_merge
from support import NOW, ScreenCase, built_ins_off, with_built_ins
from test_v2_read import READ_SHELL
from test_v2_settings import pack_home, real_sd
from test_v2_shell_shared import TheRail
from test_v2_tasks import SHELL, STAND_IN
from test_v2_today import OSASCRIPT, Refused
from test_workflow_actions import BrowserSession

V2 = Path(v2.__file__).resolve().parent
#: Notes is a built-in plugin (sd:16346): its page serves once `sd plugin list` names it.
PLUGIN = pack_library().parent / "plugins" / "notes" / "pages"
NOTES_JS = (PLUGIN / "static" / "notes.js").read_text(encoding="utf-8")
MARKUP_JS = (V2 / "static" / "markup.js").read_text(encoding="utf-8")
COMMANDS_JS = (V2 / "static" / "commands.js").read_text(encoding="utf-8")

#: Six hours behind UTC, all year: NOW (12:00 UTC) is 06:00 on 2026-09-06 here.
BEHIND = "Etc/GMT+6"


class Zoned:
    """Pin the process zone for one test; Python's local-time reads follow `TZ` after `tzset`."""

    zone = BEHIND

    def setUp(self):
        super().setUp()
        patch = mock.patch.dict(os.environ, {"TZ": self.zone})
        patch.start()
        self.addCleanup(time.tzset)
        self.addCleanup(patch.stop)
        time.tzset()


class NoVault:
    """An empty vault and config folder of the test's own, so no read reaches the machine's real vault (sd:3426)."""

    def setUp(self):
        super().setUp()
        self.vault = Path(self.tmp.name) / "vault"
        self.vault.mkdir()
        self.config = Path(self.tmp.name) / "config"
        patch = mock.patch.dict(os.environ, {"OBSIDIAN_VAULT": str(self.vault), "SYSTEM_TOOLS_CONFIG": str(self.config)})
        patch.start()
        self.addCleanup(patch.stop)

    def write(self, relative, text):
        path = self.vault / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path


class Fixture(NoVault, Zoned, ScreenCase):
    """Two merges either side of local midnight, an item opened and done on two days, and one blocked run the page does not read."""

    def setUp(self):
        super().setUp()
        repo = self.repo()
        port = self.item("Port the page", kind="task", repo=repo)
        old = self.item("An old slice", kind="task", repo=repo)
        note_merge(self.connection, port, {"pull_request": {"url": "https://github.com/example-org/system/pull/41"},
                                           "merge_commit": "1acdcf6" + "0" * 33})
        note_merge(self.connection, old, {"pull_request": {"url": "https://github.com/example-org/system/pull/7"},
                                          "merge_commit": "abcdef1" + "0" * 33})
        merges = [row[0] for row in self.connection.execute("SELECT id FROM note WHERE body LIKE 'Code delivery%' ORDER BY id")]
        # Seeding, as support.ScreenCase.age does: the library writes the real clock, and the fixture's clock is NOW.
        self.stamp(merges[0], "2026-09-06T09:30:00Z")     # 03:30 local, 09-06
        self.stamp(merges[1], "2026-09-06T03:00:00Z")     # 21:00 local, 09-05: the UTC date would be 09-06
        self.task = self.item("Finish the page", kind="task", repo=repo)
        transition(self.connection, self.task, "done", who="test")
        opened, done = [row[0] for row in self.connection.execute(
            "SELECT id FROM note WHERE item = ? AND kind = 'status_change' ORDER BY id", (self.task,))]
        self.stamp(opened, "2026-09-04T15:00:00Z")
        self.stamp(done, "2026-09-05T15:00:00Z")
        early = self.item("Done long ago", kind="task")
        transition(self.connection, early, "done", who="test")
        self.connection.execute("UPDATE note SET timestamp = '2026-08-20T10:00:00Z' WHERE item = ?", (early,))
        self.blocked = self.build(port, status="blocked")
        self.connection.execute("UPDATE build SET started = ?, ended = ? WHERE id = ?",
                                ("2026-09-06T08:00:00Z", "2026-09-06T09:30:00Z", self.blocked))
        self.connection.commit()
        self.merges = merges

    def stamp(self, note, at):
        self.connection.execute("UPDATE note SET timestamp = ? WHERE id = ?", (at, note))

    def doc(self):
        return notes_screen.document(self.connection, now=NOW)


class TheDocument(Fixture):
    def test_the_days_are_the_last_seven_in_the_machine_s_zone(self):
        doc = self.doc()
        self.assertEqual(list(doc["days"]), [f"2026-08-{d}" for d in (31,)] + [f"2026-09-0{d}" for d in range(1, 7)])
        self.assertEqual(doc["today"], "2026-09-06")
        self.assertEqual(doc["tz"], "-06")

    def test_a_merge_falls_on_its_local_day(self):
        days = self.doc()["days"]
        self.assertEqual([m["ref"] for m in days["2026-09-06"]["merges"]], ["system#41"])
        self.assertEqual([m["ref"] for m in days["2026-09-05"]["merges"]], ["system#7"])

    def test_done_and_opened_come_from_the_day_s_status_changes(self):
        days = self.doc()["days"]
        self.assertEqual([(d["item"], d["from"], d["by"]) for d in days["2026-09-05"]["done"]], [(self.task, "planning", "test")])
        self.assertEqual((days["2026-09-04"]["opened"], days["2026-09-04"]["done"]), (1, []))
        self.assertEqual(sum(len(day["done"]) for day in days.values()), 1)

    def test_a_day_carries_no_runs_and_the_runner_is_not_read(self):
        """sd:5289: the Runs area is gone, so the document neither carries runs nor reads `build_state`."""
        doc = self.doc()
        self.assertEqual({key for day in doc["days"].values() for key in day} & {"runs"}, set())
        self.assertNotIn("runs", doc["sources"])

    def test_a_source_that_raises_is_named_and_the_rest_still_answer(self):
        with mock.patch.object(reads, "status_change_notes", side_effect=sqlite3.OperationalError("database is locked")):
            doc = self.doc()
        self.assertEqual(doc["sources"], {"changes": "OperationalError: database is locked"})
        self.assertEqual(len(doc["days"]["2026-09-06"]["merges"]), 1)

    def test_every_source_has_a_reader_so_none_is_unknown(self):
        self.assertNotIn("unknown", self.doc())


class TheDailyNote(Fixture):
    """sd:3426: each day's daily note, read from the vault the obsidian tools read, named as Obsidian's daily-notes settings name it."""

    def daily(self, day="2026-09-06"):
        return self.doc()["days"][day]["daily"]

    def test_the_note_at_obsidian_s_default_name_is_read(self):
        self.write("2026-09-06.md", "Walk the dog.\nShip the page.\n")
        self.assertEqual(self.daily(), {"state": "ok", "file": "2026-09-06.md", "text": "Walk the dog.\nShip the page.", "cut": False})

    def test_the_folder_and_format_come_from_the_vault_s_daily_notes_settings(self):
        self.write(".obsidian/daily-notes.json", json.dumps({"folder": "Journal/", "format": "YYYY/MM/[Day] DD ddd"}))
        self.write("Journal/2026/09/Day 05 Sat.md", "Saturday's note")
        self.assertEqual(self.daily("2026-09-05")["file"], "Journal/2026/09/Day 05 Sat.md")
        self.assertEqual(self.daily("2026-09-05")["text"], "Saturday's note")

    def test_a_day_folder_holding_the_note_of_the_same_name_is_read(self):
        self.write(".obsidian/daily-notes.json", json.dumps({"folder": "Notes/Daily", "template": "Templates/Daily"}))
        self.write("Notes/Daily/2026-09-06/2026-09-06-summary.md", "not the note")
        self.write("Notes/Daily/2026-09-06/2026-09-06.md", "The day's own note")
        self.assertEqual(self.daily(), {"state": "ok", "file": "Notes/Daily/2026-09-06/2026-09-06.md", "text": "The day's own note", "cut": False})

    def test_front_matter_is_not_note_text(self):
        self.write("2026-09-06.md", "---\ntags: [daily]\n---\n\nThe text.\n")
        self.assertEqual(self.daily()["text"], "The text.")

    def test_a_long_note_is_cut_and_says_so(self):
        self.write("2026-09-06.md", "x" * (notes_screen.DAILY_MAX + 5))
        note = self.daily()
        self.assertEqual((len(note["text"]), note["cut"]), (notes_screen.DAILY_MAX, True))

    def test_no_note_for_the_day_is_its_own_state_naming_where_it_looked(self):
        self.write("2026-09-05.md", "yesterday")
        note = self.daily()
        self.assertEqual(note["state"], "none")
        self.assertIn("No daily note for 2026-09-06", note["why"])
        self.assertIn("2026-09-06.md", note["why"])

    def test_the_vault_comes_from_shared_env_when_none_is_exported(self):
        # sd:3990: kept once in <config>/shared.env, not in the obsidian tools' .env files.
        os.environ.pop("OBSIDIAN_VAULT")
        self.config.mkdir(parents=True, exist_ok=True)
        (self.config / "shared.env").write_text(f'OBSIDIAN_VAULT="{self.vault}"\n')
        self.write("2026-09-06.md", "from the shared vault")
        self.assertEqual(self.daily()["text"], "from the shared vault")

    def test_an_exported_empty_vault_beats_shared_env(self):
        """sd:3964: the obsidian tools keep an exported empty value and fall to their default, not to shared.env."""
        os.environ["OBSIDIAN_VAULT"] = ""
        self.config.mkdir(parents=True, exist_ok=True)
        (self.config / "shared.env").write_text(f'OBSIDIAN_VAULT="{self.vault}"\n')
        self.write("2026-09-06.md", "from the shared vault")
        with mock.patch.dict(os.environ, {"HOME": str(Path(self.tmp.name) / "home")}):
            note = self.daily()
        self.assertEqual(note["state"], "unconfigured")

    def test_no_vault_anywhere_is_vault_not_configured(self):
        os.environ.pop("OBSIDIAN_VAULT")
        with mock.patch.dict(os.environ, {"HOME": str(Path(self.tmp.name) / "home")}):
            note = self.daily()
        self.assertEqual(note["state"], "unconfigured")
        self.assertIn("OBSIDIAN_VAULT is not set", note["why"])

    def test_a_named_vault_that_is_not_a_folder_is_an_error_not_a_quiet_day(self):
        os.environ["OBSIDIAN_VAULT"] = str(Path(self.tmp.name) / "gone")
        note = self.daily()
        self.assertEqual(note["state"], "error")
        self.assertIn("is not a folder", note["why"])

    def test_a_format_this_page_cannot_read_is_an_error(self):
        self.write(".obsidian/daily-notes.json", json.dumps({"format": "gggg-[W]ww"}))
        note = self.daily()
        self.assertEqual(note["state"], "error")
        self.assertIn("gggg-[W]ww", note["why"])

    def test_a_folder_that_leaves_the_vault_is_refused(self):
        self.write(".obsidian/daily-notes.json", json.dumps({"folder": "../outside"}))
        (Path(self.tmp.name) / "outside").mkdir()
        (Path(self.tmp.name) / "outside" / "2026-09-06.md").write_text("outside the vault")
        self.assertEqual(self.daily()["state"], "error")


class InUtc(Fixture):
    zone = "UTC"

    def test_the_same_merge_falls_on_the_utc_date_under_utc(self):
        days = self.doc()["days"]
        self.assertEqual([m["ref"] for m in days["2026-09-06"]["merges"]], ["system#41", "system#7"])


class ThePage(NoVault, BrowserSession):
    def setUp(self):
        super().setUp()
        with_built_ins(self)

    def off(self):
        """Every built-in plugin turned off, and the dashboard started again."""
        built_ins_off()
        plugins.install()

    def test_off_each_address_the_page_declares_answers_404(self):
        """sd:16346: Notes is a built-in plugin. The addresses are the page's own: its route, reads, write and files."""
        [page] = [page for page in v2.registry.PAGES if page.section == "Notes"]
        assets = re.findall(r'"(/ui/[^"?]*notes\.(?:js|css))', self.request("/notes")[2])
        self.assertEqual(len(assets), 2)
        reads = [*page.routes, *(entry.path for entry in page.api if entry.read), *assets]

        def answers():
            return ([self.request(path, headers={"Cookie": self.cookie})[0] for path in reads],
                    [self.post(entry.path, {})[0] for entry in page.api if entry.write])

        with mock.patch.object(notes_screen, "quick_notes", return_value=[]), \
                mock.patch("sd_dashboard.reports_screen.collect", return_value={"sections": []}):
            self.assertEqual(answers(), ([200] * len(reads), [400]))
            self.off()
            self.assertEqual(answers(), ([404] * len(reads), [404]))

    def test_off_the_rail_draws_no_notes_entry(self):
        """sd:16346: the rail's markup from the served sections, by address."""
        def rail():
            _, nav = TheRail().rail(before=self.request("/ui/sections.js")[2])
            return re.findall(r'<a href="([^"]*)" data-section="(Notes)"', nav)

        self.assertEqual(rail(), [("/notes", "Notes")])
        self.off()
        self.assertEqual(rail(), [])

    def test_off_a_work_item_s_note_still_resolves(self):
        """sd:16346: `/api/notes/<id>/resolve` is the core's, on a work item's note, and not the page's."""
        item = self.item("Port the page", kind="task")
        note = add_note(self.connection, item, "action", "Do it")
        self.off()
        status, _, out = self.post(f"/api/notes/{note}/resolve", {"revision": workflow.item_state(self.connection, item)["revision"]})
        self.assertEqual(status, 200, out)

    def test_the_route_answers_under_the_shared_policy(self):
        status, headers, body = self.request("/notes")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Security-Policy"], server.CSP)
        self.assertIn("<title>Notes · system</title>", body)
        self.assertEqual(Refused(body).found, [])
        scripts = re.findall(r'<script src="/ui/([^"?]+)', body)
        self.assertEqual(scripts, ["theme.js", "markup.js", "icons.js", "sections.js", "read.js", "commands.js", "notes/notes.js", "shell.js"])
        for path in re.findall(r'(?:src|href)="(/ui/[^"]+)"', body):
            self.assertEqual(self.request(path)[0], 200, path)

    def test_the_data_route_needs_a_session_and_takes_no_query(self):
        self.assertEqual(self.request("/api/notes")[0], 403)
        cookie = {"Cookie": self.cookie}
        self.assertEqual(self.request("/api/notes?day=2026-09-01", headers=cookie)[0], 400)
        status, _, body = self.request("/api/notes", headers=cookie)
        self.assertEqual(status, 200)
        self.assertEqual(len(json.loads(body)["days"]), notes_screen.DAYS)

    def test_the_rail_opens_notes_at_its_page(self):
        self.assertEqual(v2.SECTIONS["Notes"], "/notes")


#: Two stored quick notes, as `sd store list` gives them: oldest first, so the newest-first order is
#: the server's; the page gets them reversed.
QUICK = [{"text": "Ring the vet", "title": "2026-09-05 180000"}, {"text": "Buy stamps", "title": "2026-09-06 050000"}]

NOTES_SHELL = r"""
window.shell.row = () => null;
window.shell.pages = { Tasks: '/tasks' };
ELS['qn-dlg'] = Object.assign(El('qn-dlg'), { open: false, showModal() { this.open = true; }, close() { this.open = false; } });
"""


class TheScript(Fixture):
    """notes.js against the document `notes_screen` builds from the fixture database."""

    def run_page(self, body, doc=None, status=200, quick=(200, {"notes": QUICK[::-1]}), kept=(200, {"title": "2026-09-06 060000", "text": "Call the plumber"}),
                 vault_answer=(200, {"title": "Vault", "sections": [], "rows": []}), vault_on=True):
        doc = doc if doc is not None else self.doc()
        script = (STAND_IN + MARKUP_JS + "\nconst mk = window.markup.html;\n" + SHELL + NOTES_SHELL + READ_SHELL
                  + f"window.SHELL_PAGES = {json.dumps({'Learning': '/vault/learning'} if vault_on else {})};"
                  + f"\nvar DOC = {json.dumps(doc)}, STATUS = {status}, QUICK = {json.dumps(list(quick))}, KEPT = {json.dumps(list(kept))}, VAULT = {json.dumps(list(vault_answer))};\n"
                  + "ANSWER = (path, body) => path === '/api/notes' ? [STATUS, DOC] : path === '/api/notes/quick' ? QUICK"
                  + " : path === '/api/notes/quick/add' ? KEPT : path === '/api/vault/areas' ? VAULT : [404, { error: 'no answer' }];\n"
                  + COMMANDS_JS + NOTES_JS + "\nvar R = {};\n(async () => { try {\n(WIN_LISTENERS.DOMContentLoaded || []).forEach(f => f());\n"
                  + "(DOC_LISTENERS.DOMContentLoaded || []).forEach(f => f());\nawait flush();\n"
                  + body + "\n} catch (e) { OUT.error = String(e) + ' ' + e.stack; } })();\n"
                  + "function run() { OUT.R = R; OUT.toasts = OUT.toasts.map(t => [t.msg, !!t.undo]); return JSON.stringify(OUT); }\n")
        result = subprocess.run([OSASCRIPT, "-l", "JavaScript", "-e", script],
                                capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        out = json.loads(result.stdout)
        self.assertIsNone(out["error"])
        return out

    def test_the_page_opens_on_today_with_its_tally_and_names_what_is_not_read(self):
        out = self.run_page("R.daily = ELS.daily.html; R.day = ELS['day-name'].textContent; R.next = ELS.next.disabled; R.prev = ELS.prev.disabled;")
        self.assertEqual(out["gets"], ["/api/notes/quick", "/api/notes", "/api/vault/areas"])
        r = out["R"]
        self.assertEqual((r["day"], r["next"], r["prev"]), ("Sunday, September 6", True, False))
        self.assertRegex(r["daily"], r'href="#merges"><b>1</b><span>merges in 1 repo</span>')
        self.assertRegex(r["daily"], r'href="#done"><b>0</b><span>tasks done · 0 opened</span>')
        self.assertIn("<b>No daily note.</b> No daily note for 2026-09-06", r["daily"])
        self.assertEqual(re.findall(r'<li class="row" data-id="([^"]+)"', r["daily"]), [f"merge:{self.merges[0]}"])
        for gone in ('id="runs"', 'href="#runs"', 'id="mail"', 'href="#mail"'):
            self.assertNotIn(gone, r["daily"], "sd:5289: the Runs area and the Mail section are gone")
        self.assertIsNone(out["states"][-1])
        self.assertEqual(out["attention"][-1], {"state": "ok", "n": 0, "what": ""})
        self.assertIn('<span class="t" title="2026-09-06 09:30:00 UTC">', r["daily"])

    def test_the_day_s_note_text_is_shown_as_text(self):
        self.write("2026-09-06.md", "Plan <b>the</b> week.\nCall the vet.")
        out = self.run_page("R.daily = ELS.daily.html;")
        self.assertIn('<b>Daily note</b><small>2026-09-06.md</small>', out["R"]["daily"])
        self.assertIn("Plan &lt;b&gt;the&lt;/b&gt; week.\nCall the vet.</div>", out["R"]["daily"])
        self.assertNotIn("Daily note text unknown", out["R"]["daily"])

    def test_a_vault_that_is_not_configured_is_named(self):
        doc = self.doc()
        doc["days"]["2026-09-06"]["daily"] = {"state": "unconfigured", "why": "OBSIDIAN_VAULT is not set."}
        out = self.run_page("R.daily = ELS.daily.html;", doc)
        self.assertIn("<b>▨ Vault not configured.</b> OBSIDIAN_VAULT is not set.", out["R"]["daily"])

    def test_read_again_reads_the_week_the_quick_notes_and_the_vault_again(self):
        # sd:5638: the shell's Read again runs window.PAGE_AGAIN.
        out = self.run_page("await window.PAGE_AGAIN.run(); await flush();")
        self.assertEqual(out["gets"], ["/api/notes/quick", "/api/notes", "/api/vault/areas",
                                       "/api/notes", "/api/notes/quick", "/api/vault/areas"])

    def test_the_vault_areas_are_drawn_escaped_and_a_refused_read_says_why(self):
        """pack sd:7527: Operations > Resources > Vault is the Notes page's Vault section."""
        vault = {"title": "Vault", "rows": [{"what": "<b>Inbox idea</b>", "detail": "inbox note untouched for a week"}],
                 "sections": [{"figures": [["inbox", "4"], ["stale inbox", "1"]]},
                              {"table": {"columns": [["Area", "text"], ["Notes", "num"]], "search": "filter areas",
                                         "rows": [[{"text": "Projects", "title": "a, b"}, {"text": "12", "num": True}]]}}]}
        out = self.run_page("R.vault = ELS.vault.html;", vault_answer=(200, vault))
        self.assertIn("<dt>&lt;b&gt;Inbox idea&lt;/b&gt;</dt>", out["R"]["vault"])
        self.assertIn("<dt>stale inbox</dt><dd>1</dd>", out["R"]["vault"])
        self.assertIn('<td title="a, b">Projects</td><td class="n">12</td>', out["R"]["vault"])
        out = self.run_page("R.vault = ELS.vault.html;", vault_answer=(503, {"error": "Vault could not be observed: vault: Full Disk Access"}))
        self.assertIn("<b>▨ Not read.</b> Vault could not be observed: vault: Full Disk Access", out["R"]["vault"])
        page = (PLUGIN / "notes.html").read_text(encoding="utf-8")
        self.assertIn('<h2 id="vault-h">Vault</h2><div id="vault"></div>', page)

    def test_off_vault_leaves_the_day_without_its_note_its_section_or_its_read(self):
        """sd:15850: the daily note and the vault's areas come with the built-in Vault plugin."""
        doc = notes_screen.document(self.connection, now=self.now)
        for day in doc["days"].values():
            day.pop("daily")
        body = ("R.daily = ELS.daily.html; R.hidden = ELS['vault-areas']?.hidden; R.details = ELS.details.html;"
                " R.title = window.PAGE_AGAIN.title; await window.PAGE_AGAIN.run();")
        out = self.run_page(body, doc=doc, vault_on=False)
        self.assertEqual(out["gets"], ["/api/notes/quick", "/api/notes", "/api/notes", "/api/notes/quick"])
        self.assertEqual((out["R"]["hidden"], out["R"]["title"]), (True, "Read the week and the quick notes again"))
        self.assertNotIn('role="note"', out["R"]["daily"])
        self.assertIn('href="#merges"', out["R"]["daily"])
        self.assertNotIn("Daily note", out["R"]["details"])
        self.assertIs(self.run_page(body)["R"]["hidden"], False)

    def test_slash_writes_a_quick_note_as_the_palette_and_keys_sheet_say(self):
        """sd:3525 (review 2026-10-12, A2 F9): the palette offers / for the quick note, so the page binds it and the ? sheet lists it.
        sd:5750: the note field is in a dialog, so / opens it first."""
        out = self.run_page("""ELS['qn-in'].focus = () => { R.focused = ELS['qn-dlg'].open; };
document.dispatchEvent({ type: 'keydown', key: '/', target: El('main'), preventDefault() { R.prevented = true; } });
R.keys = window.PAGE_KEYS; R.palette = window.PAGE_COMMANDS.filter(c => c.key === '/').map(c => c.label);""")
        self.assertEqual((out["R"].get("focused"), out["R"].get("prevented")), (True, True), "/ did not open the quick note dialog")
        self.assertEqual(out["R"]["palette"], ["Write a quick note"])
        self.assertIn(["/", "Write a quick note, where a plugin keeps them"], out["R"]["keys"])

    def test_the_previous_day_shows_its_own_rows_and_details_names_the_source(self):
        out = self.run_page(f"""ELS.prev.listeners.click[0](); R.day = ELS['day-name'].textContent; R.daily = ELS.daily.html;
open('merge:{self.merges[1]}'); R.det = ELS.details.html;""")
        r = out["R"]
        self.assertEqual(r["day"], "Saturday, September 5")
        self.assertRegex(r["daily"], r'href="#done"><b>1</b><span>tasks done · 0 opened</span>')
        self.assertIn("Finish the page", r["daily"])
        self.assertIn("system#7", r["daily"])
        self.assertIn("Source: sd-ship delivery note (ship.note_merge)", r["det"])
        # sd:6695: the pull request opens from the Act bar's button, not a text link.
        self.assertIn('<div class="bar"></div>', r["det"])

    def test_a_merge_row_opens_its_pull_request_from_an_icon_and_a_details_button(self):
        """sd:6695: a delivery row draws its icons and Details its Act bar, not a text link; a done task has no such act."""
        merge = f"merge:{self.merges[0]}"
        out = self.run_page(f"""C.rowActions = (id, o) => mk`<i data-ra="${{id}}" data-icons="${{String(!!(o && o.icons))}}"></i>`;
C.bar = id => REG.some(c => c.on === C.get(id).type) ? mk`<div class="bar" data-bar="${{id}}"></div>` : mk``; window.open = (u, t, f) => {{ R.opened = [u, t, f]; }};
window.notesDay(-1); window.notesDay(1); R.daily = ELS.daily.html;
open('{merge}'); R.det = ELS.details.html;
R.reg = REG.filter(c => c.label === 'Open on GitHub').map(c => [c.id, c.on, c.icon]);
R.on = cmd('merge.open').when(C.get('{merge}')); R.cli = cmd('merge.open').cli(C.get('{merge}'));
cmd('merge.open').run(C.get('{merge}'));
window.notesDay(-1); open(DOC.days['2026-09-05'].done[0].id); R.done = ELS.details.html;""")
        r = out["R"]
        self.assertEqual(r["reg"], [["merge.open", "merge", "arrow-up-right"]])
        self.assertIn(f'<i data-ra="{merge}" data-icons="true"></i>', r["daily"])
        self.assertIs(r["on"], True)
        self.assertEqual(r["cli"], "gh pr view 41 --repo example-org/system --web")
        self.assertEqual(r["opened"], ["https://github.com/example-org/system/pull/41", "_blank", "noopener"])
        self.assertIn(f'data-bar="{merge}"', r["det"])
        self.assertNotIn("Open the pull request", r["det"])
        self.assertIn("Finish the page", r["done"])
        self.assertNotIn("data-bar", r["done"])
        self.assertIn(">Open in Tasks</a>", r["done"])

    def test_the_kept_quick_notes_are_listed_newest_first(self):
        out = self.run_page("R.list = ELS['qn-list'].html; R.keep = ELS['qn-keep'].disabled;")
        self.assertIn("/api/notes/quick", out["gets"])
        r = out["R"]
        self.assertLess(r["list"].index("Buy stamps"), r["list"].index("Ring the vet"))
        self.assertIn('Buy stamps<small>2026-09-06 050000</small>', r["list"])
        self.assertFalse(r["keep"])

    def test_quick_notes_open_in_a_dialog_not_beside_the_day(self):
        """sd:5750: Quick notes took a column, or the whole width above the day; the date bar's button opens them as a dialog."""
        page = (PLUGIN / "notes.html").read_text(encoding="utf-8")
        self.assertNotIn('<aside class="quick"', page)
        self.assertIn('<dialog class="palette" id="qn-dlg" aria-labelledby="qn-h">', page)
        self.assertLess(page.index('<dialog class="palette" id="qn-dlg"'), page.index('id="qn-in"'))
        self.assertLess(page.index('id="qn-open"'), page.index('<div id="state" hidden>'), "the opener is not in the date bar")
        self.assertNotIn(".layout", (PLUGIN / "static" / "notes.css").read_text(encoding="utf-8"))
        out = self.run_page("""ELS['qn-in'].focus = () => { R.focused = ELS['qn-dlg'].open; };
ELS['qn-open'].listeners.click[0](); R.open = ELS['qn-dlg'].open;""")
        self.assertEqual((out["R"]["open"], out["R"].get("focused")), (True, True))

    def test_keep_posts_the_text_then_reads_the_list_again(self):
        out = self.run_page("""ELS['qn-dlg'].showModal(); ELS['qn-in'].value = 'Call the plumber'; ELS['qn-keep'].listeners.click[0](); await flush();
R.value = ELS['qn-in'].value; R.open = ELS['qn-dlg'].open;""")
        self.assertFalse(out["R"]["open"], "sd:5750: a kept note leaves the dialog open, its toast under the scrim")
        self.assertEqual(out["posts"], [["/api/notes/quick/add", {"text": "Call the plumber"}, 64]])
        self.assertEqual(out["gets"].count("/api/notes/quick"), 2)
        self.assertEqual(out["toasts"][-1], ["Kept as quick note 2026-09-06 060000.", False])
        self.assertEqual(out["R"]["value"], "")

    def test_a_second_keep_while_one_is_in_flight_posts_nothing(self):
        out = self.run_page("""ELS['qn-in'].value = 'Call the plumber'; ELS['qn-keep'].listeners.click[0](); ELS['qn-in'].listeners.keydown[0]({ key: 'Enter', metaKey: true, preventDefault() {} });
await flush();""")
        self.assertEqual(len(out["posts"]), 1)

    def test_an_empty_note_posts_nothing(self):
        out = self.run_page("ELS['qn-in'].value = '  \\n '; ELS['qn-keep'].listeners.click[0](); await flush();")
        self.assertEqual(out["posts"], [])

    def test_a_refused_note_stays_in_the_field_and_the_toast_says_why(self):
        out = self.run_page("""ELS['qn-dlg'].showModal(); ELS['qn-in'].value = 'Say "hi"'; ELS['qn-keep'].listeners.click[0](); await flush();
R.value = ELS['qn-in'].value; R.open = ELS['qn-dlg'].open; const why = document.getElementById('qn-why'); R.why = [why.hidden, why.textContent ?? null];""", kept=(400, {"error": 'A quick note holds no double quote (").'}))
        self.assertTrue(out["R"]["open"], "a refused note closed the dialog")
        # Review of sd:5750: the toast sits under the modal's scrim, so the dialog says why too.
        self.assertEqual(out["R"]["why"], [False, 'Not kept: A quick note holds no double quote (").'])
        self.assertEqual(out["toasts"][-1], ['Not kept: A quick note holds no double quote (").', False])
        self.assertEqual(out["R"]["value"], 'Say "hi"')

    def test_with_no_plugin_that_keeps_quick_notes_the_page_offers_none(self):
        """sd:16366: the button hides, / opens nothing and the palette lists no quick note; a read that failed keeps all three."""
        body = """const press = () => { DOC_LISTENERS.keydown.forEach(f => f({ key: '/', target: {}, preventDefault() {} })); return ELS['qn-dlg'].open; };
R.hidden = !!ELS['qn-open'].hidden; R.palette = window.PAGE_COMMANDS.map(c => c.label); R.open = press();"""
        days = ["Previous day", "Next day"]
        r = self.run_page(body, quick=(200, {"notes": [], "unknown": "No plugin on this machine keeps quick notes."}))["R"]
        self.assertEqual((r["hidden"], r["palette"], r["open"]), (True, days, False))
        r = self.run_page(body, quick=(503, {"error": "database is locked"}))["R"]
        self.assertEqual((r["hidden"], r["palette"], r["open"]), (False, ["Write a quick note", *days], True))
        self.assertIn("#qn-open[hidden] { display: none; }", (PLUGIN / "static" / "notes.css").read_text(encoding="utf-8"),
                      "a .btn draws over the hidden attribute")

    def test_a_list_that_does_not_arrive_says_why(self):
        out = self.run_page("R.list = ELS['qn-list'].html;", quick=(503, {"error": "sd: OBSIDIAN_VAULT is not set"}))
        self.assertIn("<b>▨ Not read.</b> sd: OBSIDIAN_VAULT is not set", out["R"]["list"])

    def test_a_source_that_failed_is_a_partial_read_and_its_section_is_unknown(self):
        doc = self.doc()
        doc["sources"] = {"merges": "OperationalError: database is locked"}
        out = self.run_page("R.daily = ELS.daily.html;", doc)
        self.assertEqual(out["states"][-1]["kind"], "partial")
        self.assertIn("merges: OperationalError: database is locked", out["states"][-1]["text"])
        self.assertRegex(out["R"]["daily"], r'href="#merges" class="unk"><b>▨</b><span>merges not read')
        self.assertIn("<b>▨ Not read.</b> OperationalError: database is locked", out["R"]["daily"])

    def test_a_document_that_does_not_arrive_leaves_no_row_and_says_so(self):
        out = self.run_page("R.daily = ELS.daily.html; R.det = ELS.details.html;", {"error": "Open a dashboard page before reading Notes."}, 403)
        self.assertEqual(out["states"][-1]["kind"], "error")
        self.assertNotIn("data-id=", out["R"]["daily"] or "")
        self.assertIn("the last week could not be read", out["R"]["det"])

    def test_the_page_keeps_the_shells_keys_and_reads_through_the_shared_reader(self):
        self.assertIn("S.read(spec)", NOTES_JS)
        self.assertNotIn("innerHTML", NOTES_JS)
        self.assertNotRegex(NOTES_JS, r"\.style\.")
        self.assertNotRegex(NOTES_JS, r"e\.key !?== '[jk]'")
        self.assertIn("window.PAGE_LIST", NOTES_JS)


class FakeWorkspace(BaseHTTPRequestHandler):
    """workspace-mcp's HTTP shape, as `local-mail-intake` speaks to it: initialize gives a session id in a header."""

    def log_message(self, *args):
        pass

    def do_POST(self):  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.calls.append(body)
        time.sleep(self.server.delay)
        if body["method"] == "initialize":
            return self.answer({"jsonrpc": "2.0", "id": body["id"], "result": {}}, session="s-1")
        if body["method"] == "notifications/initialized":
            self.send_response(202)
            self.end_headers()
            return None
        name = body["params"]["name"]
        text, error = self.server.tools.get(name, ("no such tool", True))
        return self.answer({"jsonrpc": "2.0", "id": body["id"], "result": {"content": [{"type": "text", "text": text}], "isError": error}})

    def do_DELETE(self):  # noqa: N802
        self.server.closed.append(self.headers.get("mcp-session-id"))
        self.send_response(200)
        self.end_headers()

    def answer(self, value, session=None):
        data = ("event: message\ndata: " + json.dumps(value) + "\n\n").encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        if session:
            self.send_header("mcp-session-id", session)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class TheWorkspace(NoVault, ScreenCase):
    """The workspace-mcp helpers Draft email and Today's mail tile keep using after Notes dropped its Mail section (sd:5289)."""

    def setUp(self):
        super().setUp()
        patch = mock.patch.dict(os.environ, {"WORKSPACE_MCP_URL": "http://127.0.0.1:9/mcp", "EMAIL_FROM": "operator@example.test"})
        patch.start()
        self.addCleanup(patch.stop)

    def test_the_mail_client_is_loaded_once_per_process(self):
        """sd:3532 (review 2026-10-12, A1 F10): each read compiled it again and rebound `sys.modules` under another read."""
        self.assertIs(notes_screen.mail_intake(), notes_screen.mail_intake())

    def test_the_account_comes_from_local_notify_s_config_when_none_is_exported(self):
        os.environ.pop("EMAIL_FROM")
        (self.config / "notify").mkdir(parents=True)
        (self.config / "notify" / ".env").write_text("EMAIL_FROM=from-config@example.test\n")
        self.assertEqual(notes_screen.workspace(), ("http://127.0.0.1:9/mcp", "from-config@example.test", ""))

    def test_exported_empty_values_beat_local_notify_s_config(self):
        """sd:3964: notify.sh keeps an exported empty value, so neither the file's account nor its URL is used."""
        (self.config / "notify").mkdir(parents=True)
        (self.config / "notify" / ".env").write_text("EMAIL_FROM=from-config@example.test\nWORKSPACE_MCP_URL=http://127.0.0.1:8/mcp\n")
        os.environ.update(EMAIL_FROM="", WORKSPACE_MCP_URL="")
        url, account, why = notes_screen.workspace()
        self.assertEqual((url, account), (notes_screen.MAIL_URL, ""))
        self.assertIn("EMAIL_FROM", why)

    def test_no_account_names_both_remedies(self):
        os.environ.pop("EMAIL_FROM")
        _, account, why = notes_screen.workspace()
        self.assertEqual(account, "")
        self.assertIn("EMAIL_FROM is not set", why)


class TheMailRoute(NoVault, BrowserSession):
    def setUp(self):
        super().setUp()
        with_built_ins(self)

    def test_the_mail_route_is_gone(self):
        """sd:5289: Notes reads no mail, so `/api/notes/mail` answers 404 even with a session."""
        self.assertEqual(self.request("/api/notes/mail", headers={"Cookie": self.cookie})[0], 404)


class QuickNotes(BrowserSession):
    """The quick-note routes against a plugin that declares the kind, in a home of the test's own."""

    KIND = {"fields": ["text", "status"], "initial-status": "new", "transitions": {"new": ["done"]},
            "sections": {"order": ["Note"], "template": "note.md"}}

    def setUp(self):
        super().setUp()
        with_built_ins(self)
        self.root = pack_home(self)
        (self.root / "plugin").mkdir()
        (self.root / "plugin" / "note.md").write_text("# {{title}}\n\n## Note\n", encoding="utf-8")
        self.declare("quick-note")
        real_sd("plugin", "add", str(self.root / "plugin"))

    def declare(self, kind):
        (self.root / "plugin" / "sd-plugin.json").write_text(json.dumps({
            "prefix": "pen", "interface": 2, "store": {"driver": "db"}, "kinds": {kind: self.KIND},
            "workflow": {kind: {"status": {"new": "planning", "done": "done"}}}}), encoding="utf-8")

    def rows(self):
        with contextlib.closing(connect(home=self.root / "home", write=False)) as connection:
            return [(row["title"], row["fields"]["text"], row["stage"]) for row in records.list_rows(connection, "quick-note")]

    def keep(self, text, **headers):
        return self.post("/api/notes/quick/add", {"text": text}, **headers)

    def listed(self):
        status, _, body = self.request("/api/notes/quick", headers={"Cookie": self.cookie})
        return status, json.loads(body)

    def test_keep_stores_one_row_with_a_timestamp_title_and_the_text(self):
        status, _, out = self.keep("Call the plumber; $(why) naïve")
        self.assertEqual(status, 200, out)
        self.assertRegex(out["title"], r"^20[0-9]{2}-[01][0-9]-[0-3][0-9] [0-2][0-9][0-5][0-9][0-5][0-9]$")
        self.assertEqual(self.rows(), [(out["title"], "Call the plumber; $(why) naïve", "new")])

    def test_newlines_are_flattened_to_spaces_and_the_ends_trimmed(self):
        status, _, out = self.keep("  Call the\nplumber\r\ntoday\r ")
        self.assertEqual(status, 200, out)
        self.assertEqual(self.rows()[0][1], "Call the plumber today")

    def test_each_rule_refuses_before_a_write(self):
        for text, said in (("", "empty"), (" \n\t", "empty"), (" \r\n ", "empty"), ('Say "hi"', "double quote"),
                           ("tab\there", "control character"), ("bell\x07", "control character"), ("ne\x85l", "control character"),
                           ("x" * (notes_screen.QUICK_MAX + 1), str(notes_screen.QUICK_MAX)), (5, "text")):
            status, _, out = self.keep(text)
            self.assertEqual(status, 400, text)
            self.assertIn(said, out["error"], text)
        for payload in ({}, {"text": "a", "title": "b"}):
            self.assertEqual(self.post("/api/notes/quick/add", payload)[0], 400, payload)
        self.assertEqual(self.rows(), [])

    def test_the_longest_note_is_kept(self):
        self.assertEqual(notes_screen.QUICK_MAX, 1000)
        self.assertEqual(self.keep("x" * notes_screen.QUICK_MAX)[0], 200)

    def test_a_taken_title_gets_the_next_suffix(self):
        """sd:15112: the retry looked for words the library no longer says, so a second note in one second was refused."""
        with mock.patch.object(notes_screen, "datetime", mock.Mock(now=lambda: datetime(2026, 9, 6, 5, 0, 0))):
            titles = [self.keep(text)[2].get("title") for text in ("one", "two", "three")]
        self.assertEqual(titles, ["2026-09-06 050000", "2026-09-06 050000 2", "2026-09-06 050000 3"])

    def test_a_kind_that_is_not_installed_refuses_the_write_and_is_said_on_the_list(self):
        self.declare("tip")
        said = "No plugin on this machine keeps quick notes."
        status, _, out = self.keep("Call the plumber")
        self.assertEqual((status, out["error"]), (400, said))
        self.assertEqual(self.listed(), (200, {"notes": [], "unknown": said}))

    def test_a_plugin_that_does_not_read_is_not_taken_for_none(self):
        """sd:16366: the broken manifest may be the one that declares the kind, so the list fails and the control stays."""
        (self.root / "plugin" / "sd-plugin.json").write_text("{", encoding="utf-8")
        status, out = self.listed()
        self.assertEqual(status, 503, out)
        self.assertIn("whether a plugin keeps quick notes is not known", out["error"])

    def test_a_store_that_does_not_open_is_its_own_sentence(self):
        local_path(self.root / "home").write_text("no database\n", encoding="utf-8")
        for status, out in (self.keep("Call the plumber")[::2], self.listed()):
            self.assertIn(status, (400, 503))
            self.assertIn("cannot open the database", out["error"])

    def test_a_cross_origin_or_tokenless_post_writes_nothing(self):
        self.assertEqual(self.keep("Call the plumber", Origin="https://example.invalid")[0], 403)
        self.assertEqual(self.keep("Call the plumber", **{"X-SD-CSRF": ""})[0], 403)
        self.assertEqual(self.request("/api/notes/quick/add", headers={"Cookie": self.cookie})[0], 404)
        self.assertEqual(self.rows(), [])

    def test_the_list_is_the_kinds_rows_newest_first(self):
        self.assertEqual(self.listed(), (200, {"notes": []}))
        for note in QUICK:
            real_sd("store", "add", "pen.quick-note", note["title"], "--field", f"text={note['text']}")
        self.assertEqual(self.listed(), (200, {"notes": QUICK[::-1]}))


if __name__ == "__main__":
    unittest.main()
