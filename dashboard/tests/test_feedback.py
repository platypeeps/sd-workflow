"""Feedback about a page, filed as a private item with a snapshot of the page (sd:15969).

The item is filed first and the snapshot stored after it, so each way the snapshot can fail leaves the item. The snapshot is
a page's own markup, so its GET must carry the policy that keeps it from running anything.
"""

from __future__ import annotations

import itertools
import json
import os
import random
import re
import sqlite3
import stat
import unittest
from pathlib import Path
from unittest.mock import patch

from sd_dashboard import feedback, v2
from sd_dashboard.v2 import plugins
from sd_db import upsert_repo, workflow
from test_v2_shell_shared import CAPTURE, run_js
from test_v2_tasks import SHELL_JS, TASK_DETAILS_JS
from test_workflow_actions import BrowserSession

CORE = str(Path(v2.__file__).resolve().parents[3])
PAGE = "<!doctype html><html><head><style>b { color: red }</style></head><body><b>Zoë’s row</b></body></html>"
SENT = {"page": "Tasks", "text": "The filter forgets its area.\nI expected it to stay.", "address": "/tasks?area=home#view=list",
        "window": "1440 × 900", "scroll": "0, 320", "agent": "Example/1.0"}

FEEDBACK_JS = re.search(r"^  // feedback:start\n(.*?)^  // feedback:end$", SHELL_JS, re.S | re.M)
#: A page small enough to read, over the few DOM calls the block makes: markup parses to a tree and prints back from it.
DOM = r"""
const VOID = /^(input|meta|link)$/, plain = s => s.replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&quot;/g, '"').replace(/&#39;/g, "'").replace(/&amp;/g, '&');
const esc = s => s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;'), quoted = s => esc(s).replace(/"/g, '&quot;');
class Leaf {
  constructor(nodeType, textContent) { Object.assign(this, { nodeType, textContent, parent: null }); }
  cloneNode() { return new Leaf(this.nodeType, this.textContent); } remove() { this.parent.childNodes = this.parent.childNodes.filter(k => k !== this); }
  print() { return this.nodeType === 8 ? `<!--${this.textContent}-->` : esc(this.textContent); }
}
class Tag {
  constructor(tag) { Object.assign(this, { nodeType: 1, tag, attrs: {}, childNodes: [], on: {}, parent: null }); if (tag === 'input') Object.assign(this, { value: '', checked: false }); }
  get type() { return this.attrs.type || ''; } get id() { return this.attrs.id; } get open() { return 'open' in this.attrs; } set className(v) { this.attrs.class = v; }
  get multiple() { return 'multiple' in this.attrs; } get size() { return +(this.attrs.size || 0); } get selectedOptions() { return this.querySelectorAll('option').filter(o => o.selected); }
  get children() { return this.childNodes.filter(k => k.tag); } get attributes() { return Object.keys(this.attrs).map(name => ({ name })); }
  get textContent() { return this.childNodes.filter(k => k.nodeType !== 8).map(k => k.textContent).join(''); } set textContent(v) { this.childNodes = []; if (v) this.append(new Leaf(3, v)); }
  setAttribute(k, v) { this.attrs[k] = String(v); } removeAttribute(k) { delete this.attrs[k]; }
  toggleAttribute(k, on) { on ? this.attrs[k] = '' : delete this.attrs[k]; }
  addEventListener(t, f) { (this.on[t] ||= []).push(f); } fire(t) { (this.on[t] || []).forEach(f => f({ target: this })); }
  append(...n) { for (const k of n) for (const one of k.tag === '#' ? k.childNodes : [k]) { one.parent = this; this.childNodes.push(one); } }
  replaceChildren(...n) { this.childNodes = []; this.append(...n); } remove() { this.parent.childNodes = this.parent.childNodes.filter(k => k !== this); }
  set innerHTML(v) { this.content = parse(v); }
  cloneNode(deep) { const c = new Tag(this.tag); c.attrs = { ...this.attrs }; if (deep) c.append(...this.childNodes.map(k => k.cloneNode(true))); return c; }
  matches(sel) { return sel.split(/,\s*/).some(one => { const [, tag, id] = one.match(/^([a-z][a-z0-9]*)?(?:#([\w-]+))?/);
    return (!tag || tag === this.tag) && (!id || id === this.attrs.id) && [...one.matchAll(/\[([\w-]+)(?:="([^"]*)")?\]/g)].every(([, k, v]) => k in this.attrs && (v === undefined || this.attrs[k] === v)); }); }
  querySelectorAll(sel) { return this.children.flatMap(k => [...(k.matches(sel) ? [k] : []), ...k.querySelectorAll(sel)]); }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  print() { return `<${this.tag}${Object.entries(this.attrs).map(([k, v]) => ` ${k}="${quoted(v)}"`).join('')}>${VOID.test(this.tag) ? '' : `${this.childNodes.map(k => k.print()).join('')}</${this.tag}>`}`; }
}
class XMLSerializer { serializeToString(e) { return e.print(); } }
// A browser's own answers: `display` is the element's own, so a shown child of a closed dialog says block; `visibility` is inherited.
const getComputedStyle = e => ({ display: /^(script|style|link|template)$/.test(e.tag) || (e.tag === 'dialog' && !e.open) || 'hidden' in e.attrs || e.attrs.class === 'gone' ? 'none' : 'block',
  visibility: e.attrs.class === 'blind' ? 'hidden' : e.attrs.class === 'lit' || !e.parent ? 'visible' : getComputedStyle(e.parent).visibility });
function parse(text) {
  const top = new Tag('#'), open = [top];
  for (const [, said, end, tag, attrs, words] of text.matchAll(/<!--(.*?)-->|<(\/?)([a-z][\w-]*)((?:\s+[\w-]+(?:="[^"]*")?)*)\s*\/?>|([^<]+)/g)) {
    if (said !== undefined) open[0].append(new Leaf(8, said));
    else if (words !== undefined) open[0].append(new Leaf(3, plain(words)));
    else if (end) open.shift();
    else { const e = new Tag(tag);
      for (const [, k, v] of attrs.matchAll(/([\w-]+)(?:="([^"]*)")?/g)) e.attrs[k] = plain(v || '');
      if (tag === 'input') { e.checked = 'checked' in e.attrs; e.value = e.attrs.value || ''; }
      if (tag === 'option') e.selected = 'selected' in e.attrs;
      open[0].append(e); if (!VOID.test(tag)) open.unshift(e); }
  }
  return top;
}
const root = parse(`<html data-theme="dark"><head><meta charset="utf-8"><meta name="sd-csrf" content="${'c'.repeat(64)}"><link rel="stylesheet" href="/ui/shell.css"><script src="/ui/shell.js"></script></head>
<body data-page="Tasks"><button id="open-feedback">Feedback</button><p>Zoë’s row</p><input id="q" type="search"><input id="secret" type="password" value="hush"><input id="all" type="checkbox">
<textarea id="note"></textarea><select id="pick"><option selected>One</option><option>Two</option></select><select id="many" multiple><option>Red</option><option>Blue</option></select><template><script>two()</script></template><script>one()</script></body></html>`).childNodes[0];
const body = root.querySelector('body'), rail = body, OPEN = [], TOASTS = [], at = id => root.querySelector(`#${id}`);
body.dataset = { page: 'Tasks' };
root.querySelector('#q').value = 'late & "due"'; at('secret').value = 'hunter2'; at('all').checked = true; at('note').value = 'half typed';
root.querySelectorAll('option').forEach((o, i) => { o.selected = i % 2 === 1; });
root.querySelector('meta[name="sd-csrf"]').content = 'c'.repeat(64);
document = { title: 'Tasks · system', documentElement: root, body, createElement: tag => new Tag(tag), querySelector: sel => root.querySelector(sel),
  styleSheets: [{ cssRules: [{ cssText: 'b { color: red; }' }], media: { mediaText: '' } }, { cssRules: [{ cssText: 'i { color: blue; }' }], media: { mediaText: 'print' } },
    { get cssRules() { throw new Error('SecurityError'); } }] };
var scrollX = 0, scrollY = 320.4, innerHeight = 900, navigator = { userAgent: 'Example/1.0' }, console = { error() {} };
Object.assign(location, { pathname: '/tasks', search: '?area=home', hash: '#view=list' });
const { put } = window.markup, trap = () => {}, modal = (d, first) => { OPEN.push([d, first.id]); }, toast = m => TOASTS.push(m), CLOSE_X = '';
const flush = async () => { for (let i = 0; i < 20; i++) await null; };
const press = async (value, text) => { const d = OPEN.at(-1)[0], t = d.querySelector('#fb-in'); if (text !== undefined) { t.value = text; t.fire('input'); } d.returnValue = value; d.onclose(); await flush(); };
let FEEDBACK = 'https://example.test/issues/new?body=Tasks';
ANSWER = () => [201, { item: { id: 7 }, message: 'Filed sd:7 with a snapshot of the page' }];
"""


