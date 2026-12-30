"""What every v2 page now takes from the shell (sd:2588, sd:2527, sd:2528, sd:2529, sd:2530).

`shell.js` holds the page's reads and writes (`shell.post`, `shell.getJSON`) and the list grammar (`shell.list`: sort header,
numbered pager, filter chips, and the URL keys they keep). `shell.css` holds the annunciator and ledger rules that were the
same on every page, the list grammar's styles, and the lamp hover: a ring in the lamp's ink token, not a brightness filter.

The JavaScript runs under JavaScriptCore (osascript) on the blocks the tests cut out of `shell.js`, so a test reads the
shipped code, not a copy. Reports wires the list grammar end to end; `test_v2_reports` drives that page.

sd:2680: one annunciator and one ledger layout. shell.css holds the ledger's desktop rules, with the browser's auto table
layout and no colgroup. `markup.cells(spec)` draws every page's lamps; `cell_grammar` is the markup test each page's own
suite runs on what it drew. sd:3588: the lamps sit in the foundation's <annunciator-strip>, and its stylesheet, a pinned
copy (test_v2_foundation), is the only one that styles a lamp, but for the sd:2530 hover ring in shell.css.
"""

from __future__ import annotations

import json
import re
import subprocess
import unittest
from html.parser import HTMLParser
from pathlib import Path

from sd_dashboard.v2 import plugins, registry
from support import page_files, with_built_ins  # type: ignore[import-not-found]
from test_v2_tasks import (
    FETCH_JS,
    LIST_JS,
    MARKUP_JS,
    SETTLE_JS,
    SHELL_JS,
    STAND_IN,
    V2,
)
from test_v2_today import OSASCRIPT

STATIC = V2 / "static"
SHELL_CSS = (STATIC / "shell.css").read_text(encoding="utf-8")
# The foundation's own files (test_v2_foundation pins them) are neither page nor shell code.
FOUNDATION = ("tokens.css", "theme.js", "annunciator-strip.css", "annunciator-strip.js")
PAGE_CSS = {p.name: p.read_text(encoding="utf-8") for p in page_files("css") if p.name not in ("shell.css", *FOUNDATION)}
PAGE_JS = {p.name: p.read_text(encoding="utf-8") for p in page_files("js")
           if p.name not in ("shell.js", "markup.js", "sections.js", "read.js", *FOUNDATION)}
PAGE_TEXT = {p.name: p.read_text(encoding="utf-8") for p in page_files("js")}
# The ledger rules every page that draws one shares; shell.css holds the one copy (sd:2588, sd:2680).
SHARED = (
    ".ledger { width: 100%; border-collapse: collapse; font-size: var(--text-sm); }",
    ".ledger th { text-align: left; font: 600 var(--text-2xs)/1 var(--font-label); letter-spacing: 0.09em; text-transform: uppercase;"
    " color: var(--color-muted); padding: var(--space-xs); border-bottom: var(--rule-hair) solid var(--color-rule); white-space: nowrap; }",
    ".ledger td { padding: var(--space-2xs) var(--space-xs); height: var(--row); border-bottom: var(--rule-hair) solid var(--color-rule-2); vertical-align: middle; }",
    ".ledger .g { text-align: center; font-family: var(--font-data); }",
    # sd:5463: Activity's title line and filter bar, the ones every table page draws (the bar through shell.list.fbar).
    ".sec-head { display: flex; flex-wrap: wrap; align-items: baseline; justify-content: space-between; gap: var(--space-xs) var(--space-md); margin: 0 0 var(--space-xs); }",
    ".sec-head h2 { margin: 0; font: 600 var(--text-md)/1.2 var(--font-ui); display: flex; align-items: center; gap: var(--space-2xs); }",
    ".fbar { display: flex; flex-wrap: wrap; align-items: center; gap: var(--space-xs); min-width: 0; }",
    ".fgroup { display: flex; flex-wrap: wrap; align-items: center; gap: var(--space-2xs); min-width: 0; }",
    ".fseg { display: inline-flex; gap: 2px; padding: 2px; border: var(--rule-hair) solid var(--color-rule); border-radius: var(--radius-md); background: var(--color-panel); }",
    # sd:5529 (operator, 2026-10-20): Clear all sits right after the filters, "don't have it aligned right, but left".
    ".fsum { display: flex; align-items: center; gap: var(--space-2xs); font: 400 var(--text-xs)/1 var(--font-data); color: var(--color-muted); white-space: nowrap; }",
    # sd:5641: the layout picker Tasks and Writing share, an icon button and its menu of layouts.
    ".viewpick { position: relative; }",
    ".viewmenu { position: absolute; top: calc(100% + var(--space-2xs)); right: 0; width: auto; min-width: 11rem; }",
)
# The lamp selectors only annunciator-strip.css may style, and the ledger selectors only shell.css may. A page keeps what is
# its own: a cell's extra class (`.cell.clock`), what sits inside a cell (`.cell kbd`) and its narrow-screen ledger cards.
LAMP_ONLY = re.compile(r'(?m)^\s*((\.annunciator\s+)?\.cell(\s*[{,]|:hover|:focus-visible|:disabled|\s+\.(lbl|ph|val)\b|\[data-state|\[aria-pressed)'
                       r'|(a|button)\.cell\b|\.annunciator(\s+li)?\s*[{,])')
SHELL_ONLY = re.compile(LAMP_ONLY.pattern + r'|^\s*\.(fbar|fseg|fsum|tok)\b' + r'|^\s*\.ledger(\s+(th|td)\s*[{,]|\s*[{,]|\s+col\b|\s+tbody tr(:hover td|\[aria-selected="true"\] td)?\s*[{,])')
# The pages whose script draws an annunciator; each draws it through markup.cells. Today's lamps are server HTML that
# today.js fills in place, so its test reads today.html against the same grammar.
LAMP_PAGES = ("activity", "briefs", "contributions", "designs", "health", "metrics", "reports", "intake")
# One lamp as markup.cells draws it: a link, a button or a div; the page's attributes; then the label, the value and words
# for a screen reader. A page that draws a lamp by hand fails here.
CELL = re.compile(r'<li><(button|a|div) class="cell(?: [\w-]+)?"(?: type="button"| href="[^"]*")?((?: [\w-]+="[^"]*")*)>'
                  r'<span class="lbl">(?:(?!</?li>).)*?</span><span class="val">(?:(?!</?li>).)*</span>(?:<span class="sr">[^<]*</span>)?</\1></li>', re.S)


def wide(css):
    """`css` without its comments and its @media (max-width: …) blocks, where a page lays its ledger out as cards."""
    css, out, i = re.sub(r"/\*.*?\*/", "", css, flags=re.S), [], 0
    for m in re.finditer(r"@media \(max-width:[^{]*\{", css):
        if m.start() < i:
            continue
        depth, j = 1, m.end()
        while depth:
            depth += {"{": 1, "}": -1}.get(css[j], 0)
            j += 1
        out.append(css[i:m.start()])
        i = j
    return "".join(out) + css[i:]


def cell_grammar(case, markup):
    """Fail `case` unless every <li> in `markup` is a lamp markup.cells drew; return each lamp's (tag, data-state)."""
    items = re.findall(r"<li>.*?</li>(?=<li>|$)", markup.strip(), re.S)
    case.assertTrue(items, "no lamp drawn")
    out = []
    for item in items:
        m = CELL.fullmatch(item)
        case.assertIsNotNone(m, f"not a markup.cells lamp: {item[:160]}")
        state = re.search(r' data-state="(\w+)"', m.group(2))
        out.append((m.group(1), state.group(1) if state else None))
    return out


def run_js(body):
    """The list block with markup.js, as the shell has it; body sets R."""
    script = (STAND_IN + MARKUP_JS + "\nconst { html, plural, markdown } = window.markup;\n"
              + "const ICON = n => html`<svg class=\"i\" aria-hidden=\"true\"><use href=\"#i-${n}\"/></svg>`;\n"
              + FETCH_JS + LIST_JS + "\nvar R = {};\n(async () => { try {\n" + body
              + "\n} catch (e) { OUT.error = String(e) + ' ' + e.stack; } })();\n"
              + "function run() { OUT.R = R; return JSON.stringify(OUT); }\n")
    result = subprocess.run([OSASCRIPT, "-l", "JavaScript", "-e", script], capture_output=True, text=True, timeout=60, check=False)
    if result.returncode:
        raise AssertionError(result.stderr)
    out = json.loads(result.stdout)
    if out["error"]:
        raise AssertionError(out["error"])
    return out["R"]


class TheFetchHelpers(unittest.TestCase):
    """sd:2588: one post and one getJSON, in the shell; no page keeps its own."""

    def test_no_page_defines_its_own_csrf_post_or_getjson(self):
        for name, js in PAGE_JS.items():
            with self.subTest(name):
                self.assertNotRegex(js, r"(?m)^\s*(const|let|var) csrf\b|^\s*(async )?function (post|getJSON)\b|sd-csrf")

    def test_post_sends_the_token_and_marks_a_409_stale(self):
        out = run_js("""ANSWER = path => path === '/stale' ? [409, { error: 'changed since' }] : path === '/bad' ? [400, {}] : [200, { ok: 1 }];
  R.ok = await post('/fine', { a: 1 });
  R.stale = await post('/stale', {}).catch(e => [e.message, e.stale]);
  R.bad = await post('/bad', {}).catch(e => [e.message, e.stale]);
  R.read = await getJSON('/stale').catch(e => e.message);
  R.posts = OUT.posts;""")
        self.assertEqual(out["ok"], {"ok": 1})
        self.assertEqual(out["stale"], ["changed since", True])
        self.assertEqual(out["bad"], ["HTTP 400", False])
        self.assertEqual(out["read"], "changed since")
        self.assertEqual(out["posts"][0], ["/fine", {"a": 1}, 64])

    def test_a_200_whose_body_cannot_be_read_is_an_unknown_outcome(self):
        # sd:8828: a 200 whose JSON failed to parse resolved as {}, so the
        # shell toasted success and offered Undo. It may or may not have
        # landed: post rejects marked unknown, with no status, as for no answer.
        out = run_js(SETTLE_JS + """ANSWER = () => [200, new SyntaxError('truncated')];
  const c = { label: 'Move', on: 'item', risk: 'undo', undo() {} }, o = { id: 1, label: '#1' }, toasts = [];
  const toast = (m, undo) => toasts.push([m, !!undo]);
  R.err = await post('/x', {}).catch(e => [e.message, !!e.unknown, e.status === undefined]);
  await settleOne(c, o, post('/x', {}), { toast });
  R.bulk = await settleBulk(c, [o], [post('/x', {})], { toast, plural: (n, w) => `${n} ${w}s` });
  R.toasts = toasts;""")
        self.assertEqual(out["err"], [
            "the answer (HTTP 200) could not be read, so whether it changed is not known", True, True])
        self.assertEqual(out["bulk"], {"landed": 0, "stale": 0, "failed": 0, "unknown": 1})
        self.assertEqual([t[1] for t in out["toasts"]], [False, False], "an unknown outcome offers no Undo")


# sd:3520: the shell files every capture. A page hook only adds to it; with none, the dialog still files a row.
CAPTURE = re.search(r"^  // capture:start\n(.*?)^  // capture:end$", SHELL_JS, re.S | re.M)


def run_capture(case, body):
    case.assertIsNotNone(CAPTURE, "shell.js has no capture:start block, so a page without SHELL_CAPTURE files nothing")
    return run_js(CAPTURE.group(1) + body)


class TheShownGuard(unittest.TestCase):
    """sd:5064, lane review on 16cad7b5: an answer for what the page no longer shows changes nothing."""

    def test_a_newer_read_or_another_subject_ends_an_older_reads_check(self):
        out = run_js("""let on = 'a';
  const a1 = stillShown('recs', 'a', () => on); R.first = a1();
  const a2 = stillShown('recs', 'a', () => on); R.older = a1(); R.newer = a2();
  R.away = stillShown('recs', 'b', () => on); R.kept = a2();
  const other = stillShown('poll', 'a', () => on); R.slots = [a2(), other()];
  on = 'b'; R.moved = [a2(), other()];
  on = 'a'; R.back = a2();""")
        self.assertEqual(out, {"first": True, "older": False, "newer": True, "away": None, "kept": True,
                               "slots": [True, True], "moved": [False, False], "back": True})


class TheDefaultCapture(unittest.TestCase):
    """sd:3520: a capture on a page without its own hook files a row, and a toast says Captured only with the new id."""

    def test_a_task_or_followup_posts_to_api_items_and_names_the_new_id(self):
        out = run_capture(self, """ANSWER = (path, body) => [201, { item: { id: 77, title: body.title } }];
  R.task = await fileCapture({ kind: 'task', title: 'Read it' });
  R.followup = await fileCapture({ kind: 'followup', title: 'Then this', item: 12 });
  R.p = await fileCapture({ kind: 'task', title: 'Ship it p1 today' });
  R.posts = OUT.posts;""")
        self.assertEqual(out["task"], "Captured sd:77: Read it")
        self.assertEqual(out["followup"], "Captured sd:77: Then this")
        self.assertEqual(out["posts"], [["/api/items", {"title": "Read it"}, 64],
                                        ["/api/items", {"title": "Then this", "kind": "followup", "followup_of": 12}, 64],
                                        ["/api/items", {"title": "Ship it today", "priority": 1}, 64]])
        self.assertEqual(out["p"], "Captured sd:77: Ship it today")

    def test_a_note_reads_the_items_revision_then_posts_the_note(self):
        out = run_capture(self, """ANSWER = path => path === '/api/items/12/capture-context' ? [200, { item: { id: 12 }, revision: 'r'.repeat(64) }] : [200, {}];
  R.note = await fileCapture({ kind: 'note', title: 'Seen it', item: 12 });
  R.gets = OUT.gets; R.posts = OUT.posts;""")
        self.assertEqual(out["note"], "Note added to sd:12")
        self.assertEqual(out["gets"], ["/api/items/12/capture-context"])
        self.assertEqual(out["posts"], [["/api/items/12/notes", {"body": "Seen it", "kind": "comment", "revision": "r" * 64}, 64]])

    def test_the_box_says_a_captured_note_is_a_comment_and_where_the_other_kinds_are(self):
        # sd:13654: the box holds one line, and a question needs its Option lines, so a captured note stays a comment;
        # Details' Add note (test_v2_tasks) writes the five kinds, and the box points there.
        box = SHELL_JS[SHELL_JS.index("function openCapture("):SHELL_JS.index("modal(cap, inp);")]
        self.assertIn("`A comment on #${about.item}; Add note on its page writes the other kinds`", box)
        block = SHELL_JS[SHELL_JS.index("  // capture:start\n"):SHELL_JS.index("  // capture:end\n")]
        self.assertEqual(block.count("kind: 'comment'"), 1)

    def test_a_refusal_says_not_filed_and_no_answer_says_not_known(self):
        out = run_capture(self, """ANSWER = path => [400, { error: 'A title is required.' }];
  R.refused = await fileCapture({ kind: 'task', title: 'x' }).catch(e => e.message);
  ANSWER = path => { throw new TypeError('Load failed'); };
  R.lost = await fileCapture({ kind: 'task', title: 'x' }).catch(e => e.message);
  ANSWER = path => [201, {}];
  R.empty = await fileCapture({ kind: 'task', title: 'x' }).catch(e => e.message);
  R.noRow = await fileCapture({ kind: 'note', title: 'x', item: null }).catch(e => e.message);""")
        self.assertEqual(out["refused"], "Not filed: A title is required.")
        self.assertEqual(out["lost"], "Not known if it filed: Load failed. Look in Tasks before you capture it again.")
        self.assertEqual(out["empty"], "Not known if it filed: the server named no item. Look in Tasks before you capture it again.")
        self.assertEqual(out["noRow"], "Not filed: select a row that has an item first")

    def test_a_refused_capture_reopens_with_the_kind_priority_and_repo_the_operator_picked(self):
        # Review 2026-10-12 class pass: the reopened dialog kept the text but reset Kind, Priority and Repo to the defaults.
        reopen = re.search(r"if \(m\.startsWith\('Not filed'\)\) openCapture\(o, v(, [^)]*)?\)", SHELL_JS)
        self.assertIsNotNone(reopen)
        self.assertEqual(reopen.group(1), ", picks", "a refusal reopens without the operator's picks")
        self.assertIn("function openCapture(target, text = '', picks = null) {", SHELL_JS)
        self.assertIn("if (picks) { if (!f.querySelector(`[name=\"kind\"][value=\"${picks.kind}\"]`)?.disabled) f.kind.value = picks.kind; f.priority.value = String(picks.priority); }", SHELL_JS)
        self.assertIn("sel.value = captureRepo(list, picks ? picks.repo : hint);", SHELL_JS)
        # A repo the operator picked resolves from the list as any hint does; No repo stays No repo.
        out = run_capture(self, """const LIST = [{ path: '~/repos/one', name: 'one' }];
  R.got = [captureRepo(LIST, '~/repos/one'), captureRepo(LIST, '')];""")
        self.assertEqual(out["got"], ["~/repos/one", ""])

    def test_enter_in_the_capture_box_files_it_and_does_not_cancel(self):
        # Review 2026-10-12 edit-during-refresh check: the form's first button is Cancel, so the browser's implicit submit on
        # Enter closed the box with "no" and dropped the typed text. Enter in a field submits with the Capture button, as the
        # confirm dialog does; the required text still blocks an empty capture.
        box = SHELL_JS[SHELL_JS.index("function openCapture("):SHELL_JS.index("modal(cap, inp);")]
        self.assertLess(box.index('value="no" formnovalidate data-cancel>Cancel'), box.index('value="yes">Capture'))
        enter = ("if (e.key === 'Enter' && !e.isComposing && e.target.tagName === 'INPUT') { e.preventDefault(); "
                 "f.requestSubmit(f.querySelector('[value=\"yes\"]')); }")
        self.assertTrue(enter in box, "Enter in the capture box cancels it and drops the text")

    def test_the_repo_and_priority_go_with_the_capture_and_a_typed_p_wins(self):
        # sd:3521: the box's picks (the page's repo, P3 unless changed) are fields of the new item; p1 to p4 typed in the
        # title still sets the priority.
        out = run_capture(self, """ANSWER = (path, body) => [201, { item: { id: 78, title: body.title } }];
  await fileCapture({ kind: 'task', title: 'Fix it', priority: 3, repo: '~/repos/one' });
  await fileCapture({ kind: 'followup', title: 'Fix it p1', item: 5, priority: 3, repo: '' });
  await fileCapture({ kind: 'note', title: 'Seen', item: 5, priority: 3, repo: '~/repos/one' }).catch(() => null);
  R.posts = OUT.posts.map(p => p[1]);""")
        self.assertEqual(out["posts"][:2], [{"title": "Fix it", "priority": 3, "repo": "~/repos/one"},
                                            {"title": "Fix it", "priority": 1, "kind": "followup", "followup_of": 5}])

    def test_a_capture_with_no_repo_on_an_areas_page_is_that_areas(self):
        # The Home page stands for the home area (`Area(realm="home")`), so what is typed there with no repo is Home's and
        # not Personal's. A repo picked there, or any other page, files as before, and the command line says the same.
        out = run_capture(self, """ANSWER = (path, body) => [201, { item: { id: 79, title: body.title } }];
  window.SHELL_PLUGINS = [{ label: 'Home', route: '/home', area: { icon: 'house', realm: 'home' } },
    { label: 'Studio', route: '/studio', area: { icon: 'rocket' } }];
  const at = async page => { document.body.dataset.page = page; OUT.posts.length = 0;
    await fileCapture({ kind: 'task', title: 'Clean the gutters', priority: 3, repo: '' });
    await fileCapture({ kind: 'followup', title: 'Call the roofer', item: 5, priority: 3, repo: '' });
    await fileCapture({ kind: 'task', title: 'Fix the page', priority: 3, repo: '~/repos/one' });
    return { posts: OUT.posts.map(p => p[1]), lines: [captureCli({ kind: 'task', title: 'x', priority: 3, repo: '' }),
      captureCli({ kind: 'followup', title: 'x', item: 5, priority: 3, repo: '' }),
      captureCli({ kind: 'task', title: 'x', priority: 3, repo: '~/repos/one' }), captureCli({ kind: 'note', title: 'x', item: 5 })] }; };
  R.home = await at('Home'); R.studio = await at('Studio'); R.tasks = await at('Tasks');""")
        self.assertEqual(out["home"]["posts"], [{"title": "Clean the gutters", "priority": 3, "area": "home"},
                                                {"title": "Call the roofer", "priority": 3, "area": "home", "kind": "followup", "followup_of": 5},
                                                {"title": "Fix the page", "priority": 3, "repo": "~/repos/one"}])
        self.assertEqual(out["home"]["lines"], ["sd task add --no-repo --area home --priority 3 'x'",
                                                "sd task add --no-repo --area home --kind followup --priority 3 'x'",
                                                "cd ~/repos/one && sd task add --priority 3 'x'", "sd task note 5 'x' --kind comment"])
        for page in ("studio", "tasks"):
            with self.subTest(page):
                self.assertEqual(out[page]["posts"], [{"title": "Clean the gutters", "priority": 3},
                                                      {"title": "Call the roofer", "priority": 3, "kind": "followup", "followup_of": 5},
                                                      {"title": "Fix the page", "priority": 3, "repo": "~/repos/one"}])
                self.assertEqual(out[page]["lines"], ["sd task add --no-repo --priority 3 'x'", "sd task add --no-repo --kind followup --priority 3 'x'",
                                                      "cd ~/repos/one && sd task add --priority 3 'x'", "sd task note 5 'x' --kind comment"])

    def test_a_capture_on_a_page_under_an_areas_page_is_that_areas_too(self):
        # A page that names no realm and sits under an area's page (a pond page under Home) is that area's, by the rule
        # `places.owner_areas` places its rows by: one level up, and only an entry that stands for an area.
        out = run_capture(self, """ANSWER = (path, body) => [201, { item: { id: 80, title: body.title } }];
  window.SHELL_PLUGINS = [{ label: 'Home', route: '/home', area: { icon: 'house', realm: 'home' } },
    { label: 'Pond', route: '/pond', area: { icon: 'waves', under: 'Home' } },
    { label: 'Fish', route: '/fish', area: { icon: 'waves', under: 'Pond' } },
    { label: 'Agenda', route: '/agenda', area: { icon: 'calendar', under: 'Today' } }];
  const at = async page => { document.body.dataset.page = page; OUT.posts.length = 0;
    await fileCapture({ kind: 'task', title: 'Clean the filter', priority: 3, repo: '' });
    await fileCapture({ kind: 'task', title: 'Fix the page', priority: 3, repo: '~/repos/one' });
    return { posts: OUT.posts.map(p => p[1]), line: captureCli({ kind: 'task', title: 'x', priority: 3, repo: '' }) }; };
  R.pond = await at('Pond'); R.fish = await at('Fish'); R.agenda = await at('Agenda');""")
        self.assertEqual(out["pond"], {"posts": [{"title": "Clean the filter", "priority": 3, "area": "home"},
                                                 {"title": "Fix the page", "priority": 3, "repo": "~/repos/one"}],
                                       "line": "sd task add --no-repo --area home --priority 3 'x'"})
        for page in ("fish", "agenda"):
            with self.subTest(page):
                self.assertEqual(out[page], {"posts": [{"title": "Clean the filter", "priority": 3},
                                                       {"title": "Fix the page", "priority": 3, "repo": "~/repos/one"}],
                                             "line": "sd task add --no-repo --priority 3 'x'"})

    def test_the_page_repo_resolves_by_path_or_name_and_an_unknown_one_is_no_default(self):
        out = run_capture(self, """const LIST = [{ path: '~/repos/one', name: 'one' }, { path: '~/repos/two', name: 'two' }];
  R.byPath = captureRepo(LIST, '~/repos/two'); R.byName = captureRepo(LIST, 'one'); R.byOwner = captureRepo(LIST, 'someone/two');
  R.unknown = captureRepo(LIST, 'three'); R.none = captureRepo(LIST, null); R.empty = captureRepo([], '~/repos/one');""")
        self.assertEqual([out[k] for k in ("byPath", "byName", "byOwner", "unknown", "none", "empty")],
                         ["~/repos/two", "~/repos/one", "~/repos/two", "", "", ""])

    def test_the_command_line_names_the_repo_and_priority_it_files(self):
        out = run_capture(self, """R.lines = [captureCli({ kind: 'task', title: "it's", priority: 3, repo: '~/repos/one' }),
  captureCli({ kind: 'followup', title: 'x', item: 5, priority: 2, repo: '' }),
  captureCli({ kind: 'note', title: 'x', item: 5, priority: 3, repo: '~/repos/one' }),
  captureCli({ kind: 'task', title: 'x', priority: 4, repo: '/tmp/a b' })];""")
        self.assertEqual(out["lines"], ["cd ~/repos/one && sd task add --priority 3 'it'\\''s'",
                                        "sd task add --no-repo --kind followup --priority 2 'x'",
                                        "sd task note 5 'x' --kind comment",
                                        "cd '/tmp/a b' && sd task add --priority 4 'x'"])

    def test_the_box_offers_the_pickers_with_p3_and_the_pages_repo_as_defaults(self):
        self.assertIn("window.PAGE_REPO", SHELL_JS)
        box = re.search(r"function openCapture\(.*?\n  \}\n", SHELL_JS, re.S).group(0)
        self.assertRegex(box, r'name="priority" value="\$\{n\}"\$\{n === 3 \? html` checked` : ..\}')
        self.assertIn('id="cap-repo"', box)
        self.assertIn('aria-keyshortcuts="Alt+R"', box)
        for page in ("management.js", "tasks.js", "today.js"):
            with self.subTest(page):
                self.assertIn("window.PAGE_REPO =", PAGE_JS[page])

    def test_the_dialog_files_through_the_page_hook_or_the_default_and_never_toasts_captured_itself(self):
        close = re.search(r"cap\.onclose = .*?\n    modal\(cap, inp\);", SHELL_JS, re.S)
        self.assertIsNotNone(close)
        self.assertIn("(window.SHELL_CAPTURE || fileCapture)(", close.group(0))
        self.assertNotIn("'Captured'", close.group(0))
        self.assertNotIn("Note added", close.group(0))

    #: The pages that do more than file (every other page files through the shell), and whether each reads again after a
    #: note, a task and a feedback. Today's and Briefs' hooks filed the same POST the shell now files (sd:3520). A feedback
    #: is never about the item an item page shows, and reading a brief there again marks it read (sd:15969).
    HOOKS = {"item.js": {"note": 1, "task": 1, "feedback": 0}, "review.js": {"task": 0, "feedback": 0}, "tasks.js": {"task": 1, "feedback": 1}}

    def test_each_page_hook_forwards_the_whole_request_and_reads_again_only_what_it_changed(self):
        self.assertEqual(sorted(name for name, js in PAGE_JS.items() if re.search(r"SHELL_CAPTURE\s*=[^=]", js)), sorted(self.HOOKS))
        asked = {"note": {"kind": "note", "title": "Seen", "item": 5}, "task": {"kind": "task", "title": "Fix it", "item": 5, "priority": 2, "repo": "~/repos/one"},
                 "feedback": {"kind": "feedback", "feedback": {"text": "It jumped", "page": "Tasks", "snapshot": "<p>x</p>"}}}
        for name, reads in self.HOOKS.items():
            hook = re.search(r"^  window\.SHELL_CAPTURE = .*?\};$", PAGE_JS[name], re.S | re.M)
            assert hook, f"{name} sets no hook"
            for kind, count in reads.items():
                with self.subTest(name, kind=kind):
                    out = run_js(f"""let reads = 0; const load = async () => {{ reads += 1; }}, reread = load;
  window.shell = {{ fileCapture: async o => {{ R.sent = JSON.parse(JSON.stringify(o)); R.filed = typeof o.filed; return 'Filed sd:7'; }} }};
{hook.group(0)}
  R.said = await window.SHELL_CAPTURE({{ ...{json.dumps(asked[kind])}, filed: () => {{}} }}); R.reads = reads;""")
                    self.assertEqual(out, {"sent": asked[kind], "filed": "function", "said": "Filed sd:7", "reads": count})


class TheChat(unittest.TestCase):
    """sd:5294: the pane posts the question with the page's row and shows the answer, or a failure that says no answer."""

    def test_the_box_opts_out_of_writing_extension_overlays(self):
        # sd:5455: Grammarly and LanguageTool drew badges over the box's border.
        box = re.search(r'<textarea id="chat-input"[^>]*>', SHELL_JS).group(0)
        for attr in ('data-gramm="false"', 'data-gramm_editor="false"', 'data-enable-grammarly="false"', 'data-lt-active="false"'):
            self.assertIn(attr, box)

    def run_chat(self, body):
        block = re.search(r"^  // chat:start\n(.*?)^  // chat:end$", SHELL_JS, re.S | re.M)
        self.assertIsNotNone(block, "shell.js has no chat:start block, so the pane posts nothing")
        return run_js(block.group(1) + body)

    def test_the_question_goes_with_the_row_and_the_answer_comes_back(self):
        out = self.run_chat("""ANSWER = () => [200, { answer: 'Line one\\nLine two', where: '/r' }];
  const row = chatRow({ id: 't12', type: 'item', label: '#12 Plan', item: 12, title: 'not sent' });
  R.answer = await askChat({ scope: 'tasks', page: 'Tasks', selected: row, text: 'What is left?' });
  R.posts = OUT.posts;
  R.rows = [chatRow(null), chatRow({ id: 4, type: 'brief', label: 'x' }), chatRow({ id: 'a', item: 'n/a' })];""")
        self.assertEqual(out["answer"], {"text": "Line one\nLine two", "failed": False})
        self.assertEqual(out["posts"], [["/api/chat", {"scope": "tasks", "page": "Tasks", "text": "What is left?",
                                         "selected": {"id": "t12", "type": "item", "label": "#12 Plan", "item": 12}}, 64]])
        self.assertEqual(out["rows"], [None, {"id": "4", "type": "brief", "label": "x", "item": None},
                                       {"id": "a", "type": "", "label": "", "item": None}])

    def test_a_refusal_shows_the_servers_words_and_no_reply_says_so(self):
        out = self.run_chat("""ANSWER = () => [409, { error: 'A chat answer is still running; ask again when it is shown.' }];
  R.busy = await askChat({ text: 'x' });
  ANSWER = () => [504, { error: 'No answer: claude -p gave no answer in 120 s.' }];
  R.slow = await askChat({ text: 'x' });
  ANSWER = () => { throw new TypeError('Load failed'); };
  R.lost = await askChat({ text: 'x' });
  ANSWER = () => [200, {}];
  R.empty = await askChat({ text: 'x' });""")
        self.assertEqual(out["busy"], {"text": "A chat answer is still running; ask again when it is shown.", "failed": True})
        self.assertEqual(out["slow"], {"text": "No answer: claude -p gave no answer in 120 s.", "failed": True})
        self.assertEqual(out["lost"], {"text": "No answer: the dashboard did not reply (Load failed).", "failed": True})
        self.assertEqual(out["empty"], {"text": "No answer: the server sent none.", "failed": True})

    def test_an_answer_draws_its_markdown_and_a_failure_stays_text(self):
        """sd:14379: the pane printed ** and backticks as typed. An answer draws bold, lists and inline code; a failure
        is the server's words, drawn as text; markup in either is escaped."""
        out = self.run_chat("""
  R.answer = chatAnswer('**Next:** run `make test`.\\n\\n- one\\n- two\\n\\n1. first\\n\\n<b>raw</b>', false).text;
  R.failed = chatAnswer('No answer: **x** `y`', true).text;""")
        self.assertEqual(out["answer"], '<div class="answer"><p><strong>Next:</strong> run <code>make test</code>.</p>'
                                        "<ul><li>one</li><li>two</li></ul><ol><li>first</li></ol>"
                                        "<p>&lt;b&gt;raw&lt;/b&gt;</p></div>")
        self.assertEqual(out["failed"], '<p class="failed">No answer: **x** `y`</p>')

    def test_an_answers_lines_stay_lines(self):
        """Review of sd:14379: a brief's renderer joins a paragraph's lines, so two commands on two lines drew as one
        invalid command. An answer keeps each line break; a brief still joins them, as the server's renderer does."""
        out = self.run_chat("""
  R.answer = chatAnswer('Run:\\nsd task show 1\\nsd task note 1 x', false).text;
  R.brief = markdown('one\\ntwo').text;""")
        self.assertEqual(out["answer"], '<div class="answer"><p>Run:<br>sd task show 1<br>sd task note 1 x</p></div>')
        self.assertEqual(out["brief"], "<p>one two</p>")

    def test_the_mockup_line_is_gone_from_the_built_dashboard(self):
        self.assertNotIn("No chat backend is connected", SHELL_JS)
        self.assertIn(".msg p.failed { white-space: pre-wrap;", SHELL_CSS)


