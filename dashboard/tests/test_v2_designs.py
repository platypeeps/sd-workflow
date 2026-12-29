"""The v2 Designs page (sd:2126).

What this slice promises: `/designs` answers under the shared policy and loads the reader and its script before `shell.js`,
the old listing is retired (sd:3402), and the files answer under the read's `served` address alone (sd:15861).
`/api/designs` is `designs.ledger()`, the document the design's `data/designs-data.js` holds, read live. The page draws a
row per drawn page and per brief with no page, marks a page uncommitted, without a screenshot or with a stale one, opens
each page and screenshot under that address, and registers the design's three commands, each copy only.

`designs.js` runs under JavaScriptCore (osascript) against the stand-in page and shell `test_v2_tasks` uses, with the real
reader (`read.js`). The browser half -- the look at 1440 and 375 px -- is a manual check.
"""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from sd_dashboard import designs, pack_library, places, server, v2
from sd_dashboard.v2 import plugins
from sd_db import writes
from support import built_ins_off, with_built_ins  # type: ignore[import-not-found]
from test_designs import tree, v2_tree
from test_v2_read import READ_SHELL
from test_v2_shell_shared import TheRail, cell_grammar
from test_v2_tasks import SHELL, STAND_IN
from test_v2_today import OSASCRIPT, Refused
from test_workflow_actions import BrowserSession

V2 = Path(v2.__file__).resolve().parent
#: Designs is a built-in plugin (sd:16320): its page serves once `sd plugin list` names it.
PLUGIN = pack_library().parent / "plugins" / "designs"
PAGE_JS = (PLUGIN / "pages" / "static" / "designs.js").read_text(encoding="utf-8")
MARKUP_JS = (V2 / "static" / "markup.js").read_text(encoding="utf-8")

PAGES = "products/system/designs/pages"


def page(path, **fields):
    entry = {"path": path, "product": "system", "kind": "v2 mockup", "bytes": 2048, "title": "", "changed": "2026-09-20T10:00:00Z",
             "sha": "abc1234", "subject": "Draw it", "dirty": False, "shots": [], "shotStale": [], "shotSize": {}, "shotTimes": {},
             "shotChanged": "", "shotSha": "", "shotOldest": ""}
    entry.update(fields)
    return entry


#: A ledger with one page in each state and a product with a brief and no page.
DOC = {
    "served": "/designs/0123456789abcdef0123456789abcdef/",
    "read": "2026-09-23T12:00:00Z", "root": "~/repos/example/ui-design", "head": "abc1234", "branch": "main", "caution": 3,
    "products": [{"name": "brand", "title": "brand brief", "brief": "products/brand/README.md", "status": "extracted; no `redesign`.", "pages": 0,
                  "briefText": "# brand brief\n\n**Status:** extracted; no `redesign`.\n\nWho it is for.", "briefCut": False},
                 {"name": "system", "title": "system brief", "brief": "products/system/README.md", "status": "v2 drawn.", "pages": 4}],
    "pages": [
        page(f"{PAGES}/today.html", title="Today · system", shots=["products/system/designs/shots/v2-today-1440.png", "products/system/designs/shots/v2-today-375.png"],
             shotSize={"products/system/designs/shots/v2-today-1440.png": [1440, 900]}, shotTimes={"products/system/designs/shots/v2-today-1440.png": "2026-09-20T10:00:00Z"},
             shotChanged="2026-09-20T10:00:00Z", shotSha="abc1234", shotOldest="products/system/designs/shots/v2-today-1440.png"),
        page(f"{PAGES}/tasks.html", shots=["products/system/designs/shots/v2-tasks-1440.png"], shotStale=["products/system/designs/shots/v2-tasks-1440.png"],
             changed="2026-09-01T10:00:00Z"),
        page(f"{PAGES}/notes.html", changed="2026-09-01T10:00:00Z"),
        page("products/system/designs/v1-today.html", kind="v1 mockup", dirty=True, shots=["products/system/designs/shots/v1-375.png"], changed="2026-09-22T10:00:00Z"),
    ],
}
DOC["attention"] = designs._attention(DOC)

#: The design's commands (design source products/system/designs/pages/designs.js): id, object type, label, key, risk.
COMMANDS = [
    # sd:5530 (operator, 2026-10-20): History and Retake screenshots are gone from the row menu, and so from the page.
    ["design.brief", "brief", "Read brief", "b", "safe"],
    # sd:6678: Open as drawn is a command, a row icon and a Details button, not a link in Details.
    ["design.open", "page", "Open as drawn", "o", "safe"],
    # sd:3447: Hide and Unhide, the view state Documents' Hide writes, on each row type.
    ["design.hide", "page", "Hide", "h", "undo"], ["design.unhide", "page", "Unhide", "h", "undo"],
    ["design.hide", "brief", "Hide", "h", "undo"], ["design.unhide", "brief", "Unhide", "h", "undo"],
]