class TheDialog(unittest.TestCase):
    def run_block(self, body, before=""):
        assert FEEDBACK_JS, "shell.js has no feedback:start block"
        assert CAPTURE, "shell.js has no capture:start block"
        return run_js(DOM + CAPTURE.group(1) + before + FEEDBACK_JS.group(1) + "\nconst dlg = () => OPEN.at(-1)[0];\n" + body)

    def test_feedback_opens_the_dialog_with_the_snapshot_picked(self):
        out = self.run_block("""at('open-feedback').fire('click');
  R.opened = [OPEN.length, OPEN[0][1]]; R.title = dlg().querySelector('h2').textContent; R.box = dlg().querySelector('#fb-snap').checked;
  R.names = [dlg().querySelector('[for="fb-in"]').textContent, dlg().querySelector('label[class="cap-pick"]').textContent.trim()];
  const yes = dlg().querySelector('[value="yes"]'), text = dlg().querySelector('#fb-in'); R.off = [yes.disabled];
  text.value = '  '; text.fire('input'); R.off.push(yes.disabled); text.value = 'x'; text.fire('input'); R.off.push(yes.disabled);
  R.yes = yes.textContent; R.link = dlg().querySelector('#fb-public').attrs; R.posts = OUT.posts.length;""")
        self.assertEqual((out["opened"], out["title"], out["box"], out["yes"], out["posts"]), ([1, "fb-in"], "Feedback on Tasks", True, "File feedback", 0))
        self.assertEqual(out["names"], ["What happened, and what you expected", "Include a snapshot of this page"])
        self.assertEqual(out["off"], [True, True, False], "File feedback is off until there is text")
        self.assertEqual((out["link"]["href"], out["link"]["rel"]), ("https://example.test/issues/new?body=Tasks", "noopener noreferrer"))

    def test_no_public_link_where_the_repository_has_no_forge_address(self):
        self.assertIsNone(self.run_block("openFeedback(); R.link = dlg().querySelector('#fb-public');", before="FEEDBACK = '';\n")["link"])

    def test_file_feedback_posts_the_page_and_a_snapshot_that_holds_no_script_and_not_the_dialog(self):
        out = self.run_block("openFeedback(); await press('yes', 'It broke'); R.posts = OUT.posts; R.toasts = TOASTS;")
        ((path, sent, token),) = out["posts"]
        self.assertEqual((path, token, out["toasts"]), ("/api/feedback", 64, ["Filed sd:7 with a snapshot of the page"]))
        copy = sent.pop("snapshot")
        self.assertEqual(sent, {"text": "It broke", "page": "Tasks", "address": "/tasks?area=home#view=list", "window": "1440 × 900", "scroll": "0, 320",
                                "agent": "Example/1.0"})
        self.assertTrue(copy.startswith('<!DOCTYPE HTML>\n<html data-theme="dark">'), copy[:60])
        self.assertIn("Zoë’s row", copy)
        for gone in ("<script", "<template", "<dialog", "fb-in", "<link", "sd-csrf", "c" * 64, "hush", "hunter2"):
            self.assertNotIn(gone, copy)
        self.assertIn("<style>b { color: red; }\n@media print {\ni { color: blue; }\n}\n</style><title>Tasks · system</title></head>", copy)
        self.assertIn('value="late &amp; &quot;due&quot;"', copy, "a typed value is not in the copy")
        self.assertIn('id="all" type="checkbox" checked=""', copy)
        self.assertIn("half typed</textarea>", copy)
        self.assertIn('<select id="pick"><option>Two</option></select>', copy, "a dropdown shows its pick alone")
        self.assertIn('<option>Red</option><option selected="">Blue</option>', copy)

    def copy_of(self, markup, typed="", then=""):
        """The copy of a page whose body holds `markup`; `typed` types into it first."""
        return self.run_block(f"body.append(...parse({json.dumps(markup)}).childNodes); {typed} openFeedback(); {then} R.copy = pageSnapshot();")["copy"]

    def test_a_cancelled_capture_and_a_closed_dialog_leave_the_copy_with_what_was_typed_in_them(self):
        """Lead review: a draft typed into Capture and cancelled was in the stored file."""
        copy = self.copy_of('<dialog><input id="cap-in"></dialog><dialog class="palette confirm"><p>Close sd:12?</p><textarea id="why"></textarea></dialog>'
                            '<dialog open><input id="live"></dialog>',
                            "at('cap-in').value = 'discarded-draft'; at('why').value = 'private reason'; at('live').value = 'in view';")
        for gone in ("cap-in", "discarded-draft", "Close sd:12?", "private reason"):
            self.assertNotIn(gone, copy)
        self.assertIn('value="in view"', copy)

    def test_a_field_is_copied_with_its_value_only_where_it_shows_and_a_password_never(self):
        copy = self.copy_of('<section hidden><h2>Quiet panel</h2><input id="quiet"></section><div class="gone"><input id="gone"></div>'
                            '<aside class="blind"><p>Drawer</p><input id="drawer" title="drawer hint"></aside><details><summary>More</summary>loose words<input id="folded"></details>'
                            '<!-- a remark --><input id="token" type="password"><input id="carried" type="hidden" hidden value="carried value"><input id="filter">',
                            "['quiet', 'gone', 'drawer', 'folded', 'token'].forEach(id => { at(id).value = `typed-${id}`; }); at('filter').value = 'home area';")
        for gone in ("Quiet panel", "Drawer", "drawer hint", "loose words", "typed-", "a remark", "carried value"):
            self.assertNotIn(gone, copy)
        self.assertIn('<input id="filter" value="home area">', copy)
        self.assertIn("<summary>More</summary>", copy)
        self.assertIn('<input id="token" type="password">', copy, "the field shows; its value does not")

    def test_no_text_or_value_of_a_hidden_node_is_in_the_copy(self):
        """Every nesting of three, from a table of wrappers: `shows` is None where the wrapper changes nothing."""
        table = {"<div>": None, "<dialog open>": None, "<details open>": None, "<dialog>": "none", "<div hidden>": "none", '<div class="gone">': "none",
                 "<details>": "none", '<div class="blind">': "blind", '<div class="lit">': "lit"}
        markup, shown, hidden = [], [], []
        for n, path in enumerate(itertools.product(table, repeat=3)):
            leaf = f'<p title="hint-{n}.">text-{n}.</p><input value="old-{n}." id="f{n}">'
            markup.append("".join(path) + leaf + "".join(f"</{re.match('<([a-z]+)', tag)[1]}>" for tag in reversed(path)))  # type: ignore[index]
            says = [table[tag] for tag in path]
            sight = [one for one in says if one in ("blind", "lit")]
            (hidden if "none" in says or sight[-1:] == ["blind"] else shown).append(n)
        copy = self.copy_of("".join(markup), "body.querySelectorAll('input').forEach(f => { if (/^f\\d/.test(f.id)) f.value = `typed-${f.id.slice(1)}.`; });")
        self.assertGreater(min(len(shown), len(hidden)), 50)
        self.assertEqual([n for n in hidden if any(f"{word}-{n}." in copy for word in ("text", "typed", "old", "hint"))], [])
        self.assertEqual([n for n in shown if not (f">text-{n}.<" in copy and f'value="typed-{n}."' in copy)], [])

    def test_feedback_files_through_the_hook_a_capture_files_through(self):
        out = self.run_block("""window.SHELL_CAPTURE = async o => { const said = await fileCapture(o); R.after = OUT.posts.length; return said; };
  openFeedback(); await press('yes', 'It broke'); R.toasts = TOASTS;""")
        self.assertEqual((out.get("after"), out["toasts"]), (1, ["Filed sd:7 with a snapshot of the page"]))

    def test_feedback_that_filed_never_opens_again_though_the_pages_hook_fails_or_hangs(self):
        """Fix verification of sd:15969: a hook that failed after the 201 opened the filled form over a filed item."""
        for then in ("throw new TypeError('null is not an object')", "return new Promise(() => {})"):
            with self.subTest(then):
                out = self.run_block(f"window.SHELL_CAPTURE = async o => {{ await fileCapture(o); {then}; }};\n"
                                     "openFeedback(); await press('yes', 'It broke'); R.seen = [OUT.posts.length, OPEN.length, TOASTS];")
                self.assertEqual(out["seen"], [1, 1, ["Filed sd:7 with a snapshot of the page"]])

    def test_unchecked_posts_no_snapshot_and_cancel_posts_nothing(self):
        out = self.run_block("""openFeedback(); dlg().querySelector('#fb-snap').checked = false; await press('yes', 'It broke');
  openFeedback(); await press('no', 'Typed'); openFeedback(); await press('', 'Typed'); R.posts = OUT.posts;""")
        self.assertEqual([sorted(sent) for _, sent, _ in out["posts"]], [["address", "agent", "page", "scroll", "text", "window"]])

    def test_a_page_that_cannot_be_copied_or_is_too_large_still_files_its_text(self):
        out = self.run_block("""root.cloneNode = () => { throw new Error('no'); }; openFeedback(); await press('yes', 'One');
  delete root.cloneNode; at('note').value = 'x'.repeat(FB_CAP); openFeedback(); await press('yes', 'Two');
  R.sent = OUT.posts.map(p => [p[1].text, p[1].snapshot.length]);""")
        self.assertEqual(out["sent"], [["One", 0], ["Two", feedback.SNAPSHOT_BYTES + 1]])

    def test_a_refusal_opens_again_with_the_text_the_pick_and_the_page_as_it_was(self):
        out = self.run_block("""ANSWER = () => [403, { error: 'Open the dashboard again.' }];
  openFeedback(); dlg().querySelector('#fb-snap').checked = false; await press('yes', 'It broke\\nbadly'); body.dataset.page = 'Health';
  const kept = () => [dlg().querySelector('#fb-in').value, dlg().querySelector('#fb-snap').checked, dlg().querySelector('h2').textContent, dlg().querySelector('[role="alert"]').textContent];
  R.refused = kept(); ANSWER = () => { throw new TypeError('Load failed'); }; dlg().querySelector('#fb-snap').checked = true; await press('yes'); R.lost = kept(); R.toasts = TOASTS;""")
        self.assertEqual(out["refused"], ["It broke\nbadly", False, "Feedback on Tasks", "Not filed: Open the dashboard again."])
        self.assertEqual(out["lost"], ["It broke\nbadly", True, "Feedback on Tasks", "Not known if it filed: Load failed. Look in Tasks before you capture it again."])
        self.assertEqual(out["toasts"], [])

    def test_the_page_and_the_server_hold_the_same_limits(self):
        self.assertIn("const FB_CAP = 2 * 1024 * 1024;", SHELL_JS)
        self.assertEqual(feedback.SNAPSHOT_BYTES, 2 * 1024 * 1024)
        self.assertIn(f'maxlength="{feedback.TEXT_CHARS}"', SHELL_JS)