class TheActBar(unittest.TestCase):
    """sd:3464, sd:3444: the Details Act area holds the buttons; the CLI lines and the off and copy-only notes fold away."""

    def test_the_cli_section_is_a_details_element_closed_by_default(self):
        bar = re.search(r"  function bar\(id\) \{.*?\n  \}\n", SHELL_JS, re.S).group(0)
        self.assertIn('<details class="cli-all"><summary>Same thing from the CLI</summary>', bar)
        self.assertNotIn("<details class=\"cli-all\" open", bar)
        self.assertNotIn("<h3>Same thing from the CLI</h3>", bar)
        # Nothing explains a command between the buttons and the fold: the off reasons are inside it.
        self.assertRegex(bar, r'</div>\s*<details class="cli-all">')

    def test_a_command_whose_job_runs_shows_as_a_turning_button_not_an_off_line(self):
        """pack sd:7675: Run now on a running job is off (launchd refuses a second start), so the bar folded it away and
        nothing said the job runs. A command whose `busy(o)` holds shows as its button, disabled and aria-busy, with the
        turning icon and words that say it runs; reduced motion holds the icon still."""
        bar = re.search(r"  function bar\(id\) \{.*?\n  \}\n", SHELL_JS, re.S).group(0)
        R = run_js("""const tipOf = c => c.label, cliOf = c => c.cli(), noCli = () => false,
  executes = () => true, offWhy = (c, o) => { const w = c.when ? c.when(o) : true; return w === true ? '' : w; };
const REGS = [{ id: 'jobs.retry', on: 'job', label: 'Run now', key: 't', cli: () => 'sd jobs retry x', when: o => !o.running || 'the job is already running', busy: o => o.running },
  { id: 'jobs.cancel', on: 'job', label: 'Cancel', key: 'x', cli: () => 'sd jobs cancel x', when: o => o.running || 'not running', primary: o => o.running }];
const OBJ = new Map([['job:a', { type: 'job', running: true }], ['job:b', { type: 'job', running: false }]]), cmdsFor = o => REGS.filter(c => c.on === o.type);
""" + bar + "R.on = String(bar('job:a')); R.idle = String(bar('job:b'));")
        self.assertRegex(R["on"], r'<button class="btn quiet" type="button" data-cmd="jobs.retry"[^>]* disabled aria-busy="true"><svg class="i" aria-hidden="true"><use href="#i-rotate-ccw"/></svg>Running')
        self.assertRegex(R["on"], r'<button class="btn" type="button" data-cmd="jobs.cancel"')
        self.assertNotIn("<b>Run now</b> is off", R["on"])
        self.assertNotIn("aria-busy", R["idle"])
        rules = re.findall(r"([^{}]+)\{([^{}]*)\}", re.sub(r"/\*.*?\*/", "", SHELL_CSS, flags=re.S))
        turn = [sel for sel, body in rules if '[aria-busy="true"]' in sel and "svg" in sel and "animation:" in body and "none" not in body]
        self.assertTrue(turn, "no rule turns a busy button's icon")
        still = re.search(r"@media \(prefers-reduced-motion: reduce\) \{[^@]*?\[aria-busy=\"true\"\][^{]*svg[^{]*\{ animation: none; \}", SHELL_CSS)
        self.assertIsNotNone(still, "reduced motion does not hold the busy icon still")

    def test_a_row_that_holds_no_line_for_its_command_draws_the_bar_and_says_dashboard_only(self):
        """sd:15862: Health's "merge not read" row holds no `cli`, and Re-check reads the row's (`cli: o => o.cli`). The
        bar then called `.replace` on undefined and the Machine view drew nothing. No line is no CLI, never a throw."""
        bar = re.search(r"  function bar\(id\) \{.*?\n  \}\n", SHELL_JS, re.S).group(0)
        own = "".join(re.search(rf"  const {name} = .*\n", SHELL_JS).group(0) for name in ("cliOf", "noCli"))
        R = run_js("const tipOf = c => c.label, executes = () => true, offWhy = () => '';\n" + own + """
const REGS = [{ id: 'check.recheck', on: 'check', label: 'Re-check', key: 'e', cli: o => o.cli },
  { id: 'check.note', on: 'check', label: 'Note', cli: () => 'no CLI: view state' }];
const OBJ = new Map([['build:unread', { type: 'check' }], ['aws', { type: 'check', cli: 'sd health' }]]), cmdsFor = o => REGS.filter(c => c.on === o.type);
""" + bar + "R.none = String(bar('build:unread')); R.line = String(bar('aws'));")
        self.assertIn('<p class="why"><b>Re-check</b> has no CLI; it is dashboard only.</p>', R["none"])
        self.assertIn('<p class="why"><b>Note</b> has no CLI: view state.</p>', R["none"])
        self.assertIn("sd health", R["line"])
        self.assertNotIn("<b>Re-check</b> has no CLI", R["line"])

    def test_a_help_icon_with_a_command_copies_it_when_pressed(self):
        click = re.search(r"document\.addEventListener\('click', e => \{\n(?:    .*\n)?    const b = e\.target\.closest\('\.help'\);.*?\}, true\);", SHELL_JS, re.S)
        self.assertIsNotNone(click)
        self.assertIn("if (b.dataset.copy) copy(b.dataset.copy);", click.group(0))


# How-to and legend words that sd:5733 moved out of view text, captions and table headers into the help line.
HOWTO = re.compile(r"\b(Drag|[Pp]ress \d|Tap|[Cc]lick|or use Move to)\b|Run now starts|lamps per piece")


class TheTableHelp(unittest.TestCase):
    """sd:5733: how to work a table and what its marks mean sit in one help line under it; its header keeps what it is."""

    def test_the_help_line_draws_the_legend_then_the_how_to(self):
        R = run_js("""R.both = String(list.help('Tap a job to see its reports.', [[html`<span class="g-ok">●</span>`, 'ran clean']]));
R.text = String(list.help('Drag a card.')); R.none = String(list.help(''));""")
        self.assertEqual(R["both"], '<p class="list-help"><span class="key"><span class="g-ok">●</span> ran clean</span>'
                                    '<span>Tap a job to see its reports.</span></p>')
        self.assertEqual(R["text"], '<p class="list-help"><span>Drag a card.</span></p>')
        self.assertEqual(R["none"], "")

    def test_no_view_text_caption_or_table_header_holds_how_to_or_legend_words(self):
        heads = []
        for page in page_files("html"):
            text = page.read_text(encoding="utf-8")
            heads += [(page.name, t) for t in re.findall(r"<caption[^>]*>(.*?)</caption>", text, re.S)]
            heads += [(page.name, t) for t in re.findall(r'<div class="panel-head">\s*<div>(.*?)</div>', text, re.S)]
        for name, js in PAGE_JS.items():
            heads += [(name, t) for t in re.findall(r"const SUB = \{(.*?)\};", js, re.S)]
            heads += [(name, t) for t in re.findall(r"(?:'subhead'|'cad-caption'|sub\.textContent =)[^;]*", js)]
        self.assertTrue(any(name == "tasks.js" for name, _ in heads), "the walk found no Tasks view text")
        for name, text in heads:
            with self.subTest(name, text=text[:60]):
                self.assertNotRegex(text, HOWTO)

    def test_each_moved_text_is_in_its_tables_help_line(self):
        for name, text in (("tasks.js", PAGE_JS["tasks.js"]),):
            with self.subTest(name):
                self.assertTrue("list.help(" in text or 'class="list-help"' in text)
        self.assertIn(".list-help {", SHELL_CSS)


# The shell's keys, as shell.js has them: the Keys section's keydown handler, after its chord counter.
KEYS_JS = re.search(r"^  let chord = 0;\n(  document\.addEventListener\('keydown', .*?^  \}\);)$", SHELL_JS, re.S | re.M).group(1)
# What the handler reads from the rest of the shell: no overlay open, one selected row (selId), and a record of what ran.
KEYS_STUBS = r"""
const pal = { open: false }, pop = { hidden: true }, menuEl = { hidden: true, contains: () => false }, pane = { hasAttribute: () => false };
const rail = { hasAttribute: () => false }, body = { dataset: {} }, keys = {}, t = { querySelector: () => null }, CHORDS = {};
let chord = 0, pinned = null, tUndo = null, selId = 'row-1';
const ran = n => () => { OUT.ran = (OUT.ran || []).concat(n); };
const openPal = ran('palette'), hideHelp = ran('hideHelp'), closeMenu = ran('closeMenu'), closePane = ran('closePane'), setMenu = () => {};
const shiftClear = () => false, go = ran('go'), step = () => false, flipTime = ran('flipTime'), openMenu = ran('menu'), openCapture = ran('capture');
const openChat = ran('chat'), setRail = ran('rail'), setPane = ran('pane'), openPane = ran('pane'), modal = ran('keys'), wide = () => true;
const commands = { pick: ran('pick') };
document.addEventListener('shell:open', e => { OUT.opened = e.detail; });
// An element of tag with attributes attrs: matches() reads the simple selectors the handler names (tag, .class, [attr], [attr="v"]).
const el = (tag, attrs = {}, cls = []) => ({ tagName: tag.toUpperCase(), closest: () => null,
  matches: list => list.split(',').some(s => { const m = /^([a-z]*)((?:\.[\w-]+)*)((?:\[[^\]]+\])*)$/.exec(s.trim()); if (!m) throw new Error('selector ' + s);
    return (!m[1] || m[1] === tag) && (m[2].match(/[\w-]+/g) || []).every(c => cls.includes(c))
      && (m[3].match(/\[[^\]]+\]/g) || []).every(a => { const [, k, v] = /^\[([\w-]+)(?:="([^"]*)")?\]$/.exec(a); return k in attrs && (v === undefined || attrs[k] === v); }); }) });
const press = (key, target) => { const e = { key, target, prevented: false, preventDefault() { e.prevented = true; } };
  OUT.opened = null; DOC_LISTENERS.keydown.forEach(f => f(e)); return { prevented: e.prevented, opened: OUT.opened }; };
"""


def run_keys(body):
    """The shell's keydown handler over the stand-in document, with KEYS_STUBS; body sets R."""
    script = (STAND_IN + KEYS_STUBS + KEYS_JS + "\nvar R = {};\ntry {\n" + body + "\n} catch (e) { OUT.error = String(e) + ' ' + e.stack; }\n"
              + "function run() { OUT.R = R; return JSON.stringify(OUT); }\n")
    result = subprocess.run([OSASCRIPT, "-l", "JavaScript", "-e", script], capture_output=True, text=True, timeout=60, check=False)
    if result.returncode:
        raise AssertionError(result.stderr)
    out = json.loads(result.stdout)
    if out["error"]:
        raise AssertionError(out["error"])
    return out["R"]


class AnOpenEditor(unittest.TestCase):
    """sd:11887 class pass (typed text lost): two shell paths replaced an open editor's text. Cmd-K opened the palette
    over an open dialog, and a command run from it reused the one confirm dialog, dropping what was typed; a button
    drawn before its command went off still opened the editor, whose text the command then refused."""

    def test_the_command_key_leaves_an_open_dialog_alone(self):
        R = run_keys("""const cmdK = () => { const e = { key: 'k', metaKey: true, target: el('textarea'), preventDefault() {} };
  DOC_LISTENERS.keydown.forEach(f => f(e)); };
let open = null; document.querySelector = sel => sel === 'dialog[open]' ? open : null;
cmdK(); R.none = OUT.ran || []; OUT.ran = [];
open = { open: true }; cmdK(); R.dialog = OUT.ran || []; OUT.ran = [];
pal.open = true; pal.close = ran('close palette'); open = pal; cmdK(); R.palette = OUT.ran || [];""")
        self.assertEqual(R["none"], ["palette"], "the stand-in reaches the shell's Cmd-K")
        self.assertEqual(R["dialog"], [])
        self.assertEqual(R["palette"], ["close palette"])

    # The shell's run(c, o) and runLive(c, o), which the drawn buttons, the menu and the palette call, as shell.js has
    # them, with what they read from the rest of the shell.
    RUN_JS = re.search(r"^  const actOf = .*?^  function runLive\(c, o\) \{.*?\n", SHELL_JS, re.S | re.M)
    OFF_JS = re.search(r"^  const offWhy = .*?\n", SHELL_JS, re.M)

    def test_a_command_gone_off_since_its_button_was_drawn_opens_nothing(self):
        assert self.RUN_JS is not None and self.OFF_JS is not None, "shell.js's run or offWhy moved"
        # osascript calls the script's run(), so the shell's run is read as shellRun.
        shell_run = (self.RUN_JS.group(0).replace("  function run(c, o) {", "  function shellRun(c, o) {")
                     .replace("; } run(c, o); }", "; } shellRun(c, o); }"))
        self.assertIn("shellRun(c, o); }\n", shell_run)
        script = (STAND_IN + self.OFF_JS.group(0) + r"""
OUT.confirms = []; OUT.toasts = []; OUT.ran = [];
const confirmAction = a => { OUT.confirms.push(a.title); return new Promise(() => {}); };
const runOne = c => { OUT.ran.push(c.id); return 'ran'; }, thenable = x => !!(x && x.then), settleOne = () => {};
const toast = m => { OUT.toasts.push(m); }, cliOf = () => '', noCli = () => true, asksFirst = () => false, refocus = () => {}, body = {};
""" + shell_run + r"""
var R = {}; let pending = false;
const c = { id: 'routine.edit', label: 'Edit routine', risk: 'confirm', fields: () => [{ name: 'body' }],
  when: () => pending ? 'a save of this routine is still pending' : true };
const o = { id: 'cron:digest', type: 'job', label: 'digest' };
runLive(c, o); R.on = OUT.confirms.length; pending = true; runLive(c, o); R.off = OUT.confirms.length; R.toasts = OUT.toasts;
function run() { OUT.R = R; return JSON.stringify(OUT); }
""")
        result = subprocess.run([OSASCRIPT, "-l", "JavaScript", "-e", script], capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        R = json.loads(result.stdout)["R"]
        self.assertEqual((R["on"], R["off"]), (1, 1))
        self.assertEqual(R["toasts"], ["Edit routine is off: a save of this routine is still pending"])


class TheFilterPick(unittest.TestCase):
    """sd:6254: the operator's Repo pick on Tasks did not work. A pick's summary grew with the picked name, so the control
    wrapped to the next line of the filter bar and its open menu left the pointer: the next click landed outside and closed
    it. And Enter on a focused summary opened the selected row, not the menu, on every page with a selected row."""

    def test_a_multi_pick_keeps_its_size_whatever_is_picked(self):
        R = run_js("""const opts = [['system', 'system'], ['sd-workflow', 'sd-workflow'], ['hoa', 'hoa']];
R.none = String(list.pick('repo', 'Repo', opts, new Set(), { multi: true }));
R.one = String(list.pick('repo', 'Repo', opts, new Set(['sd-workflow']), { multi: true }));
R.two = String(list.pick('repo', 'Repo', opts, new Set(['system', 'hoa']), { multi: true }));""")
        summary = {k: re.search(r"<summary[^>]*>(.*?)</summary>", v, re.S).group(1) for k, v in R.items()}
        shown = {k: re.search(r'<span id="f-repo-v">([^<]*)</span>', s).group(1) for k, s in summary.items()}
        self.assertEqual(shown, {"none": "All", "one": "sd-workflow", "two": "2 picked"})
        # Beside the shown label, every summary holds the same labels out of sight: each one it can show, as a select's
        # options size it, so the pill is as wide as its widest label whatever is picked.
        rest = {k: s.replace(f'<span id="f-repo-v">{shown[k]}</span>', "") for k, s in summary.items()}
        self.assertEqual(rest["none"], rest["one"])
        self.assertEqual(rest["none"], rest["two"])
        self.assertEqual(rest["none"], '<span class="fpick-size" aria-hidden="true"><span>All</span><span>3 picked</span>'
                                       '<span>system</span><span>sd-workflow</span><span>hoa</span></span>')
        # They share the shown label's one grid cell and take no space or paint of their own.
        self.assertIn(".fpick > summary { display: grid; }", SHELL_CSS)
        self.assertIn(".fpick > summary > span, .fpick-size > span { grid-area: 1 / 1; overflow: hidden; text-overflow: ellipsis; }", SHELL_CSS)
        self.assertIn(".fpick-size { display: contents; visibility: hidden; }", SHELL_CSS)

    def test_a_single_pick_with_no_all_option_lists_its_choices_alone(self):
        """sd:15980: a view choice has no All, so `all: null` leaves the option out; every other single pick keeps it."""
        R = run_js("""const opts = [['table', 'Table'], ['flow', 'Flow']];
R.none = String(list.pick('view', 'View', opts, 'flow', { all: null }));
R.all = String(list.pick('view', 'View', opts, 'flow'));""")
        self.assertIn('data-pick="view"><option value="table">Table</option><option value="flow" selected>Flow</option></select>', R["none"])
        self.assertIn('data-pick="view"><option value="">All</option><option value="table">Table</option>', R["all"])

    def test_a_date_range_is_one_dropdown_in_one_set_of_words(self):
        """sd:15980: the page names its own address words; the label and the words shown are the shell's."""
        R = run_js("""R.past = String(list.range('range', ['1h', '24h', '7d', '30d', '6mo'], '7d', { '30d': 'no rows yet' }));
R.days = String(list.range('days', ['1', '7', '30'], '30')); R.any = String(list.range('age', ['', '7', '30'], '')); R.today = String(list.range('window', ['today', '1y', 'all'], 'today'));""")
        self.assertIn('<label class="label" for="f-range">Range</label><select id="f-range" class="fsel" data-pick="range"><option value="1h">1 hour</option>'
                      '<option value="24h">1 day</option><option value="7d" selected>7 days</option><option value="30d" disabled title="no rows yet">30 days</option>'
                      '<option value="6mo">6 months</option></select>', R["past"])
        self.assertIn('<option value="1">1 day</option><option value="7">7 days</option><option value="30" selected>30 days</option></select>', R["days"])
        self.assertIn('data-pick="age"><option value="" selected>Any</option><option value="7">7 days</option>', R["any"])
        self.assertIn('<option value="today" selected>Today</option><option value="1y">1 year</option><option value="all">All</option></select>', R["today"])

    def test_no_page_draws_a_date_range_another_way(self):
        """sd:15980 (operator 2026-12-26): one look for a date range. The label Range and a span as a control's word are
        written once, in shell.list.range; each page below calls it, and a page that draws its own fails here."""
        span = r"\d+ ?(?:h|d|w|mo|m|y|hours?|days?|weeks?|months?|years?)"
        own = re.compile(rf"""['"](?:Time r|R)ange['"],\s*(?:\[|html|[A-Z])|aria-label="(?!Help)[^"]*(?:[Rr]ange|[Ww]indow)"|data-range|<(?:button|option)[^>]*>{span}</|(?:label|id): '{span}'""")
        files = sorted([*page_files("js"), *page_files("html")])
        found = {f.name: own.findall(f.read_text(encoding="utf-8")) for f in files if f.name != "shell.js"}
        self.assertEqual({name: hits for name, hits in found.items() if hits}, {})
        for old in ('<button type="button" data-range="7d">7d</button>', "fseg('range', 'Range', [{ v: '1h' }])", '<div class="chips" aria-label="Range">',
                    "{ id: '7d', label: '7d' }", '<button class="chip">30 d</button>'):
            self.assertRegex(old, own, "the pattern knows each way a page drew one before")
        calls = {f.name for f in files if f.name != "shell.js" and re.search(r"(?:list\.|\{)range\('", f.read_text(encoding="utf-8"))}
        self.assertEqual(calls, {"activity.js", "briefs.js", "cadence.js", "designs.js", "lane-runs.js", "messages.js", "metrics.js", "today.js", "topics.js"})

    def test_enter_on_a_pick_summary_opens_its_menu_not_the_selected_row(self):
        R = run_keys("""R.summary = press('Enter', el('summary'));
R.row = press('Enter', el('div', { 'data-id': 'row-1' }));
R.button = press('Enter', el('button'));""")
        self.assertEqual(R["row"], {"prevented": True, "opened": "row-1"}, "the stand-in reaches the shell's Enter")
        self.assertEqual(R["button"], {"prevented": False, "opened": None})
        self.assertEqual(R["summary"], {"prevented": False, "opened": None})

    # The shell's open-menu rules, as shell.js has them: toggle, a press outside, focus leaving.
    MENU_JS = re.search(r"^  // A filter dropdown in use stays open across a redraw;.*?\n\n", SHELL_JS, re.S | re.M).group(0)

    def test_a_tap_on_a_box_keeps_the_menu_open_where_the_browser_focuses_an_ancestor(self):
        """sd:6254, the operator's iPad: WebKit does not focus a checkbox on a press. A tap on a box moved focus from the
        summary to <main tabindex="-1">, its focusable ancestor; the focusout rule read that as focus leaving the menu and
        shut it on mousedown, so the click fell on what lay under it and nothing was picked. Chrome focuses the box."""
        R = run_keys(self.MENU_JS + r"""
// A tree: main > details.fpick[open] > summary, input; and a button outside the menu.
const node = (name, parent, extra = {}) => Object.assign({ name, parent,
  contains(n) { for (; n; n = n.parent) if (n === this) return true; return false; },
  closest(sel) { for (let n = this; n; n = n.parent) if (sel.split(', ').includes('details.fpick[open]') && n.name === 'details' && n.open) return n; return null; } }, extra);
const main = node('main', null), menu = node('details', main, { open: true }), summary = node('summary', menu), box = node('input', menu);
const outside = node('button', main);
const blur = (target, relatedTarget) => { menu.open = true; DOC_LISTENERS.focusout.forEach(f => f({ target, relatedTarget })); return menu.open; };
R.toMain = blur(summary, main); R.fromBoxToMain = blur(box, main); R.toBox = blur(summary, box); R.toNothing = blur(summary, null);
R.toOutside = blur(summary, outside);""")
        self.assertTrue(R["toMain"], "a press on a box moved focus to an ancestor and shut the menu")
        self.assertTrue(R["fromBoxToMain"])
        self.assertTrue(R["toBox"])
        self.assertTrue(R["toNothing"])
        self.assertFalse(R["toOutside"], "focus leaving for a control outside still shuts it")


class TheSharedRules(unittest.TestCase):
    """sd:2588: shell.css holds each shared annunciator and ledger rule once; no page repeats one."""

    def test_shell_css_holds_each_shared_rule_and_no_page_repeats_it(self):
        for rule in SHARED:
            self.assertEqual(SHELL_CSS.count(rule), 1, rule)
            for name, css in PAGE_CSS.items():
                with self.subTest(name, rule=rule[:30]):
                    self.assertNotIn(rule, css)

    def test_no_page_restyles_the_lamp_or_the_ledger(self):
        for name, css in PAGE_CSS.items():
            with self.subTest(name):
                self.assertEqual([m.group(0).strip() for m in SHELL_ONLY.finditer(wide(css))], [])

    def test_the_shell_leaves_the_lamp_to_the_foundation_strip(self):
        self.assertEqual([m.group(0).strip() for m in LAMP_ONLY.finditer(wide(SHELL_CSS))], [])
        self.assertTrue(LAMP_ONLY.search(wide((STATIC / "annunciator-strip.css").read_text(encoding="utf-8"))),
                        "the pattern finds the strip's own lamp rules")

    def test_a_disabled_quiet_button_reads_as_off(self):
        """sd:16234: `.btn.quiet` weighs what `.btn:disabled` does and came later, so an off quiet button kept its ink."""
        states = {".btn", ".btn:hover", ".btn.quiet", ".btn.quiet:hover", ".btn:disabled", ".btn.quiet:disabled"}
        won = {}
        css = re.sub(r"/\*.*?\*/", "", SHELL_CSS, flags=re.S)
        for selectors, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css):
            for sel in states & {s.strip() for s in selectors.split(",")}:
                weight = len(re.findall(r"[.:]", sel))
                for prop, value in re.findall(r"([\w-]+):\s*([^;]+);", body):
                    if weight >= won.get(prop, (0, ""))[0]:
                        won[prop] = (weight, value)
        self.assertEqual({prop: won[prop][1] for prop in ("color", "border-color", "background", "cursor")},
                         {"color": "var(--color-muted)", "border-color": "var(--color-rule)",
                          "background": "transparent", "cursor": "not-allowed"})

    def test_no_rule_lays_a_buttons_icon_label_and_count_on_lines_of_their_own(self):
        """sd:5729: shell.css's .btn is one nowrap flex line; HOA's touch rule made its toolbar buttons inline-grid, so on
        an iPad Acknowledge all stacked its icon, label and count. No rule on a .btn may make it a grid or let it wrap."""
        self.assertRegex(SHELL_CSS, r"\.btn \{[^}]*display: inline-flex;[^}]*white-space: nowrap;")
        for name, css in {**PAGE_CSS, "shell.css": SHELL_CSS}.items():
            found = []
            for m in re.finditer(r"([^{}]+)\{([^{}]*)\}", re.sub(r"/\*.*?\*/", "", css, flags=re.S)):
                # Split the selector list at its top-level commas: a :not(.a, .b) holds commas of its own.
                selectors = [sel.strip() for sel in re.split(r",(?![^(]*\))", m.group(1))]
                if re.search(r"display:\s*(inline-)?grid|white-space:\s*(normal|pre-wrap)", m.group(2)):
                    found += [sel for sel in selectors if re.search(r"\.btn(\.[\w-]+|\[[^\]]*\]|:[\w-]+)*$", sel)]
            with self.subTest(name):
                self.assertEqual(found, [])

    def test_a_due_or_when_cell_keeps_its_date_on_one_line_and_no_page_lets_it_wrap(self):
        """sd:6185: shell.css's one date-cell rule holds every Due and When cell to one line; no page loosens it, even in
        a narrow container, and none sets a width for it."""
        self.assertRegex(SHELL_CSS, r"(?m)^td:is\(\.due, \.when\) \{ white-space: nowrap; \}")
        for name, css in PAGE_CSS.items():
            found = []
            for m in re.finditer(r"([^{}]+)\{([^{}]*)\}", re.sub(r"/\*.*?\*/", "", css, flags=re.S)):
                if re.search(r"white-space:\s*(normal|pre-wrap)|(^|;)\s*(min-|max-)?width:", m.group(2)) and re.search(r"\.due\b", m.group(1)):
                    found.append(m.group(1).strip())
            with self.subTest(name):
                self.assertEqual(found, [])

    def test_one_ledger_layout_auto_with_no_colgroup(self):
        self.assertNotIn("table-layout", SHELL_CSS)
        for name, text in {**PAGE_CSS, **PAGE_JS, **{p.name: p.read_text(encoding="utf-8") for p in page_files("html")}}.items():
            with self.subTest(name):
                self.assertFalse("table-layout" in text or "<colgroup" in text)


class OneLayoutOnEveryPage(unittest.TestCase):
    """Pack sd:7084: views switch only in the rail; a section head's actions are quiet and one size; filters sit in the
    filter row, not the toolbar."""

    PAGES = {p.name: p.read_text(encoding="utf-8") for p in page_files("html")}

    def test_the_shell_draws_no_tab_row(self):
        """The rail's sub nav is the one view switch; #viewswitch is only the marker for views with no panel."""
        self.assertNotIn(".viewswitch", SHELL_CSS)
        self.assertNotIn(".viewswitch", SHELL_JS)
        self.assertIn("#viewswitch, .place-switch:empty { display: none; }", SHELL_CSS)
        for name, page in self.PAGES.items():
            with self.subTest(name):
                self.assertNotRegex(page, r'id="viewswitch"[^>]*>[^<]')

    def test_every_section_head_action_is_a_quiet_button_of_one_size(self):
        self.assertRegex(SHELL_CSS, r"\.sec-head \.tools \.btn \{ min-height: 2rem;")
        for name, page in self.PAGES.items():
            for tools in re.findall(r'<div class="sec-head">.*?<div class="tools"[^>]*>(.*?)</div>', page, re.S):
                for cls in re.findall(r'<button class="(btn[^"]*)"', tools):
                    with self.subTest(name, cls=cls):
                        self.assertIn("quiet", cls.split())

    def test_no_toolbar_row_holds_a_segment_group(self):
        """A .vseg or .fseg is a filter: it sits in the filter row (.filters.toolbar-2), never in the toolbar."""
        for name, page in self.PAGES.items():
            for row in re.findall(r'<div class="toolbar"[^>]*>\n(.*?)\n  </div>', page, re.S):
                with self.subTest(name):
                    self.assertNotRegex(row, r'class="(vseg|fseg)"')

    def test_no_section_head_or_tally_holds_a_filter(self):
        """Briefs' Range chips sat in each view's tally, and a place's Issues set-aside group beside its title."""
        class Heads(HTMLParser):
            """The class names of every element inside a .sec-head."""

            def __init__(self):
                super().__init__()
                self.depth, self.seen = 0, []

            def handle_starttag(self, tag, attrs):
                cls = (dict(attrs).get("class") or "").split()
                if self.depth and tag == "div":
                    self.depth += 1
                elif tag == "div" and "sec-head" in cls:
                    self.depth = 1
                if self.depth:
                    self.seen += cls

            def handle_endtag(self, tag):
                if self.depth and tag == "div":
                    self.depth -= 1

        for name, page in self.PAGES.items():
            heads = Heads()
            heads.feed(page)
            with self.subTest(name):
                self.assertFalse({"chips", "vseg", "fseg"} & set(heads.seen))
        # Operator 2026-12-24: a place's tickets list on Tickets alone, by its Area pick; the place says how many and links there.
        places = (STATIC / "places.js").read_text(encoding="utf-8")
        self.assertNotIn("place-issues-filters", places)
        self.assertIn('html`<p class="note place-issues-head"><a href="/issues" data-area-pick="${document.body.dataset.place || \'\'}">'
                      "${plural(doc.issues.filter(r => !r.hidden).length, 'open ticket')}</a> in this area, listed on Tickets.</p>`", places)


