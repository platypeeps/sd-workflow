"""Messages (sd:11382) and Slack, the plugin that feeds it (sd:15850): the route, its read, Mark read, and messages.js drawing the groups."""

from __future__ import annotations

import json
import re
import runpy
import subprocess
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from sd_dashboard import pack_library, pack_module, server
from sd_dashboard.v2 import pages as registry
from sd_dashboard.v2 import plugins
from sd_db import messages, routine_briefs, writes
from support import with_built_ins  # type: ignore[import-not-found]
from test_v2_tasks import LIST_JS, MARKUP_JS, STAND_IN
from test_v2_today import OSASCRIPT, Refused
from test_workflow_actions import BrowserSession

#: Messages is a built-in plugin (sd:16113): its page serves once `sd plugin list` names it.
ROOT = pack_library().parent / "plugins" / "messages"
MESSAGES_JS = (ROOT / "pages" / "static" / "messages.js").read_text(encoding="utf-8")


def feeding(doc, section="Slack", prefix="slack"):
    """A part that hands Messages `doc`, or raises it."""
    def answer(read):
        if isinstance(doc, Exception):
            raise doc
        return doc

    return registry.Page(section=section, routes=(), html="", item="sd:15850", messages=answer,
                         api=(registry.Api(f"/api/{prefix}/read", write=print),))


def served(*parts):
    """What /api/messages answers over `parts`, from the plugin's own read; an `area` a group came with stays."""
    page = runpy.run_path(str(ROOT / "pages" / "messages.py"))["PAGE"]
    given = [group.get("area") for part in parts for group in part.messages(None)["watchers"]]
    with mock.patch.object(registry, "PARTS", parts):
        doc = page.api[0].read(registry.Read())
    for group, area in zip(doc["watchers"], given, strict=True):
        group["area"] = area or group["area"]
    return doc


class MessagesSession(BrowserSession):
    def setUp(self):
        super().setUp()
        with_built_ins(self)


def file_run(connection):
    writes.set_setting(connection, messages.WATCHERS_KEY, "proj-example-watch\nproj-quiet-watch\n")
    messages.add(connection, {"watcher": "proj-example-watch", "summary": "The deploy question is open.", "messages": [
        {"id": "1.1", "text": "Can we ship <b>today</b>?", "at": "2026-11-30T17:00:00Z", "author": "alex",
         "url": "https://example.test/p11"},
        {"id": "1.2", "thread": "1.1", "text": "Yes, after the gate.", "at": "2026-11-30T17:30:00Z", "own": True},
        {"id": "1.3", "thread": "1.1", "text": "Thanks — merci.", "at": "2026-11-30T17:40:00Z", "author": "alex"},
        {"id": "2.1", "text": "Unrelated note", "at": "2026-11-30T16:00:00Z", "author": "sam"}]})
    # A row no add would take, as an older writer could leave it: the page links no other scheme either.
    connection.execute("UPDATE message SET url = 'javascript:alert(1)' WHERE source_id = '2.1'")


class ThePage(MessagesSession):
    def test_the_route_reads_the_groups_and_mark_read_moves_forward_only(self):
        file_run(self.connection)
        status, headers, body = self.request("/messages")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Security-Policy"], server.CSP)
        self.assertIn("<title>Messages · system</title>", body)
        self.assertEqual(Refused(body).found, [])
        for path in re.findall(r'(?:src|href)="(/ui/[^"]+)"', body):
            self.assertEqual(self.request(path)[0], 200, path)
        self.assertEqual(self.request("/api/messages")[0], 403)
        status, _, body = self.request("/api/messages", headers={"Cookie": self.cookie})
        doc = json.loads(body)
        self.assertEqual([(g["watcher"], g["unread"]) for g in doc["watchers"]], [("proj-example-watch", 4), ("proj-quiet-watch", 0)])
        group = doc["watchers"][0]
        first, mark = group["messages"][0]["id"], group["mark"]
        status, _, answer = self.post("/api/slack/read", {"watcher": "proj-example-watch", "to": first})
        self.assertEqual((status, answer.get("read_id")), (200, first), answer)
        status, _, answer = self.post("/api/slack/read", {"watcher": "proj-example-watch", "to": mark})
        self.assertEqual((status, answer.get("read_id")), (200, mark), answer)
        status, _, answer = self.post("/api/slack/read", {"watcher": "proj-example-watch", "to": first})
        self.assertEqual((status, answer.get("read_id")), (200, mark), answer)
        status, _, body = self.request("/api/messages", headers={"Cookie": self.cookie})
        self.assertEqual(json.loads(body)["watchers"][0]["unread"], 0)
        for bad in ({"watcher": "proj-unknown-watch", "to": first}, {"watcher": "proj-example-watch"},
                    {"watcher": "proj-example-watch", "to": "2026-11-30T10:00:00Z"}, {"watcher": "proj-quiet-watch", "to": first},
                    {"watcher": "proj-example-watch", "to": mark + 100}):
            self.assertEqual(self.post("/api/slack/read", bad)[0], 400, bad)
        self.assertEqual(self.post("/api/messages/read", {"watcher": "proj-example-watch", "to": first})[0], 404, "the source holds the mark")