class TheSnapshotSection(unittest.TestCase):
    def section(self, held):
        block = re.search(r"^    function snapshot\(s\) \{\n.*?^    \}$", TASK_DETAILS_JS, re.S | re.M)
        assert block, "task-details.js draws no snapshot"
        return run_js("const src = () => '';\n" + block.group(0) + f"\nR.out = String(snapshot({json.dumps(held)}).text ?? '');")["out"]

    def test_a_kept_snapshot_shows_in_a_frame_that_runs_nothing(self):
        out = self.section({"href": "/api/feedback/7", "host": "spare", "here": True})
        self.assertRegex(out, r'<iframe class="snapshot" src="/api/feedback/7" sandbox title="Snapshot of the page"')
        self.assertIn('<a class="ext" href="/api/feedback/7" target="_blank" rel="noopener noreferrer">Open the snapshot</a>', out)

    def test_another_host_and_a_lost_file_each_say_so_and_none_shows_nothing(self):
        away = self.section({"href": None, "host": "spare", "here": False})
        self.assertIn("The snapshot is on spare: open this item on that machine&#39;s dashboard.", away)
        self.assertIn("The snapshot file is no longer on this machine.", self.section({"href": None, "host": "spare", "here": True}))
        self.assertNotIn("<iframe", away)
        self.assertEqual(self.section(None), "")
        self.assertIn("${snapshot(d.snapshot)}", TASK_DETAILS_JS)