class AFilterBarsActionsSitAtItsRight(unittest.TestCase):
    """Operator 2026-12-26 (sd:15969): "actions in filer bars (like declining older than 30 days or toggeling auto pickup)
    should align to the right". An action is a .btn straight in the bar or in its .fbar, and shell.css places it."""

    BAR = re.compile(r'class="[^"]*\b(?:filters|toolbar-2)\b')
    #: What marks a bar's button as a filter, a pick, a segment, a view switch or help, by its class or its data key.
    FILTER = re.compile(r'class="(?:chip|tok|pick|help|linkbtn|intent)\b|\bdata-(?:f|v|r|range|aside|fclear|facet|intent)\b')
    TAG = re.compile(r"<(/?)(div|section|label|span|details|button|a)\b([^>]*)")

    #: A bar in a web view, 900 px wide, with an action before a filter and one after it: `[id, left, right]` of each part.
    LAYOUT = """ObjC.import('WebKit');
function run(argv) {
  const until = done => { for (let i = 0; i < 800 && !done(); i++) $.NSRunLoop.currentRunLoop.runUntilDate($.NSDate.dateWithTimeIntervalSinceNow(0.025)); };
  const view = $.WKWebView.alloc.initWithFrameConfiguration($.NSMakeRect(0, 0, 1200, 400), $.WKWebViewConfiguration.alloc.init);
  view.loadHTMLStringBaseURL($(argv[0]), $());
  until(() => !view.loading);
  let out = null;
  view.evaluateJavaScriptCompletionHandler($("JSON.stringify([...document.querySelectorAll('[id]')].map(e => { const r = e.getBoundingClientRect(); return [e.id, Math.round(r.left), Math.round(r.right)]; }))"),
    (found, failed) => { out = found.isNil() ? 'failed: ' + failed.localizedDescription.js : found.js; });
  until(() => out !== null);
  return out;
}"""

    def test_a_bars_actions_sit_at_its_right_edge_and_its_filters_at_its_left(self):
        """sd:15996: this read the rule's text, so a later rule that undid it passed. A web view lays the bar out."""
        parts = ('<button class="btn" id="first">Run</button><button class="chip" id="chip">7d</button>'
                 '<button class="btn" id="last">Decline</button>')
        for name, bar in (("toolbar-2", f'<div class="toolbar-2" id="bar">{parts}</div>'), ("filters", f'<div class="filters" id="bar">{parts}</div>'),
                          ("fbar", f'<div class="filters"><div class="fbar" id="bar">{parts}</div></div>')):
            page = f'<!doctype html><style>{SHELL_CSS}</style><body><div style="width: 900px">{bar}</div>'
            with self.subTest(name):
                done = subprocess.run([OSASCRIPT, "-l", "JavaScript", "-e", self.LAYOUT, page], capture_output=True, text=True, timeout=60, check=True)
                at = {part: (left, right) for part, left, right in json.loads(done.stdout)}
                self.assertLess(at["chip"][1] - at["bar"][0], 450, "the filter left the bar's left")
                self.assertGreater(at["first"][0] - at["bar"][0], 450, "the first action is not at the right")
                self.assertLessEqual(at["first"][1], at["last"][0], "the actions changed places")
                self.assertLessEqual(at["bar"][1] - at["last"][1], 24, "the last action is not at the bar's right edge")

    @classmethod
    def actions(cls, markup, inside=0):
        """Each button or link in a bar's markup that is no filter: its attributes, and whether the shared rule reaches it.
        `inside` is how many of the markup's own first elements are the bar."""
        found, stack = [], []
        for close, tag, attrs in cls.TAG.findall(markup):
            if close:
                if stack:
                    stack.pop()
                continue
            wrapped = [held for held in stack[inside:] if 'class="fbar"' not in held]
            if tag in ("button", "a") and not cls.FILTER.search(attrs) and not any(re.search(r'class="[vf]seg"', held) for held in stack):
                found.append((attrs.strip(), not wrapped and bool(re.search(r'class="btn\b', attrs))))
            stack.append(attrs)
        return found

    @staticmethod
    def statement(lines, at):
        """The statement that starts on a line: it and the deeper lines after it."""
        depth = len(lines[at]) - len(lines[at].lstrip())
        end = at + 1
        while end < len(lines) and lines[end].strip() and len(lines[end]) - len(lines[end].lstrip()) > depth:
            end += 1
        return "\n".join(lines[at:end])

    def drawn(self, script, ids):
        """What a script puts into the elements with these ids, with the markup of each name it puts there."""
        keys = [f"'{i}'" for i in ids] + ["`${id}-%s`" % i.split("-", 1)[1] for i in ids if "-" in i]
        lines = script.splitlines()
        named = {m[1]: self.statement(lines, at) for at, line in enumerate(lines)
                 if (m := re.match(r"\s*(?:const|let|function) (\w+)\b", line))}
        hosts = {name for name, text in named.items() if re.search(r"getElementById|\$\(", first := text.splitlines()[0]) and any(key in first for key in keys)}
        out = []
        for at, line in enumerate(lines):
            if "put(" in line and (any(key in line for key in keys) or hosts & set(re.findall(r"\w+", line))):
                # Each name's markup goes where the bar puts it, so an element around it counts.
                out.append(re.sub(r"\$\{\s*(\w+)\}|\b(\w+)\(", lambda m: named[n] if (n := m[1] or m[2]) in named and n not in hosts
                                  and "<button" in named[n] else m[0], self.statement(lines, at)))
        return out

    def test_the_check_tells_an_action_the_rule_reaches_from_one_it_does_not(self):
        for markup, want in (
                ('<button class="chip" data-r="7d">7d</button><button class="btn sm">Run</button>', [True]),
                ('<div class="fbar"><button class="btn sm">Run</button><div class="fsum"><button class="linkbtn" data-fclear></button></div></div>', [True]),
                ('<div class="vseg"><button type="button" data-x="1">Open</button></div>', []),
                ('<div class="wrap"><button class="btn sm">Run</button></div>', [False]),
                ('<button type="button" data-cmd="queue.decline">Decline</button>', [False])):
            with self.subTest(markup):
                self.assertEqual([reached for _, reached in self.actions(markup)], want)

    def test_every_filter_bars_action_is_one_the_shared_rule_reaches(self):
        """Every bar in the pack's pages, with what the page's scripts draw into it, and every bar a script draws whole."""
        self.assertIn(":is(.toolbar-2, .filters, .filters > .fbar) > .btn", SHELL_CSS)
        held, bars = {}, 0
        for path in page_files("html"):
            page = path.read_text(encoding="utf-8")
            scripts = [PAGE_JS[name] for name in re.findall(r'src="/ui/(?:[\w-]+/)?([\w-]+\.js)"', page) if name in PAGE_JS and name != "shell.js"]
            lines = page.splitlines()
            for at, line in enumerate(lines):
                if not self.BAR.search(line):
                    continue
                bars += 1
                markup = self.statement(lines, at)
                ids = re.findall(r'\bid="([\w-]+)"', markup)
                drawn = [text for script in scripts for text in self.drawn(script, ids)]
                with self.subTest(page=path.name, bar=ids):
                    self.assertTrue(drawn, "nothing found that draws this bar: teach the test how")
                found = self.actions(markup, inside=1) + [hit for text in drawn for hit in self.actions(text)]
                held.setdefault(path.name, []).extend(found)
        for name, script in PAGE_JS.items():
            lines = script.splitlines()
            for at, line in enumerate(lines):
                if self.BAR.search(line) and not line.lstrip().startswith("//"):
                    bars += 1
                    held.setdefault(name, []).extend(self.actions(self.BAR.split(self.statement(lines, at), maxsplit=1)[1]))
        self.assertGreater(bars, 12)
        for name, found in held.items():
            for attrs, reached in found:
                with self.subTest(page=name, action=attrs):
                    self.assertTrue(reached, "a bar's action is a .btn straight in the bar, or in its .fbar")
        # The check sees the action the pack's pages hold today, so an empty find is no pass.
        self.assertEqual({name for name, found in held.items() if found}, {"briefs.html", "today.html"})
        self.assertEqual({attrs for attrs, _ in held["briefs.html"]}, {'class="btn quiet sm" href="/briefs/topics"'})
        self.assertTrue(all("Auto-pickup" in attrs or "data-pickup" in attrs for attrs, _ in held["today.html"]))


class EveryFoldControlIsALink(unittest.TestCase):
    """sd:5878: every expand, collapse, Show all and Show more control has the table bar's link look (shell.js tfolds), the
    one shared class `linkbtn`; Reports' Show all jobs and Notes' Show all were buttons (btn quiet sm)."""

    maxDiff = None
    FOLD = re.compile(r"\b(Show (all|fewer|more|the first|only)|Expand all|Collapse all)\b|data-[\w-]*more|id=\"[\w-]*more\"|data-tfold")

    def test_no_fold_or_show_all_control_carries_btn(self):
        sources = {**PAGE_JS, "shell.js": SHELL_JS, **{p.name: p.read_text(encoding="utf-8") for p in page_files("html")}}
        found, wrong = [], []
        for name, text in sources.items():
            for m in re.finditer(r"<button\b([^>]*)>(.*?)</button>", text, re.S):
                # A help icon's text names these controls; it is not one.
                if not self.FOLD.search(re.sub(r'data-help="[^"]*"', "", m.group(1)) + m.group(2)[:200]):
                    continue
                classes = (re.search(r'class="([^"]*)"', m.group(1)) or [None, ""])[1].split()
                found.append(name)
                if "btn" in classes or "linkbtn" not in classes:
                    wrong.append(f"{name}: {m.group(0)[:120]}")
        self.assertEqual(wrong, [])
        # The sweep reaches each page that draws one, so a renamed control cannot leave it empty. today-github.js pages its
        # table with the shell's pager since sd:5899, so it draws none. Today's group folds are today.js's
        # since sd:5921 deleted today-status.js.
        # reports.js's run table, with its Show all jobs, moved to Schedules (sd:11304).
        self.assertLessEqual({"shell.js", "notes.js", "today.js"}, set(found))


class EveryDialogHasAClose(unittest.TestCase):
    """sd:5883: every dialog a page draws carries an X (aria-label Close) in its header, and the X presses the dialog's own
    Cancel ([data-cancel]), so it runs the Cancel path, never a copy of it. Esc stays the browser's."""

    maxDiff = None
    X = re.compile(r'data-dlg-x|\$\{(CLOSE_X|window\.shell\.closeX)\}')
    SOURCES = {**PAGE_JS, "shell.js": SHELL_JS, **{p.name: p.read_text(encoding="utf-8") for p in page_files("html")}}

    def test_each_dialog_form_carries_the_x_and_one_cancel(self):
        forms, wrong = [], []
        for name, text in self.SOURCES.items():
            for m in re.finditer(r'<form method="dialog".*?</form>', text, re.S):
                forms.append(name)
                cancels = re.findall(r"<button\b[^>]*\bdata-cancel\b[^>]*>", m.group(0))
                if not self.X.search(m.group(0)) or len(cancels) != 1:
                    wrong.append(f"{name}: {m.group(0)[:100]}")
        self.assertEqual(wrong, [])
        # Confirm, capture and feedback, Start next, Build (commands.js, Tasks' and Today's, pack sd:7271), the three Tasks prompts
        # and Quick notes; Writing's correction left with its page for the sdw plugin (pack sd:11262).
        self.assertEqual(sorted(forms), sorted(["shell.js"] * 3 + ["tasks.js", "commands.js", "notes.html"] + ["task-details.js"] * 3))
        # The key sheet is the shell's one dialog without a form; its Close is the Cancel the X presses.
        keys = re.search(r"put\(keys, html`(.*?)`\);", SHELL_JS, re.S).group(1)
        self.assertRegex(keys, self.X)
        self.assertRegex(keys, r'<button[^>]*id="keys-close"[^>]*data-cancel|<button[^>]*data-cancel[^>]*id="keys-close"')

    def test_every_file_that_opens_a_dialog_is_swept(self):
        opens = {name for name, text in self.SOURCES.items() if re.search(r"showModal\(|createElement\('dialog'\)|<dialog\b", text)}
        self.assertEqual(opens, {"shell.js", "tasks.js", "commands.js", "notes.html", "notes.js", "task-details.js"})

    def test_the_x_presses_the_dialogs_cancel_and_closes_nothing_itself(self):
        block = re.search(r"// dlgx:start\n(.*?)// dlgx:end", SHELL_JS, re.S)
        self.assertIsNotNone(block, "shell.js has no dlgx block")
        script = (block.group(1) + """
const OUT = [];
const cancel = { click: () => OUT.push('cancel') };
const dlg = { close: () => OUT.push('close'), querySelector: s => s === '[data-cancel]' ? cancel : null };
const x = { closest: s => s === 'dialog' ? dlg : null };
pressCancel(x); pressCancel({ closest: () => null });
function run() { return JSON.stringify(OUT); }
""")
        out = subprocess.run([OSASCRIPT, "-l", "JavaScript", "-e", script], capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout), ["cancel"])

    def test_the_x_is_an_icon_button_named_close(self):
        self.assertIn("const CLOSE_X = html`<button class=\"icon-btn dlg-x\" type=\"button\" data-dlg-x aria-label=\"Close\">${ICON('x')}</button>`;", SHELL_JS)
        self.assertIn('<button class="icon-btn dlg-x" type="button" data-dlg-x aria-label="Close"><svg class="i" aria-hidden="true"><use href="#i-x"/></svg></button>',
                      next(page for page in page_files("html") if page.name == "notes.html").read_text(encoding="utf-8"))


class TheBulkBar(unittest.TestCase):
    """sd:5904: a bulk button reads its command's label alone; the bar's "<b>N</b> selected" already counts the rows."""

    def test_each_bulk_button_reads_its_command_label_alone(self):
        found = re.search(r"  function renderBulk\(\) \{\n.*?\n  \}\n", SHELL_JS, re.S)
        self.assertIsNotNone(found, "shell.js has no renderBulk")
        out = run_js("""const picked = new Set(['a', 'b']), OBJ = new Map([['a', { type: 't' }], ['b', { type: 't' }]]);
  const REG = [{ id: 't.hide', on: 't', label: 'Hide', bulk: true }], offWhy = () => '';
  const bulk = { hidden: true }, put = (el, m) => { el.html = String(m); };
""" + found.group(0) + "  renderBulk(); R.html = bulk.html;")
        self.assertIn("<b>2</b> selected", out["html"])
        self.assertIn('data-bulk="t.hide">Hide</button>', out["html"])


class TheRowMenu(unittest.TestCase):
    """sd:7206: the ⋯ menu leaves out a command its row already shows as a button; the menu's key still runs it."""

    def run_menu(self, body):
        found = re.search(r"^  // menu:start\n(.*?)^  // menu:end$", SHELL_JS, re.S | re.M)
        self.assertIsNotNone(found, "shell.js has no menu:start ... menu:end block")
        return run_js("""var innerHeight = 900, body = document.body, put = window.markup.put, RAN = [];
  const OBJ = new Map([['r1', { id: 'r1', label: 'Row one' }]]);
  const CMDS = [{ id: 't.open', label: 'Open', icon: 'eye', key: 'o', primary: () => true },
    { id: 't.snooze', label: 'Snooze', icon: 'clock', key: 'z' }, { id: 't.copy', label: 'Copy', key: 'y' }];
  const live = () => CMDS, doesOf = c => `${c.label} it`, shownCli = () => '', run = (c, o) => RAN.push([c.id, o.id]), runLive = run;
  // A row's ⋯ button: its .rowact holds the buttons rowActions drew, each a data-cmd for its object.
  const row = btns => ({ setAttribute() {}, getBoundingClientRect: () => ({ left: 0, right: 0, top: 0, bottom: 0 }),
    closest: s => s === '.rowact' ? { querySelectorAll: q => q === '[data-cmd]' ? btns.map(([cmd, obj]) => ({ dataset: { cmd, obj } })) : [] } : null });
  const items = () => [...menuEl.html.matchAll(/role="menuitem" type="button" data-cmd="([^"]+)"/g)].map(m => m[1]);
""" + found.group(1) + "  menuEl.querySelector = () => ({ focus() {}, click() {} });\n" + body)

    def test_the_menu_leaves_out_what_the_row_shows_and_keeps_the_rest(self):
        out = self.run_menu("""openMenu('r1', row([['t.open', 'r1']])); R.primary = items(); closeMenu();
  openMenu('r1', row([['t.open', 'r1'], ['t.snooze', 'r1']])); R.icons = items(); R.html = menuEl.html;
  menuEl.listeners.keydown[0]({ key: 'z', preventDefault() {}, stopPropagation() {} }); R.ran = RAN;
  openMenu('r1', row([['t.open', 'r2']])); R.other = items(); closeMenu();
  openMenu('r1', null); R.none = items();""")
        self.assertEqual(out["primary"], ["t.snooze", "t.copy"], "the primary button's command stayed in the menu")
        self.assertEqual(out["icons"], ["t.copy"], "an icon button's command stayed in the menu")
        self.assertIn('data-menu-open="r1"><span>Open details</span>', out["html"])
        self.assertIn('data-menu-ask="r1"><span>Ask in chat</span>', out["html"])
        # The key of a command the menu left out still runs it.
        self.assertEqual(out["ran"], [["t.snooze", "r1"]])
        # Only this row's own buttons count: another object's, or no row at all, leaves every command in.
        self.assertEqual(out["other"], ["t.open", "t.snooze", "t.copy"])
        self.assertEqual(out["none"], ["t.open", "t.snooze", "t.copy"])


class TheViewPicker(unittest.TestCase):
    """sd:5641: a page's layout menu (Tasks' List, Board, Matrix; the Queue's Table, Flow, Stages; Writing's Board, Editor) is the shell's one viewPick."""

    def test_each_page_with_a_view_menu_wires_it_through_the_shell(self):
        pages = sorted(p.stem for p in page_files("html") if 'class="viewpick"' in p.read_text(encoding="utf-8"))
        self.assertEqual(pages, ["tasks", "today"])  # Writing's left for the sdw plugin (pack sd:11262)
        for name in pages:
            with self.subTest(name):
                self.assertIn("window.shell.viewPick(", PAGE_JS[f"{name}.js"])
        self.assertIn("  // viewpick:start\n", SHELL_JS)
        self.assertIn("viewPick,", SHELL_JS)

    def test_no_page_keeps_its_own_menu_keys(self):
        # The menu's roving focus and Esc are the shell's; a page that reads its radio items again has copied them.
        for name, text in PAGE_JS.items():
            with self.subTest(name):
                self.assertNotIn('[role="menuitemradio"]', text)


class TheHallmarkStamp(unittest.TestCase):
    """sd:1333: every v2 stylesheet names the Hallmark run it came from; fonts.css is a font list, not a design."""

    def test_every_stylesheet_but_fonts_carries_a_hallmark_stamp(self):
        for path in page_files("css"):
            if path.name == "fonts.css":
                continue
            with self.subTest(path.name):
                self.assertRegex(path.read_text(encoding="utf-8"), r"(?m)^(/\*| \*) Hallmark · ")


class TheCells(unittest.TestCase):
    """sd:2680: markup.cells(spec) draws every annunciator's lamps; no page writes a lamp's markup by hand."""

    def test_every_lamp_page_draws_through_cells_and_writes_no_cell_markup(self):
        for page in LAMP_PAGES:
            with self.subTest(page):
                js = PAGE_JS[f"{page}.js"]
                self.assertTrue("cells(" in js and 'class="cell' not in js)

    def test_todays_server_drawn_lamps_follow_the_same_grammar(self):
        today = (V2 / "today.html").read_text(encoding="utf-8")
        lamps = re.search(r'<ul class="annunciator" id="annunciator">(.*?)</ul>', today, re.S).group(1)
        # Six filter lamps, then the three that open the Queue: Running (sd:15969), Sessions and Gate.
        self.assertEqual(cell_grammar(self, re.sub(r">\s+<li>", "><li>", lamps)), [("button", "unknown")] * 6 + [("a", "unknown")] * 3)
        self.assertNotIn('class="cell', PAGE_JS["today.js"])

    def test_a_spec_becomes_a_button_a_link_or_a_div(self):
        out = run_js("""const { cells } = window.markup;
  R.button = cells([{ button: true, state: 'caution', pressed: true, attrs: html` data-area="wt"`, label: 'Worktrees', mark: ICON('folder'),
    val: html`<b>2</b> gone`, sr: 'state caution' }]).text;
  R.link = cells([{ href: '?row=a&b', state: 'ok', label: 'Use', mark: html`<span class="g" aria-hidden="true">●</span>`, val: '1 row', small: 'from claude' }]).text;
  R.div = cells([null, { state: 'unknown', cls: 'clock', label: '<x>', val: 'not read' }, false]).text;
  R.plain = cells([{ button: true, attrs: html` id="plain"`, label: 'Plain', val: 'now' }]).text;
  try { cells([{ attrs: ' onclick="x()"', label: 'a', val: 'b' }]); R.refused = false; } catch (e) { R.refused = e instanceof TypeError; }""")
        self.assertEqual(out["button"], '<li><button class="cell" type="button" data-area="wt" data-state="caution" aria-pressed="true">'
                         '<span class="lbl">Worktrees<svg class="i" aria-hidden="true"><use href="#i-folder"/></svg></span>'
                         '<span class="val"><b>2</b> gone</span><span class="sr">state caution</span></button></li>')
        self.assertEqual(out["link"], '<li><a class="cell" href="?row=a&amp;b" data-state="ok"><span class="lbl">Use<span class="g" aria-hidden="true">●</span></span>'
                         '<span class="val">1 row<small>from claude</small></span></a></li>')
        self.assertEqual(out["div"], '<li><div class="cell clock" data-state="unknown"><span class="lbl">&lt;x&gt;</span><span class="val">not read</span></div></li>')
        self.assertEqual(out["plain"], '<li><button class="cell" type="button" id="plain"><span class="lbl">Plain</span><span class="val">now</span></button></li>')
        self.assertTrue(out["refused"])
        self.assertEqual(cell_grammar(self, out["button"] + out["link"] + out["div"] + out["plain"]),
                         [("button", "caution"), ("a", "ok"), ("div", "unknown"), ("button", None)])


class TheLampHover(unittest.TestCase):
    """sd:2530: a lit lamp keeps its state colour under the pointer. The operator ruled for a ring (2026-10-13); the
    foundation strip draws it since ui-design sd:3743 (sd:4750), so no stylesheet here dims or rings a lamp."""

    STRIP = (STATIC / "annunciator-strip.css").read_text(encoding="utf-8")

    def test_no_state_hover_shifts_brightness(self):
        for name, css in {**PAGE_CSS, "shell.css": SHELL_CSS, "annunciator-strip.css": self.STRIP}.items():
            with self.subTest(name):
                self.assertNotRegex(css, r'data-state="(caution|warning|unknown)"\][^{]*:hover[^{]*\{[^}]*filter:(?!\s*none\b)')

    def test_the_strip_no_longer_dims(self):
        self.assertNotIn("brightness(", self.STRIP)

    def test_the_strip_draws_the_hover_ring_in_the_lamps_ink_token(self):
        for state, ink in (("caution", "--color-caution-lamp-ink"), ("warning", "--color-warning-ink"), ("unknown", "--color-ink-2")):
            self.assertIn(f'.cell[data-state="{state}"]:not([aria-pressed="true"]):is(:hover, .is-hover) '
                          f'{{ box-shadow: inset 0 0 0 1px var({ink}); }}', self.STRIP)

    def test_the_shell_neither_cancels_the_dim_nor_draws_a_ring(self):
        self.assertNotIn("filter:", SHELL_CSS.split("Annunciator and ledger")[1].split("The ledger")[0])
        self.assertNotRegex(SHELL_CSS, r'\.cell\[data-state="(caution|warning|unknown)"\][^{]*\{[^}]*box-shadow')


class TheSortHeader(unittest.TestCase):
    """sd:2527: each column with an order sorts through a button; only the sorted th carries aria-sort."""

    def test_only_the_sorted_th_carries_aria_sort_and_each_ordered_column_has_a_button(self):
        out = run_js("""const cols = [['a', 'Alpha'], ['b', 'Beta'], [null, 'Actions']];
  const st = { sort: 'b', dir: -1, page: 3 };
  R.head = sortHead(cols, st).text;
  R.flip = [sortBy({ target: { closest: () => ({ dataset: { sort: 'b' } }) } }, st), st.sort, st.dir, st.page];
  R.other = (sortBy({ target: { closest: () => ({ dataset: { sort: 'a' } }) } }, st), [st.sort, st.dir]);
  R.none = sortBy({ target: { closest: () => null } }, st);""")
        self.assertEqual(re.findall(r'aria-sort="(\w+)"', out["head"]), ["descending"])
        self.assertRegex(out["head"], r'<th scope="col" class="" aria-sort="descending"><button class="sorter" type="button" data-sort="b"[^>]*>Beta<svg[^>]*><use href="#i-arrow-down"/>')
        self.assertIn('data-sort="a" title="Sort ascending">Alpha<svg class="i" aria-hidden="true"><use href="#i-arrow-up-down"/>', out["head"])
        self.assertIn('<th scope="col" class="">Actions</th>', out["head"])
        self.assertEqual(out["flip"], [True, "b", 1, 1])
        self.assertEqual(out["other"], ["a", 1])
        self.assertFalse(out["none"])


class ThePager(unittest.TestCase):
    """sd:2528: a range line, numbered pages and the sizes 25, 50, 100 and 200."""

    def test_the_range_line_reads_like_51_to_100_of_1284(self):
        out = run_js("""R.mid = rangeText(1284, { page: 2, size: 50 }); R.last = rangeText(1284, { page: 26, size: 50 });
  R.none = rangeText(0, { page: 1, size: 50 }); R.html = pager(1284, { page: 2, size: 50 }, 'reports').text;""")
        self.assertEqual(out["mid"], "51–100 of 1,284")
        self.assertEqual(out["last"], "1,251–1,284 of 1,284")
        self.assertEqual(out["none"], "0 of 0")
        self.assertIn('<span class="range">51–100 of 1,284</span>', out["html"])
        self.assertEqual(re.findall(r'data-size="(\d+)" aria-pressed="(\w+)"', out["html"]),
                         [("25", "false"), ("50", "true"), ("100", "false"), ("200", "false")])
        self.assertEqual(re.findall(r'data-page="(\d+)"[^>]*aria-current="page"', out["html"]), ["2"])

    def test_pages_show_the_ends_and_two_either_side_with_one_gap_for_a_skipped_run(self):
        out = run_js("R.a = pageList(26, 2); R.b = pageList(26, 13); R.c = pageList(3, 1); R.d = pageList(1, 1);")
        self.assertEqual(out["a"], [1, 2, 3, 4, "…", 26])
        self.assertEqual(out["b"], [1, "…", 11, 12, 13, 14, 15, "…", 26])
        self.assertEqual(out["c"], [1, 2, 3])
        self.assertEqual(out["d"], [1])

    def test_a_click_moves_the_page_and_a_size_starts_again_at_page_one(self):
        out = run_js("""const st = { page: 4, size: 50 }, at = (sel, ds) => ({ target: { closest: s => s === sel ? { dataset: ds } : null } });
  R.page = [paging(at('.list-pager [data-page]', { page: '7' }), st), st.page];
  R.size = [paging(at('.list-pager [data-size]', { size: '200' }), st), st.page, st.size];
  const rows = Array.from({ length: 120 }, (_, i) => i), late = { page: 9, size: 50 };
  R.slice = [pageOf(rows, late).length, late.page];""")
        self.assertEqual(out["page"], [True, 7])
        self.assertEqual(out["size"], [True, 1, 200])
        self.assertEqual(out["slice"], [20, 3])


class TheFocusAfterARedraw(unittest.TestCase):
    """sd:2682 review: a redraw replaces the header and the pager, so focus moves to the new copy of the clicked button."""

    def test_focus_goes_to_the_redrawn_copy_of_the_clicked_control(self):
        out = run_js("""const click = ds => {
    const e = { target: { closest: () => ({ dataset: ds }) }, currentTarget: { querySelector: s => ({ focus: () => R.seen.push([s, R.drawn]) }) } };
    keepFocus(e, () => R.drawn++);
  };
  R.seen = []; R.drawn = 0;
  click({ sort: 'mod' }); click({ page: '3' }); click({ size: '100' });
  keepFocus({ target: { closest: () => null }, currentTarget: null }, () => R.drawn++);""")
        self.assertEqual(out["seen"], [['button[data-sort="mod"]', 1], ['button[data-page="3"]', 2], ['button[data-size="100"]', 3]])
        self.assertEqual(out["drawn"], 4)

    def test_every_page_redraws_a_sort_or_pager_click_through_keep_focus(self):
        for name, js in PAGE_JS.items():
            for line in re.findall(r"(?m)^.*\b(?:sortBy|paging)\(e, .*$", js):
                with self.subTest(name, line=line.strip()[:80]):
                    self.assertIn("keepFocus(e, ", line)

    def test_page_size_and_sort_round_trip_through_the_url_and_bad_values_are_ignored(self):
        out = run_js("""const opts = { sorts: ['at', 'what'], size: 50 }, defaults = { sort: 'at', dir: -1, size: 50 };
  const st = listParams(new URLSearchParams('?page=3&size=100&sort=what&dir=desc'), {}, opts);
  R.read = st; R.back = listQuery(new URLSearchParams(), st, defaults).toString();
  R.bad = listParams(new URLSearchParams('?page=1.5&size=30&sort=nope'), { page: 1, sort: 'at', dir: -1 }, opts);
  R.hex = listParams(new URLSearchParams('?page=0x2'), { page: 1 }, opts).page;
  R.plain = listQuery(new URLSearchParams(), { page: 1, size: 50, sort: 'at', dir: -1 }, defaults).toString();""")
        self.assertEqual(out["read"], {"page": 3, "size": 100, "sort": "what", "dir": -1})
        self.assertEqual(out["back"], "page=3&size=100&sort=what&dir=desc")
        self.assertEqual(out["bad"], {"page": 1, "sort": "at", "dir": -1, "size": 50})
        self.assertEqual(out["hex"], 1)
        self.assertEqual(out["plain"], "")


class TheFilterChips(unittest.TestCase):
    """sd:2529: one removable chip per active filter, a count, and one Clear all."""

    def test_chips_name_each_filter_the_count_and_clear_all(self):
        out = run_js("""R.two = chips([{ key: 'job', label: 'Job: nightly' }, { key: 'act', label: 'Needs action' }], 3, 1284).text;
  R.none = chips([], 10, 10).text;""")
        self.assertEqual(re.findall(r'data-unfilter="(\w+)"', out["two"]), ["job", "act"])
        self.assertIn('<span class="n">2 filters · 3 of 1,284</span>', out["two"])
        self.assertEqual(out["two"].count("data-unfilter-all"), 1)
        self.assertIn('aria-label="Remove filter: Job: nightly"', out["two"])
        self.assertEqual(out["none"], "")


TABLES = re.search(r"^  // tables:start\n(.*?)^  // tables:end$", (STATIC / "shell.js").read_text(encoding="utf-8"), re.S | re.M)


def run_tables(body):
    """The table grammar's model functions, as the shell has them; body sets R."""
    if TABLES is None:
        raise AssertionError("shell.js has no tables:start block")
    return run_js(TABLES.group(1) + body)