class TheColours(unittest.TestCase):
    def test_accent_ink_is_text_on_a_solid_accent_fill_only(self):
        """sd:16423: --color-accent-ink on --color-accent-bg, or on the panel, is dark on dark and light on light."""
        css = re.sub(r"/\*.*?\*/", "", (ROOT / "pages" / "static" / "messages.css").read_text(encoding="utf-8"), flags=re.S)
        rules = dict(re.findall(r"([^{}]+?)\s*\{([^{}]*)\}", css))
        self.assertEqual([name.strip() for name, body in rules.items()
                          if "var(--color-accent-ink)" in body and "background: var(--color-accent);" not in body], [])
        badge = next(body for name, body in rules.items() if "#digest .count" in name)
        self.assertIn("background: var(--color-accent-bg); color: var(--color-ink);", badge)


class TheAreas(MessagesSession):
    """Pack sd:15772: a plugin registers its watchers with its `watchers` key; each group names its area."""

    def test_a_plugins_row_adds_its_watchers_and_a_list_of_no_area_is_personal(self):
        file_run(self.connection)
        writes.set_setting(self.connection, "demo.watchers", "demo-incidents, proj-quiet-watch")
        status, _, body = self.request("/api/messages", headers={"Cookie": self.cookie})
        self.assertEqual(status, 200, body)
        self.assertEqual({g["watcher"]: (g["owner"], g["area"]) for g in json.loads(body)["watchers"]},
                         {"proj-example-watch": ("", "personal"), "proj-quiet-watch": ("demo", "personal"),
                          "demo-incidents": ("demo", "personal")})

    def test_a_plugin_takes_its_pages_area_or_that_of_the_entry_it_sits_under(self):
        from sd_dashboard import places, v2
        from sd_dashboard.v2 import pages as registry
        from sd_dashboard.v2.pages import Area, Page

        def made(section, route, area):
            return Page(section=section, routes=(route,), html="x.html", item="sd:15772", area=area)

        extra = [made("Demo", "/demo", Area("box", realm="demo")), made("Sub", "/sub/page", Area("box", under="Demo")),
                 made("Loose", "/loose", Area("box", group="Fleet")), made("Bare", "/bare", None)]
        with mock.patch.object(registry, "PAGES", [*v2.CORE, *extra]):
            self.assertEqual(places.owner_areas(), {"demo": "demo", "sub": "demo"})


def file_brief(case, stem):
    return routine_briefs.add(case.connection, stem, "---\nseries: x\n---\n\nA lead.\n", repo=case.repo(),
                              who="test", at="2026-11-30T12:00:00Z")["item"]


class TheDigest(MessagesSession):
    """sd:13441: the newest Slack Daily Digest brief, linked at the top of the page."""

    def read(self):
        status, _, body = self.request("/api/messages", headers={"Cookie": self.cookie})
        self.assertEqual(status, 200, body)
        return json.loads(body)

    def test_the_read_names_the_newest_digest_and_no_other_brief(self):
        self.assertIsNone(self.read()["sources"][0]["digest"])
        file_brief(self, "2026-11-28 - Slack Daily Digest")
        newest = file_brief(self, "2026-11-29 - Slack Daily Digest")
        file_brief(self, "2026-11-30 - Morning Brief")
        self.assertEqual(self.read()["sources"][0]["digest"], {"item": newest, "date": "2026-11-29", "new": True})
        routine_briefs.mark_read(self.connection, [newest], who="test")
        self.assertEqual(self.read()["sources"][0]["digest"]["new"], False)