class TheFeedback(BrowserSession):
    def setUp(self):
        super().setUp()
        upsert_repo(self.connection, CORE)
        self.connection.commit()

    def file(self, **values):
        status, _, answer = self.post("/api/feedback", {**SENT, **values})
        return status, answer

    def stored(self):
        folder = feedback.state_dir()
        return sorted(folder.iterdir()) if folder.is_dir() else []

    def notes(self, item):
        return [note["body"] for note in workflow.item_state(self.connection, item)["notes"] if note["kind"] == "comment"]

    def view(self, item, cookie=True):
        return self.request(f"/api/feedback/{item}", headers={"Cookie": self.cookie} if cookie else {})

    def test_a_feedback_files_one_item_its_note_and_its_snapshot(self):
        status, answer = self.file(snapshot=PAGE)
        self.assertEqual(status, 201)
        item = answer["item"]["id"]
        self.assertEqual(answer["message"], f"Filed sd:{item} with a snapshot of the page")
        held = workflow.item_state(self.connection, item)["item"]
        self.assertEqual((held["kind"], held["status"], held["title"]), ("task", "planning", "Feedback on Tasks: The filter forgets its area."))
        self.assertEqual(json.loads(held["body"])["text"], SENT["text"])
        first, second = self.notes(item)
        for said in ("Page: Tasks", "Address: /tasks?area=home#view=list", "Window: 1440 × 900", "Scroll: 0, 320", "Browser: Example/1.0"):
            self.assertIn(said, first)
        (kept,) = self.stored()
        self.assertIn(kept.name, second)
        self.assertIn(f"on host {feedback.this_host()}", second)
        self.assertEqual(kept.read_text(encoding="utf-8"), PAGE)
        self.assertEqual((stat.S_IMODE(kept.stat().st_mode), stat.S_IMODE(kept.parent.stat().st_mode)), (0o600, 0o700))
        self.assertTrue(kept.is_relative_to(os.environ["XDG_STATE_HOME"]), "a snapshot shows private rows: never in a checkout")
        self.assertFalse(kept.is_relative_to(CORE))

    def test_a_feedback_without_a_snapshot_stores_none_and_says_so(self):
        status, answer = self.file()
        self.assertEqual((status, answer["message"]), (201, f"Filed sd:{answer['item']['id']}"))
        self.assertEqual((len(self.notes(answer["item"]["id"])), self.stored()), (1, []))
        self.assertEqual(self.view(answer["item"]["id"])[0], 404)

    def test_no_session_files_nothing_and_reads_nothing(self):
        item = self.file(snapshot=PAGE)[1]["item"]["id"]
        before = self.snapshot()
        for headers in ({"Cookie": ""}, {"X-SD-CSRF": "0" * 64}, {"Origin": "https://example.test"}):
            with self.subTest(headers=headers):
                self.assertEqual(self.post("/api/feedback", {**SENT, "snapshot": PAGE}, **headers)[0], 403)
        self.assertEqual(self.snapshot(), before)
        status, _, body = self.view(item, cookie=False)
        self.assertEqual(status, 403)
        self.assertNotIn("Zoë", body)

    def test_the_cap_passes_and_one_byte_over_files_the_item_alone(self):
        status, answer = self.file(snapshot="x" * feedback.SNAPSHOT_BYTES)
        self.assertEqual((status, answer["message"].endswith("with a snapshot of the page")), (201, True), answer["message"])
        self.assertEqual([path.stat().st_size for path in self.stored()], [2 * 1024 * 1024])
        # Two bytes in UTF-8 and one character: the cap counts bytes.
        for over in ("x" * (feedback.SNAPSHOT_BYTES + 1), "x" * (feedback.SNAPSHOT_BYTES - 1) + "é"):
            status, answer = self.file(snapshot=over)
            item = answer["item"]["id"]
            self.assertEqual((status, answer["message"]), (201, f"Filed sd:{item}; the snapshot was not saved: it is over the 2 MB limit"))
            self.assertEqual(self.notes(item)[1], "Snapshot not saved: it is over the 2 MB limit")
        self.assertEqual(len(self.stored()), 1)

    def test_the_largest_body_the_page_can_send_is_read(self):
        """The page cuts a larger copy to one character over the cap, so the server is the one that refuses it; JSON may
        write each of those characters as six bytes. A body the server would not read would lose the text."""
        status, answer = self.file(snapshot="\x01" * (feedback.SNAPSHOT_BYTES + 1))
        self.assertEqual((status, "over the 2 MB limit" in answer["message"]), (201, True), answer)
        status, _, answer = self.post("/api/items", {"title": "x" * 70000})
        self.assertEqual((status, answer["error"]), (400, "A bounded request body is required."), "another route's bound moved")

    def test_a_snapshot_that_is_no_utf8_text_files_the_item_alone(self):
        for bad, why in (("a\ud800b", "it is not UTF-8 text"), ("", "the page sent an empty one"), (7, "the page sent an empty one"),
                         (None, "the page sent an empty one"), ({"path": "/etc"}, "the page sent an empty one")):
            with self.subTest(bad=repr(bad)):
                status, answer = self.file(snapshot=bad)
                self.assertEqual((status, answer["message"]), (201, f"Filed sd:{answer['item']['id']}; the snapshot was not saved: {why}"))
        self.assertEqual(self.stored(), [])

    def test_a_disk_that_refuses_the_file_leaves_the_item(self):
        with patch.object(feedback.os, "replace", side_effect=OSError(28, "No space left on device")):
            status, answer = self.file(snapshot=PAGE)
        item = answer["item"]["id"]
        self.assertEqual(status, 201)
        self.assertIn(f"Filed sd:{item}; the snapshot was not saved: ", answer["message"])
        self.assertIn("No space left on device", self.notes(item)[1])
        self.assertEqual(self.stored(), [], "a part file was left behind")

    def test_a_stop_between_the_file_and_its_note_shows_no_snapshot(self):
        """The note is what names the file, so a file with no note is not the item's; the item and its text stand."""
        real, calls = workflow.add_item_note, []

        def stopped(connection, item, **values):
            calls.append(values["body"])
            if len(calls) > 1:
                raise sqlite3.OperationalError("database is locked")
            return real(connection, item, **values)

        with patch.object(workflow, "add_item_note", stopped):
            status, answer = self.file(snapshot=PAGE)
        self.assertEqual((status, answer["message"]), (201, f"Filed sd:{answer['item']['id']}; the snapshot was not saved: database is locked"))
        self.assertEqual((self.stored(), self.view(answer["item"]["id"])[0]), ([], 404))

    def test_a_process_that_stops_between_two_steps_leaves_the_item_and_no_snapshot(self):
        """A stop is no `Exception`: nothing after it runs, so what is on disk and in the store is what the next read finds."""
        real = workflow.add_item_note

        def at_the_second_note(connection, item, **values):
            if values["body"].startswith("Snapshot"):
                raise SystemExit
            return real(connection, item, **values)

        for step, target, name, stop, left in (("item, file", feedback, "checked", SystemExit, 0),
                                               ("part, file", feedback.os, "replace", SystemExit, 1),
                                               ("file, note", workflow, "add_item_note", at_the_second_note, 2)):
            with self.subTest(between=step), patch.object(target, name, side_effect=stop), self.assertRaises(SystemExit):
                feedback.request({"text": "It broke", "page": "Tasks", "snapshot": PAGE})(self.connection)
            item = self.connection.execute("SELECT max(id) FROM item").fetchone()[0]
            self.assertEqual((self.notes(item)[0].splitlines()[0], len(self.notes(item)), len(self.stored())), ("Page: Tasks", 1, left), step)
            self.assertEqual((self.details(item), self.view(item)[0]), (None, 404), step)
        self.assertEqual(self.file(snapshot=PAGE)[0], 201, "feedback after a stop does not file")

    def test_text_that_is_blank_or_too_long_is_refused_and_files_nothing(self):
        before = self.snapshot()
        for text in ("", " \n ", None, 7, "x" * (feedback.TEXT_CHARS + 1)):
            with self.subTest(text=repr(text)[:20]):
                self.assertEqual(self.file(text=text, snapshot=PAGE)[0], 400)
        self.assertEqual((self.snapshot(), self.stored()), (before, []))

    def test_the_repository_is_the_pages_and_a_sent_path_is_ignored(self):
        upsert_repo(self.connection, "/repos/other")
        upsert_repo(self.connection, "/repos/boards")
        self.connection.commit()
        page = next(entry for entry in v2.registry.PAGES if entry.section == "Tasks")
        plugin, lost = v2.registry.Page("Boards", ("/bd",), "", ""), v2.registry.Page("Lost", ("/lost",), "", "")
        with patch.object(v2.registry, "PAGES", (*v2.registry.PAGES[:len(v2.CORE)], plugin, lost)), \
                patch.object(plugins, "LOADED", [{"prefix": "bd", "root": "/repos/boards"}]):
            for label, expected in ((page.section, CORE), ("No such page", CORE), (None, CORE), ("Boards", "/repos/boards"), ("Lost", None)):
                with self.subTest(label=label):
                    _, answer = self.file(page=label, repo="/repos/other", path="/repos/other", root="/repos/other")
                    held = workflow.item_state(self.connection, answer["item"]["id"])["item"]["repo"]
                    self.assertEqual(held and str(Path(held).expanduser()), expected)

    def test_an_unregistered_plugins_feedback_says_it_has_no_repository(self):
        lost = v2.registry.Page("Lost", ("/lost",), "", "")
        with patch.object(v2.registry, "PAGES", (*v2.registry.PAGES[:len(v2.CORE)], lost)), patch.object(plugins, "LOADED", []):
            note = self.notes(self.file(page="Lost")[1]["item"]["id"])[0]
        self.assertEqual(note.splitlines()[-1], "This item has no repository, because the one that holds the page's code is not registered.")
        self.assertNotIn("no repository", self.notes(self.file()[1]["item"]["id"])[0])

    def test_a_worktree_files_into_the_checkout_its_origin_names(self):
        """A preview is served from a worktree, whose path no row holds; its origin names the repository."""
        upsert_repo(self.connection, "/repos/widgets", remote="git@github.com:example/widgets.git")
        self.connection.commit()
        with patch.object(v2, "page_root", return_value="/worktrees/widgets-preview"), \
                patch("sd_db.repos.detect", return_value=("https://github.com/example/widgets.git", "work")):
            _, answer = self.file()
        self.assertEqual(workflow.item_state(self.connection, answer["item"]["id"])["item"]["repo"], "/repos/widgets")

    def test_the_snapshot_is_served_with_a_policy_that_runs_nothing(self):
        item = self.file(snapshot=PAGE + "<script>alert(1)</script>")[1]["item"]["id"]
        status, headers, body = self.view(item)
        self.assertEqual((status, "Zoë’s row" in body), (200, True))
        self.assertEqual(headers["Content-Security-Policy"], "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src 'self' data:; "
                                                             "font-src 'self' data:")
        self.assertEqual((headers["X-Content-Type-Options"], headers["X-Frame-Options"], headers["Content-Type"], headers["Cache-Control"]),
                         ("nosniff", "SAMEORIGIN", "text/html; charset=utf-8", "no-store"))
        self.assertEqual(self.request("/tasks")[1]["X-Frame-Options"], "DENY", "another page can be framed")

    def details(self, item):
        return json.loads(self.request(f"/api/tasks/{item}", headers={"Cookie": self.cookie})[2])["snapshot"]

    def test_the_items_details_name_the_snapshot_and_where_it_is(self):
        self.assertIsNone(self.details(self.file()[1]["item"]["id"]))
        item = self.file(snapshot=PAGE)[1]["item"]["id"]
        self.assertEqual(self.details(item), {"href": f"/api/feedback/{item}", "host": feedback.this_host(), "here": True})
        with patch.object(feedback, "this_host", return_value="spare"):
            self.assertEqual((self.details(item)["href"], self.details(item)["here"], self.view(item)[0]), (None, False, 404))
        self.stored()[0].unlink()
        self.assertEqual((self.details(item)["href"], self.details(item)["here"], self.view(item)[0]), (None, True, 404))

    def test_another_items_snapshot_is_never_served(self):
        """The name in the note ties the file to its item: a note that names another item's file, or a path, shows nothing."""
        item = self.file(snapshot=PAGE)[1]["item"]["id"]
        name = self.stored()[0].name
        other = self.file()[1]["item"]["id"]
        for said in (name, f"../feedback/{name}", "../../secret.html", f"{other}-{'0' * 12}.html"):
            workflow.add_item_note(self.connection, other, body=f"Snapshot of the page: {said} on host {feedback.this_host()}, 1 KB", who="test")
            with self.subTest(said=said):
                self.assertEqual(self.view(other)[0], 404)
        self.assertEqual(self.view(item)[0], 200)

    def test_an_id_that_names_no_item_is_not_found(self):
        for item in (999999, 2 ** 63, 10 ** 18 * 9, 10 ** 19):
            with self.subTest(item=item):
                self.assertEqual(self.view(item)[0], 404)