class TheTableGrammar(unittest.TestCase):
    """sd:5064: every table sorts, filters and folds through one grammar in shell.js."""

    ROWS = """const row = (pos, ...cells) => ({ kind: 'row', cells, pos }), band = (pos, label) => ({ kind: 'group', cells: [label], pos });
  const rows = [band(0, 'Mon'), row(1, '#10', 'job', '3'), row(2, '#9', 'mail', ''), row(3, '#2', 'job', '12'), { kind: 'static', cells: ['2 more'], pos: 4 },
    band(5, 'Tue'), row(6, '#1', 'job', '7'), band(7, 'Wed')];
  const cols = ['Item', 'Kind', 'Min'], ids = list => list.map(r => r.cells[0]);"""

    def test_a_sort_orders_rows_inside_each_band_numbers_as_numbers_and_empty_cells_last(self):
        out = run_tables(self.ROWS + """
  R.page = ids(torder(rows, { sort: null, dir: 1 }, cols));
  R.item = ids(torder(rows, { sort: 'Item', dir: 1 }, cols));
  R.minUp = ids(torder(rows, { sort: 'Min', dir: 1 }, cols));
  R.minDown = ids(torder(rows, { sort: 'Min', dir: -1 }, cols));
  R.lost = ids(torder(rows, { sort: 'Gone', dir: 1 }, cols));
  R.states = ['ok', 'warning', 'unknown', 'caution'].sort((a, b) => tcompare(a, b, 1));""")
        self.assertEqual(out["page"], ["Mon", "#10", "#9", "#2", "2 more", "Tue", "#1", "Wed"])
        self.assertEqual(out["item"], ["Mon", "#2", "#9", "#10", "2 more", "Tue", "#1", "Wed"])
        self.assertEqual(out["minUp"], ["Mon", "#10", "#2", "#9", "2 more", "Tue", "#1", "Wed"])
        self.assertEqual(out["minDown"], ["Mon", "#2", "#10", "#9", "2 more", "Tue", "#1", "Wed"])
        self.assertEqual(out["lost"], out["page"])
        self.assertEqual(out["states"], ["warning", "caution", "unknown", "ok"])

    def test_a_header_click_goes_ascending_descending_then_back_to_the_page_order(self):
        out = run_tables("""const st = { sort: null, dir: 1 }, seen = [];
  for (const l of ['Kind', 'Kind', 'Kind', 'Min', 'Kind']) { tsortBy(st, l); seen.push([st.sort, st.dir]); }
  R.seen = seen;""")
        self.assertEqual(out["seen"], [["Kind", 1], ["Kind", -1], [None, 1], ["Min", 1], ["Kind", 1]])

    def test_a_band_with_no_row_under_it_is_a_note_and_not_a_fold(self):
        out = run_tables(self.ROWS + """
  R.heads = tsegments(rows).filter(s => s.head).map(s => s.head.cells[0]);""")
        self.assertEqual(out["heads"], ["Mon", "Tue"])

    def test_filters_match_every_word_and_each_column_value_and_chips_name_them(self):
        out = run_tables(self.ROWS + """
  const st = { q: 'JOB 1', f: { Kind: 'job', Gone: 'x' } };
  R.shown = ids(rows.filter(r => tshows(r, st, cols)));
  R.chips = tchips(st);
  R.afterOne = tunfilter({ q: 'a', f: { Kind: 'job', Min: '3' } }, 'f:Kind');
  R.afterAll = tunfilter({ q: 'a', f: { Kind: 'job' } }, null);""")
        self.assertEqual(out["shown"], ["Mon", "#10", "#2", "2 more", "Tue", "#1", "Wed"])
        self.assertEqual(out["chips"], [{"key": "q", "label": "Text: JOB 1"}, {"key": "f:Kind", "label": "Kind: job"}, {"key": "f:Gone", "label": "Gone: x"}])
        self.assertEqual(out["afterOne"], {"q": "a", "f": {"Min": "3"}})
        self.assertEqual(out["afterAll"], {"q": "", "f": {}})

    def test_a_column_offers_its_values_when_they_repeat_over_four_rows_or_more(self):
        out = run_tables(self.ROWS + """
  R.few = tfacets(cols, rows.filter(r => r.cells[0] !== '#1'));
  R.facets = tfacets(cols, rows);
  R.skipped = tfacets(cols, rows, [false, true, false]);""")
        self.assertEqual(out["few"], [])
        self.assertEqual(out["facets"], [{"label": "Kind", "values": ["job", "mail"]}])
        self.assertEqual(out["skipped"], [])

    def test_every_table_with_a_row_gets_the_filters_and_its_count_on_one_row(self):
        # sd:5281: the toolbar standard. A column filter from the first data row, not the sixth. sd:5467 (operator,
        # 2026-10-20): a page with its own filter bar gets no column filter either, so one table has one place to filter, and
        # keeps only the folds. sd:5539: the text filter is the Shapeshift bar's, so no table draws a box of its own.
        out = run_tables("""R.one = tbar({ total: 1 }); R.none = tbar({ total: 0 }); R.on = tbar({ total: 0, filterOn: true });
  R.own = tbar({ total: 40, ownFilter: true, bands: 3 });""")
        self.assertEqual(out["one"], {"facet": True, "folds": False})
        self.assertEqual(out["none"], {"facet": False, "folds": False})
        self.assertEqual(out["on"], {"facet": True, "folds": False})
        self.assertEqual(out["own"], {"facet": False, "folds": True})

    def test_the_filter_bar_sits_in_the_tables_toolbar_with_the_count_at_its_right_end(self):
        # sd:5281: a table names its toolbar row (data-toolbar); the bar's parts join that row, the count last.
        js = (STATIC / "shell.js").read_text(encoding="utf-8")
        self.assertIn("const { facet: facetOn, folds: foldsOn } = tbar(", js)
        # The text is the Shapeshift bar's (sd:5539): a table the page filters hears it as shell:filter; the shell filters the rest.
        self.assertIn("const use = { ...st, q: ownFilter ? '' : shiftQ() }, chipped = tchips(shiftIn ? use : { ...use, q: '' }), filterOn = chipped.length > 0;", js)
        self.assertIn("document.addEventListener('shell:filter', () => { if (!tq) tq = requestAnimationFrame(tscan); });", js)
        # A table in a hidden view keeps its parts out of the shared row, and a view change rescans.
        self.assertIn("const away = !!t.dataset.toolbar && !!t.closest('[hidden]');", js)
        self.assertIn("document.addEventListener('shell:view', () => { if (!tq) tq = requestAnimationFrame(tscan); });", js)
        self.assertIn("document.getElementById(t.dataset.toolbar)", js)
        # Health and Management redraw a table on each filter key: the replaced table's bar leaves the shared row.
        self.assertIn("document.querySelectorAll('.tgrid').forEach(bar => { if (!bar._t?.isConnected) bar.remove(); });", js)
        self.assertIn("`${bar._name}: filter by column…`", js)
        self.assertIn(".toolbar > .tgrid, .filters > .tgrid { display: contents; }", SHELL_CSS)

    def test_the_view_tab_carries_the_row_count_and_the_table_bar_none(self):
        # sd:5524 (operator, 2026-10-20): "remove the row count, instead the sub tab view should carry that". The bar drew
        # "15 rows" on the title line; now each rescan gives every view the page does not count the shown rows of its one table.
        js = (STATIC / "shell.js").read_text(encoding="utf-8")
        self.assertNotIn("tcount", js)
        self.assertNotIn(".tcount", SHELL_CSS)
        self.assertIn("t._rows = { shown, total };", js)
        self.assertIn("view.auto(); shiftPlace(); tobs.takeRecords();", js)
        self.assertIn("viewSet(i, ts.length === 1 ? ts[0]._rows.shown : null);", js)
        self.assertIn("if (viewOwned.has(v.id) || (v.api && !viewSeen.has(v.id))) return;", js)
        # A page's own count wins: shell.view.count marks the view owned.
        self.assertIn("function viewCount(id, n) { viewOwned.add(id);", js)
        # The pages that printed a separate count put it on a tab, and the two pages without views have one now.
        # sd:15772: a page with an Area pick counts through shell.view.split, which puts the rows in the pick on the tab
        # (viewCount) and each area's count in the pick.
        self.assertIn("function viewSplit(id, rows) { viewCount(id, rows.filter(inArea).length); areaCounts(rows, id); }", js)
        for page, call in [("designs.js", "shell.view.split('pages', ROWS.filter(fits).map(r => ({ area: areaOf(r) })));"),
                           ("activity.js", "window.shell.view.split('timeline', EVENTS.filter(fits));"),
                           ("briefs.js", "shell.view.split('list', BRIEFS.filter(fits));"),
                           ("intake.js", "window.shell.view?.count('catalog', DOC ? v.length : null);"),
                           ("management.js", "shell.view.count('repos', rows.length);"),
                           ("documents.js", "window.shell?.view.split('documents', DOCS.filter(fits).map(d => ({ area: ROOTS.find(r => r.key === d.key)?.area })));"),
                           ("learning.js", "window.shell.view.split(id, fits(id)); else window.shell.view.count(id, null);")]:
            self.assertIn(call, PAGE_TEXT[page], page)

    def test_a_kept_state_that_is_malformed_falls_back_field_by_field(self):
        out = run_tables("""R.bad = tstate({ sort: 3, dir: 7, q: null, f: ['x'], closed: 'Mon' });
  R.good = tstate({ sort: 'Kind', dir: -1, q: 'a', f: { Kind: 'job', n: 2 }, closed: ['Mon', 4] });
  R.none = tstate(null);""")
        self.assertEqual(out["bad"], {"sort": None, "dir": 1, "f": {}, "closed": []})
        # sd:5539: an older build kept the table's own text (q); it is not read back, so no row hides behind a box that is gone.
        self.assertEqual(out["good"], {"sort": "Kind", "dir": -1, "f": {"Kind": "job"}, "closed": ["Mon"]})
        self.assertEqual(out["none"], out["bad"])

    def test_a_band_with_data_band_keys_its_fold_by_it_so_a_changing_count_keeps_it_shut(self):
        """sd:5484: Documents' repo bands carry a count that moves with every filter; data-band names the fold instead."""
        js = (STATIC / "shell.js").read_text(encoding="utf-8")
        found = re.search(r"\n  (const tlabel = .*?;)\n", js), re.search(r"\n  (function tmodel\(t\) \{.*?\n  \})\n", js, re.S)
        self.assertTrue(all(found), "shell.js has no tlabel or tmodel")
        out = run_js(found[0].group(1) + "\n" + found[1].group(1) + """
  const td = text => ({ colSpan: 7, textContent: text, matches: () => false, dataset: {} });
  const tr = (text, data) => ({ cells: [td(text)], textContent: text, dataset: data, matches: () => false });
  const t = { tBodies: [{ rows: [tr('Lab3 documents', { band: 'lab' }), tr('Monday', {})] }] };
  R.cells = tmodel(t).map(r => [r.kind, r.cells[0]]);""")
        self.assertEqual(out["cells"], [["group", "lab"], ["group", "Monday"]])
        # The fold is keyed by the band's model cell, which is that name, not the band's words.
        self.assertIn("const label = s.head.cells[0]", js)

    def test_a_band_fold_keeps_a_data_tkeep_control_beside_its_button_not_inside_it(self):
        """sd:5497: Review's band carries a checkbox; a control inside the fold button would nest one control in another."""
        js = (STATIC / "shell.js").read_text(encoding="utf-8")
        found = re.search(r"\n  (function tbandFold\(td\) \{.*?\n  \})\n", js, re.S)
        self.assertIsNotNone(found, "shell.js has no tbandFold")
        out = run_js(found.group(1) + """
  const node = (name, keep) => ({ name, matches: s => keep && s === '[data-tkeep]' });
  const kids = [node('words'), node('count'), node('box', true)];
  const td = { childNodes: kids, prepend(b) { kids.unshift(b); }, append(b) { kids.push(b); } };
  const put = window.markup.put, bare = document.createElement;
  document.createElement = tag => { if (tag === 'template') return bare(tag); const e = El(tag); e.kids = []; e.append = (...n) => { n.forEach(x => { const i = kids.indexOf(x); if (i >= 0) kids.splice(i, 1); }); e.kids.push(...n); }; return e; };
  const b = tbandFold(td);
  R.td = kids.map(k => k.name || k.className || k.id);
  R.inButton = b.kids.flatMap(k => k.kids ? k.kids.map(x => x.name) : [k.name || 'icon']);""")
        self.assertEqual(out["td"], ["tfold", "box"])
        self.assertEqual([k for k in out["inButton"] if k != "icon"], ["words", "count"])

    def test_the_grammar_keeps_its_state_in_local_storage_inside_try_and_its_chips_apart(self):
        js = (STATIC / "shell.js").read_text(encoding="utf-8")
        self.assertIn("const TKEY = `sd.tables.${location.pathname}`;", js)
        self.assertIn("try { localStorage.setItem(TKEY, JSON.stringify(TKEPT)); } catch", js)
        self.assertIn("list.chips(chipped, shown, total, 'tunfilter')", js)
        self.assertIn("tr[data-tout] { display: none !important; }", SHELL_CSS)
        self.assertIn(':is(td, th) > .tfold[aria-expanded="true"] > .i:first-child { transform: rotate(90deg); }', SHELL_CSS)

    def test_a_folded_row_stays_hidden_under_every_page_rule_that_sets_a_row_display(self):
        # A page's mobile `.ledger tbody tr { display: grid }` outranks a plain `tr[data-tout]`, so a shut fold hid nothing at
        # 899px and narrower (sd:5490). The shell's hide rule must win over every page rule that gives a table row a display.
        rule = re.compile(r"([^{}@]+)\{([^{}]*)\}")
        setters = {}
        for css in page_files("css"):
            if css.name == "shell.css":
                continue
            for sel, body in rule.findall(css.read_text(encoding="utf-8")):
                disp = re.search(r"(?<![-\w])display\s*:\s*([^;]+)", body)
                if disp and re.search(r"(^|[\s,>+~])tr\b", sel):
                    setters.setdefault(css.name, []).append((sel.strip(), disp.group(1).strip()))
        for page in ("activity.css", "briefs.css", "designs.css", "contributions.css", "documents.css"):
            self.assertIn(page, setters, page + " sets a mobile row display")
        for page, rules in setters.items():
            for sel, value in rules:
                self.assertNotIn("!important", value, f"{page}: {sel} would beat the fold")
        self.assertIn("tr[data-tout] { display: none !important; }", SHELL_CSS)
        self.assertNotIn("tr[data-tout]", (STATIC / "documents.css").read_text(encoding="utf-8"))


class _Tree(HTMLParser):
    """Each start tag with the classes and ids of its ancestors, enough to place a control on its row."""
    VOID = {"input", "br", "img", "meta", "link", "hr", "source", "use", "path"}

    def __init__(self):
        super().__init__()
        self.stack, self.tags = [], []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        me = (tag, set((a.get("class") or "").split()), a.get("id"), a)
        self.tags.append((me, list(self.stack)))
        if tag not in self.VOID:
            self.stack.append(me)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in self.VOID:
            self.stack.pop()

    def handle_endtag(self, tag):
        while self.stack and self.stack.pop()[0] != tag:
            pass


def tree(page):
    t = _Tree()
    t.feed(page.read_text(encoding="utf-8"))
    return t.tags


#: Scripts every page loads that draw no table of a page's own.
SHELL_SCRIPTS = {"shell", "markup", "sections", "read", "commands", "theme"}
TABLE = re.compile(r'<table\b([^>]*)>\s*(?:<caption(?:[^>]*\bid="([^"]+)")?[^>]*>([^<$]*))?')


def page_tables(page):
    """Each table the page or a script it loads draws, as (key, attributes); the key is its label, id, class or caption."""
    text = page.read_text(encoding="utf-8")
    sources = [text] + [(STATIC / f"{name}.js").read_text(encoding="utf-8")
                        for name in re.findall(r'<script src="/ui/(?:[\w-]+/)?([\w-]+)\.js"', text)
                        if name not in SHELL_SCRIPTS and (STATIC / f"{name}.js").exists()]
    for source in sources:
        for found in TABLE.finditer(source):
            attrs = dict(re.findall(r'([\w-]+)="([^"]*)"', found[1]))
            if "sr" in attrs.get("class", "").split():
                continue
            yield (attrs.get("aria-labelledby") or attrs.get("id") or attrs.get("aria-label")
                   or (attrs.get("class", "").split() or [None])[-1] or found[2] or (found[3] or "").strip()), attrs


def page_finds(page):
    """The ids of the rows (row 1 or a filter row) that hold the page's own text filter."""
    rows = set()
    for (tag, _c, _i, a), up in tree(page):
        if tag == "input" and a.get("type", "text") in ("text", "search") and a.get("role") != "combobox":
            row = next((i for _t, c, i, _x in reversed(up) if c & {"toolbar", "filters"}), None)
            if row:
                rows.add(row)
    return rows


class TheToolbarStandard(unittest.TestCase):
    """sd:5281: every page puts its controls on at most two rows from the shared standard, not in its head."""

    PAGES = page_files("html")
    HEAD = {"head", "home-head"}
    # The controls the standard moved out of the head: Shapeshift, a page's view group, its range and its filter box.
    MOVED = {"shift", "views", "range", "filter", "repo-scope", "place-switch"}

    def test_no_page_head_holds_a_control(self):
        for page in self.PAGES:
            for (tag, cls, _id, _a), up in tree(page):
                in_head = any(c & self.HEAD for _t, c, _i, _x in up)
                with self.subTest(page=page.name, tag=tag, cls=sorted(cls)):
                    self.assertFalse(in_head and (tag in ("input", "select", "textarea") or cls & self.MOVED))

    def test_the_view_switch_and_the_moved_controls_sit_in_row_one(self):
        for page in self.PAGES:
            for (_tag, cls, id_, _a), up in tree(page):
                # A panel's own range (HOA's Trends) belongs to its panel head, not to the page's rows.
                if id_ == "viewswitch" or (cls & self.MOVED and not any("panel-head" in c for _t, c, _i, _x in up)):
                    with self.subTest(page=page.name, el=id_ or sorted(cls)):
                        self.assertTrue(any("toolbar" in c for _t, c, _i, _x in up))

    def test_a_page_has_one_row_one_and_its_filter_rows_are_row_two(self):
        for page in self.PAGES:
            tags = tree(page)
            with self.subTest(page=page.name):
                self.assertLessEqual(sum(1 for (_t, _c, i, _a), _u in tags if i == "toolbar"), 1)
                for (_tag, cls, _i, _a), _u in tags:
                    if cls & {"filters", "facets"}:
                        self.assertIn("toolbar-2", cls)
        for name in ("health.js", "management.js"):
            self.assertNotIn('<div class="filters"', (STATIC / name).read_text(encoding="utf-8"))

    def test_every_page_with_a_table_has_one_bar_and_no_box_of_its_own(self):
        # sd:5539 (operator, 2026-10-20): one "Filter, capture or ask" bar on every page with a table, and no table-level
        # "Filter rows" box. The shell draws the bar in row 1 marked data-shift; a page whose own Shapeshift has readings of
        # its own (a .shift in its markup) keeps that one. A page-filtered table's column filter joins the bar's row.
        for page in self.PAGES:
            tags, tables = tree(page), list(page_tables(page))
            marked = [i for (_t, _c, i, a), _u in tags if "data-shift" in a]
            own = [c for (_t, c, _i, _a), _u in tags if "shift" in c]
            finds = page_finds(page)
            with self.subTest(page=page.name):
                if tables:
                    self.assertEqual(len(marked) + len(own), 1, "a page with a table has one bar")
                self.assertEqual(set(marked), {"toolbar"} if marked else set(), "the shell's bar goes in row 1")
                if marked:
                    self.assertFalse(finds, "a text box of the page's own beside the shell's bar")
            for key, attrs in tables:
                with self.subTest(page=page.name, table=key):
                    if attrs.get("data-tfilter") == "page":
                        self.assertIn(attrs.get("data-toolbar"), set(marked) | finds, "its column filter is not in the bar's row")

    def test_a_page_with_its_own_bar_hands_its_text_to_every_other_table(self):
        # sd:5539 follow-up (operator, note 25755): the tables 697344e6 left with no text filter (Skills' tracked
        # repositories, Tasks' issues) take the page's own bar's text: the page calls shell.filter(q) at each change, and the
        # shell keeps it as the text filter of every table the page does not filter itself.
        for page in self.PAGES:
            own = any("shift" in c for (_t, c, _i, _a), _u in tree(page))
            others = [k for k, a in page_tables(page) if a.get("data-tfilter") != "page"]
            if not own or not others:
                continue
            text = page.read_text(encoding="utf-8")
            scripts = "".join(PAGE_TEXT[f"{n}.js"] for n in re.findall(r'<script src="/ui/(?:[\w-]+/)?([\w-]+)\.js"', text)
                              if n not in SHELL_SCRIPTS and f"{n}.js" in PAGE_TEXT)
            with self.subTest(page=page.name, tables=others):
                self.assertTrue(re.search(r"\bshell\.filter\((q|Q)\)", scripts), "the page's bar never hands its text to the shell")
        self.assertIn("const shiftQ = () => shiftIn ? (shiftMode === 'filter' ? shiftIn.value.trim() : '') : pageQ;", SHELL_JS)
        self.assertIn("else if (a.length && v.trim() !== pageQ) { pageQ = v.trim(); if (!tq) tq = requestAnimationFrame(tscan); }", SHELL_JS)

    def test_a_page_that_filters_its_own_rows_hears_the_bar(self):
        # One hook (sd:5539): a page-filtered table on a page with the shell's bar takes the text from shell:filter, and
        # no page script keeps a box, a / key or a Shapeshift of its own.
        for page in self.PAGES:
            text = page.read_text(encoding="utf-8")
            if "data-shift" not in text:
                continue
            scripts = "".join(PAGE_TEXT[f"{n}.js"] for n in re.findall(r'<script src="/ui/(?:[\w-]+/)?([\w-]+)\.js"', text)
                              if n not in SHELL_SCRIPTS and f"{n}.js" in PAGE_TEXT)
            with self.subTest(page=page.name):
                if any(a.get("data-tfilter") == "page" for _k, a in page_tables(page)):
                    self.assertIn("addEventListener('shell:filter'", scripts)
                self.assertNotIn("getElementById('shift')", scripts)
                self.assertNotIn("$('q')", scripts)
                self.assertNotRegex(scripts, r"\[\s*'/'\s*,", "a / key of the page's own: the shell's bar owns /")
                self.assertNotIn("shift-as", scripts)

    def test_each_view_keeps_row_one_visible(self):
        # Review round 1: HOA's row 1 sat inside view-overview, so picking Tasks hid the tabs; pack sd:7084: Today's row 1
        # sat inside Needs you. Select each view as shell.viewApply (view-<id>) and places.place ([data-place-view]) do:
        # every other panel turns hidden.
        def panel(a):
            return a.get("data-place-view") or ((a.get("id") or "").startswith("view-") and a["id"])
        for page in self.PAGES:
            tags = tree(page)
            views = [panel(a) for (_t, _c, _i, a), _u in tags if panel(a)]
            for (_tag, cls, id_, _a), up in tags:
                if id_ not in ("toolbar", "viewswitch") and "place-switch" not in cls:
                    continue
                inside = {panel(a) for _t, _c, _i, a in up if panel(a)}
                for shown in views:
                    with self.subTest(page=page.name, el=id_ or sorted(cls), view=shown):
                        self.assertEqual(inside - {shown}, set(), "selecting this view hides the switch")

    def test_the_shell_draws_the_view_switch_in_the_rail_alone(self):
        # pack sd:7084: the rail's sub-entries are the one view switch; no page gets a tab row.
        # Operator 2026-12-24: the list follows the page's link, ahead of the pages under the entry, which then join it.
        self.assertIn("if (!lone) rail.querySelector(`[data-section=\"${page}\"]`)?.after(sub);", SHELL_JS)
        self.assertNotIn("role', 'tablist'", SHELL_JS)
        self.assertNotIn("toolbar.prepend(bar)", SHELL_JS)


class TheToolbarBoxesAlign(unittest.TestCase):
    """sd:5619: in row 1 the view switch and the Shapeshift box share one height and one top and bottom edge. The JXA harness
    has no layout engine, so these pin the CSS that makes them equal. Cause: .place-switch (places.css) kept a margin-bottom
    of --space-md, so the box that wraps Home's, HOA's and Tasks' switch stood 16px taller than the switch and, centred in
    the row, put the Shapeshift box 7px lower at its top and 9px lower at its bottom; the switch (42px) and the box (44px)
    also took their heights from different numbers."""

    PLACES_CSS = (STATIC / "places.css").read_text(encoding="utf-8")

    @staticmethod
    def rule(css, selector):
        m = re.search(r"(?m)^" + re.escape(selector) + r" \{([^}]*)\}", css)
        return m.group(1) if m else None

    def test_the_box_around_a_places_switch_has_no_margin_in_row_one(self):
        self.assertRegex(self.PLACES_CSS, r"\.place-switch \{ margin: 0 0 var\(--space-md\); \}")  # outside a toolbar it still spaces
        body = self.rule(SHELL_CSS, ".toolbar .place-switch, .toolbar .vseg, .toolbar > .fgroup")
        self.assertIsNotNone(body, "no row-1 rule zeroes the margin of the switch, the box around it and a chip group")
        self.assertIn("margin: 0;", body)

    def test_the_switch_and_the_shapeshift_box_take_one_height_token(self):
        row = self.rule(SHELL_CSS, ".toolbar")
        self.assertIsNotNone(row, "the row-1 height token is declared on .toolbar")
        self.assertIn("--bar-h: var(--row-touch);", row)
        self.assertIn("--bar-h: calc(var(--row-touch) + 2 * (var(--space-3xs) + var(--rule-hair)));",
                      re.search(r"@media \(pointer: coarse\) \{ \.toolbar \{[^}]*\} \}", SHELL_CSS).group(0))
        both = self.rule(SHELL_CSS, ".toolbar .vseg, .toolbar .shift .field")
        self.assertIsNotNone(both, "the pressed group and the box share one rule")
        self.assertIn("height: var(--bar-h);", both)

    def test_a_segment_fills_its_group_instead_of_setting_its_height(self):
        # The touch rule gave a tab 44px, which made the switch 50px beside a 44px box; in row 1 a segment stretches instead.
        body = self.rule(SHELL_CSS, ".toolbar .vseg > button")
        self.assertIsNotNone(body)
        self.assertIn("min-height: 0;", body)


class EveryToolbarHasOneOrder(unittest.TestCase):
    """sd:6693 (operator, 2026-10-29): "the filter should be to the left" of the page's actions, and every segment group the
    size of Tasks'. Every row-1 toolbar on every page holds, in order, its segments (the shell's view switch, a place switch
    or a .vseg), then the filter (the Shapeshift bar, then the column filter), then the page's actions in one .tools at the
    right. HOA's Alarms row put the column filter after Acknowledge all; Queue's Show chips, Contributions' scope radios,
    Metrics' range chips and HOA's Tasks segments each drew a segment group of another size."""

    PAGES = page_files("html")
    SEGMENTS = {"viewswitch", "place-switch", "vseg"}

    @staticmethod
    def rows(page):
        """Each toolbar on `page` as its direct children's (classes, id), in order."""
        tags, out = tree(page), {}
        for (_t, cls, id_, _a), up in tags:
            if up and "toolbar" in up[-1][1]:
                out.setdefault(id(up[-1][3]), []).append((cls, id_))
        return list(out.values())

    def kind(self, cls, id_):
        if cls & self.SEGMENTS or id_ == "viewswitch":
            return 0
        if cls & {"shift", "tgrid", "chips"}:
            return 1
        if "tools" in cls:
            return 2
        return None

    def test_segments_then_the_filter_then_the_actions_in_every_toolbar(self):
        for page in self.PAGES:
            for row in self.rows(page):
                # A help button explains the control before it, wherever that sits.
                kinds = [self.kind(c, i) for c, i in row if "help" not in c]
                with self.subTest(page=page.name, row=[sorted(c) or i for c, i in row]):
                    self.assertNotIn(None, kinds, "a toolbar child that is no segment group, filter or .tools")
                    self.assertEqual(kinds, sorted(kinds), "out of order: segments, filter, then actions")

    def test_the_shell_puts_its_filters_after_the_segments_and_before_the_actions(self):
        js = (STATIC / "shell.js").read_text(encoding="utf-8")
        # sd:15772: the Area pick is first in row 1, so the bar goes after it too.
        self.assertIn("const segs = shiftRow.querySelectorAll(':scope > :is(#viewswitch, .place-switch, .vseg, .area-pick)');", js)
        self.assertIn("segEnd ? (segHelp || segEnd).after(el) : shiftRow.prepend(el);", js)
        self.assertIn("tools = row?.querySelector(':scope > .tools');", js)
        self.assertIn("tools ? tools.before(bar) : row ? row.append(bar) : twrap(t).before(bar);", js)
        self.assertIn(".toolbar > .tools { display: flex; flex-wrap: wrap; align-items: center; gap: var(--space-2xs); margin-left: auto; }", SHELL_CSS)

    def test_one_segment_size_from_one_rule(self):
        # Every .vseg button takes one rule (pack sd:7084 dropped the tab row that shared it), so every group is one size.
        self.assertEqual(len(re.findall(r"(?m)^\.vseg > button \{ display: inline-flex;", SHELL_CSS)), 1)
        for name, css in PAGE_CSS.items():
            with self.subTest(css=name):
                self.assertNotRegex(wide(css), r"\.(vseg|viewswitch|repo-scope)\b[^{]*\{", "a page sizes a segment group")


class EverySetAsideIsOneSegmentGroup(unittest.TestCase):
    """sd:6701 (operator, 2026-10-29): "I want one consistent way everywhere". Writing's Parked chip, the Show hidden toggles
    (Contributions, Designs, GitHub's issues, a place's issues), Documents' Hidden chip and Tasks' Parked only in Scope each
    set rows aside their own way. Every one is now shell.aside: a .vseg of Open | Parked or Hidden with its counts.
    Pack sd:7263 (operator 2026-11-02) dropped All; an older <key>=all link lands on Open."""

    # Operator 2026-12-24: a place's issues list on Tickets alone, so places.js sets no rows aside any more.
    PAGES = {"contributions.js": "hidden", "designs.js": "hidden", "issues.js": "hidden", "tasks.js": "parked"}

    def test_the_shell_reads_the_choice_from_the_url_and_counts_each_segment(self):
        found = re.search(r"\n  // aside:start\n(.*?)\n  // aside:end\n", SHELL_JS, re.S)
        self.assertIsNotNone(found, "shell.js has no aside block")
        out = run_js(found.group(1) + """
  R.modes = ['', '?hidden=1', '?hidden=all', '?hidden=x'].map(s => { location.search = s; return aside.mode('hidden'); });
  R.shows = [['open', true], ['open', false], ['aside', true], ['aside', false]].map(([m, a]) => aside.shows(m, a));
  R.params = ['open', 'aside'].map(aside.param);
  R.seg = aside.seg('parked', 'Parked', 'aside', { open: 4, aside: 2 }).text;""")
        self.assertEqual(out["modes"], ["open", "aside", "open", "open"])
        self.assertEqual(out["shows"], [False, True, True, False])
        self.assertEqual(out["params"], [None, "1"])
        self.assertEqual(re.findall(r'data-v="(\w+)" aria-pressed="(\w+)">(\w+) <span class="n">(\d+)</span>', out["seg"]),
                         [("open", "false", "Open", "4"), ("aside", "true", "Parked", "2")])
        self.assertTrue(out["seg"].startswith('<div class="vseg" role="group" aria-label="Parked rows">'))

    def test_no_page_keeps_a_set_aside_toggle_of_its_own(self):
        pages = [p.read_text(encoding="utf-8") for p in page_files("html")] + list(PAGE_JS.values())
        for text in pages:
            for toggle in ("Show hidden", "show-parked", "f-hidden", "Parked only", "Hide hidden"):
                self.assertNotIn(toggle, text)

    def test_every_page_that_sets_rows_aside_draws_the_shells_group(self):
        for name, key in self.PAGES.items():
            with self.subTest(page=name):
                self.assertRegex(PAGE_JS[name], r"shell\.aside\.(seg|buttons)\('" + re.escape(key) + "'")
                self.assertRegex(PAGE_JS[name], rf"shell\.aside\.mode\('{key}'[,)]")
        self.assertNotIn("issues-hidden", PAGE_JS["places.js"])

    def test_documents_group_has_pinned_between_open_and_hidden_in_the_shells_shape(self):
        """Operator 2026-12-24: Pinned is the middle choice of Documents' set-aside group, the open rows that are pinned,
        not a chip beside it. The shell's group has two choices, so the page draws this one: the same .vseg, the same
        buttons (data-aside, data-v, aria-pressed, a count), and the shell still reads and writes ?hidden=."""
        js = PAGE_JS["documents.js"]
        self.assertIn('<div class="vseg" role="group" aria-label="Open, pinned or hidden rows">'
                      "${[['open', 'Open', DOCS.length - hid], ['pinned', 'Pinned', DOCS.filter(d => d.pinned && !d.hidden).length], ['aside', 'Hidden', hid]].map(([v, label, n]) =>", js)
        self.assertIn('html`<button type="button" data-aside="hidden" data-v="${v}" aria-pressed="${String(v === now)}">${v === \'pinned\' ? I(\'pin\') : \'\'}${label} <span class="n">${String(n)}</span></button>`', js)
        # The shell's own button, but for the pin icon.
        self.assertIn('html`<button type="button" data-aside="${key}" data-v="${v}" aria-pressed="${String(v === mode)}">${label} <span class="n">${String(c)}</span></button>`', SHELL_JS)
        for call in ("window.shell.aside.mode('hidden', q)", "window.shell.aside.param(F.hidden)", "window.shell.aside.shows(F.hidden, d.hidden)"):
            self.assertIn(call, js)
        self.assertIn("const now = F.hidden === 'aside' ? 'aside' : F.pinned ? 'pinned' : 'open';", js)
        self.assertIn("if (b) { F.pinned = b.dataset.v === 'pinned'; F.hidden = b.dataset.v === 'aside' ? 'aside' : 'open'; L.page = 1; render(); return; }", js)
        self.assertNotIn("f-pinned", js)


class EveryPageHasOneReadAgain(unittest.TestCase):
    """sd:6697 (operator, 2026-10-29): one Read again and Refresh model, as Research has it. The shell's head button
    (window.PAGE_AGAIN) is the one re-read control on a page: no Observed cell re-reads and no page draws its own Read
    again. Every source refresh is a Refresh <what> command, so its label names what it refreshes."""

    PAGES = {**PAGE_JS, **{p.name: p.read_text(encoding="utf-8") for p in page_files("html")}}

    def test_no_page_draws_a_second_read_again_control(self):
        for name, text in self.PAGES.items():
            with self.subTest(page=name):
                self.assertNotIn('id="refresh"', text, "an Observed cell that reads the page again")
                self.assertNotRegex(text, r">\s*Read again\s*<", "a page's own Read again button")

    def test_the_r_key_presses_read_again(self):
        line = SHELL_JS.split("if (e.key === 'r')")[1].split("\n")[0]
        self.assertIn("document.getElementById('read-again')", line)
        self.assertIn("a.click()", line)

    def test_every_refresh_label_names_what_it_refreshes(self):
        bare = re.compile(r"""label: '(Refresh(?: all)?)'|>\s*(Refresh(?: all)?)\s*</(?:button|span|h2)""")
        for name, text in self.PAGES.items():
            with self.subTest(page=name):
                self.assertEqual([m.group(0) for m in bare.finditer(text)], [], "a Refresh that names no object")


class EveryDisclosureHasOneArrow(unittest.TestCase):
    """sd:5637: every <details> summary but a filter pick wears one ▸/▾ arrow from shell.css. Cause: Briefs' and Activity's
    "as a table" summaries were inline-flex, which drops the native marker, while Notes drew its own arrow."""

    def test_shell_css_draws_the_arrow_for_every_summary(self):
        self.assertIn("details:not(.fpick, .usage-drop) > summary::before { content: '▸';", SHELL_CSS)
        self.assertIn("details:not(.fpick, .usage-drop)[open] > summary::before { content: '▾'; }", SHELL_CSS)

    def test_no_page_draws_its_own_arrow(self):
        for css in page_files("css"):
            if css.name != "shell.css":
                self.assertNotIn("summary::before", css.read_text(encoding="utf-8"), css.name)


SHELL_JS = (STATIC / "shell.js").read_text(encoding="utf-8")
#: The rail's markup as shell.js draws it: its head row (the mark and its controls) and its foot.
RAIL = re.search(r"put\(rail, html`(.*?)`\);", SHELL_JS, re.S).group(1)
RAIL_HEAD = re.search(r'<div class="rail-head">(.*?)\n    </div>', RAIL, re.S)
RAIL_FOOT = re.search(r'<div class="foot">(.*?)</div>\s*$', RAIL, re.S).group(1)


class TheScopeNotes(unittest.TestCase):
    """sd:11305: the GitHub-fed sections each say their scope in one line on the rail link. Operator 2026-12-24: Issues is
    Tickets, and Contributions is a view of the GitHub plugin's page, so GitHub's line names it."""

    def test_each_github_fed_section_has_a_one_line_scope(self):
        notes = re.search(r"const SCOPE = \{(.*?)\};", SHELL_JS, re.S)
        self.assertIsNotNone(notes, "the rail has no scope notes")
        scope = notes.group(1)
        self.assertEqual(re.findall(r"(\w+): '", scope), ["GitHub", "Tickets"])
        self.assertIn("GitHub: 'Pull requests, the contributions you owe or wait on, Dependabot alerts and branch protection'", scope)
        self.assertIn("Tickets: 'Jira tickets and GitHub issues assigned to you, filed by you or watched'", scope)
        self.assertIn('title="${SCOPE[name]}"', RAIL)