class TheSources(MessagesSession):
    """sd:15850: Messages draws what each part that feeds it hands over (`Page.messages`); Slack is the one built in."""

    def read(self):
        status, _, body = self.request("/api/messages", headers={"Cookie": self.cookie})
        self.assertEqual(status, 200, body)
        return json.loads(body)

    def beside_slack(self, *parts):
        self.enterContext(mock.patch.object(registry, "PARTS", (*registry.PARTS, *parts)))

    def test_with_slack_off_messages_stays_and_says_what_is_missing(self):
        file_run(self.connection)
        before = messages.read(self.connection)["watchers"][0]
        pack = pack_module("sd_main_plugin")
        plugins.install([pack.describe(root) for name, root in pack.shipped().items() if name != "slack"])
        self.assertEqual(self.request("/messages")[0], 200)
        doc = self.read()
        self.assertEqual((doc["watchers"], doc["sources"], doc["state"]), ([], [], "unset"))
        self.assertIn("Turn on Slack in Settings, under Plugins", doc["reason"])
        self.assertEqual(self.post("/api/slack/read", {"watcher": "proj-example-watch", "to": before["mark"]})[0], 404)
        self.assertEqual(messages.read(self.connection)["watchers"][0]["unread"], before["unread"])

    def test_each_source_names_its_groups_and_one_that_fails_leaves_the_others(self):
        file_run(self.connection)
        doc = self.read()
        self.assertEqual((doc["state"], {g["source"] for g in doc["watchers"]}, [s["name"] for s in doc["sources"]]), ("read", {"slack"}, ["Slack"]))
        group = {**messages.read(self.connection)["watchers"][0], "owner": "pond"}
        self.beside_slack(feeding({"watchers": [group]}, "Pond", "pond"), feeding(ValueError("no login"), "Reef", "reef"))
        doc = self.read()
        self.assertEqual([(g["source"], g["watcher"]) for g in doc["watchers"]],
                         [("slack", "proj-example-watch"), ("slack", "proj-quiet-watch"), ("pond", "proj-example-watch")])
        self.assertEqual((doc["state"], doc["reason"]), ("partial", "Reef: ValueError: no login"))

    def test_an_answer_the_page_could_not_draw_is_that_sources_failure(self):
        group = {"watcher": "a", "unread": 0, "messages": [], "mentioned": [], "attention": [], "recent": []}
        whole = {"watchers": [group]}
        shapes: tuple = (None, [], {}, {"watchers": "a"}, {"watchers": ["a"]}, {"watchers": [{**group, "watcher": 1}]},
                         {"watchers": [{**group, "unread": "1"}]}, {"watchers": [{**group, "recent": None}]},
                         {"watchers": [{**group, "messages": ["a"]}]}, {"watchers": [{**group, "owner": []}]}, {**whole, "problems": "a"},
                         {**whole, "mentions": []}, {**whole, "mentions": {"names": 1}}, {**whole, "digest": "a"})
        for bad in shapes:
            with self.subTest(bad=bad), mock.patch.object(registry, "PARTS", (feeding(bad, "Pond", "pond"),)):
                doc = self.read()
                self.assertEqual((doc["state"], doc["watchers"], doc["sources"]), ("down", [], []))
                self.assertTrue(doc["reason"].startswith("Pond: "), doc["reason"])
        with mock.patch.object(registry, "PARTS", (feeding(whole, "Pond", "pond"),)):
            self.assertEqual(self.read()["state"], "read")