class ThePage(BrowserSession):
    def setUp(self):
        super().setUp()
        with_built_ins(self)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "ui-design"
        tree(self.root)
        patcher = mock.patch.object(designs, "ROOT", self.root)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_route_answers_under_the_shared_policy(self):
        status, headers, body = self.request("/designs")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Security-Policy"], server.CSP)
        self.assertIn("<title>Designs · system</title>", body)
        self.assertEqual(Refused(body).found, [])
        scripts = re.findall(r'<script src="/ui/([^"?]+)', body)
        self.assertEqual(scripts, ["theme.js", "markup.js", "annunciator-strip.js", "icons.js", "sections.js", "read.js", "designs/designs.js", "shell.js"])
        for path in re.findall(r'(?:src|href)="(/ui/[^"]+)"', body):
            self.assertEqual(self.request(path)[0], 200, path)

    def test_the_rail_opens_the_new_page_the_old_one_is_retired_and_the_files_stay_put(self):
        self.assertEqual(v2.SECTIONS.get("Designs"), "/designs")
        # sd:3402 retired the classic listing; `test_classic_retired` holds the 404.
        self.assertEqual(self.request("/classic/designs")[0], 404)
        self.assertEqual(self.request(f"{designs.served()}products/system/designs/v1-today.html")[0], 200)

    def off(self):
        """Every built-in plugin turned off, and the dashboard started again."""
        built_ins_off()
        plugins.install()

    def test_off_each_address_the_page_declares_answers_404(self):
        """sd:16320: Designs is a built-in plugin. The addresses are the page's own: its route, reads, write and files."""
        [page] = [page for page in v2.registry.PAGES if page.section == "Designs"]
        assets = re.findall(r'"(/ui/[^"?]*designs\.(?:js|css))', self.request("/designs")[2])
        self.assertEqual(len(assets), 2)
        # A design file stands for the raw route: its declared example names no file, so it answers 404 either way.
        reads = [*page.routes, *(entry.path for entry in page.api if entry.read), f"{designs.served()}foundation/tokens.css", *assets]

        def answers():
            return ([self.request(path, headers={"Cookie": self.cookie})[0] for path in reads],
                    [self.post(entry.path, {})[0] for entry in page.api if entry.write])

        self.assertEqual(answers(), ([200] * len(reads), [400]))
        self.off()
        self.assertEqual(answers(), ([404] * len(reads), [404]))

    def test_off_the_rail_draws_no_designs_entry_and_files_opens_documents(self):
        """sd:16320: the rail's markup from the served sections: the Files entry and the Designs one under it, by address."""
        def rail():
            _, nav = TheRail().rail(before=self.request("/ui/sections.js")[2])
            return re.findall(r'<a href="([^"]*)" data-section="(Files|Designs)"', nav)

        self.assertEqual(rail(), [("/designs", "Files"), ("/designs", "Designs")])
        self.off()
        self.assertEqual(rail(), [("/documents", "Files")])

    def test_a_design_file_takes_no_session_no_store_and_no_read_slot(self):
        """sd:16320: a mockup's many files load beside the page's reads, so none waits on a read slot or a store."""
        address = f"{designs.served()}foundation/tokens.css"
        with mock.patch.object(server.sd_db, "connect", side_effect=AssertionError("a design file opened the store")), \
                mock.patch.object(self.listening.RequestHandlerClass, "reads", threading.Semaphore(0)), mock.patch.object(server, "READ_WAIT", 0):
            self.assertEqual(self.request(address)[0], 200)
            self.assertEqual(self.request("/documents")[0], 503, "a page's own read waits for a slot")

    def test_a_design_file_answers_only_at_the_address_a_session_was_handed(self):
        """sd:15861: the ledger answered at a fixed address with no session and a cross-origin resource policy, so a
        page on any site could include it as a script and read every page path, commit and brief."""
        v2_tree(self.root)
        ledger = f"{PAGES}/data/designs-data.js"
        for bare in (f"/designs/{ledger}", f"/designs/{'0' * 32}/{ledger}", f"/designs//{ledger}"):
            status, _, body = self.request(bare)
            self.assertEqual(status, 404, bare)
            self.assertNotIn("window.DESIGNS", body, bare)
        self.assertEqual(self.request(f"/designs/{ledger}", headers={"Cookie": self.cookie})[0], 404, "a session is no address")
        served = json.loads(self.request("/api/designs", headers={"Cookie": self.cookie})[2])["served"]
        self.assertRegex(served, r"\A/designs/[0-9a-f]{32}/\Z")
        # A sandboxed mockup's own loads carry no cookie: the address alone opens them.
        status, _, body = self.request(served + ledger)
        self.assertEqual(status, 200)
        self.assertIn("window.DESIGNS", body)

    def test_the_data_route_needs_a_session_takes_no_query_and_is_the_ledger(self):
        self.assertEqual(self.request("/api/designs")[0], 403)
        cookie = {"Cookie": self.cookie}
        self.assertEqual(self.request("/api/designs?f=stale", headers=cookie)[0], 400)
        status, _, body = self.request("/api/designs", headers=cookie)
        self.assertEqual(status, 200)
        doc = json.loads(body)
        self.assertEqual([p["path"] for p in doc["pages"]], ["products/system/designs/v1-today.html"])
        self.assertEqual({p["name"]: p["pages"] for p in doc["products"]}, {"empty": 0, "system": 1})
        self.assertEqual(set(doc), set(designs.ledger(self.root)) | {"store", "attention", "served"})
        self.assertEqual(doc["store"], {"available": True, "reason": ""})
        self.assertEqual([p["hidden"] for p in doc["pages"]], [False])

    def test_a_product_named_as_an_area_is_that_areas_and_every_other_is_the_checkouts(self):
        """sd:15772: `/api/designs` gives each product its area, which the page's Area pick reads."""
        cookie = {"Cookie": self.cookie}
        writes.set_setting(self.connection, "dashboard.realms", "realm|system|System|/nowhere/*\n")
        self.connection.commit()
        with mock.patch.object(places, "plugin_areas", return_value={"system": "System"}):
            doc = json.loads(self.request("/api/designs", headers=cookie)[2])
        self.assertEqual({p["name"]: p["area"] for p in doc["products"]}, {"empty": "personal", "system": "system"})
        # Without the plugin there is no such area: the product is Personal's.
        doc = json.loads(self.request("/api/designs", headers=cookie)[2])
        self.assertEqual({p["name"]: p["area"] for p in doc["products"]}, {"empty": "personal", "system": "personal"})

    def test_every_page_shows_the_badge_the_last_read_carried(self):
        # sd:3446: the ledger runs git, so the rail never reads it; it shows the page's own last read, with its time.
        cookie = {"Cookie": self.cookie}
        badges = lambda: json.loads(re.search(r"^window\.SHELL_COUNTS = (.*);$", self.request("/ui/sections.js", headers=cookie)[2],  # noqa: E731
                                              re.M).group(1))["pages"]
        self.assertNotIn("Designs", badges())
        doc = json.loads(self.request("/api/designs", headers=cookie)[2])
        kept = badges()["Designs"]
        self.assertEqual({key: kept[key] for key in ("state", "n", "what")}, doc["attention"])
        self.assertRegex(kept["at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")

    def test_hide_writes_the_view_state_the_ledger_reads_back_and_refuses_an_unlisted_row(self):
        # sd:3447: the write is Documents' view store, keyed designs/<path>; a row the checkout does not list writes nothing.
        cookie = {"Cookie": self.cookie}
        status, _, out = self.post("/api/designs/view", {"id": "products/system/designs/v1-today.html", "hidden": True})
        self.assertEqual((status, out), (200, {"id": "products/system/designs/v1-today.html", "pinned": False, "hidden": True, "tags": []}))
        status, _, out = self.post("/api/designs/view", {"id": "product:empty", "hidden": True})
        self.assertEqual(status, 200, out)
        self.assertEqual(self.post("/api/designs/view", {"id": "products/system/designs/gone.html", "hidden": True})[0], 400)
        self.assertEqual(self.post("/api/designs/view", {"id": "product:..", "hidden": True})[0], 400)
        self.assertEqual(self.post("/api/designs/view", {"id": "products/system/designs/v1-today.html", "hidden": "yes"})[0], 400)
        self.assertEqual(self.post("/api/designs/view", {"id": "products/system/designs/v1-today.html", "hidden": False},
                                   **{"X-SD-CSRF": "0" * 64})[0], 403)
        doc = json.loads(self.request("/api/designs", headers=cookie)[2])
        self.assertEqual([p["hidden"] for p in doc["pages"]], [True])
        self.assertEqual({p["name"]: p["hidden"] for p in doc["products"]}, {"empty": True, "system": False})
        self.assertEqual(writes.views(self.connection)["designs/products/system/designs/v1-today.html"]["hidden"], True)


SHELL_MORE = r"""
window.shell.row = () => null; window.shell.closePane = () => {}; OUT.urls = []; window.shell.url = q => OUT.urls.push(q);
OUT.selected = []; C.select = id => OUT.selected.push(id);
const click = sel => DOC_LISTENERS.click.forEach(f => f({ target: { closest: s => s === sel.s ? { id: sel.id, dataset: sel.dataset || {} } : null } }));
// The shell's view switch, Pages alone; count() records each tab's count. replaceState moves the query and the hash.
location.pathname = '/designs'; OUT.counts = {}; OUT.replacedState = null;
var history = { state: null, replaceState(s, t, u) { OUT.replacedState = u; const h = u.indexOf('#'), q = u.indexOf('?');
  location.hash = h < 0 ? '' : u.slice(h); location.search = q < 0 ? '' : u.slice(q, h < 0 ? undefined : h); } };
window.shell.view = { ...window.shell.view, current: () => 'pages' };
OUT.rowActs = []; C.rowActions = (id, o) => { OUT.rowActs.push([id, o || null]); return mk``; };
OUT.opened = []; window.open = (u, t, f) => OUT.opened.push([u, t, f]);
"""


class TheScript(unittest.TestCase):
    """designs.js against a ledger with a page in each state."""

    def run_page(self, body, answer=None, search="", hash="", pre=""):
        answer = answer or "(path) => [200, DOC]"
        script = (STAND_IN + f"location.search = {json.dumps(search)};\nvar DOC = {json.dumps(DOC)};\n" + MARKUP_JS
                  + "\nconst mk = window.markup.html;\n" + SHELL + SHELL_MORE + pre + f"location.hash = {json.dumps(hash)};\n" + READ_SHELL + f"\nANSWER = {answer};\n" + PAGE_JS
                  + "\nvar R = {};\n(async () => { try {\n(DOC_LISTENERS.DOMContentLoaded || []).forEach(f => f());\nawait flush();\n"
                  + body + "\n} catch (e) { OUT.error = String(e) + ' ' + e.stack; } })();\n"
                  + "function run() { OUT.R = R; OUT.page_attention = window.PAGE_ATTENTION; OUT.html = Object.fromEntries(Object.entries(ELS).map(([k, e]) => [k, e.html]));"
                  + " OUT.text = Object.fromEntries(Object.entries(ELS).map(([k, e]) => [k, e.textContent])); OUT.toasts = OUT.toasts.map(t => t.msg); return JSON.stringify(OUT); }\n")
        result = subprocess.run([OSASCRIPT, "-l", "JavaScript", "-e", script], capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        out = json.loads(result.stdout)
        self.assertIsNone(out["error"])
        return out

    def test_the_design_commands_are_registered_and_each_is_copy_only(self):
        out = self.run_page("R.reg = REG.map(c => [c.id, c.on, c.label, c.key, c.risk]); R.exec = REG.map(c => c.executes);")
        self.assertEqual(out["R"]["reg"], COMMANDS)
        # Read brief is copy only; Hide and Unhide (sd:3447) write view state, as Documents' do.
        self.assertEqual(out["R"]["exec"], [False, None, None, None, None, None])

    def test_hide_and_unhide_are_the_rows_act(self):
        # sd:5457: the row shows Hide (or Unhide, under Hidden) on every page and brief row.
        rows = {"page": f"{PAGES}/tasks.html", "brief": "product:brand"}
        out = self.run_page(f"const ROWS_ = {json.dumps(rows)};"
                            " R.primary = Object.fromEntries(Object.entries(ROWS_).map(([t, id]) => [t, REG.filter(c => c.on === t && c.primary?.(C.get(id))).map(c => c.id)]));")
        self.assertEqual(out["R"]["primary"], {"page": ["design.hide", "design.unhide"], "brief": ["design.hide", "design.unhide"]})

    def test_read_brief_shows_the_brief_in_details(self):
        # Tuning: Read brief only toasted "Copy the line", its line folded shut, so it seemed to do nothing. It now selects
        # the row and shows the brief's text in Details, as the design source's run ("Brief of <product> shown") meant.
        out = self.run_page(f"open('{PAGES}/today.html'); shellRun(cmd('design.brief'), C.get('product:brand')); await flush(); R.details = ELS.details.html;")
        self.assertEqual(out["posts"], [])
        self.assertEqual(out["toasts"], ["Brief of brand shown in Details"])
        self.assertEqual(out["selected"][-1], "product:brand")
        self.assertIn('<pre class="brief">', out["R"]["details"])
        self.assertIn("Who it is for.", out["R"]["details"])

    def test_open_as_drawn_opens_the_page_in_a_new_tab_from_the_row_icon_and_details(self):
        # sd:6678: one command on page rows, shown as the row's icon (rowActions icons) and in Details' bar.
        out = self.run_page(f"R.icon = cmd('design.open').icon; R.bar = cmd('design.open').bar;"
                            f" R.off = C.offWhy(cmd('design.open'), C.get('{PAGES}/today.html'));"
                            f" shellRun(cmd('design.open'), C.get('{PAGES}/today.html')); await flush();")
        self.assertEqual((out["R"]["icon"], out["R"].get("bar"), out["R"]["off"]), ("arrow-up-right", None, ""))
        self.assertEqual(out["opened"], [[f"{DOC['served']}{PAGES}/today.html", "_blank", "noopener"]])  # sd:15861: under the read's address
        self.assertEqual(out["toasts"], ["Opened in a new tab · designs/pages/today.html"])
        self.assertEqual({tuple(sorted((o or {}).items())) for _, o in out["rowActs"]}, {(("icons", True),)})

    def test_a_cut_brief_says_where_the_rest_is(self):
        doc = json.loads(json.dumps(DOC))
        doc["products"][0]["briefCut"] = True
        out = self.run_page("open('product:brand'); R.details = ELS.details.html;", answer=f"(path) => [200, {json.dumps(doc)}]")
        self.assertIn("The rest is in products/brand/README.md.", out["R"]["details"])

    def test_the_area_pick_narrows_the_pages_to_the_products_of_one_area(self):
        """sd:15772: a page is in its product's area; the Area pick keeps one area's pages and counts each area's."""
        out = self.run_page("""R.declared = window.PAGE_AREAS; R.all = ELS.rows.html; R.count = OUT.counts.pages; R.areas = JSON.parse(JSON.stringify(OUT.areaCounts));
window.shell.view.areaSet('mail'); await flush(); R.mail = ELS.rows.html; R.mailCount = OUT.counts.pages;
window.shell.view.areaSet('personal'); await flush(); R.own = ELS.rows.html;
window.shell.view.areaSet(''); await flush(); R.back = ELS.rows.html;""",
                            pre="window.SHELL_AREAS = [{ id: 'personal', label: 'Personal' }, { id: 'mail', label: 'Mail' }];\n"
                                + "DOC = JSON.parse(JSON.stringify(DOC)); DOC.products[0].area = 'mail'; DOC.products[1].area = 'personal';\n")
        r = out["R"]
        ids = lambda rows: re.findall(r'<tr data-id="([^"]+)"', rows)  # noqa: E731
        self.assertEqual(r["declared"], "pages")
        self.assertEqual((len(ids(r["all"])), r["count"], r["areas"]), (5, 5, {"pages": {"all": 5, "mail": 1, "personal": 4}}))
        self.assertEqual((ids(r["mail"]), r["mailCount"]), (["product:brand"], 1))
        self.assertEqual(len(ids(r["own"])), 4)
        self.assertNotIn("product:brand", ids(r["own"]))
        self.assertEqual(ids(r["back"]), ids(r["all"]))

    def test_rows_lamps_and_the_badge_come_from_the_ledger(self):
        out = self.run_page("")
        rows, lamps = out["html"]["rows"], out["html"]["annunciator"]
        # Products with pages first; within one, v2 pages before v1, then by path.
        self.assertEqual(re.findall(r'<tr data-id="([^"]+)"', rows),
                         [f"{PAGES}/notes.html", f"{PAGES}/tasks.html", f"{PAGES}/today.html", "products/system/designs/v1-today.html", "product:brand"])
        self.assertIn("v2 mockup · no screenshot", rows)
        self.assertIn("v2 mockup · stale screenshot: v2-tasks-1440.png", rows)
        self.assertIn("v1 mockup · uncommitted change in the working tree", rows)
        self.assertIn("brief only · a brief and no page yet", rows)
        self.assertEqual(re.findall(r'data-filter="(\w+)" data-state="(\w+)"', lamps),
                         [("open", "ok"), ("recent", "ok"), ("stale", "caution"), ("noshot", "caution"), ("dirty", "caution"), ("brief", "ok")])
        self.assertEqual(cell_grammar(self, lamps), [("button", s) for s in ("ok", "ok", "caution", "caution", "caution", "ok")])
        self.assertEqual(re.findall(r'data-filter="(\w+)"[^>]*>.*?<b>(\d+)</b>', lamps, re.S),
                         [("open", "5"), ("recent", "2"), ("stale", "1"), ("noshot", "1"), ("dirty", "1"), ("brief", "1")])
        self.assertEqual(out["text"]["sub"], "4 pages in 2 products")
        self.assertEqual(out["text"]["src"], "~/repos/example/ui-design at abc1234")
        self.assertEqual(out["page_attention"], {"state": "caution", "n": 3, "what": "pages uncommitted or without a current screenshot"})

    PRESS = "ELS.filters.listeners.click[0]({ target: { closest: s => s === '[data-fclear], [data-f], [data-aside]' ? { dataset: { aside: 'hidden', v: '%s' } } : null } });"
    SHOW_HIDDEN = PRESS % "aside"

    def hidden_doc(self):
        """The ledger with the stale page hidden."""
        doc = json.loads(json.dumps(DOC))
        doc["pages"][1]["hidden"] = True
        doc["store"] = {"available": True, "reason": ""}
        doc["attention"] = designs._attention(doc)
        return doc

    def test_a_hidden_row_leaves_the_ledger_the_lamps_and_the_badge_and_show_hidden_lists_it(self):
        # sd:3447: the stale page is hidden, so the Shot stale lamp and the badge drop it. sd:5753, sd:6701: Hidden, in the
        # filter bar's Open | Hidden, lists the hidden rows alone; the lamps and the Pages tab count the rows drawn.
        out = self.run_page(f"R.lamps = ELS.annunciator.html; R.rows = ELS.rows.html; R.counts = {{ ...OUT.counts }}; R.bar = ELS.filters.html; {self.SHOW_HIDDEN}"
                            " R.hidden = ELS.rows.html; R.lamps2 = ELS.annunciator.html; R.bar2 = ELS.filters.html;"
                            " R.unhide = cmd('design.unhide').when(C.get('" + PAGES + "/tasks.html'));"
                            " R.hide = cmd('design.hide').when(C.get('" + PAGES + "/tasks.html'));", answer=f"(path) => [200, {json.dumps(self.hidden_doc())}]")
        self.assertEqual(re.findall(r'data-filter="(\w+)"[^>]*>.*?<b>(\d+)</b>', out["R"]["lamps"], re.S),
                         [("open", "4"), ("recent", "2"), ("stale", "0"), ("noshot", "1"), ("dirty", "1"), ("brief", "1")])
        self.assertNotIn(f"{PAGES}/tasks.html", out["R"]["rows"])
        self.assertEqual((out["R"]["counts"], out["counts"]), ({"pages": 4}, {"pages": 1}))
        seg = r'data-aside="hidden" data-v="(\w+)" aria-pressed="(\w+)">\w+ <span class="n">(\d+)</span>'
        self.assertEqual(re.findall(seg, out["R"]["bar"]), [("open", "true", "4"), ("aside", "false", "1")])
        self.assertEqual(re.findall(seg, out["R"]["bar2"])[1], ("aside", "true", "1"))
        self.assertIn("Clear all", out["R"]["bar2"])
        self.assertEqual(re.findall(r'<tr data-id="([^"]+)"', out["R"]["hidden"]), [f"{PAGES}/tasks.html"])
        self.assertEqual(re.findall(r'data-filter="(\w+)"[^>]*>.*?<b>(\d+)</b>', out["R"]["lamps2"], re.S),
                         [("open", "4"), ("recent", "0"), ("stale", "1"), ("noshot", "0"), ("dirty", "0"), ("brief", "0")])
        self.assertNotIn("data-show", json.dumps(out["html"]))
        self.assertEqual((out["R"]["unhide"], out["R"]["hide"]), (True, "already hidden"))
        self.assertEqual(out["page_attention"]["n"], 2)

    def test_an_older_show_hidden_hidden_lamp_or_hidden_view_link_lands_on_show_hidden(self):
        # sd:5753: Hidden was a view (sd:5064); its #view=hidden link, and the older query links, land on the toggle.
        for search, hash, query in (("?show=hidden", "", "?hidden=1"), ("?f=hidden", "", "?hidden=1"), ("?show=hidden&q=tasks", "", "?q=tasks&hidden=1"),
                                    ("", "#view=hidden", "?hidden=1"), ("?q=tasks", "#view=hidden", "?q=tasks&hidden=1"), ("?hidden=1", "", None)):
            out = self.run_page("R.rows = ELS.rows.html;", answer=f"(path) => [200, {json.dumps(self.hidden_doc())}]", search=search, hash=hash)
            self.assertEqual(out["replacedState"], query and f"/designs{query}", (search, hash))
            self.assertEqual(re.findall(r'<tr data-id="([^"]+)"', out["R"]["rows"]), [f"{PAGES}/tasks.html"], (search, hash))
        out = self.run_page("", search="?f=stale")
        self.assertIsNone(out["replacedState"])

    def test_a_lamp_and_the_hidden_view_combine(self):
        out = self.run_page(f"{self.SHOW_HIDDEN} click({{ s: '.annunciator .cell', dataset: {{ filter: 'noshot' }} }}); R.rows = ELS.rows.html; R.empty = ELS.empty.textContent;",
                            answer=f"(path) => [200, {json.dumps(self.hidden_doc())}]")
        self.assertEqual(re.findall(r'<tr data-id="([^"]+)"', out["R"]["rows"]), [])
        self.assertEqual(out["urls"][-1], {"f": "noshot", "hidden": "1"})

    def test_hide_posts_the_row_and_undo_posts_it_back(self):
        out = self.run_page(f"shellRun(cmd('design.hide'), C.get('{PAGES}/notes.html')); await flush();"
                            " cmd('design.hide').undo(C.get('" + PAGES + "/notes.html')); await flush();")
        self.assertEqual([p[:2] for p in out["posts"]], [["/api/designs/view", {"id": f"{PAGES}/notes.html", "hidden": True}],
                                                         ["/api/designs/view", {"id": f"{PAGES}/notes.html", "hidden": False}]])
        self.assertEqual(out["toasts"][0], "Hidden: designs/pages/notes.html. Hidden lists it.")

    def test_an_unread_store_hides_nothing_and_turns_hide_off_with_its_reason(self):
        doc = json.loads(json.dumps(DOC))
        doc["store"] = {"available": False, "reason": "the view store was not read: locked"}
        out = self.run_page("R.off = cmd('design.hide').when(C.get('" + PAGES + "/notes.html'));", answer=f"(path) => [200, {json.dumps(doc)}]")
        self.assertEqual(out["R"]["off"], "Hide is off: the view store was not read: locked")
        self.assertEqual(len(re.findall(r'<tr data-id=', out["html"]["rows"])), 5)

    def test_a_header_sorts_the_pages_inside_their_product_and_the_url_keeps_it(self):
        # sd:3455: the shell's sort header; the product groups stay, a tie keeps the design's order (kind, then path).
        head = "ELS['rows-head'].listeners.click[0]({ target: { closest: s => s === 'button[data-sort]' ? { dataset: { sort: 'at' } } : null } });"
        ids = r'<tr data-id="([^"]+)"'
        out = self.run_page(f"R.head = ELS['rows-head'].html; {head} R.up = ELS.rows.html; R.head2 = ELS['rows-head'].html; {head} R.down = ELS.rows.html;")
        self.assertEqual(re.findall(r'data-sort="(\w+)"', out["R"]["head"]), ["s", "page", "at"])
        self.assertEqual(re.findall(r'aria-sort="(\w+)"[^>]*><button[^>]*data-sort="(\w+)"', out["R"]["head"]), [("ascending", "page")])
        self.assertEqual(re.findall(r'aria-sort="(\w+)"[^>]*><button[^>]*data-sort="(\w+)"', out["R"]["head2"]), [("ascending", "at")])
        self.assertEqual(re.findall(ids, out["R"]["up"]), [f"{PAGES}/notes.html", f"{PAGES}/tasks.html", f"{PAGES}/today.html",
                                                            "products/system/designs/v1-today.html", "product:brand"])
        self.assertEqual(re.findall(ids, out["R"]["down"]), ["products/system/designs/v1-today.html", f"{PAGES}/today.html",
                                                              f"{PAGES}/notes.html", f"{PAGES}/tasks.html", "product:brand"])
        self.assertEqual(out["urls"][-1], {"sort": "at", "dir": "desc"})
        out = self.run_page("R.rows = ELS.rows.html; R.head = ELS['rows-head'].html;", search="?sort=at&dir=desc")
        self.assertEqual(re.findall(ids, out["R"]["rows"])[0], "products/system/designs/v1-today.html")
        self.assertEqual(re.findall(r'aria-sort="(\w+)"[^>]*><button[^>]*data-sort="(\w+)"', out["R"]["head"]), [("descending", "at")])

    def test_a_lamp_filters_the_ledger_and_the_url_keeps_it(self):
        out = self.run_page("click({ s: '.annunciator .cell', dataset: { filter: 'stale' } }); R.rows = ELS.rows.html;")
        self.assertEqual(re.findall(r'<tr data-id="([^"]+)"', out["R"]["rows"]), [f"{PAGES}/tasks.html"])
        self.assertEqual(out["urls"][-1], {"f": "stale"})
        out = self.run_page("R.rows = ELS.rows.html;", search="?f=brief")
        self.assertEqual(re.findall(r'<tr data-id="([^"]+)"', out["R"]["rows"]), ["product:brand"])

    def test_the_open_lamp_counts_the_open_rows_and_sets_the_filter_bars_open(self):
        # sd:7361: Open is the filter bar's Open | Hidden shown as a lamp: no predicate of its own, so ?f= never names it.
        def open_cell(html):
            return re.search(r'<button[^>]*data-filter="open"[^>]*>.*?</button>', html, re.S).group(0)

        press = " click({ s: '.annunciator .cell', dataset: { filter: 'open' } });"
        out = self.run_page(f"R.l1 = ELS.annunciator.html; {self.SHOW_HIDDEN} R.l2 = ELS.annunciator.html; R.u2 = OUT.urls[OUT.urls.length - 1];"
                            f"{press} R.l3 = ELS.annunciator.html; R.u3 = OUT.urls[OUT.urls.length - 1]; R.bar3 = ELS.filters.html; R.rows3 = ELS.rows.html;"
                            f"{press} R.u4 = OUT.urls[OUT.urls.length - 1];",
                            answer=f"(path) => [200, {json.dumps(self.hidden_doc())}]")
        R = out["R"]
        cells = [open_cell(R[k]) for k in ("l1", "l2", "l3")]
        self.assertEqual([re.search(r"<b>(\d+)</b>", c).group(1) for c in cells], ["4", "4", "4"], "the lamp counts the rows Open lists, in either view")
        self.assertEqual([re.search(r'aria-pressed="(\w+)"', c).group(1) for c in cells], ["true", "false", "true"], "pressed follows the bar's Open")
        self.assertIn("Rows you have not hidden", cells[0])
        self.assertEqual((R["u2"], R["u3"], R["u4"]), ({"hidden": "1"}, {}, {}), "the URL keeps ?hidden=1 for Hidden and nothing for Open")
        self.assertIn('data-v="open" aria-pressed="true"', R["bar3"])
        self.assertNotIn(f"{PAGES}/tasks.html", R["rows3"])

    def test_the_range_dropdown_keeps_pages_committed_within_7_or_30_days(self):
        # sd:7361: Range Any, 7 or 30 days over the last commit, from the reading (2026-09-23): today 3 d old, tasks 22 d,
        # notes 84 d, v1-today 1 d, and the brief has no commit. It combines with a lamp, and keeps ?age=.
        doc = json.loads(json.dumps(DOC))
        doc["pages"][2]["changed"] = "2026-07-01T10:00:00Z"
        ids = r'<tr data-id="([^"]+)"'
        seg = r'<option value="(|7|30)"( selected)?>(?:Any|7 days|30 days)<'

        def press(**data):
            return ("ELS.filters.listeners.click[0]({ target: { closest: s => s === '[data-fclear], [data-f], [data-aside]' ? { dataset: "
                    + json.dumps(data) + " } : null } }); ")

        def age(value):
            return ("ELS.filters.listeners.change[0]({ target: { type: 'select-one', dataset: { pick: 'age' }, value: '" + value + "' }, currentTarget: { querySelectorAll: () => "
                    '[...ELS.filters.html.matchAll(/<select [^>]*data-pick="(\\w+)"/g)].map(m => ({ dataset: { pick: m[1] }, focus() { R.focus = m[1]; } })) } }); ')

        grab = "R.%s = ELS.rows.html; R.%sb = ELS.filters.html; R.%su = OUT.urls[OUT.urls.length - 1]; "
        out = self.run_page(grab % ("r0", "r0", "r0")
                            + age("7") + grab % ("r7", "r7", "r7")
                            + age("30") + grab % ("r30", "r30", "r30")
                            + "click({ s: '.annunciator .cell', dataset: { filter: 'dirty' } }); " + grab % ("rd", "rd", "rd")
                            + age("") + grab % ("rtok", "rtok", "rtok")
                            + age("7") + press(fclear="") + grab % ("rclear", "rclear", "rclear"),
                            answer=f"(path) => [200, {json.dumps(doc)}]")
        R = out["R"]
        today, tasks, notes, v1, brief = f"{PAGES}/today.html", f"{PAGES}/tasks.html", f"{PAGES}/notes.html", "products/system/designs/v1-today.html", "product:brand"
        self.assertEqual(re.findall(ids, R["r0"]), [notes, tasks, today, v1, brief])
        self.assertEqual(re.findall(seg, R["r0b"]), [("", " selected"), ("7", ""), ("30", "")])
        self.assertIn('<label class="label" for="f-age">Range</label>', R["r0b"])
        self.assertEqual(R["focus"], "age", "the redraw replaced the select, so the pick lost the keyboard")
        self.assertEqual(re.findall(ids, R["r7"]), [today, v1])
        self.assertEqual(re.findall(seg, R["r7b"]), [("", ""), ("7", " selected"), ("30", "")])
        self.assertIn("Clear all", R["r7b"])
        self.assertEqual(R["r7u"], {"age": "7"})
        self.assertEqual(re.findall(ids, R["r30"]), [tasks, today, v1], "the 84 d page and the brief with no commit leave")
        self.assertEqual(R["r30u"], {"age": "30"})
        self.assertEqual(re.findall(ids, R["rd"]), [v1], "a lamp narrows the aged rows further")
        self.assertEqual(R["rdu"], {"f": "dirty", "age": "30"})
        self.assertEqual(re.findall(ids, R["rtok"]), [v1])
        self.assertEqual(R["rtoku"], {"f": "dirty"}, "Any drops ?age=")
        self.assertEqual((re.findall(ids, R["rclear"]), R["rclearu"]), ([notes, tasks, today, v1, brief], {}))
        # The Changed 7 d lamp is unchanged, and a ?age= link restores the pick; a value it does not offer is ignored.
        out = self.run_page("R.rows = ELS.rows.html; R.bar = ELS.filters.html;", answer=f"(path) => [200, {json.dumps(doc)}]", search="?age=30")
        self.assertEqual(re.findall(ids, out["R"]["rows"]), [tasks, today, v1])
        self.assertEqual(re.findall(seg, out["R"]["bar"]), [("", ""), ("7", ""), ("30", " selected")])
        out = self.run_page("R.rows = ELS.rows.html;", search="?age=9")
        self.assertEqual(len(re.findall(ids, out["R"]["rows"])), 5)

    def test_the_filters_are_activitys_bar_with_state_product_tokens_and_clear_all(self):
        """sd:5463: Activity's layout from shell.list.fbar: the state as a segment with its counts, the product as a pick,
        the pressed lamp and the query as tokens, then Clear all; the count stays once, on the title line."""
        bar = "ELS.filters.listeners.%s[0]({ target: %s });"
        out = self.run_page("R.bar = ELS.filters.html; R.tally = OUT.counts.pages;"
                            + bar % ("click", "{ closest: s => s === '[data-fclear], [data-f], [data-aside]' ? { dataset: { f: 'q', v: '' } } : null }")
                            + " R.bar2 = ELS.filters.html; R.url2 = OUT.urls[OUT.urls.length - 1]; R.input = (OUT.shift ?? null);"
                            + bar % ("click", "{ closest: s => s === '[data-fclear], [data-f], [data-aside]' ? { dataset: { f: 'state', v: 'ok' } } : null }")
                            + " R.url3 = OUT.urls[OUT.urls.length - 1];"
                            + bar % ("click", "{ closest: s => s === '[data-fclear], [data-f], [data-aside]' ? { dataset: { fclear: '' } } : null }")
                            + " R.bar4 = ELS.filters.html; R.url4 = OUT.urls[OUT.urls.length - 1]; R.tally4 = OUT.counts.pages;"
                            + bar % ("change", "{ dataset: { pick: 'product' }, type: 'select-one', value: 'brand' }")
                            + " R.rows5 = ELS.rows.html; R.url5 = OUT.urls[OUT.urls.length - 1];",
                            search="?f=stale&q=tasks")
        R = out["R"]
        # sd:6701: Open | Hidden sits at the bar's left, then the state.
        self.assertTrue(R["bar"].startswith('<div class="fbar" role="group" aria-label="Filters"><div class="vseg" role="group" aria-label="Hidden rows">'), R["bar"][:120])
        self.assertIn('</div>\n    <div class="fseg" role="group" aria-label="State">', R["bar"])
        self.assertEqual(re.findall(r'data-f="state" data-v="(\w+)" aria-pressed="false" title="[^"]*: (\d+)"', R["bar"]),
                         [("caution", "3"), ("ok", "1"), ("queued", "1")])
        self.assertIn('<select id="f-product" class="fsel" data-pick="product"><option value="" selected>All products</option>'
                      '<option value="system">system · 4</option><option value="brand">brand · 1</option></select>', R["bar"])
        self.assertEqual(re.findall(r'class="tok" data-f="(\w+)"', R["bar"]), ["f", "q"])
        self.assertTrue(R["bar"].endswith('<div class="fsum"><button class="linkbtn" type="button" data-fclear>Clear all</button></div></div>'))
        self.assertEqual(R["tally"], 1, "sd:5524: the Pages tab carries the rows shown")
        self.assertEqual((R["url2"], R["input"]), ({"f": "stale"}, ""))
        self.assertEqual(re.findall(r'class="tok" data-f="(\w+)"', R["bar2"]), ["f"])
        self.assertEqual(R["url3"], {"f": "stale", "state": "ok"})
        self.assertEqual(R["url4"], {})
        self.assertTrue(R["bar4"].endswith('<div class="fsum"></div></div>'))
        self.assertEqual(R["tally4"], 5)
        self.assertEqual(re.findall(r'<tr data-id="([^"]+)"', R["rows5"]), ["product:brand"])
        self.assertEqual(R["url5"], {"product": "brand"})

    def test_details_open_the_page_and_its_screenshot_where_the_tab_serves_them(self):
        out = self.run_page(f"open('{PAGES}/today.html'); R.page = ELS.details.html; open('product:brand'); R.brief = ELS.details.html;")
        # sd:6678: Open as drawn left Details' text link for the command bar.
        self.assertNotIn('class="open"', out["R"]["page"])
        self.assertIn(f'<img src="{DOC["served"]}products/system/designs/shots/v2-today-1440.png"', out["R"]["page"])
        self.assertIn('width="1440" height="900"', out["R"]["page"])
        self.assertIn("2, current", out["R"]["page"])
        self.assertIn("extracted; no redesign.", out["R"]["brief"])

    def test_a_failed_read_clears_the_page_and_says_so(self):
        out = self.run_page("", answer="() => [503, { error: 'no checkout' }]")
        self.assertEqual(out["states"][-1]["kind"], "error")
        self.assertIn("The designs were not read: no checkout", out["states"][-1]["text"])
        self.assertEqual(out["text"]["sub"], "Not read")
        self.assertEqual(out["page_attention"], {"state": "unknown", "n": 0, "what": "designs not read"})

    def test_an_empty_checkout_says_where_it_looked(self):
        out = self.run_page("", answer="() => [200, { read: '2026-09-23T12:00:00Z', root: '~/absent', head: '', branch: '', products: [], pages: [], caution: 0 }]")
        self.assertEqual(out["states"][-1]["kind"], "empty")
        self.assertIn("No design pages found in ~/absent/products.", out["states"][-1]["text"])

    def test_the_script_adds_no_sink_no_inline_style_and_no_reader_of_its_own(self):
        self.assertNotIn("innerHTML", PAGE_JS)
        self.assertNotIn("location.reload", PAGE_JS)
        self.assertNotIn("window.DESIGNS", PAGE_JS)
        self.assertNotIn("../../", PAGE_JS)
        self.assertIn("shell.read({", PAGE_JS)


class TheToolbar(unittest.TestCase):
    """sd:5281: the Designs page's top controls are one toolbar row: the views, then the shell's Shapeshift bar (sd:5539)."""

    HTML = (PLUGIN / "pages" / "designs.html").read_text(encoding="utf-8")

    def test_the_views_then_the_filter_share_one_row_and_no_count_sits_on_the_title_line(self):
        row = re.search(r'<div class="toolbar" id="toolbar" data-shift>(.*?)\n    </div>', self.HTML, re.S)
        self.assertIsNotNone(row, "designs.html has no toolbar row the shell draws its bar in")
        self.assertIn('id="viewswitch"', row.group(1))
        self.assertNotIn("<input", row.group(1), "the page draws a text box of its own beside the shell's bar")
        self.assertNotIn('id="tally"', row.group(1))
        title = re.search(r'<div class="sec-head">(.*?)\n      </div>', self.HTML, re.S).group(1)
        self.assertNotIn('id="tally"', title, "sd:5524: the Pages tab carries the count")

    def test_the_head_keeps_no_control_of_its_own(self):
        head = re.search(r'<header class="head">(.*?)</header>', self.HTML, re.S).group(1)
        self.assertNotIn('class="shift"', head)
        self.assertNotIn("<input", head)


if __name__ == "__main__":
    unittest.main()