class TheRailHead(unittest.TestCase):
    """sd:3442, sd:3443: the rail's fold and Reload are small icon buttons beside the title, not rows in the foot."""

    def test_the_fold_sits_in_the_head_beside_the_mark_and_not_in_the_foot(self):
        self.assertIsNotNone(RAIL_HEAD, "the rail has no head row")
        head = RAIL_HEAD.group(1)
        self.assertLess(head.index('class="mark"'), head.index('id="fold-rail"'))
        self.assertRegex(head, r'<button class="icon-btn" type="button" id="fold-rail"[^>]* aria-label="Collapse sections \(\[\)"')
        self.assertNotIn("fold-rail", RAIL_FOOT)

    def test_reload_sits_in_the_head_between_the_mark_and_the_fold(self):
        # sd:3443: Reload moves up beside the fold; the shell still binds it by id within the rail.
        self.assertIsNotNone(RAIL_HEAD, "the rail has no head row")
        head = RAIL_HEAD.group(1)
        self.assertLess(head.index('class="mark"'), head.index('id="reload"'))
        self.assertLess(head.index('id="reload"'), head.index('id="fold-rail"'))
        self.assertRegex(head, r'<button class="icon-btn" type="button" id="reload"[^>]* aria-label="Reload this page \(r\)"')
        self.assertNotIn('id="reload"', RAIL_FOOT)
        self.assertIn("rail.querySelector('#reload').addEventListener('click', () => location.reload());", SHELL_JS)


WIDTH = re.search(r"^  // width:start\n(.*?)^  // width:end$", SHELL_JS, re.S | re.M)


class TheRailWidth(unittest.TestCase):
    """sd:3445: the rail's width is set on its edge, clamped, kept per browser as sd.rail.width, and reset to the default."""

    def run_width(self, body, stored=None):
        self.assertIsNotNone(WIDTH, "shell.js has no width block")
        script = ("var OUT = {}, STORE = " + json.dumps({} if stored is None else {"sd.rail.width": stored}) + ", ATTR = {}, PROPS = {};\n"
                  "var EVENTS = []; function CustomEvent(type, o) { this.type = type; this.detail = o.detail; }\n"
                  "var document = { documentElement: { style: { setProperty: (k, v) => { PROPS[k] = v; }, removeProperty: k => { delete PROPS[k]; } } },\n"
                  "  dispatchEvent: e => EVENTS.push([e.type, e.detail]) };\n"
                  "const store = (k, v) => { if (v === undefined) return k in STORE ? STORE[k] : null; STORE[k] = v; return v; };\n"
                  "const rail = { getBoundingClientRect: () => ({ width: 216 }) }, grip = { setAttribute: (k, v) => { ATTR[k] = v; } };\n"
                  + WIDTH.group(1) + "\nvar R = {};\n" + body
                  + "\nfunction run() { return JSON.stringify({ R, STORE, ATTR, PROPS, EVENTS }); }\n")
        result = subprocess.run([OSASCRIPT, "-l", "JavaScript", "-e", script], capture_output=True, text=True, timeout=60, check=False)
        if result.returncode:
            raise AssertionError(result.stderr)
        return json.loads(result.stdout)

    def test_the_nav_never_scrolls_sideways_at_any_width(self):
        # sd:9311: at the default 216 px the nav's auto column grew to its widest entry (182 px in 168), so a sideways
        # scrollbar showed and cut the g-chord hints and the badges. Headless Chrome at 176, 216, 288 and 384 px: the
        # columns below held the width (scrollWidth == clientWidth) and the name gave way.
        css = re.sub(r"/\*.*?\*/", "", SHELL_CSS, flags=re.S)
        rule = lambda sel: " ".join(re.findall(r"(?:^|\})\s*" + re.escape(sel) + r"(?:\s*,[^{]*)?\s*\{([^}]*)\}", css))  # noqa: E731
        self.assertIn("grid-template-columns: minmax(0, 1fr)", rule(".rail nav, .rail nav ul"))
        name = rule(".rail nav a .nm")
        for want in ("min-width: 0", "overflow: hidden", "text-overflow: ellipsis"):
            self.assertIn(want, name)
        self.assertIn("flex: none", rule(".rail nav a :is(.i, .count, kbd, .n)"))

    def test_a_width_is_clamped_set_on_the_root_and_kept(self):
        out = self.run_width("R.set = setWidth(250.4); R.low = railWidth(20); R.high = railWidth('900'); R.junk = railWidth('wide');")
        self.assertEqual(out["R"], {"set": 250, "low": 176, "high": 384, "junk": None})
        self.assertEqual(out["PROPS"], {"--rail": "250px"})
        self.assertEqual(out["STORE"], {"sd.rail.width": "250"})
        self.assertEqual((out["ATTR"]["role"], out["ATTR"]["aria-valuenow"], out["ATTR"]["aria-valuemin"], out["ATTR"]["aria-valuemax"]),
                         ("separator", "250", "176", "384"))

    def test_a_drag_moves_without_storing_and_a_reset_clears_the_kept_width(self):
        out = self.run_width("setWidth(300, false); R.moved = Object.assign({}, PROPS); setWidth(null);", stored="240")
        self.assertEqual(out["R"]["moved"], {"--rail": "300px"})
        self.assertEqual(out["PROPS"], {})
        self.assertEqual(out["STORE"], {"sd.rail.width": ""})
        self.assertEqual(out["ATTR"]["aria-valuenow"], "216")

    def test_a_kept_width_tells_the_page_and_a_drag_in_progress_does_not(self):
        # Settings shows the width the edge set; without the event its control kept the old preset checked.
        out = self.run_width("setWidth(300, false); setWidth(250); setWidth(null);")
        self.assertEqual(out["EVENTS"], [["shell:rail-width", 250], ["shell:rail-width", None]])

    def test_the_shell_applies_the_kept_width_on_load_and_hands_pages_the_setter(self):
        self.assertIn("setWidth(store('sd.rail.width'), false);", SHELL_JS)
        self.assertIn("railWidth: (...a) => a.length ? setWidth(a[0]) : railWidth(store('sd.rail.width'))", SHELL_JS)

    def test_the_grip_sizes_come_from_tokens(self):
        # Foundation tokens.css covers space and rules, so the grip's own rules carry no raw px (the 2px focus ring aside: no token).
        rules = re.findall(r"^[^\n]*\.rail-grip[^{\n]*\{([^}]*)\}", SHELL_CSS, re.M)
        self.assertTrue(rules)
        self.assertEqual([r for r in rules if re.search(r"\d+px", r)], [])




EDGES = re.search(r"^  const grip = document\.createElement\('div'\);\n.*?^  pgrip\.addEventListener\('dblclick', \(\) => setPaneWidth\(null\)\);$", SHELL_JS, re.S | re.M)


class TheDraggedEdges(unittest.TestCase):
    """Operator 2026-12-24 (sd:15772): the sections and the docked panel are sized by dragging their edge, not by preset
    sizes. Each edge is a separator: a drag moves it and keeps the width at the end, the arrow keys move it by 16 px, a
    double-click resets it. The panel's width is kept per browser as sd.pane.width, within 320 to 720 px."""

    def run_edges(self, body, stored=None):
        if EDGES is None:
            raise AssertionError("shell.js no longer holds the edge lines this test cuts out")
        script = ("var OUT = {}, STORE = " + json.dumps(stored or {}) + ", PROPS = {}, EVENTS = [], MADE = [];\n"
                  "function CustomEvent(type, o) { this.type = type; this.detail = o.detail; }\n"
                  "const El = () => { const e = { attrs: {}, listeners: {}, captured: null, setAttribute: (k, v) => { e.attrs[k] = v; }, getAttribute: k => e.attrs[k] ?? null,\n"
                  "  addEventListener: (t, f) => { (e.listeners[t] = e.listeners[t] || []).push(f); },\n"
                  "  removeEventListener: (t, f) => { e.listeners[t] = (e.listeners[t] || []).filter(x => x !== f); },\n"
                  "  setPointerCapture: id => { e.captured = id; },\n"
                  "  fire: (t, ev = {}) => { const said = { stopped: false, prevented: false }; (e.listeners[t] || []).slice().forEach(f => f(Object.assign({ type: t,\n"
                  "    preventDefault() { said.prevented = true; }, stopPropagation() { said.stopped = true; } }, ev))); return said; } }; MADE.push(e); return e; };\n"
                  "var document = { createElement: El, documentElement: { style: { setProperty: (k, v) => { PROPS[k] = v; }, removeProperty: k => { delete PROPS[k]; } } },\n"
                  "  dispatchEvent: e => EVENTS.push([e.type, e.detail]) };\n"
                  "const store = (k, v) => { if (v === undefined) return k in STORE ? STORE[k] : null; STORE[k] = v; return v; };\n"
                  "const body = { dataset: {} }, HELD = { rail: [], pane: [] };\n"
                  "const rail = { append: c => HELD.rail.push(c), getBoundingClientRect: () => ({ left: 0, width: 216 }) };\n"
                  "const pane = { append: c => HELD.pane.push(c), getBoundingClientRect: () => ({ right: 1400, width: 384 }) };\n"
                  + EDGES.group(0) + "\nvar R = {};\nconst live = g => Object.fromEntries(Object.entries(g.listeners).map(([t, fs]) => [t, fs.length]));\n" + body
                  + "\nfunction run() { return JSON.stringify({ R, STORE, PROPS, EVENTS, RAIL: grip.attrs, PANE: pgrip.attrs, resizing: 'resizing' in body.dataset }); }\n")
        result = subprocess.run([OSASCRIPT, "-l", "JavaScript", "-e", script], capture_output=True, text=True, timeout=60, check=False)
        if result.returncode:
            raise AssertionError(result.stderr)
        return json.loads(result.stdout)

    def test_each_panel_gets_one_edge_a_focusable_separator_that_says_what_it_does(self):
        out = self.run_edges("R.held = [HELD.rail[0] === grip, HELD.pane[0] === pgrip, HELD.rail.length, HELD.pane.length];"
                             " R.said = [grip, pgrip].map(g => [g.className, g.tabIndex, g.title]);")
        self.assertEqual(out["R"]["held"], [True, True, 1, 1])
        self.assertEqual(out["R"]["said"], [["rail-grip", 0, "Drag to resize the sections; double-click resets"],
                                            ["rail-grip pane-grip", 0, "Drag to resize the panel; double-click resets"]])
        self.assertEqual(out["PANE"], {"role": "separator", "aria-orientation": "vertical", "aria-controls": "pane", "aria-label": "Panel width",
                                       "aria-valuemin": "320", "aria-valuemax": "720", "aria-valuenow": "384"})
        self.assertEqual((out["RAIL"]["aria-controls"], out["RAIL"]["aria-label"], out["RAIL"]["aria-valuenow"]), ("sections", "Sections width", "216"))
        self.assertEqual((out["PROPS"], out["EVENTS"], out["STORE"]), ({}, [], {}), "with no kept width the tokens' defaults stand")

    def test_the_panels_width_is_clamped_set_on_the_root_and_kept(self):
        out = self.run_edges("R.set = setPaneWidth(500.4); R.low = paneWidth(20); R.high = paneWidth('900'); R.junk = [paneWidth('wide'), paneWidth(0), paneWidth(null)];")
        self.assertEqual(out["R"], {"set": 500, "low": 320, "high": 720, "junk": [None, None, None]})
        self.assertEqual(out["PROPS"], {"--drawer": "500px"})
        self.assertEqual(out["STORE"], {"sd.pane.width": "500"})
        self.assertEqual(out["EVENTS"], [["shell:pane-width", 500]])
        self.assertEqual(out["PANE"]["aria-valuenow"], "500")

    def test_the_kept_widths_are_applied_on_load_and_tell_no_page(self):
        out = self.run_edges("", stored={"sd.pane.width": "640", "sd.rail.width": "300"})
        self.assertEqual(out["PROPS"], {"--rail": "300px", "--drawer": "640px"})
        self.assertEqual(out["EVENTS"], [])
        self.assertEqual((out["RAIL"]["aria-valuenow"], out["PANE"]["aria-valuenow"]), ("300", "640"))
        junk = self.run_edges("", stored={"sd.pane.width": "9999", "sd.rail.width": "wide"})
        self.assertEqual(junk["PROPS"], {"--drawer": "720px"}, "a kept value past the bounds is clamped, and one that is no number is none")

    def test_a_drag_moves_the_edge_and_keeps_the_width_once_at_the_end(self):
        out = self.run_edges("R.down = grip.fire('pointerdown', { button: 0, pointerId: 7 }).prevented; R.captured = grip.captured; R.during = 'resizing' in body.dataset;\n"
                             "grip.fire('pointermove', { clientX: 250 }); grip.fire('pointermove', { clientX: 301.6 });\n"
                             "R.moved = [Object.assign({}, PROPS), Object.assign({}, STORE), EVENTS.length]; grip.fire('pointerup'); R.left = live(grip);\n"
                             "grip.fire('pointermove', { clientX: 200 });")
        self.assertEqual((out["R"]["down"], out["R"]["captured"], out["R"]["during"]), (True, 7, True))
        self.assertEqual(out["R"]["moved"], [{"--rail": "302px"}, {}, 0], "a drag in progress stores nothing and tells no page")
        self.assertEqual((out["PROPS"], out["STORE"], out["EVENTS"]), ({"--rail": "302px"}, {"sd.rail.width": "302"}, [["shell:rail-width", 302]]))
        self.assertEqual((out["R"]["left"]["pointermove"], out["R"]["left"]["pointerup"], out["R"]["left"]["pointercancel"]), (0, 0, 0))
        self.assertIs(out["resizing"], False)

    def test_the_panels_edge_widens_to_the_left_and_a_drag_past_a_bound_stops_there(self):
        out = self.run_edges("pgrip.fire('pointerdown', { button: 0, pointerId: 1 }); pgrip.fire('pointermove', { clientX: 900 }); R.at = PROPS['--drawer'];\n"
                             "pgrip.fire('pointermove', { clientX: 100 }); R.far = PROPS['--drawer']; pgrip.fire('pointercancel');\n"
                             "grip.fire('pointerdown', { button: 0, pointerId: 2 }); grip.fire('pointermove', { clientX: 40 }); grip.fire('pointerup');")
        self.assertEqual((out["R"]["at"], out["R"]["far"]), ("500px", "720px"))
        self.assertEqual(out["STORE"], {"sd.pane.width": "720", "sd.rail.width": "176"}, "a drag that is cancelled keeps the last width too")
        self.assertEqual(out["EVENTS"], [["shell:pane-width", 720], ["shell:rail-width", 176]])

    def test_another_button_or_a_press_with_no_move_changes_nothing(self):
        out = self.run_edges("R.other = pgrip.fire('pointerdown', { button: 2, pointerId: 1 }).prevented; R.live = live(pgrip).pointermove || 0;\n"
                             "pgrip.fire('pointerdown', { button: 0, pointerId: 1 }); pgrip.fire('pointerup');", stored={"sd.pane.width": "400"})
        self.assertEqual((out["R"]["other"], out["R"]["live"]), (False, 0))
        self.assertEqual((out["STORE"], out["EVENTS"], out["PROPS"]), ({"sd.pane.width": "400"}, [], {"--drawer": "400px"}))
        self.assertIs(out["resizing"], False)

    def test_the_arrow_keys_move_an_edge_by_16_px_and_home_and_end_go_to_its_bounds(self):
        out = self.run_edges("const key = (g, k) => { const said = g.fire('keydown', { key: k }); return [PROPS['--drawer'] || null, PROPS['--rail'] || null, said.prevented && said.stopped]; };\n"
                             "R.pane = ['ArrowLeft', 'ArrowRight', 'ArrowRight', 'Home', 'End', 'a'].map(k => key(pgrip, k)[0]); R.other = key(pgrip, 'a')[2];\n"
                             "R.rail = ['ArrowRight', 'ArrowLeft', 'ArrowLeft', 'Home', 'End'].map(k => key(grip, k)[1]); R.took = key(grip, 'End')[2];")
        # The panel's edge is its left one: Left widens it, and Home is its widest. The sections' edge is their right one.
        self.assertEqual(out["R"]["pane"], ["400px", "384px", "368px", "720px", "320px", "320px"])
        self.assertEqual(out["R"]["rail"], ["232px", "216px", "200px", "176px", "384px"])
        self.assertEqual((out["R"]["other"], out["R"]["took"]), (False, True), "a key the edge does not use stays the page's")
        self.assertEqual(out["STORE"], {"sd.pane.width": "320", "sd.rail.width": "384"})

    def test_a_double_click_resets_the_edge_to_the_default(self):
        out = self.run_edges("pgrip.fire('dblclick'); R.pane = [Object.assign({}, PROPS), pgrip.attrs['aria-valuenow']]; grip.fire('dblclick');",
                             stored={"sd.pane.width": "640", "sd.rail.width": "300"})
        self.assertEqual(out["R"]["pane"], [{"--rail": "300px"}, "384"])
        self.assertEqual((out["PROPS"], out["STORE"]), ({}, {"sd.pane.width": "", "sd.rail.width": ""}))
        self.assertEqual(out["EVENTS"], [["shell:pane-width", None], ["shell:rail-width", None]])

    def test_the_shell_hands_pages_both_widths_and_the_panels_edge_shows_only_on_a_docked_open_panel(self):
        self.assertIn("paneWidth: (...a) => a.length ? setPaneWidth(a[0]) : paneWidth(store('sd.pane.width')) };", SHELL_JS)
        self.assertIn(".pane-grip { right: auto; left: calc(var(--space-xs) / -2); }", SHELL_CSS)
        self.assertIn('body[data-pane="min"] .pane-grip { display: none; }', SHELL_CSS)
        self.assertIn("@media (max-width: 1239px) { .pane-grip { display: none; } }", SHELL_CSS)
        # While an edge is dragged the page selects no text and the panels do not animate to the pointer.
        self.assertRegex(SHELL_CSS, r"body\[data-resizing\][^{]*\{[^}]*user-select: none")


PANE = re.search(r"^  // pane:start\n(.*?)^  // pane:end$", SHELL_JS, re.S | re.M)
IPAD = {"maxTouchPoints": 5, "platform": "MacIntel"}


class ThePaneFold(unittest.TestCase):
    """sd:5725: each page keeps its own pane fold, and an iPad starts folded whatever is kept."""

    def run_pane(self, body, stored=None, path="/v2/tasks", nav=None):
        self.assertIsNotNone(PANE, "shell.js has no pane block")
        script = ("var STORE = " + json.dumps(stored or {}) + ", ATTR = {};\n"
                  "var location = { pathname: " + json.dumps(path) + " }, navigator = "
                  + json.dumps(nav or {"maxTouchPoints": 0, "platform": "MacIntel"}) + ";\n"
                  "const body = { dataset: {} };\n"
                  "const store = (k, v) => { if (v === undefined) return k in STORE ? STORE[k] : null; STORE[k] = v; return v; };\n"
                  "const foldPane = { setAttribute: (k, v) => { ATTR[k] = v; }, querySelector: () => ({ setAttribute: () => {} }) };\n"
                  + PANE.group(1) + "\nvar R = {};\n" + body
                  + "\nfunction run() { return JSON.stringify({ R, STORE, ATTR, pane: body.dataset.pane || null }); }\n")
        result = subprocess.run([OSASCRIPT, "-l", "JavaScript", "-e", script], capture_output=True, text=True, timeout=60, check=False)
        if result.returncode:
            raise AssertionError(result.stderr)
        return json.loads(result.stdout)

    def test_a_fold_is_kept_for_its_page_alone(self):
        out = self.run_pane("setPane(true);")
        self.assertEqual(out["STORE"], {"sd.pane./v2/tasks": "min"})
        self.assertEqual(out["ATTR"]["aria-expanded"], False)
        # Reports kept its pane open; Tasks folding does not fold it.
        out = self.run_pane("R.kept = paneKept();", stored={"sd.pane./v2/tasks": "min", "sd.pane./v2/reports": ""}, path="/v2/reports")
        self.assertIs(out["R"]["kept"], False)

    def test_a_page_with_no_fold_yet_takes_the_old_browser_wide_one(self):
        out = self.run_pane("R.kept = paneKept();", stored={"sd.pane": "min"})
        self.assertIs(out["R"]["kept"], True)
        out = self.run_pane("R.kept = paneKept();", stored={"sd.pane": "min", "sd.pane./v2/tasks": ""})
        self.assertIs(out["R"]["kept"], False)

    def test_an_ipad_starts_folded_whatever_is_kept_and_a_click_still_toggles(self):
        out = self.run_pane("R.kept = paneKept(); setPane(false);", stored={"sd.pane./v2/tasks": ""}, nav=IPAD)
        self.assertIs(out["R"]["kept"], True)
        self.assertIsNone(out["pane"])
        # An older iPad names itself; a Mac without touch and an iPhone do not count.
        self.assertIs(self.run_pane("R.kept = paneKept();", nav={"maxTouchPoints": 5, "platform": "iPad"})["R"]["kept"], True)
        self.assertIs(self.run_pane("R.kept = paneKept();", nav={"maxTouchPoints": 0, "platform": "MacIntel"})["R"]["kept"], False)
        self.assertIs(self.run_pane("R.kept = paneKept();", nav={"maxTouchPoints": 5, "platform": "iPhone"})["R"]["kept"], False)

    def test_a_row_select_opens_the_pane_for_the_visit_and_keeps_the_pages_fold(self):
        """sd:5730: a select is a one-time open; the fold the operator chose for the page stays kept."""
        out = self.run_pane("setPane(false, false);", stored={"sd.pane./v2/notes": "min"}, path="/v2/notes")
        self.assertIsNone(out["pane"])
        self.assertEqual(out["STORE"], {"sd.pane./v2/notes": "min"})
        self.assertIn("if (body.dataset.pane) setPane(false, false);", SHELL_JS)

    def test_every_pages_row_click_opens_details_at_every_width(self):
        """sd:5730: Notes, Tasks and Writing opened Details only below 1240 px, so a folded pane stayed folded; Notes' row
        click did not open it at all. Each page with Details opens it on a row click, the shell's openPane unfolding it."""
        pages = {name: js for name, js in PAGE_JS.items() if "openPane('tab-details')" in js}
        self.assertTrue({"notes.js", "tasks.js", "reports.js"} <= set(pages))
        for name, js in pages.items():
            with self.subTest(name):
                self.assertNotRegex(js, r"innerWidth\s*<\s*1240\)\s*(window\.shell\.)?openPane")
        self.assertIn("if (r && !e.target.closest('button, a, time')) select(r.dataset.id, true);", PAGE_JS["notes.js"])

    def test_the_shell_applies_the_kept_fold_on_load_and_the_rail_keeps_one_key(self):
        self.assertIn("if (paneKept()) setPane(true);", SHELL_JS)
        self.assertIn("if (store('sd.rail') === 'min') setRail(true);", SHELL_JS)


WALK = re.search(r"^  // walk:start\n(.*?)^  // walk:end$", SHELL_JS, re.S | re.M)


class TheRowWalk(unittest.TestCase):
    """sd:5113: j / k walk only the rows of the shown view; a row in a panel the view switch hid is never selected."""

    def walk(self, body):
        self.assertIsNotNone(WALK, "shell.js has no walk block")
        # Every row has a box, as a stylesheet that shows a hidden panel would give it; only `hidden` tells them apart.
        script = ("var OUT = { picked: [] };\n"
                  "function panel(hidden) { return { hidden }; }\n"
                  "function row(id, p) { return { dataset: { id }, getClientRects: () => [1], scrollIntoView() {}, getAttribute: () => null,\n"
                  "  closest: sel => sel === '[hidden]' && p.hidden ? p : null }; }\n"
                  "var shown = panel(false), gone = panel(true);\n"
                  "var ROWS = [row('a1', gone), row('a2', gone), row('b1', shown), row('b2', shown)];\n"
                  "var SEL = null; window = { PAGE_LIST: { rows: () => ROWS, current: () => SEL, select: id => { SEL = id; OUT.picked.push(id); } } };\n"
                  + WALK.group(1) + "\nvar R = {};\n" + body
                  + "\nfunction run() { return JSON.stringify({ R, OUT }); }\n")
        result = subprocess.run([OSASCRIPT, "-l", "JavaScript", "-e", script], capture_output=True, text=True, timeout=60, check=False)
        if result.returncode:
            raise AssertionError(result.stderr)
        return json.loads(result.stdout)

    def test_j_and_k_walk_only_the_shown_views_rows(self):
        out = self.walk("step(1); step(1); step(1); step(-1); step(-1); step(-1);")
        self.assertEqual(out["OUT"]["picked"], ["b1", "b2", "b2", "b1", "b1", "b1"])

    def test_a_selection_left_in_a_hidden_view_moves_to_the_shown_views_first_row(self):
        out = self.walk("SEL = 'a2'; step(1);")
        self.assertEqual(out["OUT"]["picked"], ["b1"])

    def test_reconcile_reads_the_same_rule(self):
        self.assertIn("const all = [...rows], vis = all.filter(shownRow);", SHELL_JS)

# The view switch's stand-in: elements that keep their attributes, a rail with one current page, and an address whose
# pushState writes the hash. Events on window (hashchange, popstate) and document (DOMContentLoaded, keydown, shell:view)
# are recorded, so a test fires them as the browser would.
VIEW_STAND_IN = r"""
var window = globalThis, OUT = { events: [], areas: [], pushed: [], error: null };
var WIN = {}, DOC = {};
function addEventListener(t, f) { (WIN[t] = WIN[t] || []).push(f); }
const fireWin = t => (WIN[t] || []).forEach(f => f({ type: t }));
// A <select> as markup drew it: its options, its value and its change listeners.
const Select = markup => { const s = El('select'); s.value = '';
  s.options = [...String(markup).matchAll(/<option value="([^"]*)">([^<]*)<\/option>/g)].map(m => ({ value: m[1], textContent: m[2] })); return s; };
function El(tag) { const e = { tagName: tag, id: '', attrs: {}, hidden: false, dataset: {}, children: [], listeners: {}, textContent: '', className: '', tabIndex: 0,
  setAttribute(k, v) { e.attrs[k] = String(v); if (k === 'id') e.id = String(v); }, getAttribute(k) { return k in e.attrs ? e.attrs[k] : null; },
  removeAttribute(k) { delete e.attrs[k]; }, before(c) { OUT.before = [c.getAttribute('role'), e.id]; },
  // append and prepend move a child, as in a browser: a child listed again leaves its old place.
  append(...cs) { for (const c of cs) { c.remove(); e.children.push(c); c.parentElement = e; } },
  prepend(c) { c.remove(); e.children.unshift(c); c.parentElement = e; },
  remove() { const p = e.parentElement; if (p) p.children.splice(p.children.indexOf(e), 1); e.parentElement = null; },
  replaceChildren(markup) { e.html = String(markup); },
  querySelector(sel) {
    if (sel === 'select') return e.select || (e.select = Select(e.html));
    if (sel === ':scope > ul') return e.children.find(c => c.tagName === 'ul') || null;
    if (sel === ':scope > a .nm') return e.children.find(c => c.tagName === 'a')?.children.find(c => c.className === 'nm') || null;
    if (sel === ':scope > ul.subnav[aria-label$=" pages"]') return e.children.find(c => c.tagName === 'ul' && / pages$/.test(c.attrs['aria-label'] || '')) || null;
    return null; },
  addEventListener(t, f) { (e.listeners[t] = e.listeners[t] || []).push(f); }, fire(t, ev) { (e.listeners[t] || []).forEach(f => f(Object.assign({ type: t, target: e, preventDefault() {} }, ev))); },
  focus() { OUT.focused = e.id; }, closest() { return null; } };
  return e; }
// What belongs to some views only, as the page's html marks it (data-views): a strip of one view, a filter row of both.
var PARTS = ['reports', 'reports cadence'].map(views => ({ dataset: { views }, hidden: false }));
var PANELS = {}, MADE = [], HOST = WITH_HOST ? El('div') : null, TOOLBAR = El('div');
['reports', 'cadence'].forEach(id => { const p = El('section'); p.id = 'view-' + id; PANELS[p.id] = p; });
var document = { readyState: 'loading', activeElement: null,
  getElementById: id => (id === 'viewswitch' ? HOST : id === 'toolbar' ? TOOLBAR : PANELS[id]) || null,
  // markup.js's put() parses its markup in a <template>; here the markup is kept as text.
  createElement: tag => { if (tag === 'template') return { set innerHTML(v) { this.content = v; } }; const e = El(tag); MADE.push(e); return e; },
  querySelector: () => null,
  querySelectorAll: sel => sel === '[data-views]' ? PARTS : [],
  addEventListener(t, f) { (DOC[t] = DOC[t] || []).push(f); },
  dispatchEvent(e) { if (e.type === 'shell:view') OUT.events.push(e.detail); if (e.type === 'shell:area') OUT.areas.push(e.detail);
    (DOC[e.type] || []).forEach(f => f(e)); } };
function CustomEvent(type, o) { this.type = type; this.detail = o && o.detail; }
var location = { hash: HASH, pathname: '/reports', search: '?job=nightly' };
var history = { state: null, pushState(s, t, u) { OUT.pushed.push(u); location.hash = u.slice(u.indexOf('#')); } };
var STORE = KEPT_STORE;
var localStorage = STORE === null ? undefined : { getItem: k => k in STORE ? STORE[k] : null, setItem: (k, v) => { STORE[k] = String(v); } };
// The rail entry of the page: its link, and what follows the link in its <li> (the view list; the pages under it).
var LI = El('li'), LINK = El('a');
LINK.closest = sel => sel === 'li' ? LI : null;
LINK.after = c => LI.append(c);
var rail = { querySelector: sel => sel === '[data-section="Reports"]' ? LINK : null };
var page = 'Reports', hrefOf = name => name === 'Reports' ? '/reports' : undefined;
// The rail's names in the shell's scope: the operator's order (SHELL_ORDER) and the groups, each entry [name, icon, key, under].
var ORDER = {}, GROUPS = [['Knowledge', [['Activity', 'activity', 'a'], ['Reports', 'file-text', 'r', 'Activity']]]];
window.PAGE_KEYS = [['/', 'Filter reports']];
window.PAGE_VIEWS = [{ id: 'reports', label: 'Reports' }, { id: 'cadence', label: 'Cadence', api: '/api/reports/cadence' }, { id: 'gone', label: 'No panel' }];
"""


#: The one order of a sub menu, which the rail and the view switch share.
SUB_SORT = (re.sub(r"const FIRST = (.*?), ORDER = .*", r"const FIRST = \1;", (re.search(r"^  const FIRST = [^\n]*\n", SHELL_JS, re.M) or [""])[0])
            + (re.search(r"^  const subSort = .*?^    return [^\n]*\n", SHELL_JS, re.S | re.M) or [""])[0])