class TheScript(BrowserSession):
    def run_page(self, doc, click=False, area="", pick=None, fold=(), press=None, days="", pages=(), before=""):
        """The page over `doc` with `area` picked. `pick` is an area picked after the page drew, as the shell's Area pick
        does it: the choice moves, then `shell:area` fires. `counted` is each row the page handed the pick to count.
        `pages` is (watcher, page) presses on a group's pager; R.pages is the group's list after each (sd:16106). `doc` is
        Slack's, or the whole answer of several sources. R.marked is what a press on every Mark read drawn posted."""
        doc = doc if "sources" in doc else served(feeding(doc))
        script = (STAND_IN + MARKUP_JS + f"\nconst DOC = {json.dumps(doc)}; const CLICK = {json.dumps(click)}; let AREA = {json.dumps(area)}; const PICK = {json.dumps(pick)}; const FOLD = {json.dumps(fold)}; const PRESS = {json.dumps(press)}; const DAYS = {json.dumps(days)}; const PAGES = {json.dumps(pages)};\n" + r"""
window.shell = { list: (() => { const { html, plural } = window.markup, ICON = () => '';
""" + LIST_JS + r"""
  return list; })(), view: { inArea: row => !AREA || row.area === AREA, areaCounts: rows => { OUT.counted = rows.map(r => [r.watcher, r.area]); } }, read: spec => ({ load: async () => { try { OUT.adopted = spec.adopt(JSON.parse(JSON.stringify(DOC))); spec.draw(); } catch (e) { OUT.error = String(e) + ' ' + e.stack; } }, reread() {} }),
  post: async (p, b) => { OUT.posts.push([p, b]); return {}; }, briefHref: n => '/items/' + n, toast: m => OUT.toasts.push(m) };
""" + before + MESSAGES_JS + """
var R = {};
(async () => { try { (WIN_LISTENERS.DOMContentLoaded || []).forEach(f => f()); for (let i = 0; i < 50; i++) await null;
  R.sub = ELS.sub.textContent; R.digest = ELS.digest.html; R.digestHidden = ELS.digest.hidden; R.groups = ELS.groups.html; R.tools = ELS.tools.html;
  R.counted = OUT.counted; R.adopted = OUT.adopted;
  const press = data => ELS.groups.listeners.click[0]({ target: { closest: s => s === 'button[data-read]' ? { disabled: false, dataset: data } : null } });
  for (const m of ELS.groups.html.matchAll(/data-source="([^"]*)" data-read="([^"]*)" data-to="([^"]*)"/g)) await press({ source: m[1], read: m[2], to: m[3] });
  R.marked = OUT.posts.splice(0);
  if (PICK !== null) { OUT.counted = null; AREA = PICK; document.dispatchEvent(new CustomEvent('shell:area', { detail: { id: PICK } }));
    for (let i = 0; i < 50; i++) await null; R.picked = { sub: ELS.sub.textContent, groups: ELS.groups.html, counted: OUT.counted }; }
  R.folds = [];
  for (const all of FOLD) { ELS.tools.listeners.click[0]({ target: { closest: s => s === '[data-all]' ? { dataset: { all } } : null } }); R.folds.push(ELS.groups.html); }
  R.pages = [];
  for (const [watcher, page] of PAGES) { const box = Object.assign(El('box'), { dataset: { of: watcher.includes('/') ? watcher : `slack/${watcher}` } }), whole = ELS.groups.html;
    ELS.groups.listeners.click[0]({ currentTarget: ELS.groups, target: { closest: s => s === '.page-of' ? box : s.includes('[data-page]') ? { dataset: { page: String(page) } } : null } });
    R.pages.push(box.html); R.whole = ELS.groups.html === whole; }
  if (PRESS) ELS.tools.listeners.click[0]({ target: { closest: s => s === `[data-${PRESS}]` ? { dataset: {} } : null } });
  if (DAYS) ELS.tools.listeners.change[0]({ target: { value: DAYS, dataset: { pick: 'range' } } });
  if (PRESS || DAYS) R.filtered = { groups: ELS.groups.html, tools: ELS.tools.html, sub: ELS.sub.textContent };
  if (CLICK) { ELS.tools.listeners.click[0]({ target: { closest: () => ({ dataset: { mine: '1' } }) } });
    for (let i = 0; i < 50; i++) await null; R.after = ELS.groups.html; R.toolsAfter = ELS.tools.html; R.subAfter = ELS.sub.textContent;
    // A Mark read button the page drew before the filter went on, clicked after it.
    const stale = { disabled: false, dataset: { source: 'slack', read: 'proj-example-watch', to: String(CLICK) } };
    await ELS.groups.listeners.click[0]({ target: { closest: s => s === 'button[data-read]' ? stale : null } });
    for (let i = 0; i < 50; i++) await null; R.posts = OUT.posts.slice(); }
} catch (e) { OUT.error = String(e) + ' ' + e.stack; } })();
function run() { OUT.R = R; return JSON.stringify(OUT); }
""")
        result = subprocess.run([OSASCRIPT, "-l", "JavaScript", "-e", script], capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        out = json.loads(result.stdout)
        self.assertIsNone(out["error"])
        return out["R"]

    def test_a_group_shows_its_summary_then_threads_newest_first_with_replies_in_order(self):
        file_run(self.connection)
        out = self.run_page(messages.read(self.connection))
        self.assertEqual(out["sub"], "2 watchers · 4 new")
        groups = out["groups"]
        self.assertIn('data-watcher="proj-example-watch" open', groups)
        self.assertIn("The deploy question is open.", groups)
        # The thread with the newest reply first; its replies in the order they were sent.
        order = [groups.index(s) for s in ("Can we ship", "Yes, after the gate.", "Thanks — merci.", "Unrelated note")]
        self.assertEqual(order, sorted(order))
        self.assertIn("<b>You</b>", groups)
        self.assertIn("&lt;b&gt;today&lt;/b&gt;", groups)
        self.assertNotIn("javascript:", groups)
        self.assertIn('href="https://example.test/p11"', groups)
        mark = messages.read(self.connection)["watchers"][0]["mark"]
        self.assertIn(f'data-read="proj-example-watch" data-to="{mark}"', groups)
        self.assertEqual(groups.count('class="msg new"') + groups.count('class="msg own new"'), 4)
        self.assertIn("The watcher has kept no summary.", groups)

    def test_expand_all_opens_every_group_and_collapse_all_closes_each(self):
        """sd:16089: a group opens by itself only with a new message in it."""
        file_run(self.connection)
        out = self.run_page(messages.read(self.connection), fold=["open", "shut"])
        self.assertIn('data-all="open">Expand all</button>', out["tools"])
        self.assertIn('data-all="shut">Collapse all</button>', out["tools"])
        def opened(html):
            return re.findall(r'<details class="msg-group" data-watcher="[^"]*"( open)?>', html)
        self.assertEqual(opened(out["groups"]), [" open", ""])
        self.assertEqual([opened(html) for html in out["folds"]], [[" open", " open"], ["", ""]])

    def test_the_area_pick_shows_one_areas_watchers_and_counts_them_all(self):
        """Pack sd:15772: each group carries its area; the pick narrows the groups and the heading's counts."""
        file_run(self.connection)
        doc = messages.read(self.connection)
        doc["watchers"][0]["area"], doc["watchers"][1]["area"] = "personal", "demo"
        out = self.run_page(doc, area="demo")
        self.assertEqual(out["sub"], "1 watcher · 0 new")
        self.assertIn('data-watcher="proj-quiet-watch"', out["groups"])
        self.assertNotIn('data-watcher="proj-example-watch"', out["groups"])
        self.assertIn("No watcher of this area", self.run_page(doc, area="other")["groups"])
        self.assertEqual(self.run_page(doc)["sub"], "2 watchers · 4 new")

    def areas(self):
        """The fixture's two groups, one in each of two areas; `proj-example-watch` holds the four new messages."""
        file_run(self.connection)
        doc = messages.read(self.connection)
        doc["watchers"][0]["area"], doc["watchers"][1]["area"] = "personal", "demo"
        return doc

    def test_the_pick_counts_every_area_s_watchers_whichever_area_is_shown(self):
        """Pack sd:15772: the pick shows each area's count beside its name, so the page hands it every group, not the shown
        ones: a pick fed the shown groups would count 0 for each area but the one picked."""
        doc = self.areas()
        every = [["proj-example-watch", "personal"], ["proj-quiet-watch", "demo"]]
        for area in ("", "personal", "demo", "other"):
            with self.subTest(area=area):
                self.assertEqual(self.run_page(doc, area=area)["counted"], every)

    def test_an_area_picked_after_the_page_drew_redraws_the_groups_the_heading_and_the_counts(self):
        """Pack sd:15772: the page hears `shell:area` and draws again from the read it holds."""
        out = self.run_page(self.areas(), pick="demo")
        self.assertEqual(out["sub"], "2 watchers · 4 new")
        self.assertEqual(re.findall(r'data-watcher="([^"]*)"', out["groups"]), ["proj-example-watch", "proj-quiet-watch"])
        picked = out["picked"]
        self.assertEqual(picked["sub"], "1 watcher · 0 new")
        self.assertEqual(re.findall(r'data-watcher="([^"]*)"', picked["groups"]), ["proj-quiet-watch"])
        self.assertEqual(picked["counted"], [["proj-example-watch", "personal"], ["proj-quiet-watch", "demo"]])
        # And back to All areas: nothing of the first draw was lost.
        back = self.run_page(self.areas(), area="demo", pick="")["picked"]
        self.assertEqual(back["sub"], "2 watchers · 4 new")
        self.assertEqual(re.findall(r'data-watcher="([^"]*)"', back["groups"]), ["proj-example-watch", "proj-quiet-watch"])

    def test_an_area_with_no_watcher_says_so_names_where_a_plugin_lists_its_own_and_shows_no_group(self):
        """Pack sd:15772: an area none of whose watchers is listed is not a machine with no watch list: the text says which."""
        doc = self.areas()
        out = self.run_page(doc, area="other")
        self.assertEqual(out["sub"], "0 watchers · 0 new")
        self.assertNotIn("<details", out["groups"])
        self.assertIn('<p class="why">No watcher of this area is on a watch list. A plugin lists its own in its watchers key, '
                      'on <a href="/settings">Settings</a>.</p>', out["groups"])
        self.assertNotIn("No watcher is on the watch list.", out["groups"])
        # A machine with no watcher at all keeps its own text under any pick, and the heading does not count an area.
        doc["watchers"] = []
        none = self.run_page(doc, area="other")
        self.assertEqual(none["sub"], "No watchers listed")
        self.assertIn("No watcher is on the watch list.", none["groups"])
        self.assertNotIn("No watcher of this area", none["groups"])

    def test_the_heading_counts_the_mentions_of_the_picked_area_alone(self):
        """Pack sd:15772: with Mentions me on, the heading's mention count is the shown groups', as its new count is."""
        writes.set_setting(self.connection, messages.MENTIONS_KEY, "alex\n")
        doc = self.areas()
        self.assertEqual([len(group["mentioned"]) for group in doc["watchers"]], [2, 0], "alex wrote two of the four")
        self.assertIn("2 watchers · 4 new · 2 mention you", self.run_page(doc, click=1)["subAfter"])
        self.assertIn("1 watcher · 4 new · 2 mention you", self.run_page(doc, click=1, area="personal")["subAfter"])
        self.assertIn("1 watcher · 0 new · 0 mention you", self.run_page(doc, click=1, area="demo")["subAfter"])

    def test_each_group_counts_its_new_messages_and_none_at_zero(self):
        """sd:12066. The count of a group's new messages is a chip beside its name; a group at zero shows none."""
        file_run(self.connection)
        out = self.run_page(messages.read(self.connection))
        heads = re.findall(r"<summary>(.*?)</summary>", out["groups"], re.S)
        self.assertEqual(len(heads), 2, out["groups"])
        self.assertRegex(heads[0], r'^proj-example-watch <span class="count" title="4 new messages">4 new</span> ')
        self.assertNotIn('class="count"', heads[1])
        self.assertNotIn(" new", heads[1])

    def test_new_is_the_reads_flag_not_the_sent_time(self):
        """Review of build/sd-2560: a message filed after the mark, sent before it, drew as read."""
        file_run(self.connection)
        doc = messages.read(self.connection)
        group = doc["watchers"][0]
        messages.mark_read(self.connection, "proj-example-watch", group["mark"])
        messages.add(self.connection, {"watcher": "proj-example-watch", "messages": [
            {"id": "0.9", "text": "Sent early, filed late", "at": "2026-11-30T08:00:00Z", "author": "sam"}]})
        out = self.run_page(messages.read(self.connection))
        late = re.search(r'<div class="msg([^"]*)">\s*<span class="meta"><b>sam</b>[^<]*</span>\s*<p class="text">Sent early', out["groups"])
        self.assertEqual(late.group(1), " new")
        self.assertEqual(out["groups"].count(" new\""), 1)
        self.assertIn(f'data-to="{messages.read(self.connection)["watchers"][0]["mark"]}"', out["groups"])

    def test_no_watcher_listed_says_where_to_list_one(self):
        out = self.run_page(messages.read(self.connection))
        self.assertEqual(out["sub"], "No watchers listed")
        self.assertIn('href="/settings#f-dashboard.message_watchers"', out["groups"])

    def test_the_mentions_chip_shows_only_messages_that_name_the_operator(self):
        """sd:11997: one mentioning and one plain message; the chip on shows one row, off shows two."""
        writes.set_setting(self.connection, messages.WATCHERS_KEY, "proj-example-watch\n")
        writes.set_setting(self.connection, messages.MENTIONS_KEY, "@operator\n")
        messages.add(self.connection, {"watcher": "proj-example-watch", "messages": [
            {"id": "1.1", "text": "Can @operator look?", "at": "2026-11-30T17:00:00Z", "author": "alex"},
            {"id": "1.2", "text": "Plain text", "at": "2026-11-30T17:10:00Z", "author": "sam"}]})
        out = self.run_page(messages.read(self.connection), click=True)
        self.assertEqual(out["groups"].count('<div class="msg'), 2)
        self.assertIn('data-mine="1" aria-pressed="false"', out["tools"])
        self.assertEqual(out["after"].count('<div class="msg'), 1)
        self.assertIn("Can @operator look?", out["after"])
        self.assertNotIn("Plain text", out["after"])
        self.assertIn('aria-pressed="true"', out["toolsAfter"])
        self.assertIn("mention you", out["subAfter"])

    def test_mentions_me_lists_a_mention_past_the_page_and_marks_nothing_read(self):
        """Lane review of build/sd-2917: Mentions me filtered the first 300 unread rows, so a later mention was
        hidden. It now shows the read's `mentioned` list, and the view is read-only: Mark read would clear the
        plain messages it hides, so it is not drawn and a button drawn before the filter went on posts nothing."""
        writes.set_setting(self.connection, messages.WATCHERS_KEY, "proj-example-watch\n")
        writes.set_setting(self.connection, messages.MENTIONS_KEY, "@operator\n")
        plain = [{"id": f"1.{n:04d}", "text": f"plain {n}", "at": "2026-11-30T10:00:00Z"}
                 for n in range(messages.PAGE_LIMIT)]
        messages.add(self.connection, {"watcher": "proj-example-watch", "messages": plain + [
            {"id": "2.1", "text": "Late @operator ask", "at": "2026-11-30T11:00:00Z", "author": "alex"}]})
        doc = messages.read(self.connection)
        mark = doc["watchers"][0]["mark"]
        out = self.run_page(doc, click=mark)
        self.assertNotIn("Late @operator ask", out["groups"])
        self.assertIn("Late @operator ask", out["after"])
        self.assertEqual(out["after"].count('<div class="msg'), 1)
        self.assertNotIn("data-read=", out["after"])
        self.assertEqual(out["posts"], [])

    def test_mentions_me_says_when_the_read_looked_at_a_watchers_newest_messages_only(self):
        """sd:15861: the mention scan stops at the watcher's newest `SCAN_ROWS` rows; the group then says which it read."""
        writes.set_setting(self.connection, messages.WATCHERS_KEY, "proj-example-watch\nproj-other-watch\n")
        writes.set_setting(self.connection, messages.MENTIONS_KEY, "@operator\n")
        for watcher, texts in (("proj-example-watch", ["@operator old", "plain 1", "plain 2", "Late @operator ask"]),
                               ("proj-other-watch", ["plain 3", "plain 4", "plain 5", "plain 6"])):
            messages.add(self.connection, {"watcher": watcher, "messages": [
                {"id": f"1.{n}", "text": text, "at": "2026-11-30T10:00:00Z"} for n, text in enumerate(texts)]})
        with mock.patch.multiple(messages, SCAN_ROWS=3, SCAN_PAGE=2):
            doc = messages.read(self.connection)
        out = self.run_page(doc, click=True)
        heads = re.findall(r'<summary>.*?<span class="n">(.*?)</span></summary>', out["after"], re.S)
        self.assertEqual(heads, ["1 mention in its newest 3 messages", "0 mentions in its newest 3 messages"])
        self.assertIn("None of its newest 3 messages mentions you.", out["after"])
        self.assertNotIn("newest 3", out["groups"], "the unfiltered page reads no scan")
        # A watcher the scan read whole names no bound.
        out = self.run_page(messages.read(self.connection), click=True)
        self.assertEqual(re.findall(r'<summary>.*?<span class="n">(.*?)</span></summary>', out["after"], re.S), ["2 mentions", "0 mentions"])
        self.assertIn("No message here mentions you.", out["after"])

    def test_needs_me_shows_the_messages_that_wait_on_the_operator(self):
        """sd:16090: it needs no name list, since a reply in the operator's own thread counts too."""
        writes.set_setting(self.connection, messages.WATCHERS_KEY, "proj-example-watch\nproj-other-watch\n")
        messages.add(self.connection, {"watcher": "proj-example-watch", "messages": [
            {"id": "1.1", "text": "My question", "own": True, "at": "2026-11-30T17:00:00Z"},
            {"id": "1.2", "text": "An answer", "thread": "1.1", "author": "alex", "at": "2026-11-30T17:05:00Z"},
            {"id": "1.3", "text": "Plain text", "at": "2026-11-30T17:10:00Z", "author": "sam"}]})
        out = self.run_page(messages.read(self.connection), press="need")["filtered"]
        self.assertEqual(re.findall(r'<p class="text">([^<]*)', out["groups"]), ["An answer"])
        self.assertIn('data-need="1" aria-pressed="true"', out["tools"])
        self.assertIn("1 need you", out["sub"])
        self.assertNotIn("data-read=", out["groups"], "Mark read would clear what the filter hides")
        self.assertIn("No new message here waits for you.", out["groups"])
        self.assertEqual(re.findall(r'<details[^>]*?( open)?>', out["groups"]), [" open", ""])

    def test_range_shows_the_newest_message_behind_a_full_unread_page(self):
        """Review of sd:16090: Range filtered `messages`, which starts at the oldest unread row, so the last hour read empty."""
        writes.set_setting(self.connection, messages.WATCHERS_KEY, "proj-example-watch\n")
        def ago(**span):
            return (datetime.now(timezone.utc) - timedelta(**span)).isoformat()
        messages.add(self.connection, {"watcher": "proj-example-watch", "messages": [
            *({"id": f"1.{n}", "text": "plain", "at": ago(hours=2)} for n in range(messages.PAGE_LIMIT)),
            {"id": "2.1", "text": "just now", "at": ago(minutes=1)}]})
        doc = messages.read(self.connection)
        self.assertEqual(re.findall(r'<p class="text">([^<]*)', self.run_page(doc, days="1h")["filtered"]["groups"]), ["just now"])
        day = self.run_page(doc, days="24h")["filtered"]["groups"]
        self.assertIn("300 messages, the newest; older ones in this range are not shown", day)

    def test_range_says_older_ones_are_left_out_only_when_they_fall_inside_it(self):
        """Review of sd:16090: a full page inside the hour said so for a message two hours old."""
        writes.set_setting(self.connection, messages.WATCHERS_KEY, "proj-example-watch\n")
        def ago(**span):
            return (datetime.now(timezone.utc) - timedelta(**span)).isoformat()
        messages.add(self.connection, {"watcher": "proj-example-watch", "messages": [
            {"id": "1.0", "text": "older", "at": ago(hours=2)},
            *({"id": f"2.{n}", "text": "plain", "at": ago(minutes=5)} for n in range(messages.PAGE_LIMIT))]})
        doc = messages.read(self.connection)
        self.assertNotIn("not shown", self.run_page(doc, days="1h")["filtered"]["groups"])
        self.assertIn("not shown", self.run_page(doc, days="24h")["filtered"]["groups"])

    def test_needs_me_says_when_older_new_messages_were_not_read(self):
        """Review of sd:16090: a scan that stopped short read as nothing waiting."""
        writes.set_setting(self.connection, messages.WATCHERS_KEY, "proj-example-watch\n")
        writes.set_setting(self.connection, messages.MENTIONS_KEY, "@operator\n")
        messages.add(self.connection, {"watcher": "proj-example-watch", "messages": [
            {"id": str(n), "text": "@operator look?" if n in (0, 5) else "plain", "at": f"2026-11-30T17:{n:02d}:00Z"} for n in range(6)]})
        for rows, said in ((1, "1 message, older new ones not checked"), (6, "2 messages</span>")):
            with mock.patch.object(messages, "SCAN_ROWS", rows):
                self.assertIn(said, self.run_page(messages.read(self.connection), press="need")["filtered"]["groups"])
        messages.add(self.connection, {"watcher": "proj-example-watch", "messages": [
            {"id": "9", "text": "plain", "at": "2026-11-30T18:00:00Z"}]})
        with mock.patch.object(messages, "SCAN_ROWS", 1):
            self.assertIn("None of the newest new messages waits for you; older ones were not checked.",
                          self.run_page(messages.read(self.connection), press="need")["filtered"]["groups"])

    def test_range_shows_the_messages_sent_inside_it(self):
        writes.set_setting(self.connection, messages.WATCHERS_KEY, "proj-example-watch\n")
        def ago(**span):
            return (datetime.now(timezone.utc) - timedelta(**span)).isoformat()
        messages.add(self.connection, {"watcher": "proj-example-watch", "messages": [
            {"id": "1.1", "text": "minutes", "at": ago(minutes=20)}, {"id": "1.2", "text": "hours", "at": ago(hours=5)},
            {"id": "1.3", "text": "days", "at": ago(days=3)}, {"id": "1.4", "text": "weeks", "at": ago(days=20)}]})
        doc = messages.read(self.connection)
        for days, texts in (("1h", ["minutes"]), ("24h", ["minutes", "hours"]), ("7d", ["minutes", "hours", "days"])):
            out = self.run_page(doc, days=days)["filtered"]
            self.assertEqual(re.findall(r'<p class="text">([^<]*)', out["groups"]), texts)
            self.assertIn(f'<option value="{days}" selected>', out["tools"])
            self.assertNotIn("data-read=", out["groups"])

    def test_a_long_group_pages_its_threads_with_each_reply_under_its_first_message(self):
        """sd:16106: 30 threads, 25 on the first page; a page press redraws that group's list alone, so no fold moves."""
        writes.set_setting(self.connection, messages.WATCHERS_KEY, "proj-example-watch\nproj-quiet-watch\n")
        first = datetime.now(timezone.utc) - timedelta(hours=2)
        def at(minutes):
            return (first + timedelta(minutes=minutes)).isoformat()
        messages.add(self.connection, {"watcher": "proj-example-watch", "messages": [
            *({"id": f"{n}.0", "text": f"thread {n}", "at": at(n)} for n in range(30)),
            {"id": "0.1", "thread": "0.0", "text": "late reply", "at": at(1.5)}]})
        messages.add(self.connection, {"watcher": "proj-quiet-watch", "messages": [{"id": "9.9", "text": "alone", "at": at(0)}]})
        doc = messages.read(self.connection)
        out = self.run_page(doc, pages=[["proj-example-watch", 2], ["proj-example-watch", 9]], days="7d")
        busy, quiet = out["groups"].split('data-watcher="proj-quiet-watch" open')
        self.assertEqual(re.findall(r'<p class="text">thread (\d+)', busy), [str(n) for n in range(29, 4, -1)])
        self.assertIn("31 messages in 30 threads", busy)
        self.assertIn('aria-label="Pages of threads"', busy)
        self.assertIn('<span class="range">1–25 of 30</span>', busy)
        self.assertNotIn("list-pager", quiet)
        self.assertIn(">Mark read on every page</button>", busy)
        self.assertIn(">Mark read</button>", quiet)
        self.assertEqual(re.findall(r'<p class="text">([^<]*)', out["pages"][0]), ["thread 4", "thread 3", "thread 2", "thread 0", "late reply", "thread 1"])
        self.assertEqual(out["pages"][1], out["pages"][0], "a page past the last is the last")
        self.assertTrue(out["whole"], "a page press redrew the other groups")
        # A watcher named as an Object member pages as any other (review of sd:15783).
        named = self.run_page(json.loads(json.dumps(doc).replace("proj-example-watch", "constructor")), pages=[["constructor", 2]], days="7d")
        self.assertIn('<span class="range">1–25 of 30</span>', named["groups"])
        self.assertIn("thread 4", named["pages"][0])
        # A filter starts each group at its first page again.
        self.assertIn('<span class="range">1–25 of 30</span>', out["filtered"]["groups"])

    def test_with_no_names_listed_the_chip_says_where_to_list_them(self):
        file_run(self.connection)
        out = self.run_page(messages.read(self.connection))
        self.assertNotIn("data-mine", out["tools"])
        self.assertIn('href="/settings#f-dashboard.operator_mentions"', out["tools"])

    def test_the_digest_links_its_brief_and_shows_nothing_without_one(self):
        """sd:13441: one line under the heading links the newest digest, marked new while unread."""
        doc = messages.read(self.connection)
        out = self.run_page({**doc, "digest": {"item": 42, "date": "2026-11-29", "new": True}})
        self.assertFalse(out["digestHidden"])
        self.assertIn('<a href="/items/42">Slack digest 2026-11-29</a>', out["digest"])
        self.assertIn('class="count"', out["digest"])
        # sd:16354: with the Briefs plugin off nothing marks a brief read, so the mark could never clear.
        out = self.run_page({**doc, "digest": {"item": 42, "date": "2026-11-29", "new": True}}, before="window.SHELL_PAGES = { Messages: '/messages' };")
        self.assertIn("Slack digest 2026-11-29", out["digest"])
        self.assertNotIn('class="count"', out["digest"])
        out = self.run_page({**doc, "digest": {"item": 42, "date": "2026-11-29", "new": False}})
        self.assertNotIn('class="count"', out["digest"])
        out = self.run_page({**doc, "digest": None})
        self.assertTrue(out["digestHidden"])
        self.assertNotIn("/items/", out["digest"] or "")

    def test_mark_read_posts_to_the_source_of_its_group(self):
        """sd:15850: two sources may list one watcher name; each group pages and marks by itself."""
        file_run(self.connection)
        doc = messages.read(self.connection)
        mark = doc["watchers"][0]["mark"]
        out = self.run_page(served(feeding(doc), feeding({"watchers": [{**doc["watchers"][0], "mark": 7}]}, "Pond", "pond")))
        self.assertEqual(out["marked"], [["/api/slack/read", {"watcher": "proj-example-watch", "to": mark}],
                                         ["/api/pond/read", {"watcher": "proj-example-watch", "to": 7}]])
        self.assertEqual(re.findall(r'data-of="([^"]*)"', out["groups"]), ["slack/proj-example-watch", "pond/proj-example-watch"])
        self.assertEqual(out["sub"], "3 watchers · 8 new")

    def test_with_no_source_the_page_leaves_the_words_to_the_read_state(self):
        """sd:15850: the shell's reader draws the document's own state, so the page hands it none and asks for no watch list."""
        out = self.run_page({"watchers": [], "sources": [], "state": "unset", "reason": "Nothing feeds Messages."})
        self.assertNotIn("state", out["adopted"])
        self.assertEqual((out["sub"], out["groups"], out["tools"], out["digestHidden"]), ("No messages to show", "", "", True))
