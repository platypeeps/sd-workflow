"""Feedback about a page, filed as a private item with a snapshot of the page (sd:15969).

The item is filed first and the snapshot stored after it, so each way the snapshot can fail leaves the item. The snapshot is
a page's own markup, so its GET must carry the policy that keeps it from running anything.
"""

# This module checks a table against the package's files, so no narrowed run may skip it (sd:16619).
# select-tests: always-run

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
from support import page_files  # type: ignore[import-not-found]
from test_v2_shell_shared import CAPTURE, run_js  # type: ignore[import-not-found]
from test_v2_tasks import SHELL_JS, TASK_DETAILS_JS  # type: ignore[import-not-found]
from test_workflow_actions import BrowserSession  # type: ignore[import-not-found]

CORE = str(Path(v2.__file__).resolve().parents[3])
SERVER = Path(feedback.__file__).resolve().parent
STATIC = SERVER / "v2" / "static"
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
  get children() { return this.childNodes.filter(k => k.tag); } get attributes() { return Object.entries(this.attrs).map(([name, value]) => ({ name, value })); }
  get textContent() { return this.childNodes.filter(k => k.nodeType !== 8).map(k => k.textContent).join(''); } set textContent(v) { this.childNodes = []; if (v) this.append(new Leaf(3, v)); }
  setAttribute(k, v) { this.attrs[k] = String(v); } removeAttribute(k) { delete this.attrs[k]; }
  toggleAttribute(k, on) { on ? this.attrs[k] = '' : delete this.attrs[k]; }
  addEventListener(t, f) { (this.on[t] ||= []).push(f); } fire(t) { (this.on[t] || []).forEach(f => f({ target: this })); }
  append(...n) { for (const k of n) for (const one of k.tag === '#' ? k.childNodes : [k]) { one.parent = this; this.childNodes.push(one); } }
  replaceChildren(...n) { this.childNodes = []; this.append(...n); } remove() { this.parent.childNodes = this.parent.childNodes.filter(k => k !== this); }
  set innerHTML(v) { this.content = parse(v); }
  // A box starts at 0, 0 and is as large as its style says, else the page.
  getBoundingClientRect() { const n = k => +((this.attrs.style || '').match(`${k}: (\\d+)px`) || [0, 5000])[1]; return { left: 0, top: 0, right: n('width'), bottom: n('height') }; }
  cloneNode(deep) { const c = new Tag(this.tag); c.attrs = { ...this.attrs }; if (deep) c.append(...this.childNodes.map(k => k.cloneNode(true))); return c; }
  matches(sel) { return sel.split(/,\s*/).some(one => { const [, tag, id] = one.match(/^([a-z][a-z0-9]*)?(?:#([\w-]+))?/), has = (this.attrs.class || '').split(' ');
    return (!tag || tag === this.tag) && [...one.replace(/\[[^\]]*\]/g, '').matchAll(/\.([\w-]+)/g)].every(([, k]) => has.includes(k)) && (!id || id === this.attrs.id) && [...one.matchAll(/\[([\w-]+)(?:="([^"]*)")?\]/g)].every(([, k, v]) => k in this.attrs && (v === undefined || this.attrs[k] === v)); }); }
  querySelectorAll(sel) { return this.children.flatMap(k => [...(k.matches(sel) ? [k] : []), ...k.querySelectorAll(sel)]); }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  print() { return `<${this.tag}${Object.entries(this.attrs).map(([k, v]) => ` ${k}="${quoted(v)}"`).join('')}>${VOID.test(this.tag) ? '' : `${this.childNodes.map(k => k.print()).join('')}</${this.tag}>`}`; }
}
class XMLSerializer { serializeToString(e) { return e.print(); } }
// What the page's styles write beside an element: [selector, '::before' or '::after', content]. Chrome answers with the words, Firefox with attr().
const WRITES = []; let SPOKEN = true;
const written = (e, at) => { const [, , content] = WRITES.find(([sel, where]) => where === at && e.matches(sel)) || [];
  return { display: 'inline', visibility: 'visible', opacity: '1', content: !content ? 'none' : SPOKEN ? content.replace(/attr\(([\w-]+)\)/g, (_, n) => JSON.stringify(e.attrs[n] || '')) : content }; };
// A browser's own answers: `display` is the element's own, so a shown child of a closed dialog says block; `visibility` is inherited.
const getComputedStyle = (e, at) => at ? written(e, at) : ({ display: /^(script|style|link|template)$/.test(e.tag) || (e.tag === 'dialog' && !e.open) || 'hidden' in e.attrs || e.attrs.class === 'gone' ? 'none' : 'block',
  position: e.attrs.class === 'fixed' ? 'fixed' : 'static', opacity: e.attrs.class === 'clear' ? '0' : '1',
  overflowX: { clip: 'hidden', roll: 'auto' }[e.attrs.class] || 'visible', overflowY: { clip: 'hidden', roll: 'auto' }[e.attrs.class] || 'visible',
  visibility: e.attrs.class === 'blind' ? 'hidden' : e.attrs.class === 'lit' || !e.parent ? 'visible' : getComputedStyle(e.parent).visibility });
// Text is set in 10px squares from 0, 0, a line for each line of it.
const createRange = () => ({ setStart(n) { this.n = n; }, setEnd(n, end) { this.end = end; },
  getClientRects() { return this.n.parent.tag === 'title' ? [] : this.n.textContent.slice(0, this.end).split('\n').map((l, i) => ({ left: 0, right: 10 * l.length, top: 10 * i, bottom: 10 * i + 10 })); } });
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
document = { title: 'Tasks · system', documentElement: root, body, createElement: tag => new Tag(tag), createRange, querySelector: sel => root.querySelector(sel),
  styleSheets: [{ cssRules: [{ cssText: '[data-theme="dark"] b { color: red; }' }], media: { mediaText: '' } }, { cssRules: [{ cssText: 'i { color: blue; }' }], media: { mediaText: 'print' } },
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
        self.assertIn("<style>[data-theme=\"dark\"] b { color: red; }\n@media print {\ni { color: blue; }\n}\n</style><title>Tasks · system</title></head>", copy)
        self.assertIn('value="late &amp; &quot;due&quot;"', copy, "a typed value is not in the copy")
        self.assertIn('<input type="checkbox" checked="">', copy)
        self.assertIn("half typed</textarea>", copy)
        self.assertIn('<select><option selected="">Two</option></select>', copy, "a dropdown shows its pick alone")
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
        self.assertIn('<input value="home area">', copy)
        self.assertIn("<summary>More</summary>", copy)
        self.assertIn('<input type="password">', copy, "the field shows; its value does not")

    def test_no_text_or_value_of_a_hidden_node_is_in_the_copy(self):
        """Every nesting of three, from a table of wrappers: `shows` is None where the wrapper changes nothing."""
        table = {"<div>": None, "<dialog open>": None, "<details open>": None, "<dialog>": "none", "<div hidden>": "none", '<div class="gone">': "none",
                 "<details>": "none", '<div class="blind">': "blind", '<div class="lit">': "lit"}
        markup: list[str] = []
        shown: list[int] = []
        hidden: list[int] = []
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

    def test_a_copy_cut_inside_a_pair_is_refused_as_too_large(self):
        """The cap's cut can fall between the two halves of an emoji; the half was refused as "not UTF-8 text"."""
        out = self.run_block("""at('note').value = 'MARK'; const before = pageSnapshot().indexOf('MARK');
  at('note').value = 'x'.repeat(FB_CAP - before) + '😀'.repeat(3); const cut = pageSnapshot(); R.end = [cut.length, cut.charCodeAt(cut.length - 1)];""")
        length, last = out["end"]
        self.assertEqual(length, feedback.SNAPSHOT_BYTES + 1)
        with self.assertRaisesRegex(ValueError, "^it is over the 2 MB limit$"):
            feedback.checked("x" * (length - 1) + chr(last))

    def test_a_font_the_copy_cannot_load_is_not_in_it(self):
        out = self.run_block("""document.styleSheets.push({ cssRules: [{ cssText: '@font-face { font-family: "Far"; src: url("fonts/far.woff2"); }' },
    { cssText: '@font-face { font-family: "Near"; src: url("data:font/woff2;base64,AA=="); }' }] }); R.copy = pageSnapshot();""")
        self.assertNotIn("fonts/far.woff2", out["copy"])
        self.assertIn("data:font/woff2", out["copy"])

    def test_a_refusal_opens_again_with_the_text_the_pick_and_the_page_as_it_was(self):
        out = self.run_block("""ANSWER = () => [403, { error: 'Open the dashboard again.' }];
  openFeedback(); dlg().querySelector('#fb-snap').checked = false; await press('yes', 'It broke\\nbadly'); body.dataset.page = 'Health';
  const kept = () => [dlg().querySelector('#fb-in').value, dlg().querySelector('#fb-snap').checked, dlg().querySelector('h2').textContent, dlg().querySelector('[role="alert"]').textContent];
  R.refused = kept(); ANSWER = () => { throw new TypeError('Load failed'); }; dlg().querySelector('#fb-snap').checked = true; await press('yes'); R.lost = kept();
  ANSWER = () => [200, []]; await press('yes'); R.empty = kept()[3]; R.toasts = TOASTS;""")
        self.assertEqual(out["refused"], ["It broke\nbadly", False, "Feedback on Tasks", "Not filed: Open the dashboard again."])
        self.assertEqual(out["lost"], ["It broke\nbadly", True, "Feedback on Tasks", "Not known if it filed: Load failed. Look in Tasks before you capture it again."])
        self.assertEqual(out["empty"], "Not known if it filed: the server named no item. Look in Tasks before you capture it again.")
        self.assertEqual(out["toasts"], [])

    def test_the_page_and_the_server_hold_the_same_limits(self):
        self.assertIn("const FB_CAP = 2 * 1024 * 1024;", SHELL_JS)
        self.assertEqual(feedback.SNAPSHOT_BYTES, 2 * 1024 * 1024)
        self.assertIn(f'maxlength="{feedback.TEXT_CHARS}"', SHELL_JS)


def written_labels() -> list[tuple[str, str, str, str]]:
    """Each rule of the dashboard's stylesheets that draws an attribute: its media, the last part of its selector, where, and its content."""
    found = []
    for path in page_files("css"):
        css, inside = re.sub(r"/\*.*?\*/", "", path.read_text(encoding="utf-8"), flags=re.S), []
        for before, brace in re.findall(r"([^{}]*)([{}])", css):
            if brace == "{":
                inside.append(before.strip())
                continue
            rule = inside.pop()
            for content in re.findall(r"content:\s*([^;}]*attr\([^;}]*)", before):
                for selector in re.split(r",(?![^()]*\))", rule):  # a comma inside :is() is not a list of rules
                    last = re.split(r"[\s>+~]+", selector.strip())[-1]
                    drawn, colons, where = last.partition("::")
                    found.append((" and ".join(inside), drawn, colons + where, content.strip()))
    return found


def at_width(width: int) -> str:
    """The script that gives the small page the labels the dashboard's own styles write in a window this wide."""
    wide = {"max": lambda edge: width <= edge, "min": lambda edge: width >= edge}
    shown = [[sel, where, content] for media, sel, where, content in written_labels()
             if all(wide[way](int(edge)) for way, edge in re.findall(r"(max|min)-width: (\d+)px", media))]
    return f"WRITES.push(...{json.dumps(shown)}); document.styleSheets.push({{ cssRules: WRITES.map(([sel, at, content]) => ({{ cssText: `${{sel}}${{at}} {{ content: ${{content}} }}` }})) }});"


#: What makes, reads or names a credential in a server module.
CREDENTIAL = re.compile(r"\bsecrets\.\w|\bpresigned\b|\bdevice[_ ](?:url|code)\b|\bone-time\b|\b(?:secret|token|password)s?\b", re.I)
#: Each server module that does, and the page scripts that draw one it sends: (script, the expression that holds it). A module
#: with none says why.
DRAWN: dict[str, list[tuple[str, str]] | str] = {
    "upload_link.py": [("management.js", r"\b[lu]\.(?:link\.)?(?:curl|url|fields)\b")],
    "run_actions.py": [("commands.js", r"\br\.(?:url|code|output)\b")],
    "designs.py": [("designs.js", r"\bUP\b")],
    "queue_screen.py": [("today.js", r"\bshell\.shq\(claim\)")],
    "issue_filing.py": "its filing token is published in the issue it marks and grants nothing",
    "place_tiles.py": "makes a request's id, which grants nothing",
    "job_failures.py": "makes a run's name and reads expired logins out of logs",
    "server.py": "the session cookie and its CSRF token go to the browser in a header and in the page's head, which no copy holds",
    "secret_retry.py": "sends the names of variables, never a value",
    "health_screen.py": "sends whether a credential is there and valid, never the credential",
    "chat.py": "reads a token for a run's environment and sends it nowhere",
    "claude_env.py": "reads a token for a run's environment and sends it nowhere",
    "publish_drain.py": "reads a token for a run's environment and sends it nowhere",
    "realm_sweep.py": "reads a token for a run's environment and sends it nowhere",
    "sample_remote.py": "stands in for GitHub in the sample and names a token's rights in comments, never a token",
    "research_slides.py": "holds no token",
    "auth.py": "refuses an address with a password in it",
    "contribution_screen.py": "leaves out an address with a password in it",
    "v2/github_routes.py": "counts secret-scanning alerts",
    **dict.fromkeys(("caching.py", "help_screen.py", "metrics_screen.py", "notes_screen.py", "shots.py", "v2/__init__.py"), "a token there is a word of a text, or a model's"),
}


class TheCopy(unittest.TestCase):
    """What a snapshot holds (sd:15982): what the operator could see, and never a credential, seen or not."""

    def test_an_attribute_carries_none_of_the_pages_text(self):
        said = ("title", "aria-label", "data-copy", "data-help", "data-id", "alt", "onclick", "placeholder", "value", "class", "id")
        markup = "<button " + " ".join(f'{name}="page-text of {name}, as long as a line"' for name in said) + ' style="width: 40px; --x: url(/page-text-style)">Go</button>'
        markup += '<a href="/page-text-href">Away</a><img src="/page-text-src" width="40"><img src="data:image/png;base64,AA=="><svg><title>page-text-svg</title><path d="M0 0L9 9"></path></svg>'
        for css in ("b { color: red; }", "[title], [data-id], [data-copy=\"\"], [aria-label^=\"page\"], [value=\"page\"] { color: red; } i::after { content: attr(data-help); }"):
            with self.subTest(css=css):
                copy = TheDialog().copy_of(markup, f"document.styleSheets.push({{ cssRules: [{{ cssText: {json.dumps(css)} }}] }});").split("</head>")[1]
                self.assertNotIn("page-text", copy.replace('aria-label="page"', ""))
                for kept in ("Go</button>", 'style="width: 40px"', '<a href="#">Away</a>', '<img width="40">', '<img src="data:image/png;base64,AA==">', '<path d="M0 0L9 9">'):
                    self.assertIn(kept, copy)

    def test_every_selector_of_the_dashboards_styles_matches_the_copy_as_it_matched_the_page(self):
        css = "\n".join(re.sub(r"/\*.*?\*/", "", path.read_text(encoding="utf-8"), flags=re.S) for path in page_files("css"))
        css = re.sub(r"@font-face\s*\{[^}]*\}", "", css)
        selectors = " ".join(re.findall(r"[^{}]*(?=\{)", css))
        named = sorted({(name, how if equals else "any", text)
                        for name, how, equals, text in re.findall(r"""\[([\w-]+)(?:([~|^$*]?)(=)["']?([^"'\]]*)["']?)?\]""", selectors)})
        words = sorted(set(re.findall(r"\.([a-zA-Z][\w-]*)", selectors)))
        self.assertGreater(min(len(named), len(words)), 80)
        out = TheDialog().run_block(f"const keep = keeper({json.dumps(css)}), NAMED = {json.dumps(named)}, WORDS = {json.dumps(words)};" + """
  const on = (how, v, t) => v !== undefined && (how === 'any' || FB_MATCH[how](v, t));
  const through = (tag, name, v) => { const e = new Tag(tag), c = new Tag(tag); e.attrs[name] = c.attrs[name] = v; keep(e, c, ALL); return c.attrs[name]; };
  R.moved = []; R.seen = 0;
  for (const name of new Set(NAMED.map(n => n[0]))) {
    const rules = NAMED.filter(n => n[0] === name).map(n => n.slice(1));
    const values = ['', 'other', 'Some words of the page', ...rules.flatMap(([, t]) => [t, `${t} and more`, `more ${t}`])];
    for (const tag of name === 'value' ? ['option', 'button'] : ['div', 'input', 'a']) for (const v of values) {
      const after = through(tag, name, v); R.seen++;
      for (const [how, t] of rules) if (on(how, v, t) !== on(how, after, t)) R.moved.push([tag, name, v, after, how, t]);
    }
  }
  R.lost = WORDS.filter(w => through('div', 'class', `${w} page-text`) !== w);""")
        self.assertGreater(out["seen"], 500)
        self.assertEqual((out["moved"], out["lost"]), ([], []))

    def test_text_a_box_clips_is_cut_to_what_fits(self):
        copy = TheDialog().copy_of('<div class="clip" style="width: 100px; height: 20px"><p>twenty-characters-on</p><p>nine-char</p><p>one\ntwo\nthree-under</p>'
                            '<input id="wide"></div><div class="clip" style="width: 1px; height: 1px">read aloud</div><p class="clear">see-through</p>'
                            '<div class="roll" style="width: 100px; height: 20px"><p>scrolled-out-of-the-box</p></div>'
                            '<div class="clip" style="width: 30px"><p class="fixed">over-the-top-of-it</p></div>',
                            "at('wide').value = 'a typed value';")
        self.assertIn("<p>twenty-…</p><p>nine-char</p>", copy)
        self.assertRegex(copy, "<p>one\n?…</p>")
        for unseen in ("characters", "under", "read aloud", "see-through", "a typed value"):
            self.assertNotIn(unseen, copy)
        for kept in ("scrolled-out-of-the-box", "over-the-top-of-it"):
            self.assertIn(kept, copy)

    def test_a_marked_credential_is_not_copied_though_it_is_in_plain_sight(self):
        copy = TheDialog().copy_of('<p>Before</p><p class="why" data-secret="" title="hunter-3">Open <a href="https://example.test/#hunter-3">hunter-3</a><input value="hunter-3"></p><p>After</p>'
                            '<div class="blind"><p data-secret="">hunter-3</p></div>')
        self.assertNotIn("hunter-3", copy)
        self.assertEqual(copy.count("<p>[credential, not copied]</p>"), 1)
        self.assertIn("<p>Before</p><p>[credential, not copied]</p><p>After</p>", copy)

    def test_a_marked_option_or_dropdown_is_not_copied_picked_or_not(self):
        """Fix verification of round 4: a dropdown's pick was copied again from the page, over the words that took its place."""
        said = "[credential, not copied]"
        for kind, picked, copied in (("", 0, f'<option selected="">{said}</option>'), ("", 1, '<option selected="">Plain</option>'),
                                     (" multiple", 0, f'<option selected="">{said}</option><option>Plain</option>'),
                                     (" multiple", 1, f'<option>{said}</option><option selected="">Plain</option>')):
            for group in ("", "<optgroup>"):
                with self.subTest(kind=kind, picked=picked, group=group):
                    options = [f'<option data-secret="" value="CODE-1"{" selected" if picked == 0 else ""}>CODE-1234</option>', f'<option{" selected" if picked else ""}>Plain</option>']
                    end = group.replace("<", "</")
                    copy = TheDialog().copy_of(f"<select{kind}>{group}{''.join(options)}{end}</select>")
                    self.assertNotIn("CODE-1", copy)
                    self.assertIn(copied if not kind else group + copied + end, copy)
        for marked in ('<select data-secret=""><option selected value="CODE-1">CODE-1234</option></select>', '<select><optgroup data-secret="" label="CODE-1"><option selected>CODE-1234</option></optgroup></select>',
                       '<select><option selected><b data-secret="">CODE-1234</b></option></select>'):
            with self.subTest(marked):
                self.assertNotIn("CODE-1", TheDialog().copy_of(marked))

    def test_a_label_the_styles_write_from_an_attribute_is_copied_where_it_shows(self):
        """Fix verification of round 4: Documents, Learning and a proposal of two channels lost theirs, as each holds a space."""
        documents, learning, proposal = " · design · 3 d ago · 12 KB", " · to read · video.example.test", "drive=Team/Plans notion=Plans"
        rows = (f'<table class="ledger"><tr><td class="repo" data-meta="{documents}">docs</td></tr><tr><td class="repo" data-meta="{learning}">talks</td></tr></table>'
                f'<div class="row" data-pending=""><div class="v" data-proposed="{proposal}">off</div></div><div class="clip" style="width: 1px; height: 0px"><p class="v" data-proposed="page text">x</p></div>'
                '<div class="blind"><p class="v" data-proposed="page text">x</p></div>')
        for width, shown in ((800, [documents, learning, proposal]), (1440, [proposal])):
            with self.subTest(width=width):
                copy = TheDialog().copy_of(rows, at_width(width))
                self.assertEqual([one for one in (documents, learning, proposal) if f'="{one}"' in copy], shown)
                self.assertNotIn("page text", copy)

    def test_each_attribute_the_dashboards_styles_draw_is_copied(self):
        """Read from disk, so a new use that the copy's rule does not know fails here, not as an empty label in a snapshot."""
        labels = written_labels()
        sheets = "".join(re.sub(r"/\*.*?\*/", "", path.read_text(encoding="utf-8"), flags=re.S) for path in page_files("css"))
        self.assertEqual(sum(content.count("attr(") for *_, content in labels), sheets.count("attr("), "a style uses attr() outside a content the copy's rule knows, or in a list of selectors")
        self.assertGreater(len(labels), 0)
        for _, selector, where, content in labels:
            self.assertIn(where, ("::before", "::after"), selector)
            tag, classes = re.match(r"[a-z]*", selector)[0] or "div", " ".join(re.findall(r"\.([\w-]+)", selector))  # type: ignore[index]
            for name in re.findall(r"attr\(([^)]*)\)", content):
                says = ' · key=A other=B, "as long" as a whole line \\ of a page'
                markup = f"<{tag} class=\"{classes}\" {name}=\"{says.replace(chr(34), '&quot;')}\">x</{tag}>"
                kept = f'{name}="{says.replace(chr(34), "&quot;")}"'
                sheet = f"document.styleSheets.push({{ cssRules: [{{ cssText: {json.dumps(selector + where + ' { content: ' + content + ' }')} }}] }});"
                for words in ("true", "false"):
                    with self.subTest(selector=selector, name=name, words=words):
                        self.assertIn(kept, TheDialog().copy_of(markup, f"{sheet} SPOKEN = {words}; WRITES.push({json.dumps([selector, where, content])});"))
                self.assertNotIn("whole line", TheDialog().copy_of(markup, sheet).split("</style>")[1])

    def test_each_place_that_draws_a_credential_marks_it(self):
        """A new source has to be listed here, with its draw inside a marked element or the reason it needs none."""
        found = {str(path.relative_to(SERVER)) for path in SERVER.rglob("*.py") if CREDENTIAL.search(path.read_text(encoding="utf-8"))}
        self.assertEqual(sorted(found ^ set(DRAWN)), [], "a server module names a credential that this table does not, or the reverse")
        scripts = {path.name: path.read_text(encoding="utf-8") for path in page_files("js")}
        for module, draws in DRAWN.items():
            for script, holds in draws if isinstance(draws, list) else []:
                with self.subTest(module, script=script):
                    js = scripts[script]
                    self.assertRegex(js, holds)
                    self.assertEqual(re.findall(rf'(?<!=")\$\{{[^{{}}]*?(?:{holds}).*', unmarked(js)), [])

    def test_a_command_line_that_holds_a_credential_is_marked_wherever_the_shell_draws_it(self):
        drawn = [line for line in SHELL_JS.splitlines() if re.search(r"<code.*?>\$\{(?:shownCli|cliOf|line)\(", line)]
        self.assertGreaterEqual(len(drawn), 4)
        self.assertEqual(re.findall(r'(?<!=")\$\{(?:shownCli|cliOf|line)\((?:c, o|\{\})\)\}', unmarked("\n".join(drawn))), [])


def unmarked(js: str) -> str:
    """A page script without the elements it marks `data-secret` and the commands that say `secret: true`."""
    marked = re.compile(r"<(\w+)\b(?=[^>]*data-secret)")
    while found := marked.search(js):
        depth, at = 0, found.start()
        for tag in re.finditer(rf"<(/?){found[1]}\b[^>]*>", js[at:]):
            depth += -1 if tag[1] else 1
            if not depth:
                js = js[:at] + js[at + tag.end():]
                break
        else:
            raise AssertionError(f"a marked <{found[1]}> does not end: {js[at:at + 80]}")
    return "\n".join(line for line in js.splitlines() if "secret: true" not in line)


class TheSnapshotSection(unittest.TestCase):
    def section(self, held):
        block = re.search(r"^    function snapshot\(s\) \{\n.*?^    \}$", TASK_DETAILS_JS, re.S | re.M)
        assert block, "task-details.js draws no snapshot"
        return run_js("const src = () => '';\n" + block.group(0) + f"\nR.out = String(snapshot({json.dumps(held)}).text ?? '');")["out"]

    def test_a_kept_snapshot_shows_in_a_frame_that_runs_nothing(self):
        out = self.section({"href": "/api/feedback/7", "host": "spare", "here": True})
        self.assertIn('<div class="snapshot"><iframe src="/api/feedback/7" sandbox title="Snapshot of the page"', out)
        self.assertIn('<a class="ext" href="/api/feedback/7" target="_blank" rel="noopener noreferrer">Open the snapshot</a>', out)

    def test_the_frame_is_as_wide_as_the_window_was_so_a_docked_pane_stays_docked(self):
        """Review of sd:15982: drawn at the pane's width, a page filed at 1440 px fell under the shell's 1240 px breakpoint, which
        hides the docked pane or lays it over the page."""
        out = self.section({"href": "/api/feedback/7", "host": "spare", "here": True, "size": [1440, 900]})
        self.assertIn('<div class="snapshot" data-w="1440" data-h="900"><iframe ', out)
        sized = re.search(r"^    const sized = .*$", TASK_DETAILS_JS, re.M)
        assert sized, "nothing gives the frame its size"
        set_ = run_js(sized.group(0) + """
  const set = [], b = { dataset: { w: '1440', h: '900' }, style: { setProperty: (k, v) => set.push([k, v]) } };
  sized({ querySelectorAll: s => s === '.snapshot[data-w]' ? [b] : [] }); sized({}); R.set = set;""")["set"]
        self.assertEqual(set_, [["--w", "1440"], ["--h", "900"]])
        self.assertRegex(TASK_DETAILS_JS, r"</p>`\);\n      sized\(el\);")
        frame = re.search(r"^\.details \.snapshot\[data-w\] iframe \{(.*)\}$", (STATIC / "task-details.css").read_text(encoding="utf-8"), re.M)
        assert frame, "the frame has no size of its own"
        for rule in ("width: calc(var(--w) * 1px)", "height: calc(var(--h) * 1px)", "transform: scale("):
            self.assertIn(rule, frame[1])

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

    def test_the_stored_file_holds_no_upload_command_and_no_sign_in_code(self):
        """Review of sd:15982, end to end: the pages' own templates draw the credential, the shell copies the page, the server
        stores it. Both were in the file, the command also in `data-copy`, though the page clipped it."""
        lines = re.findall(r'<div class="cli fold"[^>]*><button[^`]*\$\{l\.curl\}.*?</div>', (STATIC / "management.js").read_text(encoding="utf-8"))
        ran = re.search(r"^  function drawRan\(id\) \{\n.*?^  \}\n.*?^  function runAction\(.*?^  \}$", (STATIC / "commands.js").read_text(encoding="utf-8"), re.S | re.M)
        assert ran and len(lines) == 2, "a page draws its credential in another place"
        curl = "curl --form-string policy=SIGNED-POLICY https://upload.example.test"
        copy = TheDialog().run_block(ran[0] + f"""
  const I = () => '', l = {{ curl: {json.dumps(curl)} }}, RAN = new Map(); let watched = null;
  for (const line of [html`{lines[0]}`, html`{lines[1]}`]) put(body, line, 'append');
  const pane = parse('<div id="details"></div>').childNodes[0]; body.append(pane); pane.querySelector = () => null; document.getElementById = id => id === 'details' ? pane : null;
  window.shell = {{ openPane() {{}}, post: async () => SAID }}; let SAID;
  for (SAID of [{{ label: 'Sign in', exit: 0, line: 'aws sso login', output: 'waits', account: 'work', url: 'https://device.example.test/#CODE-LINK', code: 'ABCD-EFGH' }},
    {{ label: 'Sign in', exit: 1, line: 'aws sso login', output: 'Open https://device.example.test/#CODE-LINK and type ABCD-EFGH' }}])
    await runAction({{ id: 'cred:aws' }}, 'credentials.signin', {{ probe: 'aws' }});
  R.copy = pageSnapshot();""")["copy"]
        item = self.file(snapshot=copy)[1]["item"]["id"]
        (kept,) = self.stored()
        text = kept.read_text(encoding="utf-8")
        for secret in ("SIGNED-POLICY", "upload.example.test", "ABCD-EFGH", "CODE-LINK"):
            self.assertNotIn(secret, text)
        self.assertEqual(text.count("[credential, not copied]"), 5, text[-2000:])
        self.assertIn("Exit 1 · ", text)
        self.assertEqual(self.view(item)[0], 200)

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
        self.assertEqual(headers["Content-Security-Policy"], "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:; font-src data:")
        self.assertEqual((headers["X-Content-Type-Options"], headers["X-Frame-Options"], headers["Content-Type"], headers["Cache-Control"]),
                         ("nosniff", "SAMEORIGIN", "text/html; charset=utf-8", "no-store"))
        self.assertEqual(self.request("/tasks")[1]["X-Frame-Options"], "DENY", "another page can be framed")

    def details(self, item):
        return json.loads(self.request(f"/api/tasks/{item}", headers={"Cookie": self.cookie})[2])["snapshot"]

    def test_the_items_details_name_the_snapshot_and_where_it_is(self):
        self.assertIsNone(self.details(self.file()[1]["item"]["id"]))
        item = self.file(snapshot=PAGE)[1]["item"]["id"]
        self.assertEqual(self.details(item), {"href": f"/api/feedback/{item}", "host": feedback.this_host(), "here": True, "size": [1440, 900]})
        for said in ("", "1440 x 900", "0 × 900", "1440 × 900; x", None):
            with self.subTest(window=said):
                self.assertIsNone(self.details(self.file(snapshot=PAGE, window=said)[1]["item"]["id"])["size"])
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