class ViewCase(unittest.TestCase):
    """The view block of shell.js (view:start to view:end) over the stand-in page; it holds the Area pick too."""

    def run_view(self, body, hash="", host=False, store=None, before=""):
        block = re.search(r"^  // view:start\n(.*?)^  // view:end$", SHELL_JS, re.S | re.M)
        self.assertIsNotNone(block, "shell.js has no view:start block")
        stand_in = (VIEW_STAND_IN.replace("HASH", json.dumps(hash)).replace("WITH_HOST", json.dumps(host))
                    .replace("KEPT_STORE", json.dumps({} if store is None else store or None)))
        # `before` runs ahead of the block: a page's own listeners, registered before shell.js's.
        script = (stand_in + SUB_SORT + MARKUP_JS + "\nconst { html, put } = window.markup;\n" + before + "\n" + block.group(1) + r"""
var R = {};
const shown = () => Object.values(PANELS).filter(p => !p.hidden).map(p => p.id);
// The rail's entries under the page, in the order shown: each view's link. ENTRY(id) is one view's.
const RAIL = () => LI.children.length ? LI.children[0].children.map(li => li.children[0]) : [];
const ENTRY = id => RAIL().find(a => a.getAttribute('href').endsWith('#view=' + id));
try {
(DOC.DOMContentLoaded || []).forEach(f => f({ type: 'DOMContentLoaded' }));
""" + body + """
} catch (e) { OUT.error = String(e) + ' ' + e.stack; }
function run() { OUT.R = R; OUT.STORE = STORE; return JSON.stringify(OUT); }
""")
        result = subprocess.run([OSASCRIPT, "-l", "JavaScript", "-e", script], capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        out = json.loads(result.stdout)
        self.assertIsNone(out["error"])
        return out


class TheViewSwitch(ViewCase):
    """The view switch, cut out of shell.js: one declaration, window.PAGE_VIEWS, draws the rail's sub-entries, the one
    switch (pack sd:7084)."""

    def test_the_last_chosen_view_is_kept_per_page_and_the_address_wins(self):
        # sd:5064: a view the reader picked opens again when the address names none; #view= in the address wins.
        out = self.run_view("view.show('cadence'); R.cur = view.current();")
        self.assertEqual(out["STORE"], {"sd.view./reports": "cadence"})
        out = self.run_view("R.cur = view.current(); R.shown = shown();", store={"sd.view./reports": "cadence"})
        self.assertEqual((out["R"]["cur"], out["R"]["shown"]), ("cadence", ["view-cadence"]))
        self.assertEqual(out["events"], [{"id": "cadence", "first": True, "api": "/api/reports/cadence"}])
        self.assertEqual(out["pushed"], [])
        out = self.run_view("R.cur = view.current();", hash="#view=reports", store={"sd.view./reports": "cadence"})
        self.assertEqual(out["R"]["cur"], "reports")
        # Another page's key, a view the page no longer declares and a junk value all fall back to the first view.
        for kept in ({"sd.view./tasks": "cadence"}, {"sd.view./reports": "gone-for-good"}, {"sd.view./reports": "<b>"}):
            self.assertEqual(self.run_view("R.cur = view.current();", store=kept)["R"]["cur"], "reports", kept)

    def test_a_hidden_view_does_not_show_and_hiding_the_shown_one_shows_the_first_left(self):
        # sd:5064: Writing hides a realm view no piece is in: its rail entry goes, and v-keys and show() skip it.
        out = self.run_view("view.hide('reports', true); R.cur = view.current(); R.li = ENTRY('reports').parentElement.hidden;"
                            " R.back = view.show('reports'); R.cur2 = view.current(); view.hide('reports', false); R.again = view.show('reports');")
        r = out["R"]
        self.assertEqual((r["cur"], r["li"], r["back"], r["cur2"], r["again"]), ("cadence", True, False, "cadence", True))
        # A panel's own display (Today's grid) would beat the hidden attribute without this rule.
        self.assertIn('main [id^="view-"][hidden]', SHELL_CSS)

    def test_none_shows_no_view_until_the_next_show_even_of_the_last_one(self):
        # pack sd:7216: Tasks' ?realm=all lists every realm at once, so no rail entry is current. A page calls none() in
        # its DOMContentLoaded listener, before the shell's start, which then fires no view; the next show(), even of the
        # view shown before, shows it and fires shell:view.
        out = self.run_view("R.cur = view.current(); R.links = RAIL().map(a => a.getAttribute('aria-current'));"
                            " R.back = view.show('reports'); R.cur2 = view.current(); R.links2 = RAIL().map(a => a.getAttribute('aria-current'));",
                            host=True, before="document.addEventListener('DOMContentLoaded', () => view.none());")
        r = out["R"]
        self.assertEqual((r["cur"], r["links"]), (None, [None, None, None]))
        self.assertEqual((r["back"], r["cur2"], r["links2"]), (True, "reports", [None, None, "true"]))
        self.assertEqual(out["events"], [{"id": "reports", "first": True, "api": None}])

    def test_a_part_that_names_its_views_shows_with_them_alone(self):
        # sd:15977: a page whose views come from several scripts keeps one lamp strip per view; only the shown view's is on screen.
        out = self.run_view("const hid = () => PARTS.map(p => p.hidden); R.first = hid(); view.show('cadence'); R.other = hid();"
                            " view.show('reports'); R.back = hid();")
        self.assertEqual((out["R"]["first"], out["R"]["other"], out["R"]["back"]), ([False, False], [True, False], [False, False]))
        # The strip's own display would beat the hidden attribute without this rule.
        self.assertIn("[data-views][hidden]", SHELL_CSS)

    def test_storage_that_throws_is_no_view(self):
        # sd:5753: keep: false went with the last views that set it (Designs' and Contributions' Hidden); a stored id no page
        # declares any more is not restored (test_the_last_chosen_view_is_kept_per_page_and_the_address_wins covers it).
        # Storage off (a private window): no localStorage at all, and a show still works.
        out = self.run_view("view.show('cadence'); R.cur = view.current();", store=False)
        self.assertEqual(out["R"]["cur"], "cadence")

    def test_the_first_view_is_the_default_and_only_its_panel_renders(self):
        out = self.run_view("R.cur = view.current(); R.shown = shown(); R.links = RAIL().map(a => [a.getAttribute('href'), a.getAttribute('aria-current')]);"
                            " R.labels = Object.values(PANELS).map(p => [p.getAttribute('role'), p.getAttribute('aria-label')]);")
        self.assertEqual(out["R"]["cur"], "reports")
        self.assertEqual(out["R"]["shown"], ["view-reports"])
        # A view whose page has no panel is not drawn. The entries read by name (operator 2026-12-24: every sub menu is
        # alphabetical); the view the page declared first still opens first.
        self.assertEqual(out["R"]["links"], [["/reports#view=cadence", None], ["/reports#view=reports", "true"]])
        # A panel the page did not label takes its view's name; it is no tabpanel, as no tab names it.
        self.assertEqual(out["R"]["labels"], [[None, "Reports"], [None, "Cadence"]])
        # No tab row goes on the page, and the page hears the first view once, at DOMContentLoaded.
        self.assertNotIn("before", out)
        self.assertEqual(out["events"], [{"id": "reports", "first": True, "api": None}])
        self.assertEqual(out["pushed"], [])

    def test_the_hash_round_trips(self):
        out = self.run_view("""R.start = [view.current(), shown()];
view.show('reports'); R.shown = [location.hash, shown()];
location.hash = '#view=cadence'; fireWin('hashchange'); R.back = [view.current(), shown()];
location.hash = '#main'; fireWin('hashchange'); R.other = view.current();
location.hash = ''; fireWin('popstate'); R.none = view.current();
R.unknown = view.show('nope');""", hash="#view=cadence")
        self.assertEqual(out["R"]["start"], ["cadence", ["view-cadence"]])
        self.assertEqual(out["R"]["shown"], ["#view=reports", ["view-reports"]])
        self.assertEqual(out["R"]["back"], ["cadence", ["view-cadence"]])
        # Another hash (the skip link's #main) leaves the view alone; no hash at all is the first view.
        self.assertEqual((out["R"]["other"], out["R"]["none"], out["R"]["unknown"]), ("cadence", "reports", False))
        self.assertEqual(out["pushed"], ["#view=reports"])
        self.assertEqual(out["events"], [{"id": "cadence", "first": True, "api": "/api/reports/cadence"},
                                         {"id": "reports", "first": True, "api": None},
                                         {"id": "cadence", "first": False, "api": "/api/reports/cadence"},
                                         {"id": "reports", "first": False, "api": None}])

    def test_a_rail_entry_and_a_v_chord_switch_the_view(self):
        out = self.run_view("""ENTRY('cadence').fire('click'); R.click = view.current();
const key = k => (DOC.keydown || []).forEach(f => f({ type: 'keydown', key: k, target: { matches: () => false }, preventDefault() {}, stopImmediatePropagation() {} }));
key('v'); key('r'); R.chord = view.current(); R.keys = window.PAGE_KEYS;""")
        self.assertEqual(out["R"]["click"], "cadence")
        self.assertEqual(out["R"]["chord"], "reports")
        self.assertEqual(out["R"]["keys"], [["/", "Filter reports"], ["v c / v r", "Cadence or Reports view"]])

    def test_the_rail_lists_the_views_under_the_page_and_marks_the_current_one(self):
        out = self.run_view("""const links = () => LI.children[0].children.map(li => li.children[0]);
R.links = links().map(a => [a.getAttribute('href'), a.children[0].textContent, a.getAttribute('aria-current')]);
let stopped = false; links()[0].fire('click', { preventDefault() { stopped = true; } }); R.after = [view.current(), stopped, location.hash];
R.marked = links().map(a => a.getAttribute('aria-current'));""")
        self.assertEqual(out["R"]["links"], [["/reports#view=cadence", "Cadence", None], ["/reports#view=reports", "Reports", "true"]])
        # On the page a sub-entry switches in place, so the page keeps its filters (?job=); the href opens a new tab there.
        self.assertEqual(out["R"]["after"], ["cadence", True, "#view=cadence"])
        self.assertEqual(out["R"]["marked"], ["true", None])

    def test_a_count_shows_on_its_rail_entry_and_null_hides_it(self):
        out = self.run_view("""view.count('cadence', 7); const n = ENTRY('cadence').children[1]; R.on = [n.textContent, n.hidden];
view.count('cadence', null); R.off = n.hidden; R.label = ENTRY('cadence').children[0].textContent; R.other = ENTRY('reports').children[1].hidden;""")
        self.assertEqual(out["R"]["on"], ["7", False])
        self.assertEqual((out["R"]["off"], out["R"]["label"], out["R"]["other"]), (True, "Cadence", True))

    def test_a_page_with_a_marker_keeps_views_without_a_panel_and_gets_no_tab_row(self):
        out = self.run_view("""R.hostEmpty = HOST.children.length === 0;
R.links = RAIL().map(a => a.getAttribute('href'));
view.show('gone'); R.gone = [view.current(), shown(), location.hash];
view.show('cadence'); R.back = shown();""", host=True)
        # Tasks filters one board, matrix and list: its views have no panels, so the page's #viewswitch marks that it keeps
        # them; the rail lists them, and the marker stays empty (pack sd:7084).
        self.assertTrue(out["R"]["hostEmpty"], "a tab row went in the page's #viewswitch")
        self.assertNotIn("before", out)
        self.assertEqual(out["R"]["links"], ["/reports#view=cadence", "/reports#view=gone", "/reports#view=reports"])
        self.assertEqual(out["R"]["gone"], ["gone", [], "#view=gone"])
        self.assertEqual(out["R"]["back"], ["view-cadence"])
        self.assertEqual([e["id"] for e in out["events"]], ["reports", "gone", "cadence"])

    def test_the_views_read_by_name_whatever_order_the_page_declared_them_in(self):
        """Operator 2026-12-24: every sub menu is alphabetical, case and digits read as a person does."""
        views = ("window.PAGE_VIEWS = [{ id: 'reports', label: 'reports' }, { id: 'cadence', label: 'View 10' }, { id: 'b', label: 'View 9' },"
                 " { id: 'a', label: 'Alarms' }, { id: 'z', label: 'Zones' }];\n")
        out = self.run_view("R.names = RAIL().map(a => a.children[0].textContent); R.cur = view.current(); R.keys = window.PAGE_KEYS.at(-1);", host=True, before=views)
        self.assertEqual(out["R"]["names"], ["Alarms", "reports", "View 9", "View 10", "Zones"])
        self.assertEqual(out["R"]["cur"], "reports", "the view declared first opens first, wherever its name puts it")
        self.assertEqual(out["R"]["keys"], ["v a / v r / v b / v c / v z", "Alarms, reports, View 9, View 10 or Zones view"])

    def test_a_view_the_page_marks_first_opens_first(self):
        views = "window.PAGE_VIEWS = [{ id: 'reports', label: 'Reports' }, { id: 'cadence', label: 'Cadence' }, { id: 'pulls', label: 'Pull requests', first: true }];\n"
        out = self.run_view("R.cur = view.current();", host=True, before=views)
        self.assertEqual(out["R"]["cur"], "pulls")
        self.assertEqual(self.run_view("R.cur = view.current();", host=True, before=views, hash="#view=cadence")["R"]["cur"], "cadence")

    def test_the_operators_order_of_the_pages_views_wins_and_the_rest_follow_by_name(self):
        """Settings > Sidebar saves `order|<page>|<view>, …` (SHELL_ORDER): the views it names lead, in its order."""
        out = self.run_view("R.names = RAIL().map(a => a.children[0].textContent); R.cur = view.current();", host=True,
                            before="ORDER.Reports = ['Reports', 'A view that left', 'No panel']; ORDER.Tasks = ['Cadence'];\n")
        self.assertEqual(out["R"]["names"], ["Reports", "No panel", "Cadence"])
        self.assertEqual(out["R"]["cur"], "reports")
        junk = self.run_view("R.names = RAIL().map(a => a.children[0].textContent);", host=True, before="ORDER.Reports = 'Reports';\n")
        self.assertEqual(junk["R"]["names"], ["Cadence", "No panel", "Reports"], "an order that is no list is no order")

    def test_a_view_that_names_another_in_under_is_that_views_sub_entry(self):
        """sd:15772: each plugin's settings view sits under Plugins. A sub-view follows its view, by name among its own."""
        views = ("window.PAGE_VIEWS = [{ id: 'general', label: 'General' }, { id: 'p-bb', label: 'Beta', under: 'plugins' }, { id: 'sidebar', label: 'Sidebar' },"
                 " { id: 'plugins', label: 'Plugins' }, { id: 'p-aa', label: 'Alpha', under: 'plugins' }, { id: 'lost', label: 'Lost', under: 'no-such-view' }];\n")
        body = ("const tree = ul => ul.children.map(li => { const box = li.querySelector(':scope > ul'); const name = li.children[0].children[0].textContent;"
                " return box ? [name, box.className, tree(box)] : name; });\n"
                "R.tree = tree(LI.children[0]); R.keys = window.PAGE_KEYS.at(-1)[1]; R.shown = view.show('p-aa') && view.current();"
                " R.marked = MADE.filter(e => e.tagName === 'a' && e.getAttribute('aria-current')).map(a => a.getAttribute('href'));")
        out = self.run_view(body, host=True, before=views)
        self.assertEqual(out["R"]["tree"], ["General", "Lost", ["Plugins", "subnav", ["Alpha", "Beta"]], "Sidebar"])
        self.assertEqual(out["R"]["keys"], "General, Lost, Plugins, Alpha, Beta or Sidebar view")
        self.assertEqual((out["R"]["shown"], out["R"]["marked"]), ("p-aa", ["/reports#view=p-aa"]))

    def test_a_sub_entry_with_one_view_lists_no_view_under_it(self):
        """Operator 2026-12-24: a third level for one item says nothing. Reports is a sub-entry under Activity here."""
        one = "window.PAGE_VIEWS = [{ id: 'reports', label: 'Reports' }];\n"
        out = self.run_view("R.under = LI.children.length; R.cur = view.current(); R.shown = !PANELS['view-reports'].hidden;", before=one)
        self.assertEqual((out["R"]["under"], out["R"]["cur"], out["R"]["shown"]), (0, "reports", True))
        self.assertEqual(out["events"], [{"id": "reports", "first": True, "api": None}], "the view still shows and fires")
        # A top-level entry keeps its one view, and a sub-entry with two lists both.
        top = self.run_view("R.names = RAIL().map(a => a.children[0].textContent);", before=one + "GROUPS[0][1][1].length = 3;\n")
        self.assertEqual(top["R"]["names"], ["Reports"])
        self.assertEqual(self.run_view("R.names = RAIL().map(a => a.children[0].textContent);")["R"]["names"], ["Cadence", "Reports"])

    def test_the_pages_under_the_entry_join_its_views_in_one_list_by_name(self):
        """Operator 2026-12-24: views and sub-pages are one alphabetical list under the open entry, not two."""
        pages = ("{ const ul = El('ul'); ul.className = 'subnav'; ul.setAttribute('aria-label', 'Reports pages');\n"
                 "  for (const name of ['Ponytail Board', 'Brief Cadence']) { const li = El('li'), a = El('a'), nm = El('span'); nm.className = 'nm'; nm.textContent = name;"
                 " a.setAttribute('href', '/' + name[0]); a.append(nm); li.append(a); ul.append(li); }\n  LI.append(ul); }\n")
        body = "R.lists = LI.children.map(ul => ul.getAttribute('aria-label')); R.names = LI.children[0].children.map(li => li.children[0].children[0].textContent);"
        out = self.run_view(body, before=pages)
        self.assertEqual(out["R"]["lists"], ["Reports views"], "the pages' own list is gone")
        self.assertEqual(out["R"]["names"], ["Brief Cadence", "Cadence", "Ponytail Board", "Reports"])
        ordered = self.run_view(body, before=pages + "ORDER.Reports = ['Reports', 'Ponytail Board'];\n")
        self.assertEqual(ordered["R"]["names"], ["Reports", "Ponytail Board", "Brief Cadence", "Cadence"])

    def test_the_palette_lists_the_page_views_and_the_saved_view_chips_are_gone(self):
        # sd:5064: "views" are the page's panels only; the saved-view chips (shell.views) and their CSS are gone.
        self.assertNotRegex(SHELL_JS, r"\bfunction views\(|\bviewHref\b|\bVIEWS\b")
        self.assertNotRegex(SHELL_JS, r"window\.shell = \{[^\n]*\bviews\b")
        self.assertNotIn("Saved views", SHELL_CSS)
        self.assertIn("data-pview", SHELL_JS)
        self.assertIn("viewShow(o.dataset.pview)", SHELL_JS)

    def test_the_shell_hands_pages_the_view_api_and_styles_the_rail_entries(self):
        self.assertRegex(SHELL_JS, r"window\.shell = \{[^\n]*\bview\b")
        self.assertIn('.rail nav .subnav a[aria-current="true"]', SHELL_CSS)
        self.assertIn(".rail nav .subnav .n { margin-left: auto;", SHELL_CSS)



#: The rail's own lines, cut out of shell.js: the groups, where a plugin page joins them, their order, and the markup.
RAIL_GROUPS = re.search(r"^  const GROUPS = \[\n.*?^  const hrefOf = name => PAGES\[name\];$", SHELL_JS, re.S | re.M)
RAIL_BADGES = re.search(r"^  const counts = Object\.assign.*?^  const badge = [^\n]*$", SHELL_JS, re.S | re.M)
#: Every entry shell.js writes, served: a test that turns one off sets SHELL_PAGES itself.
RAIL_PAGES = {name: f"/{name.lower()}" for name in re.findall(r"\['([^']+)', '[a-z-]+', '[a-z]?'(?:, '[^']*')?\]", RAIL_GROUPS.group(0).split("\n  ];")[0])} if RAIL_GROUPS else {}
RAIL_NAV = re.search(r'<nav aria-label="Sections" id="sections">.*?\n    </nav>', SHELL_JS, re.S)


class TheRail(unittest.TestCase):
    """Operator 2026-12-24 (sd:15772): the sidebar's groups are Now, Work, Knowledge, Areas and Fleet, then Settings and
    Help with no group name. A group's dashboards read by name, but for the entries the core puts first and a plugin
    page's own place; the operator's order (Settings > Sidebar, SHELL_ORDER) wins. A page that sits under an entry is its
    sub-entry, listed by name and shown only while that entry is open."""

    def rail(self, page="Today", before=""):
        """The rail drawn on `page`: `[[group, [entry | [entry, shown, [sub, ...]], ...]], ...]` and the markup."""
        cuts = [cut.group(0) for cut in (RAIL_GROUPS, RAIL_BADGES, RAIL_NAV) if cut]
        self.assertEqual(len(cuts), 3, "shell.js no longer holds the rail lines this test cuts out")
        groups_js, badges_js, nav_js = cuts
        script = ("var window = globalThis, OUT = { error: null };\n" + MARKUP_JS + "\nconst { html } = window.markup;\n"
                  f"var document = {{ body: {{ dataset: {{ page: {json.dumps(page)} }} }} }};\n"
                  "const ICON = n => html`<svg data-icon=\"${n}\"></svg>`;\n"
                  f"window.SHELL_PAGES = {json.dumps(RAIL_PAGES)};\n" + before + "\ntry {\n"
                  + groups_js + "\nconst page = document.body.dataset.page;\n" + badges_js
                  + "\nOUT.nav = html`" + nav_js + "`.text; OUT.feedback = FEEDBACK; OUT.button = FB_ON; OUT.usual = RAIL_DEFAULT;\n} catch (e) { OUT.error = String(e) + ' ' + e.stack; }\n"
                  "function run() { return JSON.stringify(OUT); }\n")
        result = subprocess.run([OSASCRIPT, "-l", "JavaScript", "-e", script], capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        out = json.loads(result.stdout)
        self.assertIsNone(out["error"])
        groups = []
        for chunk in out["nav"].split("<div>")[1:]:
            label = re.match(r'<span class="label">([^<]*)</span>', chunk)
            entries: list = []
            under = None
            for sub, hidden, close, name in re.findall(r'<ul class="subnav" aria-label="([^"]*) pages"( hidden)?>|(</ul>)|<a href="[^"]*" data-section="([^"]*)"', chunk):
                if sub:
                    self.assertEqual(sub, entries[-1], "a sub-entry list is named for the entry it follows")
                    under = entries[-1] = [sub, not hidden, []]
                elif close:
                    under = None
                elif under:
                    under[2].append(name)
                else:
                    entries.append(name)
            groups.append([label.group(1) if label else "", entries])
        self.feedback, self.button, self.usual = out["feedback"], out["button"], out["usual"]
        return groups, out["nav"]

    def test_the_groups_are_now_work_knowledge_areas_fleet_and_each_reads_by_name(self):
        groups, _ = self.rail()
        self.assertEqual(groups, [
            ["Now", [["Today", True, ["Briefs"]], "Decide", "Messages"]],  # Today leads Now: the core puts it first
            ["Work", ["Research", "Tasks", "Tickets", "Writing"]],
            ["Knowledge", [["Files", False, ["Designs", "Documents", "Learning", "Studio"]], "Notes", "Skills", "Watches"]],
            ["Areas", ["Personal"]],
            ["Fleet", ["Activity", "Jobs", "Machines", "Metrics"]],  # operator 2026-12-26 (sd:15977): one question each
            ["", ["Settings", "Help"]]])  # the group with no name keeps its written order

    def test_sub_entries_show_only_while_their_entry_or_one_of_them_is_the_page(self):
        def shown(page):
            return {entry[0]: entry[1] for _, entries in self.rail(page)[0] for entry in entries if isinstance(entry, list)}

        self.assertEqual(shown("Today"), {"Today": True, "Files": False})
        self.assertEqual(shown("Files"), {"Today": False, "Files": True})
        self.assertEqual(shown("Learning"), {"Today": False, "Files": True})
        self.assertEqual(shown("Briefs"), {"Today": True, "Files": False})
        self.assertIn('<ul class="subnav" aria-label="Files pages" hidden>', self.rail("Today")[1])
        _, nav = self.rail("Learning")
        self.assertIn('<ul class="subnav" aria-label="Files pages">', nav)
        # The sub-entry that is the page is the current one; its entry is not.
        self.assertRegex(nav, r'data-section="Learning" aria-current="page"><span class="nm">Learning</span>')
        self.assertNotRegex(nav, r'data-section="Files"[^>]*aria-current')
        self.assertIn('.rail nav .subnav[hidden] { display: none; }', SHELL_CSS)

    def test_an_entry_with_no_page_opens_its_first_sub_entry(self):
        """sd:15969: Files has no page. A click on it answered "not built yet"; it now opens the first sub-entry, in the operator's order. An entry with a page keeps it, and one with neither is not listed (sd:16113)."""
        pages = "window.SHELL_PAGES = { Designs: '/designs', Studio: '/studio', Activity: '/activity' };\n"

        def link(nav, name):
            found = re.search(rf'<a href="([^"]*)" data-section="{name}"', nav)
            return found and found.group(1)

        _, nav = self.rail(before=pages)
        self.assertEqual(link(nav, "Files"), "/designs")
        self.assertEqual(link(nav, "Activity"), "/activity", "an entry's own page wins over its sub-entries")
        self.assertIsNone(link(nav, "Watches"), "no page and no sub-entry: no entry")
        _, ordered = self.rail(before=pages + "window.SHELL_ORDER = { Files: ['Studio'] };\n")
        self.assertEqual(link(ordered, "Files"), "/studio")
        # sd:15996: a sub-entry with no page linked to an empty address, which reloads the page it is on.
        self.assertEqual([link(nav, name) for name in ("Documents", "Designs")], [None, "/designs"])
        _, skipped = self.rail(before=pages + "window.SHELL_ORDER = { Files: ['Documents'] };\n")
        self.assertEqual(link(skipped, "Files"), "/designs", "the first sub-entry that has a page")

    def test_a_sub_page_keeps_its_entrys_own_views_beside_the_pages_under_it(self):
        """sd:15969: on a page under Today the list held the pages and not Today's views, so Needs you, Queue and the rest
        left the rail. SHELL_VIEWS (/ui/sections.js) names each page's views: they stay, as links, in the same one list."""
        before = ("window.SHELL_PAGES = { Today: '/today', Briefs: '/briefs', Files: '/documents', Designs: '/designs' };\n"
                  "window.SHELL_PLUGINS = [{ label: 'Calendar', route: '/calendar', views: [], area: { icon: 'package', key: '', under: 'Today' } },\n"
                  " { label: 'Runs', route: '/runs', views: [], area: { icon: 'package', key: '', under: 'Today' } }];\n"
                  "window.SHELL_VIEWS = { Today: [{ id: 'needs', label: 'Needs you' }, { id: 'queue', label: 'Queue' }, { id: 'pin-b', label: 'a pinned one' }],"
                  " Calendar: [{ id: 'day', label: 'Day' }, { id: 'week', label: 'Week' }] };\n")

        def subs(page, more=""):
            nav = self.rail(page, before=before + more)[1]
            found = re.search(r'<ul class="subnav" aria-label="Today pages"( hidden)?>(.*?)</ul>', nav, re.S)
            return bool(found.group(1)), re.findall(r'<a href="([^"]*)"[^>]*><span class="nm">([^<]*)</span>', found.group(2))

        listed = [("/today#view=needs", "Needs you"), ("/today#view=queue", "Queue"), ("/today#view=pin-b", "a pinned one"), ("/briefs", "Briefs"), ("/calendar", "Calendar"), ("/runs", "Runs")]
        self.assertEqual(subs("Calendar"), (False, listed))
        self.assertEqual(subs("Runs"), (False, listed))
        order = "window.SHELL_ORDER = { Today: ['Queue', 'Runs'] };\n"
        self.assertEqual([name for _, name in subs("Calendar", order)[1]], ["Needs you", "Queue", "Runs", "a pinned one", "Briefs", "Calendar"])
        # On the entry's own page the view switch adds the views (view:start), and a closed list holds the pages alone.
        self.assertEqual(subs("Today"), (False, [("/briefs", "Briefs"), ("/calendar", "Calendar"), ("/runs", "Runs")]))
        self.assertEqual(subs("Tasks"), (True, [("/briefs", "Briefs"), ("/calendar", "Calendar"), ("/runs", "Runs")]))

    def test_the_palette_and_a_g_key_open_what_the_rail_opens(self):
        """Batch review of sd:15969: the palette's "Go to" an entry with no page said "not built yet", as go() read the entry's own
        page alone. Crates is an invented entry with a g key, two sub-entries and no page; Empty has neither. The lane's
        review: with Documents served, a fallback pointed Files at it, past the operator's order; the pages here hold it."""
        cut = {name: re.search(pattern, SHELL_JS, re.S | re.M) for name, pattern in {
            "go": r"^  function go\(name\) \{\n.*?^  \}$", "run": r"^  function runOpt\(o\) \{\n.*?^  \}$", "chords": r"^  const CHORDS = [^\n]*$"}.items()}
        self.assertTrue(all(cut.values()) and RAIL_GROUPS, cut)
        groups = RAIL_GROUPS.group(0).replace("  const GROUPS = [\n", "  const GROUPS = [\n    ['Yard', [['Crates', 'package', 'b'], ['Barrels', 'package', '', 'Crates'], "
                                              "['Acorns', 'package', '', 'Crates'], ['Empty', 'package', 'h']]],\n", 1)
        stubs = KEYS_STUBS.replace(", CHORDS = {}", "").replace(" go = ran('go'),", "")
        self.assertNotIn("CHORDS", stubs)
        script = (STAND_IN + stubs + "pal.close = () => {}; OUT.said = []; const toast = m => OUT.said.push(m);\n"
                  "window.SHELL_PAGES = { Designs: '/designs', Documents: '/documents', Studio: '/studio', Activity: '/activity', Barrels: '/barrels', Acorns: '/acorns' };\n"
                  "window.SHELL_ORDER = ORDER_IN;\nvar R = {};\ntry {\n" + groups + "\n" + "\n".join(c.group(0) for c in cut.values()) + "\n" + KEYS_JS
                  + """
const went = f => { location.href = ''; f(); return location.href; };
const palette = n => went(() => runOpt({ dataset: { go: n } })), g = k => went(() => { press('g', el('div')); press(k, el('div')); });
R = { files: palette('Files'), activity: palette('Activity'), crates: palette('Crates'), key: g('b'), said: [...OUT.said], empty: [palette('Empty'), g('h')] };
} catch (e) { OUT.error = String(e) + ' ' + e.stack; }
function run() { OUT.R = R; return JSON.stringify(OUT); }
""")
        def went(order):
            result = subprocess.run([OSASCRIPT, "-l", "JavaScript", "-e", script.replace("ORDER_IN", order)], capture_output=True, text=True, timeout=60, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            out = json.loads(result.stdout)
            self.assertIsNone(out["error"])
            return out["R"], out["said"]

        R, said = went("{}")
        self.assertEqual(R, {"files": "/designs", "activity": "/activity", "crates": "/acorns", "key": "/acorns", "said": [], "empty": ["", ""]})
        self.assertEqual(said, [], "no page and no sub-entry: no entry, no g key and nothing said (sd:16113)")
        R, _ = went("{ Files: ['Studio'], Crates: ['Barrels'] }")
        self.assertEqual((R["files"], R["crates"], R["key"]), ("/studio", "/barrels", "/barrels"))

    def test_the_operators_order_wins_and_what_it_does_not_name_follows_in_the_default_order(self):
        order = ("window.SHELL_ORDER = { Work: ['Writing', 'Tasks', 'Writing', 'Today', 'No such page'], Now: ['Decide'], Files: ['Studio', 'Documents'],"
                 " Fleet: 'Metrics', '': ['Help', 'Settings'] };\n")
        groups = dict(self.rail(before=order)[0])
        self.assertEqual(groups["Work"], ["Writing", "Tasks", "Research", "Tickets"])
        self.assertEqual(groups["Now"], ["Decide", ["Today", True, ["Briefs"]], "Messages"], "the operator's order outranks the core's first entry")
        self.assertEqual(groups["Knowledge"][0], ["Files", False, ["Studio", "Documents", "Designs", "Learning"]])
        self.assertEqual(groups["Fleet"], ["Activity", "Jobs", "Machines", "Metrics"], "an order that is no list is no order")
        self.assertEqual(groups[""], ["Settings", "Help"], "the group with no name is not ordered")
        # sd:15785: the order before the operator's own goes to Settings' Sidebar view, each group's entries without the sub-entries.
        self.assertEqual(self.usual, {"Now": ["Today", "Decide", "Messages"], "Work": ["Research", "Tasks", "Tickets", "Writing"],
                                      "Knowledge": ["Files", "Notes", "Skills", "Watches"], "Areas": ["Personal"],
                                      "Fleet": ["Activity", "Jobs", "Machines", "Metrics"]})
        self.assertIn("groups: GROUPS, railDefault: RAIL_DEFAULT,", SHELL_JS)

    def test_briefs_sits_under_today_by_name_and_no_page_lists_topics(self):
        """sd:15977 (operator 2026-12-26): on Today, on Briefs, on its Topics page (which is Briefs to the rail) and on a plugin
        page under Today, Today's list is open and Briefs stands in it by name, with its count and no view under it."""
        with_built_ins(self)
        views = {page.section: plugins.page_views(str(V2 / page.html)) for page in registry.PAGES}
        before = (f"window.SHELL_PAGES = {json.dumps({page.section: page.routes[0] for page in registry.PAGES})};\n"
                  f"window.SHELL_VIEWS = {json.dumps(views)};\n"
                  "window.SHELL_COUNTS = { pages: { Briefs: { state: 'info', n: 3, what: 'new briefs' } } };\n"
                  "window.SHELL_PLUGINS = [{ label: 'Calendar', route: '/calendar', views: [], area: { icon: 'package', key: '', under: 'Today' } }];\n")
        [topics] = re.findall(r'<body data-page="([^"]+)"', next(page for page in page_files("html") if page.name == "topics.html").read_text(encoding="utf-8"))

        def today(page, more=""):
            nav = self.rail(page, before=before + more)[1]
            self.assertNotIn("Topics", nav)
            [(hidden, held)] = re.findall(r'<ul class="subnav" aria-label="Today pages"( hidden)?>(.*?)</ul>', nav, re.S)
            return bool(hidden), re.findall(r'<span class="nm">([^<]*)</span>', held), re.findall(r'aria-current="page"><span class="nm">([^<]*)', held), held

        self.assertEqual(today("Today")[:3], (False, ["Briefs", "Calendar"], []))
        shown = [view["label"] for view in views["Today"]]
        for page in ("Briefs", topics, "Calendar"):
            hidden, names, current, held = today(page)
            self.assertEqual((hidden, current), (False, [page]))
            lead = ["Needs you", "Queue"]
            self.assertEqual(names, [*lead, *sorted({*shown, "Briefs", "Calendar"} - {*lead}, key=str.casefold)])
            self.assertRegex(held, r'href="/briefs"[^>]*><span class="nm">Briefs</span><span class="count[^>]*>3')
        self.assertTrue(today("Tasks")[0])
        self.assertEqual(today("Today", "window.SHELL_ORDER = { Today: ['Calendar', 'Briefs'] };\n")[1], ["Calendar", "Briefs"], "the operator's order wins")
        self.assertEqual([view["label"] for view in views["Briefs"]], ["Briefs"])

    def test_fleet_opens_one_sub_list_its_own_and_hides_every_other(self):
        """sd:15977: the Fleet group on each of its pages, and on Checkouts, the plugin page under Machines, with the views
        the server reads from each page's own html. On an entry's own page the view switch adds the views (TheViewSwitch)."""
        with_built_ins(self)
        views = {page.section: plugins.page_views(str(V2 / page.html)) for page in registry.PAGES}
        before = (f"window.SHELL_PAGES = {json.dumps({page.section: page.routes[0] for page in registry.PAGES})};\n"
                  f"window.SHELL_VIEWS = {json.dumps(views)};\n"
                  "window.SHELL_PLUGINS = [{ label: 'Checkouts', route: '/github/checkouts', views: [], area: { icon: 'package', key: '', under: 'Machines' } }];\n")

        def lists(page):
            nav = self.rail(page, before=before)[1]
            nav = nav[nav.index('aria-label="Fleet"') if 'aria-label="Fleet"' in nav else nav.index("Fleet"):]
            return {name: (bool(hidden), re.findall(r'<a href="([^"]*)"[^>]*><span class="nm">([^<]*)</span>', held))
                    for name, hidden, held in re.findall(r'<ul class="subnav" aria-label="(\w+) pages"( hidden)?>(.*?)</ul>', nav, re.S)}

        under = [("/github/checkouts", "Checkouts")]
        for page in ("Activity", "Jobs", "Metrics"):
            self.assertEqual(lists(page), {"Machines": (True, under)}, page)
        self.assertEqual(lists("Machines"), {"Machines": (False, under)})
        self.assertEqual(lists("Checkouts"), {"Machines": (False, [
            ("/machines#view=machines", "Overview"), *under, ("/machines#view=status", "Services"),
            ("/machines#view=sessions", "Sessions"), ("/machines#view=machine", "This machine")])})
        self.assertEqual({name: [view["label"] for view in views[name]] for name in ("Activity", "Jobs", "Machines", "Metrics")}, {
            "Activity": ["Day", "Events"], "Jobs": ["Cadence", "Facets", "Reports", "Schedules"],
            "Machines": ["Overview", "Services", "Sessions", "This machine"],
            "Metrics": ["Cost and attention", "Delivery flow", "Review quality", "Settled", "Spend"]})

    def test_a_saved_order_that_names_the_old_entries_changes_nothing(self):
        """sd:15977: `order|Fleet|...` and `order|Operations|...` rows of an earlier sidebar name entries that are gone."""
        order = ("window.SHELL_ORDER = { Fleet: ['Operations', 'Metrics', 'Reports', 'Health'], Operations: ['Management', 'Health'],"
                 " Activity: ['Brief Cadence', 'Reports'] };\n")
        self.assertEqual(dict(self.rail(before=order)[0])["Fleet"], ["Metrics", "Activity", "Jobs", "Machines"])

    PLUGINS = ("window.SHELL_PLUGINS = [\n"
               " { label: 'Zebra', route: '/zb', views: [], area: { icon: 'package', key: '', realm: '', group: '', under: '', after: '', before: '' } },\n"
               " { label: 'Alpha', route: '/aa', views: [], area: { icon: 'package', key: '', realm: '', group: '', under: '', after: '', before: '' } },\n"
               " { label: 'Boards', route: '/bd', views: [], area: { icon: 'package', key: '', realm: '', group: 'Work', under: '', after: 'Tasks', before: '' } },\n"
               " { label: 'Zoo', route: '/zo', views: [], area: { icon: 'package', key: '', realm: '', group: '', under: '', after: '', before: 'Metrics' } },\n"
               " { label: 'Albums', route: '/al', views: [], area: { icon: 'package', key: '', realm: '', group: '', under: 'Files', after: '', before: '' } },\n"
               " { label: 'Plain', route: '/pl', views: [] }];\n")

    def test_a_plugin_page_sits_where_its_area_says_by_name_unless_it_names_its_neighbour(self):
        groups = dict(self.rail(before=self.PLUGINS)[0])
        self.assertEqual(groups["Areas"], ["Alpha", "Personal", "Zebra"], "an area with no group is a dashboard of Areas, by name")
        self.assertEqual(groups["Work"], ["Research", "Tasks", "Boards", "Tickets", "Writing"], "after: right behind the entry it names")
        self.assertEqual(groups["Fleet"], ["Activity", "Jobs", "Machines", "Zoo", "Metrics"],
                         "before, with no group: the group of the entry it names, right ahead of it")
        self.assertEqual(groups["Knowledge"][0], ["Files", False, ["Albums", "Designs", "Documents", "Learning", "Studio"]], "under: a sub-entry, by name")
        self.assertEqual(groups["Plugins"], ["Plain"], "a page with no area keeps the Plugins group")
        self.assertEqual(list(groups), ["Now", "Work", "Knowledge", "Areas", "Plugins", "Fleet", ""])

    def test_a_sub_entry_named_overview_comes_first_unless_the_operators_order_names_another(self):
        """sd:16076: Overview leads every sub-menu, then the rest by name; Settings' Sidebar order still wins."""
        before = self.PLUGINS.replace("'Albums'", "'Overview'")
        self.assertEqual(dict(self.rail(before=before)[0])["Knowledge"][0], ["Files", False, ["Overview", "Designs", "Documents", "Learning", "Studio"]])
        moved = dict(self.rail(before=before + "window.SHELL_ORDER = { Files: ['Studio'] };\n")[0])
        self.assertEqual(moved["Knowledge"][0], ["Files", False, ["Studio", "Overview", "Designs", "Documents", "Learning"]])

    def test_todays_sub_menu_starts_needs_you_then_queue(self):
        """sd:16092 (operator 2026-12-27): the two lead, on Today and on the pages under it; the rest keep the rule."""
        views = [{"id": "digest", "label": "Since yesterday"}, {"id": "needs", "label": "Needs you"}, {"id": "queue", "label": "Queue"}]
        before = ("window.SHELL_PLUGINS = [{ label: 'Calendar', route: '/calendar', views: [], area: { icon: 'package', key: '', realm: '', group: '', under: 'Today', after: '', before: '' } }];\n"
                  f"window.SHELL_VIEWS = {json.dumps({'Today': views})};\n")
        def listed(order=""):
            nav = self.rail("Calendar", before=before + order)[1]
            held = re.search(r'<ul class="subnav" aria-label="Today pages">(.*?)</ul>', nav, re.S).group(1)
            return re.findall(r'<span class="nm">([^<]*)</span>', held)
        self.assertEqual(listed()[:2], ["Needs you", "Queue"])
        self.assertEqual(listed("window.SHELL_ORDER = { Today: ['Calendar', 'Briefs'] };\n"),
                         ["Needs you", "Queue", "Calendar", "Briefs", "Since yesterday"], "a saved order of the pages keeps the two first")

    def test_the_operators_order_moves_a_plugin_page_off_its_own_place(self):
        groups = dict(self.rail(before=self.PLUGINS + "window.SHELL_ORDER = { Work: ['Boards'], Areas: ['Zebra', 'Personal'] };\n")[0])
        self.assertEqual(groups["Work"], ["Boards", "Research", "Tasks", "Tickets", "Writing"])
        self.assertEqual(groups["Areas"], ["Zebra", "Personal", "Alpha"])

    def test_a_closed_entry_carries_the_badge_its_hidden_sub_entries_would_show(self):
        """A count is not lost with the list: closed, the entry shows the worst badge among its own and its sub-entries',
        and says which page it is of. Open, each shows its own."""
        counts = ("window.SHELL_COUNTS = { pages: { Studio: { n: 2, state: 'warning', what: 'late' }, Learning: { n: 5, state: 'info', what: 'due' },"
                  " Documents: { n: 1, state: 'ok', what: 'new' } } };\n")
        _, closed = self.rail(before=counts)
        self.assertIn('data-section="Files"><svg data-icon="archive"></svg><span class="nm">Files</span><span class="count warning" title="2 late in Studio">2', closed)
        self.assertNotIn('title="1 new', closed, "a badge whose state is ok does not show")
        _, opened = self.rail("Files", before=counts)
        self.assertIn('<span class="nm">Files</span></a>', opened)
        self.assertIn('data-section="Studio"><span class="nm">Studio</span><span class="count warning" title="2 late">2', opened)
        self.assertIn('data-section="Learning"><span class="nm">Learning</span><span class="count info" title="5 due">5', opened)

    def test_files_opens_the_first_of_its_pages_and_personal_its_place(self):
        pages = "window.SHELL_PAGES = { Today: '/', Documents: '/documents', Designs: '/designs' };\n"
        _, nav = self.rail(before=pages)
        # The lane's review of sd:15969: an entry with no page opens its first listed page, Files as every other.
        self.assertIn('<a href="/designs" data-section="Files">', nav)
        _, nav = self.rail(before=pages + "window.SHELL_ORDER = { Files: ['Documents'] };\n")
        self.assertIn('<a href="/documents" data-section="Files">', nav, "the operator's order picks the page")
        self.assertIn('<a href="/places?realm=personal" data-section="Personal">', nav)
        self.assertNotIn('data-section="Notes"', nav, "a section no page serves is not listed")

    def test_a_page_under_an_entry_that_is_off_sits_by_name(self):
        """sd:16113: with a built-in off, its entry is in no list, and a page placed under, after or before it stands by name."""
        def pages(*off):
            return f"window.SHELL_PAGES = {json.dumps({name: at for name, at in RAIL_PAGES.items() if name not in off})};\n"
        area = "window.SHELL_PLUGINS = [{ label: 'Pings', route: '/pings', views: [], area: { icon: 'package', key: '', group: '%s', under: '%s', after: '%s' } }];\n"

        self.assertEqual(dict(self.rail(before=pages("Messages"))[0])["Now"], [["Today", True, ["Briefs"]], "Decide"])
        self.assertNotIn("Messages", self.rail(before=pages("Messages") + "window.SHELL_ORDER = { Now: ['Messages'] };\n")[1])
        self.assertEqual(dict(self.rail(before=pages() + area % ("", "Messages", ""))[0])["Now"][-1], ["Messages", False, ["Pings"]])
        self.assertEqual(dict(self.rail(before=pages("Messages") + area % ("", "Messages", ""))[0])["Areas"], ["Personal", "Pings"])
        self.assertEqual(dict(self.rail(before=pages("Messages") + area % ("", "", "Messages"))[0])["Areas"], ["Personal", "Pings"])
        self.assertEqual(dict(self.rail(before=pages("Messages") + area % ("Now", "", "Messages"))[0])["Now"],
                         [["Today", True, ["Briefs"]], "Decide", "Pings"])

    def test_the_public_link_opens_an_issue_in_the_repository_of_the_page_shown(self):
        """Operator 2026-12-24: Feedback's public link opens the new-issue page of the page's own repository (SHELL_FEEDBACK,
        /ui/sections.js): the core's for a core page, the plugin's for a plugin page, with the page's name in the text."""
        core = "https://example.test/pack/issues/new?body=Dashboard%20page%3A%20__PAGE__%0A"
        said = ("window.SHELL_PLUGINS = [{ label: 'Boards', route: '/bd', views: [] }, { label: 'No Origin', route: '/no', views: [] }];\n"
                f"window.SHELL_FEEDBACK = {{ core: '{core}', pages: {{ Boards: 'https://example.test/boards/issues/new?body=__PAGE__' }} }};\n")
        self.rail("Jobs", before=said)
        self.assertEqual(self.feedback, core.replace("__PAGE__", "Jobs"))
        self.rail("Boards", before=said)
        self.assertEqual(self.feedback, "https://example.test/boards/issues/new?body=Boards")
        self.rail("No Origin", before=said)
        self.assertEqual(self.feedback, "", "a plugin with no origin has no link, not the core's")
        # `{}` is what a request without a session gets (sd:15865).
        for none in ("", "window.SHELL_FEEDBACK = {};\n", "window.SHELL_FEEDBACK = { core: null, pages: {} };\n", "window.SHELL_FEEDBACK = { core: 'javascript:alert(1)' };\n",
                     "window.SHELL_FEEDBACK = { core: 'http://example.test/new' };\n"):
            self.rail(before=none)
            self.assertEqual(self.feedback, "", none)

    def test_the_feedback_button_shows_for_every_request_with_a_session(self):
        """sd:15969: filing needs a session, not a forge address, so a repository with no public link still has the button."""
        for said, shown in (("", False), ("window.SHELL_FEEDBACK = {};\n", False),
                            ("window.SHELL_FEEDBACK = { core: null, pages: {} };\n", True)):
            self.rail(before=said)
            self.assertEqual(self.button, shown, said)
        self.assertIn("${FB_ON ? html`<button class=\"cmd\" type=\"button\" id=\"open-feedback\" aria-haspopup=\"dialog\"", SHELL_JS)


class TheAreaPick(ViewCase):
    """sd:15772: a dashboard's Area pick, first in its toolbar: All areas, Personal and each plugin area by name
    (SHELL_AREAS). A page that sets PAGE_AREAS filters with shell.view.inArea(row) and draws again on 'shell:area'; the
    pick is the page's own, kept in localStorage. Cut out of shell.js with the view switch, which it shares a scope with."""

    AREAS = ("window.SHELL_AREAS = [{ id: 'personal', label: 'Personal' }, { id: 'print', label: '3D-Printing' }, { id: 'sdw', label: 'Writing' }, { id: '', label: 'No id' }];\n"
             "window.PAGE_AREAS = true;\n")
    SEL = "const BOX = MADE[0], SEL = BOX.select, labels = () => SEL.options.map(o => o.textContent);\n"

    def run_view(self, body, hash="", host=False, store=None, before=None):
        return super().run_view(self.SEL + body, hash, host, store, self.AREAS if before is None else before)

    def test_the_pick_is_first_in_the_toolbar_and_lists_all_areas_personal_and_each_area(self):
        out = self.run_view("R.first = TOOLBAR.children[0] === BOX; R.box = [BOX.tagName, BOX.className, BOX.hidden]; R.html = BOX.html;"
                            " R.options = SEL.options.map(o => [o.value, o.textContent]); R.areas = view.areas(); R.now = [view.area(), SEL.value];")
        r = out["R"]
        self.assertEqual((r["first"], r["box"]), (True, ["label", "area-pick", False]))
        self.assertIn('<span class="sr">Area</span><select id="area-pick" title="Show all areas, your own items or one plugin\'s">', r["html"])
        self.assertEqual(r["options"], [["", "All areas"], ["personal", "Personal"], ["print", "3D-Printing"], ["sdw", "Writing"]])
        self.assertEqual(r["areas"], [{"id": "", "label": "All areas"}, {"id": "personal", "label": "Personal"},
                                      {"id": "print", "label": "3D-Printing"}, {"id": "sdw", "label": "Writing"}])
        self.assertEqual(r["now"], ["", ""])
        self.assertEqual(out["areas"], [], "opening the page is no pick")

    def test_a_page_that_declares_no_areas_gets_no_pick_and_every_row_is_in(self):
        out = self.run_view("R.toolbar = TOOLBAR.children.length; R.area = view.area(); R.in = view.inArea({ area: 'print' });",
                            before="window.SHELL_AREAS = [{ id: 'print', label: '3D-Printing' }];\n", store={"sd.area./reports": "print"})
        self.assertEqual(out["R"], {"toolbar": 0, "area": "", "in": True})

    def test_a_pick_filters_rows_is_kept_and_tells_the_page_and_the_shown_view(self):
        out = self.run_view("const rows = [{ area: 'print' }, { area: 'personal' }, {}, { area: 'sdw' }];\n"
                            "R.all = rows.filter(view.inArea).length; SEL.value = 'print'; SEL.fire('change');\n"
                            "R.now = [view.area(), SEL.value]; R.in = rows.filter(view.inArea);")
        self.assertEqual((out["R"]["all"], out["R"]["now"], out["R"]["in"]), (4, ["print", "print"], [{"area": "print"}]))
        self.assertEqual(out["STORE"], {"sd.area./reports": "print"})
        self.assertEqual(out["areas"], [{"id": "print"}])
        # 'shell:view' fires again for the shown view, so a page that reads on it draws the narrowed rows.
        self.assertEqual(out["events"], [{"id": "reports", "first": True, "api": None}, {"id": "reports", "first": False, "api": None}])

    def test_area_set_makes_the_pick_and_the_same_or_an_unknown_one_does_nothing(self):
        out = self.run_view("view.areaSet('sdw'); R.set = [view.area(), SEL.value]; view.areaSet('sdw'); view.areaSet('nope'); view.areaSet('No id');"
                            " R.kept = view.area(); view.areaSet(''); R.all = [view.area(), SEL.value];")
        self.assertEqual((out["R"]["set"], out["R"]["kept"], out["R"]["all"]), (["sdw", "sdw"], "sdw", ["", ""]))
        self.assertEqual(out["areas"], [{"id": "sdw"}, {"id": ""}])
        self.assertEqual(out["STORE"], {"sd.area./reports": ""})

    def test_the_kept_pick_opens_the_page_and_one_no_area_has_is_all_areas(self):
        out = self.run_view("R.now = [view.area(), SEL.value]; R.in = [{ area: 'print' }, { area: 'sdw' }].filter(view.inArea).length;", store={"sd.area./reports": "print"})
        self.assertEqual((out["R"]["now"], out["R"]["in"], out["areas"]), (["print", "print"], 1, []))
        for kept in ({"sd.area./tasks": "print"}, {"sd.area./reports": "removed-plugin"}, {"sd.area./reports": "<b>"}):
            self.assertEqual(self.run_view("R.now = view.area();", store=kept)["R"]["now"], "", kept)
        # A link that counts every area's rows says ?area=all: it is the pick, and it leaves the address, so a reload keeps
        # a later pick (review of sd:15783). Any other value is another page's own (Health's lamp).
        here = "globalThis.location.search = %s; globalThis.history.replaceState = (_s, _t, to) => { OUT.to = to; };\n"
        for search, now, to in (("?area=all", "", "/reports#view=reports"), ("?x=1&area=all&y=2", "", "/reports?x=1&y=2#view=reports"),
                                ("?area=cred", "print", None), ("?area=allied", "print", None)):
            with self.subTest(search=search):
                out = self.run_view("R.now = view.area();", hash="#view=reports", store={"sd.area./reports": "print"},
                                    before=self.AREAS + here % json.dumps(search))
                self.assertEqual((out["R"]["now"], out.get("to")), (now, to))
                self.assertEqual(out["STORE"]["sd.area./reports"], now)
        # Storage off (a private window): the pick still works for the visit.
        off = self.run_view("view.areaSet('print'); R.now = view.area();", store=False)
        self.assertEqual((off["R"]["now"], off["areas"]), ("print", [{"id": "print"}]))

    def test_area_counts_put_each_areas_count_beside_its_name_for_the_view_they_are_of(self):
        out = self.run_view("const rows = [{ area: 'print' }, { area: 'print' }, { area: 'personal' }, {}];\n"
                            "R.bare = labels(); view.areaCounts(rows); R.counted = labels();\n"
                            "view.show('cadence'); R.other = labels(); view.areaCounts({ '': 9, sdw: 4 }); R.given = labels();\n"
                            "view.show('reports'); R.back = labels(); view.areaCounts([], 'cadence'); R.still = labels();")
        r = out["R"]
        self.assertEqual(r["bare"], ["All areas", "Personal", "3D-Printing", "Writing"])
        self.assertEqual(r["counted"], ["All areas · 4", "Personal · 1", "3D-Printing · 2", "Writing · 0"])
        self.assertEqual(r["other"], r["bare"], "a view that was not counted shows the names alone")
        self.assertEqual(r["given"], ["All areas · 9", "Personal · 0", "3D-Printing · 0", "Writing · 4"])
        self.assertEqual((r["back"], r["still"]), (r["counted"], r["counted"]))

    def test_an_area_whose_count_is_null_shows_its_name_alone_and_never_a_zero(self):
        # A page whose read failed for one area passes null for it (sd:15869): "· 0" would say the area holds nothing.
        out = self.run_view("view.areaCounts({ '': 3, print: 3, sdw: null }); R.given = labels();")
        self.assertEqual(out["R"]["given"], ["All areas · 3", "Personal · 0", "3D-Printing · 3", "Writing"])

    def test_a_view_whose_rows_were_not_read_says_so_on_every_area(self):
        """sd:15890: a page passed an empty list for a read that failed, and the pick drew 0 for rows nobody read. The next
        read that answers counts again."""
        out = self.run_view("view.areaCounts(null); R.failed = labels(); view.areaCounts([{ area: 'print' }]); R.read = labels();")
        self.assertEqual(out["R"]["failed"], [f"{name} · not read" for name in ("All areas", "Personal", "3D-Printing", "Writing")])
        self.assertEqual(out["R"]["read"], ["All areas · 1", "Personal · 0", "3D-Printing · 1", "Writing · 0"])

    def test_split_counts_a_views_rows_in_the_pick_on_its_entry_and_every_area_in_the_pick(self):
        out = self.run_view("const rows = [{ area: 'print' }, { area: 'print' }, { area: 'sdw' }];\n"
                            "view.split('reports', rows); R.all = [ENTRY('reports').children[1].textContent, labels()];\n"
                            "view.areaSet('print'); view.split('reports', rows); R.print = [ENTRY('reports').children[1].textContent, labels()];")
        self.assertEqual(out["R"]["all"], ["3", ["All areas · 3", "Personal · 0", "3D-Printing · 2", "Writing · 1"]])
        self.assertEqual(out["R"]["print"], ["2", ["All areas · 3", "Personal · 0", "3D-Printing · 2", "Writing · 1"]])

    def test_a_page_that_names_the_views_it_narrows_shows_the_pick_on_those_alone(self):
        before = self.AREAS.replace("window.PAGE_AREAS = true;", "window.PAGE_AREAS = ['cadence'];")
        out = self.run_view("R.start = BOX.hidden; view.show('cadence'); R.on = BOX.hidden; view.show('reports'); R.off = BOX.hidden;", before=before)
        self.assertEqual(out["R"], {"start": True, "on": False, "off": True})
        one = self.run_view("R.start = BOX.hidden;", before=self.AREAS.replace("window.PAGE_AREAS = true;", "window.PAGE_AREAS = 'reports';"))
        self.assertIs(one["R"]["start"], False)

    def test_the_shell_hands_pages_the_area_api_and_styles_the_pick_as_a_toolbar_select(self):
        self.assertIn("const view = { inArea, panel: viewPanelId, split: viewSplit, area: () => areaNow, areas: () => AREAS, areaSet, areaCounts,", SHELL_JS)
        self.assertRegex(SHELL_CSS, r"\.toolbar \.area-pick select \{")
        self.assertIn(".area-pick[hidden] { display: none; }", SHELL_CSS)


SHIFT = re.search(r"^  // shift:start\n(.*?)^  // shift:end$", SHELL_JS, re.S | re.M)


class TheShapeshiftBar(unittest.TestCase):
    """sd:5539: one Filter, capture or ask bar, in shell.js; the pages that drew a copy only mark row 1 for it."""

    def run_shift(self, body):
        if SHIFT is None:
            raise AssertionError("shell.js has no shift:start block")
        return run_js(SHIFT.group(1) + body)

    def test_the_bar_guesses_the_reading_and_the_arrow_cycles_filter_task_ask(self):
        out = self.run_shift("""R.guess = ['port 8767', 'why is it red?', 'what failed', 'p1 fix the gate', 'add a test', 'renew it due friday', ''].map(shiftGuess);
  R.next = ['filter', 'task', 'ask'].map(shiftNext);""")
        self.assertEqual(out["guess"], ["filter", "ask", "ask", "task", "task", "task", "filter"])
        self.assertEqual(out["next"], ["task", "ask", "filter"])

    def test_the_ask_line_names_the_page_and_the_filter_line_what_it_filters(self):
        out = self.run_shift("""R.ask = shiftAs('ask', 'why?', 'Reports', 'reports');
  R.task = shiftAs('task', 'p1 fix', 'Reports', 'reports');
  R.filter = shiftAs('filter', 'x', 'Reports', 'reports, bodies included'); R.none = shiftAs('filter', 'x', 'Metrics', '');
  R.what = [[], ['Timeline'], ['Repos', 'Lane'], ['CI runs', 'Mail', 'Briefs'], ['A', 'B', 'C', 'D'], ['Now', 'Now', '']].map(shiftWhat);""")
        self.assertEqual(out["ask"], ["message-square", "ask chat about reports"])
        self.assertEqual(out["task"], ["list-todo", "task “p1 fix”"])
        self.assertEqual(out["filter"], ["filter", "filter reports, bodies included"])
        self.assertEqual(out["none"], ["filter", "filter this view"])
        self.assertEqual(out["what"], ["", "timeline", "repos and lane", "CI runs, mail and briefs", "4 tables", "now"])

    def test_no_table_draws_a_filter_rows_box(self):
        # The operator's ruling: no table-level text box anywhere; Filter by column, the folds and the count stay.
        self.assertNotIn("tfind", SHELL_JS)
        self.assertNotIn("tfind", SHELL_CSS)
        self.assertNotIn("Filter rows", SHELL_JS)
        self.assertIn('<label class="tfacet"><span class="sr">Filter by a column value</span>', SHELL_JS)
        self.assertIn('data-tfold-all="open">Expand all</button>', SHELL_JS)

    def test_no_page_carries_a_copy_of_the_bar(self):
        # Reports, Activity, Briefs and Today drew the bar in their markup and wired it in their script; the shell draws it
        # now on every page that marks row 1 (data-shift). The pages whose own bar has readings of its own keep theirs.
        marked = [p for p in page_files("html") if "data-shift" in p.read_text(encoding="utf-8")]
        # sd:15772: Contributions and GitHub are the GitHub plugin's documents now, so the pack holds neither.
        for name in ("jobs", "activity", "briefs", "today", "machines", "designs", "decide"):
            self.assertIn(f"{name}.html", [page.name for page in marked])
        for name in ("contributions", "github"):
            self.assertFalse((V2 / f"{name}.html").exists(), name)
        for page in marked:
            text = page.read_text(encoding="utf-8")
            files = [(page.name, text)] + [(f"{n}.js", PAGE_TEXT[f"{n}.js"])
                                           for n in re.findall(r'<script src="/ui/(?:[\w-]+/)?([\w-]+)\.js"', text)
                                           if n not in SHELL_SCRIPTS and f"{n}.js" in PAGE_TEXT]
            for name, body in files:
                with self.subTest(page=page.name, file=name):
                    self.assertNotIn('class="shift"', body)
                    self.assertNotIn("shift-as", body)
                    self.assertNotIn("shell.capture(null, v)", body)

    def test_the_shell_wires_the_bar_once(self):
        # Enter: a task opens Capture with the text, an ask goes to chat; Esc clears; / focuses; each view keeps its text.
        self.assertIn("if (shiftMode === 'task') { shiftSet(''); openCapture(null, v); }", SHELL_JS)
        self.assertIn("if (shiftMode === 'ask') { shiftSet(''); openChat(); send(v); }", SHELL_JS)
        self.assertIn("document.addEventListener('shell:view', e => { if (e.detail.id !== shiftOn) shiftSet(SQ[e.detail.id] || ''); });", SHELL_JS)
        self.assertIn("document.dispatchEvent(new CustomEvent('shell:filter', { detail: { q, view: shiftView() } }));", SHELL_JS)
        self.assertIn("if (window.PAGE_LIST?.clear?.() || shiftClear()) e.preventDefault();", SHELL_JS)
        self.assertIn("window.PAGE_KEYS = [['/', 'Filter, capture a task or ask']", SHELL_JS)
        self.assertRegex(SHELL_JS, r"window\.shell = \{[^\n]*\bfilter\b")

    def test_shell_filter_is_the_bars_and_not_the_palettes(self):
        # 697344e6 declared a second function filter (the palette's) in the same scope; the later one won, so shell.filter
        # ran the palette filter: a page's Clear all left the bar's text, and Skills and Tasks could not hand theirs over.
        self.assertEqual(len(re.findall(r"\bfunction filter\(", SHELL_JS)), 1)
        self.assertIn("function filter(...a) {", SHELL_JS)
        self.assertIn("palIn.addEventListener('input', palFilter);", SHELL_JS)

class TheSelect(unittest.TestCase):
    """sd:5064: one native select style in shell.css; a page sets only size and width, so every select reads the same."""

    def test_the_shell_styles_every_select_from_tokens(self):
        rule = re.search(r"^:where\(select:not\(\.tile-f\)\) \{([^}]*)\}", SHELL_CSS, re.M)
        self.assertIsNotNone(rule, "shell.css has no shared select rule")
        body = rule.group(1)
        for want in ("appearance: none", "var(--color-panel)", "var(--color-ink)", "var(--color-rule)",
                     "var(--color-muted) 50%", "color-scheme: inherit"):
            self.assertIn(want, body)
        self.assertRegex(SHELL_CSS, r":where\(select:not\(\.tile-f\):focus-visible\) \{ outline: 2px solid var\(--color-focus\)")
        self.assertRegex(SHELL_CSS, r":where\(select:not\(\.tile-f\):hover:not\(:disabled\)\) \{ border-color: var\(--color-ink-2\)")
        self.assertRegex(SHELL_CSS, r":where\(select:not\(\.tile-f\):disabled\) \{[^}]*var\(--color-well\)")
        self.assertRegex(SHELL_CSS, r"@media \(forced-colors: active\) \{ :where\(select:not\(\.tile-f\)\) \{ appearance: auto")
        # The option popup follows the theme: tokens.css sets color-scheme on :root.
        self.assertIn("color-scheme", (STATIC / "tokens.css").read_text(encoding="utf-8"))

    def test_a_filter_bar_select_has_the_chips_shape_and_a_form_select_the_inputs(self):
        # The operator's ruling: a filter-bar select sits with chips, so it takes their height and pill radius; a form
        # select (Details, Settings, Management, dialogs) keeps the text inputs' radius, and its page sets their height.
        chip = re.search(r"^\.chip \{([^}]*)\}", SHELL_CSS, re.M).group(1)
        select = re.search(r"^:where\(select:not\(\.tile-f\)\) \{([^}]*)\}", SHELL_CSS, re.M).group(1)
        bar = re.search(r"^:where\(\.fsel, \.filters select, \.tgrid select, \.toolbar select\) \{([^}]*)\}", SHELL_CSS, re.M)
        self.assertIsNotNone(bar, "shell.css has no filter-bar select rule")
        for prop in ("min-height", "border-radius"):
            want = re.search(rf"\b{prop}: ([^;]+);", chip).group(1)
            self.assertEqual(re.search(rf"\b{prop}: ([^;]+);", bar.group(1)).group(1), want, prop)
        self.assertIn("border-radius: var(--radius-md);", select)
        for name in ("settings.css", "management.css", "task-details.css"):
            css = (STATIC / name).read_text(encoding="utf-8")
            field = re.search(r"select\.fld \{ min-height: ([^;]+);", css).group(1)
            self.assertEqual(re.search(r"\.fld:not\(select\) \{ min-height: ([^;]+);", css).group(1), field, name)
        # A filter bar sizes no select of its own (Reports' .filters select was row-touch tall); a coarse pointer's
        # row-touch comes from the shared rule.
        reports = (STATIC / "reports.css").read_text(encoding="utf-8")
        self.assertNotRegex(reports, r"(?m)^\.filters select \{[^}]*min-height")

    FILTERS = ".fsel, .filters select, .tgrid select, .toolbar select"
    EVERY = 'select:not(.tile-f, [multiple], [size]:not([size="1"]))'

    def test_every_filter_dropdown_is_one_shared_pill_enumerated_from_the_code(self):
        """sd:5281: every filter dropdown on every page wears the chip's pill: shell.list.pick's single select (.fsel, on
        Tasks, Briefs and Documents' facet, which sits outside a .filters bar) and its multi menu (.fpick), the column
        filter (.tgrid), a page's .filters selects (Reports) and the toolbar row's."""
        self.assertRegex(SHELL_CSS, r"(?m)" + r"^:where\(\.fsel, \.filters select, \.tgrid select, \.toolbar select\) \{([^}]*)\}")
        self.assertIn('<select id="f-${key}" class="fsel" data-pick="${key}">', SHELL_JS)
        self.assertIn('put(bar, html`<label class="tfacet">', SHELL_JS)
        summary = re.search(r"^\.fpick > summary, [^{]*\{([^}]*)\}", SHELL_CSS, re.M).group(1)
        self.assertIn("border-radius: 999px", summary)

    def test_a_filter_narrowed_to_a_value_wears_the_accent_pill(self):
        # The picked .fpick and an active column filter wear the accent; a single select with a value does too.
        # A pick with no All option (a view choice) narrows nothing, so it never wears it.
        self.assertIn(":where(.fsel, .filters select, .toolbar select):where(:has(option[value=\"\"]):has(option:checked:not([value=\"\"]))) "
                      "{ border-color: var(--color-accent); background-color: var(--color-accent-bg); }", SHELL_CSS)

    def test_the_open_list_follows_the_theme_where_the_browser_allows(self):
        # Customizable select (appearance: base-select) draws the open list as the panel's box; elsewhere the native
        # popup follows :root's color-scheme. The OS chevron gives way to the shared one.
        block = re.search(r"@supports \(appearance: base-select\) \{(.*?)\n\}", SHELL_CSS, re.S)
        self.assertIsNotNone(block, "shell.css does not theme the open list")
        body = block.group(1)
        # Decision #24588: every select's open list, not only a filter's; a list box (multiple, size) draws no popup.
        self.assertIn(f":where({self.EVERY})::picker(select)", body)
        self.assertIn(f":where({self.EVERY}) option:checked", body)
        self.assertIn("::picker-icon { display: none; }", body)
        for token in ("var(--color-panel)", "var(--color-rule)", "var(--shadow-overlay)", "var(--color-accent-bg)"):
            self.assertIn(token, body)

    def test_a_page_listbox_button_wears_the_filter_pill(self):
        # Decision #24588: a custom combobox (Activity's Repo button) reads as the shared dropdown, not its own box.
        self.assertRegex(SHELL_CSS, r'(?m)^\.fpick > summary, button\[aria-haspopup="listbox"\] \{')
        self.assertIn('.fpick:has(:checked) > summary, button[aria-haspopup="listbox"]:has(> .n) {', SHELL_CSS)
        buttons = set()
        for path in page_files("js"):
            for cls in re.findall(r'<button[^>]*class="([\w-]+)"[^>]*aria-haspopup="listbox"', path.read_text(encoding="utf-8")):
                buttons.add(cls)
        self.assertEqual(buttons, {"pick"})
        for name, css in PAGE_CSS.items():
            for cls in buttons:
                with self.subTest(page=name, cls=cls):
                    self.assertNotRegex(css, rf"(?m)^\.{cls}(?::[^\s{{,]+)?\s*\{{[^}}]*\b(?:border|background|border-radius):")

    def test_no_page_redraws_the_select_box(self):
        # Enumerated from every stylesheet: a rule that names a select may size it, never redraw its box, chevron, ink or
        # face (decision #24588). The card tiles' borderless pickers (.tile-f) are the one exception, outside the shared rule.
        redraw = re.compile(r"(?:^|;)\s*(?:background|border|appearance|border-radius|padding|outline|font|font-family|color|box-shadow)\s*:")
        found = []
        for path in page_files("css"):
            css = re.sub(r"/\*.*?\*/", "", path.read_text(encoding="utf-8"), flags=re.S)
            for selector, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css):
                if selector.strip().startswith(":where("):
                    continue  # the shell's shared rules, which may list several selects in one :where()
                names = [part.strip() for part in selector.split(",") if re.search(r"\bselect\b(?![-\w])", part)]
                names = [n for n in names if not n.startswith(":where(") and "tile-f" not in n and ":not(select)" not in n]
                if names and redraw.search(body):
                    found.append(f"{path.name}: {', '.join(names)}")
        # sd:15772: the shell's own Area pick stands beside the search field in row 1, so it takes the field's corners
        # and text size, not a filter row's pill. That one rule, with those two properties and no other, is the shell's.
        self.assertIn("\n.toolbar .area-pick select { border-radius: var(--radius-md); font-size: var(--text-sm); }\n", SHELL_CSS)
        self.assertEqual(found, ["shell.css: .toolbar .area-pick select"])


class TheOneViewModel(unittest.TestCase):
    """sd:5080: a page with several areas shows them through the shell's view switch (shell.js, view:start) and no other.

    The shell alone draws tabs: no page's markup or script carries a tab role or the old Management sub-view strip. Every
    view-<id> panel is a view its page declares, in PAGE_VIEWS or as a places.js data-place-view block, and every view a
    page declares by name has its panel, unless the page draws the switch into #viewswitch (a view that filters one list).
    """

    PAGES = {p.stem: p.read_text(encoding="utf-8") for p in page_files("html")}
    # Tasks' List, Board and Matrix show one list three ways: a layout, not an area.
    # Their ids predate the switch; the page keeps a realm of the same id out of PAGE_VIEWS (tasks.js).
    # Topics is a whole page, whose one section kept its id when it left Briefs (sd:15977).
    LAYOUT = {"tasks": {"btn", "menu", "board", "matrix", "list"}, "topics": {"topics"}}
    TAB = re.compile(r"""role=["']?tab(list|panel)?\b|'role', 'tab|class="(subviews|sv)\b|\bsv-[a-z]""")

    def declared(self, stem):
        """The view ids the scripts of `stem`'s document declare: all of them, and those a script declares only where the
        document holds the panel. A script sets the list, or adds its own to it (`(window.PAGE_VIEWS || []).concat`)."""
        views: set[str] = set()
        kept: set[str] = set()
        for name in re.findall(r'src="/ui/(?:[\w-]+/)?([\w-]+\.js)', self.PAGES[stem]):
            js = PAGE_JS.get(name, "")
            block = re.search(r"^ *window\.PAGE_VIEWS = (\(window\.PAGE_VIEWS \|\| \[\]\)\.concat\()?([^{;\n]*\[?\n?\s*\{ id: .*?\])(\.filter\(v => [^\n]*\))?\)?;", js, re.S | re.M)
            if not block:
                continue
            # A view that names another view's panel (panel: 'reports', sd:5461) has no panel of its own.
            own = {m.group(1) for m in re.finditer(r"\{ id: '([a-z0-9-]+)'[^}]*\}", block.group(2)) if "panel:" not in m.group(0)}
            if not block.group(1):
                views, kept = set(), set()
            views |= own
            kept |= own if block.group(3) else set()
        return views | set(re.findall(r'data-place-view="([a-z0-9-]+)"', self.PAGES[stem])), kept

    def test_every_rail_page_is_read(self):
        from sd_dashboard import v2
        with_built_ins(self)
        # A page served only under another section's route (watch.html, sd:11214) is not a rail page.
        more = {Path(html).stem for entry in v2.registry.PAGES for _, html in entry.more}
        self.assertEqual(set(self.PAGES) - more, {Path(entry.html).stem for entry in v2.registry.PAGES},
                         "a page joined the rail without this test reading it")
        self.assertEqual({entry.section: entry.html for entry in v2.registry.PAGES if Path(entry.html).name != f"{entry.name}.html"},
                         {})

    def test_no_page_draws_tabs_outside_the_shells_view_switch(self):
        found = [(name, m.group(0)) for name, text in [*((f"{k}.html", v) for k, v in self.PAGES.items()), *PAGE_JS.items()]
                 for m in self.TAB.finditer(text)]
        found += [(name, m.group(0)) for name, text in PAGE_CSS.items() for m in re.finditer(r"\.(subviews|sv)\b", text)]
        self.assertEqual(found, [])

    def test_every_view_panel_is_a_declared_view_and_every_declared_view_has_its_panel(self):
        stray, missing, elsewhere = [], [], {}
        for stem, page in sorted(self.PAGES.items()):
            (views, kept), panels = self.declared(stem), set(re.findall(r'id="view-([a-z0-9-]+)"', page)) - self.LAYOUT.get(stem, set())
            stray += [f"{stem}: view-{p}" for p in sorted(panels - views)]
            # sd:15784: a view is on the page that holds its panel. A script that two documents load (Health's, with the
            # GitHub plugin's Checkouts; Management's, with its Repos) keeps the views whose panel its document holds.
            if 'id="viewswitch"' not in page:
                missing += [f"{stem}: {v}" for v in sorted(views - kept - panels)]
            if kept - panels:
                elsewhere[stem] = sorted(kept - panels)
        self.assertEqual((stray, missing), ([], []))
        self.assertEqual(elsewhere, {"jobs": ["checkouts", "machine", "status"], "machines": ["checkouts", "jobs", "repos"]})


class TheFilterBar(unittest.TestCase):
    """sd:5463: Activity's filter row, drawn by the shell once: segments, picks, tokens, then Clear all at the right."""

    def test_a_segment_group_names_its_filter_and_marks_the_pressed_value(self):
        out = run_js("""R.seg = String(list.fseg('state', 'State', [{ v: 'warning', label: html`<span class="g-warning">■</span><span class="n">2</span>`, pressed: true, title: 'failed: 2' },
  { v: 'ok', label: 'ok', off: true }]));""")
        self.assertEqual(out["seg"], '<div class="fseg" role="group" aria-label="State">'
                         '<button type="button" data-f="state" data-v="warning" aria-pressed="true" title="failed: 2"><span class="g-warning">■</span><span class="n">2</span></button>'
                         '<button type="button" data-f="state" data-v="ok" aria-pressed="false" aria-disabled="true">ok</button></div>')

    def test_the_bar_ends_with_clear_all_only_while_a_filter_is_on(self):
        out = run_js("""R.on = String(list.fbar([list.tok('repo', 'system', 'system')], { clear: true }));
  R.off = String(list.fbar([], { clear: false }));""")
        self.assertEqual(out["on"], '<div class="fbar" role="group" aria-label="Filters">'
                         '<button type="button" class="tok" data-f="repo" data-v="system" aria-label="Remove filter: system"><span>system</span><span class="x" aria-hidden="true">×</span></button>'
                         '<div class="fsum"><button class="linkbtn" type="button" data-fclear>Clear all</button></div></div>')
        self.assertEqual(out["off"], '<div class="fbar" role="group" aria-label="Filters"><div class="fsum"></div></div>')

    def test_the_count_names_every_row_or_how_many_the_filters_leave(self):
        out = run_js("R.c = [list.count(3, 3, 'report'), list.count(1, 1, 'report'), list.count(2, 12, 'report')];")
        self.assertEqual(out["c"], ["3 reports", "1 report", "2 of 12 reports"])


class TheWholeShell(unittest.TestCase):
    """sd:5463: the suites run cut blocks of shell.js, so a name one block declares twice in the file's scope passed them
    while the browser refused the whole shell (the filter bar's tok beside the badge's tok). The file must compile whole."""

    def test_shell_js_compiles_as_one_script(self):
        script = f"(() => {{ try {{ new Function({json.dumps(SHELL_JS)}); return 'ok'; }} catch (e) {{ return String(e); }} }})()"
        result = subprocess.run([OSASCRIPT, "-l", "JavaScript", "-e", script], capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(result.stdout.strip(), "ok", result.stderr)


class TheStateSlot(unittest.TestCase):
    """Pack sd:7536: the state banner says what holds in plain words; the route or file it read is not shown text."""

    STATE = re.search(r"  const STATES = .*?\n  function state\(s, at\) \{.*?\n  \}\n", SHELL_JS, re.S).group(0)
    STATE = re.sub(r"  let stateSlot = .*?\n  if \(!stateSlot.*?\n", "", STATE)

    def draw(self, spec):
        script = (STAND_IN + MARKUP_JS + "\nconst { html, put: realPut } = window.markup;\n"
                  + "const SLOT = { className: '', hidden: true, dataset: {}, attrs: {}, setAttribute(k, v) { this.attrs[k] = v; }, replaceChildren() {} };\n"
                  + "let stateSlot = SLOT; const put = (el, m) => { el.html = String(m); };\n" + self.STATE
                  + f"\nvar R = {{}};\ntry {{ state({spec}); R.html = SLOT.html; R.source = SLOT.dataset.source; }}"
                  + " catch (e) { OUT.error = String(e) + ' ' + e.stack; }\n"
                  + "function run() { OUT.R = R; return JSON.stringify(OUT); }\n")
        result = subprocess.run([OSASCRIPT, "-l", "JavaScript", "-e", script], capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        out = json.loads(result.stdout)
        self.assertIsNone(out["error"])
        return out["R"]

    def test_the_banner_shows_the_text_and_keeps_the_route_off_the_page(self):
        got = self.draw("{ kind: 'error', text: 'The rows were not read: boom.', source: '/api/rows' }")
        self.assertIn("The rows were not read: boom.", got["html"])
        self.assertNotIn("/api/rows", got["html"])
        # The route stays on the slot's data for a reader with dev tools.
        self.assertEqual(got["source"], "/api/rows")

    def test_the_review_hooks_say_plain_words(self):
        hooks = re.search(r"const hookState = \{.*?\}\[location\.hash\];", SHELL_JS, re.S).group(0)
        self.assertNotIn("collector", hooks)


class TheRowActions(unittest.TestCase):
    """sd:5457: a row's act is its icon when the command declares one, a text button when it does not, then ⋯."""

    ROW_ACTIONS = re.search(r"  function rowActions\(id, \{ icons = false \} = \{\}\) \{.*?\n  \}\n", SHELL_JS, re.S).group(0)

    def row(self, command, call="rowActions('r1')", extra=""):
        script = (STAND_IN + MARKUP_JS + "\nconst { html, plural, markdown } = window.markup;\n"
                  + "const ICON = n => html`<svg class=\"i\" aria-hidden=\"true\"><use href=\"#i-${n}\"/></svg>`;\n"
                  + SETTLE_JS + "\nconst OBJ = new Map([['r1', { id: 'r1', type: 'row', label: 'notes.html' }]]);\n"
                  + f"const CMD = {command};\nconst live = () => [CMD{extra}];\n" + self.ROW_ACTIONS
                  + f"\nvar R = {{}};\n(async () => {{ try {{\nR.html = String({call});\n}} catch (e) {{ OUT.error = String(e) + ' ' + e.stack; }} }})();\n"
                  + "function run() { OUT.R = R; return JSON.stringify(OUT); }\n")
        result = subprocess.run([OSASCRIPT, "-l", "JavaScript", "-e", script], capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        out = json.loads(result.stdout)
        self.assertIsNone(out["error"])
        return out["R"]["html"]

    def test_a_command_with_an_icon_is_an_icon_button_named_by_its_label(self):
        html = self.row("{ id: 'x.hide', label: 'Hide', does: 'Hides this row.', key: 'h', icon: 'eye-off', risk: 'undo', undo() {},"
                        " primary: () => true, cli: () => 'no CLI: view state' }")
        self.assertIn('<button class="icon-btn" type="button" data-cmd="x.hide" data-obj="r1" aria-label="Hide" aria-keyshortcuts=". h"'
                      ' data-tip="Hide (. h): Hides this row. Undo offered.">'
                      '<svg class="i" aria-hidden="true"><use href="#i-eye-off"/></svg></button>', html)
        self.assertNotIn(">Hide<", html)
        self.assertIn('data-menu-for="r1"', html)

    def test_a_command_without_an_icon_stays_a_text_button(self):
        html = self.row("{ id: 'x.run', label: 'Run', does: 'Runs it.', risk: 'safe', primary: () => true, cli: () => 'sd run' }")
        self.assertIn('<button class="btn quiet sm" type="button" data-cmd="x.run" data-obj="r1" data-tip="Runs it.">Run</button>', html)

    def test_icons_shows_every_live_command_with_an_icon_and_keeps_text_ones_in_the_menu(self):
        # sd:5747: a row that offers what its Details offer; a text-only command stays in the ⋯ menu.
        html = self.row("{ id: 'x.deck', label: 'Build deck', does: 'Builds it.', icon: 'file-text', risk: 'safe', cli: () => 'sd deck' }",
                        call="rowActions('r1', { icons: true })",
                        extra=", { id: 'x.slides', label: 'Import', does: 'Imports it.', icon: 'send', risk: 'safe', cli: () => 'no CLI: here' },"
                              " { id: 'x.apply', label: 'Apply', does: 'Applies it.', risk: 'safe', cli: () => 'sd apply' }")
        self.assertEqual(re.findall(r'data-cmd="([^"]+)"', html), ["x.deck", "x.slides"])
        self.assertIn('data-menu-for="r1"', html)

    def test_icons_as_a_list_shows_only_those_and_an_empty_list_leaves_the_menu_alone(self):
        # pack sd:7700: a Studio project row keeps its commands in ⋯; a primary one is not drawn on the row.
        extra = (", { id: 'x.pin', label: 'Pin', does: 'Pins it.', icon: 'pin', risk: 'undo', undo() {}, cli: () => 'no CLI: view' },"
                 " { id: 'x.stage', label: 'Next stage', does: 'Moves it.', icon: 'chevron-right', primary: () => true,"
                 " risk: 'confirm', cli: () => 'no CLI: here' }")
        deck = "{ id: 'x.deck', label: 'Build deck', does: 'Builds it.', icon: 'file-text', risk: 'safe', cli: () => 'sd deck' }"
        html = self.row(deck, call="rowActions('r1', { icons: ['x.pin'] })", extra=extra)
        self.assertEqual(re.findall(r'data-cmd="([^"]+)"', html), ["x.pin"])
        html = self.row(deck, call="rowActions('r1', { icons: [] })", extra=extra)
        self.assertEqual(re.findall(r'data-cmd="([^"]+)"', html), [])
        self.assertIn('data-menu-for="r1"', html)


class ThePaneWithoutDetails(unittest.TestCase):
    """sd:5592. A page whose Details never shows a row has no Details element; the shell hides the tab and opens on Chat."""

    def test_only_the_pages_with_no_detail_rows_have_no_details_and_the_shell_shows_chat(self):
        v2 = V2
        bare = sorted(p.stem for p in page_files("html") if 'id="details"' not in p.read_text(encoding="utf-8"))
        # Queue's open lane shows in Details since sd:5921.
        # Messages (sd:11382) has no row to show in Details: its groups open in place.
        # The core's area page (sd:15783) lists no row: it links the core pages that do.
        self.assertEqual(bare, ["decide", "messages", "place", "settings"])
        self.assertIn("if (!details) { pane.querySelector('#tab-details').hidden = true; showTab('tab-chat'); }", SHELL_JS)
        self.assertIn('.pane [role="tab"][hidden] { display: none; }', (v2 / "static" / "shell.css").read_text(encoding="utf-8"))


AGAIN = re.search(r"^  // again:start\n(.*?)^  // again:end$", SHELL_JS, re.S | re.M)
USAGE = re.search(r"^  // usage:start\n(.*?)^  // usage:end$", SHELL_JS, re.S | re.M)
STALENESS = re.search(r"^  function staleness\(\) \{\n.*?^  \}$", SHELL_JS, re.S | re.M)


class TheReadAgainButton(unittest.TestCase):
    """sd:5638: the shell draws one Read again button for a page's window.PAGE_AGAIN, the same on every page; pack
    sd:9569: beside it, on every page, the Usage dropdown."""

    def run_again(self, body, slot=False):
        self.assertIsNotNone(AGAIN, "shell.js has no again:start block")
        self.assertIsNotNone(USAGE, "shell.js has no usage:start block, so no page has the Usage dropdown")
        script = "var window = globalThis;\n" + MARKUP_JS + r"""
const { html, put } = window.markup;
const ICON = n => html`<svg class="i" aria-hidden="true"><use href="#i-${n}"/></svg>`;
var OUT = { toasts: [], gets: [], error: null }, R = {}, WIN = [], ELS = {}, location = { hash: "" }, innerHeight = 900;
var setInterval = () => 0;
const toast = m => OUT.toasts.push(m), flush = async () => { for (let i = 0; i < 50; i++) await null; };
var ANSWER = { error: '', rows: [], nosource: [] };
const getJSON = async path => { OUT.gets.push(path); if (typeof ANSWER === 'string') throw new Error(ANSWER); return typeof ANSWER === 'function' ? ANSWER() : ANSWER; };
function addEventListener(t, f) { WIN.push([t, f]); }
function El(id) { const e = { id, html: '', attrs: {}, dataset: {}, listeners: {}, style: {}, getBoundingClientRect: () => ({ top: 60, bottom: 52 }), setAttribute(k, v) { e.attrs[k] = v; }, removeAttribute(k) { delete e.attrs[k]; },
  addEventListener(t, f) { (e.listeners[t] = e.listeners[t] || []).push(f); }, append(f) { e.html += f.parsed; }, replaceChildren(f) { e.html = f ? f.parsed : ''; } }; return e; }
var HEAD = El('head'), SLOT = """ + ("El('slot')" if slot else "null") + r""";
const main = { querySelector: s => s === '.head, .home-head' ? HEAD : null };
var document = { readyState: 'loading', querySelector: s => s === '[data-again]' ? SLOT : null,
  getElementById: id => new RegExp(`id="${id}"`).test(HEAD.html + (SLOT ? SLOT.html : '')) ? (ELS[id] = ELS[id] || El(id)) : null,
  createElement: () => { const t = {}; Object.defineProperty(t, 'innerHTML', { set(v) { t.content = { parsed: v }; } }); return t; } };
const loaded = () => WIN.filter(([t]) => t === 'DOMContentLoaded').forEach(([, f]) => f());
const click = () => ELS['read-again'].listeners.click.forEach(f => f());
(async () => { try {
""" + body.replace("SHELL_AGAIN", USAGE.group(1) + AGAIN.group(1)).replace("BTN", "ELS['read-again']") + r"""
} catch (e) { OUT.error = String(e) + ' ' + e.stack; } })();
function run() { OUT.R = R; return JSON.stringify(OUT); }
"""
        result = subprocess.run([OSASCRIPT, "-l", "JavaScript", "-e", script], capture_output=True, text=True, timeout=60, check=False)
        if result.returncode:
            raise AssertionError(result.stderr)
        out = json.loads(result.stdout)
        if out["error"]:
            raise AssertionError(out["error"])
        return out

    def test_a_page_that_declares_it_in_its_own_load_handler_gets_the_button_at_the_end_of_its_head(self):
        out = self.run_again("""let done; R.runs = 0;
addEventListener('DOMContentLoaded', () => { window.PAGE_AGAIN = { title: 'Read the rows again', run: () => { R.runs++; return new Promise(f => { done = f; }); } }; });
SHELL_AGAIN
loaded(); R.head = HEAD.html;
click(); await flush(); R.busy = BTN.attrs['aria-busy'];
done(); await flush(); R.after = BTN.attrs['aria-busy'] || null;""")
        self.assertIn('<button class="btn quiet sm" type="button" id="read-again" title="Read the rows again">'
                      '<svg class="i" aria-hidden="true"><use href="#i-rotate-ccw"/></svg><span>Read again</span></button></div>',
                      out["R"]["head"])
        self.assertEqual((out["R"]["runs"], out["R"]["busy"], out["R"]["after"]), (1, "true", None))

    def test_a_page_slot_holds_it_and_a_page_without_page_again_gets_none(self):
        placed = self.run_again("window.PAGE_AGAIN = { run() {} };\nSHELL_AGAIN\nloaded(); R.head = HEAD.html; R.slot = SLOT.html;", slot=True)
        self.assertEqual(placed["R"]["head"], "")
        self.assertIn('id="read-again" title="Read this page again"', placed["R"]["slot"])
        bare = self.run_again("SHELL_AGAIN\nloaded(); R.head = HEAD.html;")
        self.assertNotIn('id="read-again"', bare["R"]["head"])

    def test_a_page_with_no_observed_cell_gets_the_staleness_mark_on_read_again(self):
        """sd:5750: Home's Read again is the shell's button now, so the band marks #read-again when no #refresh is drawn."""
        out = self.run_again("""window.PAGE_AGAIN = { run() {} };
SHELL_AGAIN
loaded(); const b = document.getElementById('read-again'); b.dataset = {}; b.querySelector = () => null;
var body = { dataset: { observed: new Date(Date.now() - 3 * 60000).toISOString(), interval: '1' } };
""" + STALENESS.group(0) + """
staleness(); R.state = b.dataset.state || null; R.html = b.html;""")
        self.assertEqual(out["R"]["state"], "caution")
        self.assertIn('<small class="stale">stale since ', out["R"]["html"])

    def test_the_usage_dropdown_sits_beside_read_again_and_reads_on_load_and_on_open(self):
        """pack sd:9569: Today's Usage strip moved into a dropdown beside Read again, the same on every page."""
        out = self.run_again("""window.PAGE_AGAIN = { run() {} };
SHELL_AGAIN
loaded(); await flush(); R.head = HEAD.html; R.gets = OUT.gets.length;
const d = ELS['usage-drop']; d.open = true; d.listeners.toggle.forEach(f => f()); await flush();
R.menu = ELS['usage-menu'].html;""")
        head = out["R"]["head"]
        self.assertRegex(head, r'^<div class="head-acts" id="head-acts"><details class="usage-drop" id="usage-drop">'
                               r'<summary class="btn quiet sm" id="usage-sum">.*</details><button class="btn quiet sm" type="button" id="read-again"')
        self.assertIn('<div class="fpick-menu ustrip" id="usage-menu" role="group" aria-label="Usage">', head)
        self.assertEqual((out["R"]["gets"], out["gets"]), (1, ["/api/usage/strip", "/api/usage/strip"]))
        self.assertIn("Providers in Settings", out["R"]["menu"])

    def test_a_malformed_usage_answer_is_unknown_with_its_reason(self):
        """Lead review of 8f483c6: a 200 without rows ({} from getJSON) left "Reading usage…" and no state."""
        for answer in ("{}", "{ rows: null }", "{ rows: [{ state: 'ok' }], nosource: [] }"):
            with self.subTest(answer=answer):
                out = self.run_again(f"ANSWER = {answer};\nSHELL_AGAIN\nloaded(); await flush();"
                                     " R.menu = ELS['usage-menu'].html; R.state = ELS['usage-sum'].dataset.state;")
                self.assertIn("Not read: ", out["R"]["menu"])
                self.assertNotIn("Reading usage", out["R"]["menu"])
                self.assertEqual(out["R"]["state"], "unknown")

    def test_read_again_reads_usage_again(self):
        """Lead review of 8f483c6: Read again redrew the page but left the Usage summary at its load-time state."""
        out = self.run_again("""window.PAGE_AGAIN = { run() {} };
SHELL_AGAIN
loaded(); await flush(); R.before = OUT.gets.length; click(); await flush(); R.after = OUT.gets.length;""")
        self.assertEqual((out["R"]["before"], out["R"]["after"]), (1, 2))
        self.assertEqual(out["gets"], ["/api/usage/strip", "/api/usage/strip"])

    def test_a_page_without_read_again_still_gets_the_usage_dropdown(self):
        """Settings has no Read again (AGAIN_ALLOWED in test_v2_registry); the dropdown is on every page all the same."""
        out = self.run_again("SHELL_AGAIN\nloaded(); R.head = HEAD.html;")
        self.assertIn('id="usage-drop"', out["R"]["head"])
        self.assertNotIn('id="read-again"', out["R"]["head"])
        slot = self.run_again("window.PAGE_AGAIN = { run() {} };\nSHELL_AGAIN\nloaded(); R.slot = SLOT.html;", slot=True)
        self.assertIn('id="usage-drop"', slot["R"]["slot"])

    def test_service_status_sits_beside_usage_only_while_a_service_is_down(self):
        """pack sd:9656: a Service status dropdown beside Usage, hidden while every watched service is ok, unknown
        or not read; shown, with its worst state, while one is degraded or out. A later read that finds none hides it."""
        out = self.run_again("""window.PAGE_AGAIN = { run() {} };
ANSWER = { rows: [{ id: 'usage:codex', label: 'codex', state: 'ok', windows: [], service: null }], nosource: [], down: [] };
SHELL_AGAIN
loaded(); await flush(); R.head = HEAD.html; const s = ELS['status-drop']; R.quiet = s.hidden;
ANSWER = { rows: [], nosource: [], down: [
  { name: 'openai', status: 'outage', state: 'warning', title: 'API errors', url: 'https://status.example.test/i/9', lasted: '1h' },
  { name: 'github', status: 'degraded', state: 'caution', title: '', url: 'https://status.example.test', lasted: '' }] };
click(); await flush(); R.loud = s.hidden; R.state = ELS['status-sum'].dataset.state; R.menu = ELS['status-menu'].html;
s.open = true; ANSWER = 'not read'; click(); await flush(); R.failed = [s.hidden, s.open];""")
        head = out["R"]["head"]
        self.assertRegex(head, r'id="usage-drop">.*</details><details class="usage-drop" id="status-drop" hidden>'
                               r'<summary class="btn quiet sm" id="status-sum">.*<span>Service status</span>')
        self.assertLess(head.index('id="status-drop"'), head.index('id="read-again"'))
        self.assertEqual((out["R"]["quiet"], out["R"]["loud"], out["R"]["state"]), (True, False, "warning"))
        menu = out["R"]["menu"]
        self.assertIn('href="https://status.example.test/i/9"', menu)
        self.assertIn("openai outage: API errors", menu)
        self.assertIn("for 1h", menu)
        self.assertIn("github degraded", menu)
        self.assertIn('href="/machines#view=status"', menu)
        self.assertEqual(out["R"]["failed"], [True, False])

    def test_the_usage_menus_link_to_machines_only_where_that_page_is(self):
        """sd:16361: Machines is a built-in plugin. Off, a service's flag with no address of its own is text, and Service
        status has no link to Services."""
        body = """window.PAGE_AGAIN = { run() {} }; PAGES_LINE
const down = { name: 'openai', status: 'not read', state: 'unknown', title: '', url: '', lasted: '' };
ANSWER = { rows: [{ id: 'usage:codex', label: 'codex', state: 'ok', windows: [], service: down }], nosource: [], down: [down] };
SHELL_AGAIN
loaded(); await flush(); R.usage = ELS['usage-menu'].html; R.status = ELS['status-menu'].html;"""
        there = self.run_again(body.replace("PAGES_LINE", "window.SHELL_PAGES = { Machines: '/machines' };"))["R"]
        self.assertIn('<a class="flag" href="/machines#view=status">', there["usage"])
        self.assertIn('<a href="/machines#view=status">Services in Machines</a>', there["status"])
        off = self.run_again(body.replace("PAGES_LINE", "window.SHELL_PAGES = { Today: '/today' };"))["R"]
        self.assertIn("openai not read", off["usage"])
        self.assertIn("openai not read", off["status"])
        self.assertNotIn("/machines", off["usage"] + off["status"])

    def test_a_run_that_fails_says_so_and_ends_busy(self):
        out = self.run_again("""window.PAGE_AGAIN = { run: () => Promise.reject(new Error('no answer')) };
SHELL_AGAIN
loaded(); click(); await flush(); R.busy = BTN.attrs['aria-busy'] || null;""")
        self.assertEqual((out["toasts"], out["R"]["busy"]), (["Not read again: no answer"], None))


# Pack sd:6019: the palette's why search, a path or a rule's text to the items whose pages say why.
WHY = re.search(r"^  // why:start\n(.*?)^  // why:end$", SHELL_JS, re.S | re.M)


class TheWhySearch(unittest.TestCase):
    """The palette reads /api/why for what is typed and lists each item as an option that opens its page."""

    DOC = {"query": "dashboard/page.py", "kind": "path", "uncited": ["pack/CLAUDE.md:4"],
           "errors": ["git log in system failed: fatal: bad object"],
           "items": [{"item": 42, "title": "Queue <times>", "status": "done", "repo": "pack",
                      "why": "pack commit abc123: feat: first (#1)"},
                     {"item": 999, "title": None, "status": None, "repo": None, "why": "~/.claude/CLAUDE.md:1: rule"}]}

    def run_why(self, body, answer):
        self.assertIsNotNone(WHY, "shell.js has no why:start block, so the palette has no why search")
        return run_js("const itemHref = n => `/tasks?row=${n}`;\nANSWER = " + answer + ";\n" + WHY.group(1) + body)

    def test_each_item_is_an_option_that_opens_its_page_and_values_stay_text(self):
        out = self.run_why("Object.assign(WHY, await whyRead('dashboard/page.py')); R.group = String(whyGroup('dashboard/page.py'));"
                           " R.stale = String(whyGroup('dashboard/other.py')); R.gets = OUT.gets;",
                           f"(path) => [200, {json.dumps(self.DOC)}]")
        self.assertEqual(out["gets"], ["/api/why?q=dashboard%2Fpage.py"])
        group = out["group"]
        self.assertIn("Why · commits on this path", group)
        self.assertIn('data-why data-href="/tasks?row=42"', group)
        self.assertIn("#42 Queue &lt;times&gt;", group)
        self.assertIn("#999 not in this database", group)
        self.assertIn("▨ git log in system failed: fatal: bad object", group)
        self.assertIn("1 matching rule line cites no item", group)
        # A reply for other text draws nothing.
        self.assertEqual(out["stale"], "")

    def test_a_failed_read_says_so(self):
        out = self.run_why("Object.assign(WHY, await whyRead('some rule text')); R.group = String(whyGroup('some rule text'));",
                           "(path) => [500, { error: 'database locked' }]")
        self.assertIn("Why · not read: database locked", out["group"])


# The shell's relative-time words, as shell.js has them: observedAt and relText.
REL_JS = re.search(r"^  const observedAt = .*?^  }\n", SHELL_JS, re.S | re.M).group(0)


class TheRelativeTime(unittest.TestCase):
    """sd:11134: HOA phone's 'The order turns by one at' drew next week's turn as 'ago'. relText said 'ago' for any time
    without data-future, so a later time read as a past one. The words now follow the time's side of the reading time."""

    def words(self, *cases):
        script = ("var body = { dataset: { observed: '2026-11-29T12:00:00Z' } };\n" + REL_JS
                  + "function run() { return JSON.stringify(" + json.dumps(list(cases))
                  + ".map(c => relText(c[0], { future: c[1] }))); }\n")
        result = subprocess.run([OSASCRIPT, "-l", "JavaScript", "-e", script], capture_output=True, text=True, timeout=60, check=False)
        if result.returncode:
            raise AssertionError(result.stderr)
        return json.loads(result.stdout)

    def test_a_later_time_reads_in_and_an_earlier_one_ago_whatever_the_flag(self):
        self.assertEqual(self.words(["2026-12-06T12:00:00Z", False], ["2026-11-29T10:00:00Z", False],
                                    ["2026-11-29T14:00:00Z", True], ["2026-11-29T11:30:00Z", True],
                                    ["2026-11-29T12:00:20Z", False], ["not a time", False]),
                         ["in 7d", "2h ago", "in 2h", "30m ago", "just now", ""])


if __name__ == "__main__":
    unittest.main()