class TheValidator(unittest.TestCase):
    def test_what_it_answers_is_the_text_within_the_cap_or_a_refusal(self):
        """Over extreme and random values: bytes that decode to what was sent and fit, or a `ValueError` with a reason."""
        cap, chance = feedback.SNAPSHOT_BYTES, random.Random(15969)
        values: list = ["", "x" * cap, "x" * (cap + 1), "x" * (cap * 4), "é" * (cap // 2), "é" * (cap // 2 + 1), "\ud800", "\udfff" * 9,
                  "\x00", "😀", "😀" * (cap // 4), "😀" * (cap // 4) + "x", None, 0, -1, 2 ** 70, 1.5, True, b"x", [], ["x"], {}]
        values += ["".join(chr(chance.randrange(0x110000)) for _ in range(chance.randrange(40))) for _ in range(300)]
        for value in values:
            legal = isinstance(value, str) and value and not any(0xD800 <= ord(char) < 0xE000 for char in value[:cap + 1])
            legal = legal and len(value.encode("utf-8")) <= cap
            with self.subTest(value=repr(value)[:30]):
                try:
                    data = feedback.checked(value)
                except ValueError as refused:
                    self.assertFalse(legal, refused)
                    self.assertTrue(str(refused))
                else:
                    self.assertTrue(legal)
                    self.assertEqual(data.decode("utf-8"), value)
