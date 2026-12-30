"""Today reads /api/now through the shared reader (sd:2483).

What this slice promises: `today.js` reads its document through `shell.read`
(`read.js`, sd:2418) and draws its `needs` (sd:5921). Of two overlapping reads only the newest draws; a row a
read no longer lists runs no command; a failed read clears the rows and
retires their objects; a selection whose row is gone moves to the first row
the filter shows.

`today.js` runs under JavaScriptCore (osascript) against the Tasks stand-in
page and shell, with the real reader and the shell's own `reconcile`, and
with the document `now_screen.document` builds as its fetch answer.
"""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
import unittest
from html.parser import HTMLParser
from pathlib import Path

from sd_dashboard import now_screen, pack_library, queue_screen, v2
from support import NOW, ScreenCase
from test_now_screen import JobsBackend, fleet_document, repo
from test_today_needs import blocked, lane, work
from test_v2_commands import DRAWN  # type: ignore[import-not-found]
from test_v2_read import READ_SHELL
from test_v2_tasks import SHELL, STAND_IN
from test_v2_today import OSASCRIPT

V2 = Path(v2.__file__).resolve().parent
TODAY_JS = (V2 / "static" / "today.js").read_text(encoding="utf-8")
SNOOZE_JS = (V2 / "static" / "snooze.js").read_text(encoding="utf-8")
SHELL_JS = (V2 / "static" / "shell.js").read_text(encoding="utf-8")
MARKUP_JS = (V2 / "static" / "markup.js").read_text(encoding="utf-8")
COMMANDS_JS = (V2 / "static" / "commands.js").read_text(encoding="utf-8")
# pack sd:7271: a suggested Queue row's Details are the Tasks page's, so today.html loads task-details.js before today.js.
TASK_DETAILS_JS = (V2 / "static" / "task-details.js").read_text(encoding="utf-8")
# reconcile reads the walk's rule for a shown row (sd:5113), so the extract carries that line too.
RECONCILE = (re.search(r"^  const shownRow = .*$", SHELL_JS, re.M).group(0) + "\n"
             + re.search(r"^  function reconcile\(.*?^  }$", SHELL_JS, re.S | re.M).group(0))

# What today.js reads beyond the Tasks stand-in: the address it writes ?row= into, and the ledger's rows as elements that
# keep their hidden flag and aria-selected between calls. The shell's row is the address's, as shell.js reads it.
PAGE = r"""
function URL(h) { var i = h.indexOf('?'), m = new Map();
  (i < 0 ? '' : h.slice(i + 1)).split('&').filter(Boolean).forEach(p => { var kv = p.split('='); m.set(kv[0], decodeURIComponent(kv[1] || '')); });
  this.searchParams = { set: (k, v) => m.set(k, String(v)), delete: k => m.delete(k), get: k => m.has(k) ? m.get(k) : null };
  Object.defineProperty(this, 'search', { get: () => { var s = [...m].map(([k, v]) => k + '=' + encodeURIComponent(v)).join('&'); return s ? '?' + s : ''; } }); }
Object.defineProperty(location, 'href', { get: () => 'http://example.test/today' + location.search });
var history = { replaceState(a, b, u) { location.search = u.search; } };
var ROWS_EL = document.getElementById('rows'), ROW_CACHE = { html: null, els: [] };
ROWS_EL.querySelectorAll = () => {
  if (ROW_CACHE.html !== ROWS_EL.html) { ROW_CACHE.html = ROWS_EL.html;
    ROW_CACHE.els = [...(ROWS_EL.html || '').matchAll(/<tr data-id="([^"]*)" data-src="([^"]*)"/g)].map(m => { var e = El('tr'), attrs = {};
      e.dataset = { id: m[1], src: m[2] }; e.textContent = m[1]; e.getClientRects = () => e.hidden ? [] : [1]; e.closest = sel => sel === '[hidden]' && e.hidden ? e : null;
      e.setAttribute = (k, v) => { attrs[k] = String(v); }; e.getAttribute = k => k in attrs ? attrs[k] : null; return e; }); }
  return ROW_CACHE.els; };
ROWS_EL.querySelector = () => ROWS_EL.querySelectorAll()[0] || null;
// The Running, Sessions and Gate lamps are links today.js fills in place: each holds a value.
['lamp-running', 'lamp-sessions', 'lamp-gate'].forEach(id => { const c = document.getElementById(id), v = El(id + '-val'); c.querySelector = () => v; c.val = v; });
// today.html holds <tbody id="queue"> inside the Queue's table, which the Flow and Stages views hide whole (operator 2026-12-24).
{ const table = document.getElementById('queue-table'); document.getElementById('queue').closest = sel => sel === 'table' ? table : null; }
"""
# The Area pick stays the shared stand-in's (test_v2_tasks.SHELL): Decisions reads it on this page.
SHELL_MORE = r"""
window.shell.row = () => new URLSearchParams(location.search).get('row');
OUT.shown = []; OUT.counts = {}; window.shell.view = Object.assign({}, window.shell.view, { show: id => { OUT.shown.push(id); return true; }, current: () => 'now', count: (id, n) => { OUT.counts[id] = n; } });
{ const commands = C;
""" + RECONCILE + """
  window.shell.reconcile = reconcile; }
const refresh = () => window.PAGE_COMMANDS.find(c => c.label === 'Read Today again').run();
const selected = () => ROWS_EL.querySelectorAll().filter(tr => tr.getAttribute('aria-selected') === 'true').map(tr => tr.dataset.id);
"""
# Every read waits until the test answers it: held[i](doc) answers the i-th read since the page started.
HELD = r"""
const held = [], copy = d => JSON.parse(JSON.stringify(d));
ANSWER = () => new Promise(ok => held.push(doc => ok(doc && doc.error ? [500, doc] : [200, doc])));
"""


class ReaderCase(ScreenCase):
    def setUp(self):
        super().setUp()
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        jobs = JobsBackend(root.name, jobs=[("nightly-sync", "failed", 7, None)])
        self.doc = now_screen.document(self.connection, now=NOW, jobs=jobs,
                                       fleet=lambda area: fleet_document(area, repos=[repo("pushy", ahead=1)]))
        self.assertEqual([row["id"] for row in self.doc["needs"]], ["job:nightly-sync:7", "ahead:pushy:1"])

    def run_page(self, body, search="", after="", before=""):
        script = (STAND_IN + MARKUP_JS + "\nconst mk = window.markup.html;\n" + SHELL + PAGE + SHELL_MORE + READ_SHELL
                  + f"\nconst DOC0 = {json.dumps(self.doc)};\nlocation.search = {json.dumps(search)};\n"
                  + "ANSWER = () => [200, DOC0];\n" + SNOOZE_JS + COMMANDS_JS + TASK_DETAILS_JS + before + TODAY_JS + after
                  + "\nvar R = {};\n(async () => { try {\n(DOC_LISTENERS.DOMContentLoaded || []).forEach(f => f());\nawait flush();\n"
                  + body + "\n} catch (e) { OUT.error = String(e) + ' ' + e.stack; } })();\n"
                  + "function run() { OUT.R = R; return JSON.stringify(OUT); }\n")
        result = subprocess.run([OSASCRIPT, "-l", "JavaScript", "-e", script],
                                capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        out = json.loads(result.stdout)
        self.assertIsNone(out["error"])
        return out


class TheReader(ReaderCase):
    def test_the_first_read_draws_the_rows_and_selects_the_first(self):
        """A guard: the page as it was, through the reader."""
        out = self.run_page("R.rows = ELS.rows.html; R.sel = selected(); R.row = location.search;")
        self.assertEqual(out["gets"], ["/api/now"])
        self.assertIn("nightly-sync", out["R"]["rows"])
        self.assertEqual(out["R"]["sel"], ["job:nightly-sync:7"])
        self.assertEqual(out["R"]["row"], "?row=job%3Anightly-sync%3A7")

    def test_only_the_newest_read_draws(self):
        out = self.run_page(HELD + """const gone = copy(DOC0); gone.needs = gone.needs.filter(r => r.kind !== 'job');
refresh(); await flush(); refresh(); await flush();
held[1](gone); await flush(); held[0](copy(DOC0)); await flush();
R.rows = ELS.rows.html; R.type = C.get('job:nightly-sync:7').type;""")
        self.assertNotIn("nightly-sync", out["R"]["rows"], "an older read answered last and drew over the newest")
        self.assertEqual(out["R"]["type"], "not listed")

    def test_a_row_the_read_no_longer_lists_runs_no_command(self):
        out = self.run_page("""DOC0.needs = DOC0.needs.filter(r => r.kind !== 'job'); refresh(); await flush();
R.obj = [C.get('job:nightly-sync:7').type, C.get('job:nightly-sync:7').label]; R.kept = C.get('ahead:pushy:1').type;""")
        self.assertEqual(out["R"]["obj"], ["not listed", "nightly-sync failed with exit 7 (no longer listed)"])
        self.assertEqual(out["R"]["kept"], "repo")

    def test_the_loading_line_names_the_today_rows_in_lower_case(self):
        """sd:9314: the loading line read 'Reading The Today rows'."""
        out = self.run_page("")
        self.assertEqual(out["states"][0]["text"], "Reading the Today rows. Rows appear when the read finishes.")

    def test_a_failed_read_clears_the_rows_and_retires_their_objects(self):
        out = self.run_page("""ANSWER = () => [500, { error: 'fleet collection was stopped at its budget' }]; refresh(); await flush();
R.rows = ELS.rows.html; R.sub = ELS.subhead.textContent; R.type = C.get('job:nightly-sync:7').type; R.row = location.search;""")
        self.assertEqual(out["states"][-1:], [{"kind": "error", "source": "/api/now",
                                               "text": "The Today rows were not read: fleet collection was stopped at its budget. Reload retries it."}])
        self.assertNotIn("nightly-sync", out["R"]["rows"])
        self.assertIn("Needs you could not be read: fleet collection was stopped at its budget", out["R"]["rows"])
        self.assertEqual(out["R"]["type"], "not listed")
        self.assertEqual(out["R"]["row"], "")
        self.assertEqual(out["attention"][-1], {"state": "unknown", "n": 0, "what": "rows"})

    def test_a_selection_whose_row_is_gone_moves_to_the_first_row(self):
        """A guard: shell.reconcile did this before the reader; the reader keeps it."""
        out = self.run_page("""DOC0.needs = DOC0.needs.filter(r => r.kind !== 'job'); refresh(); await flush();
R.sel = selected(); R.details = ELS.details.html;""", search="?row=job%3Anightly-sync%3A7")
        self.assertEqual(out["R"]["sel"], ["ahead:pushy:1"])
        self.assertIn("pushy", out["R"]["details"])

    def test_the_page_reads_through_the_shared_reader(self):
        self.assertIn("shell.read(", TODAY_JS)
        self.assertNotIn("fetch('/api/now'", TODAY_JS)

    # sd:3525 (review 2026-10-12, A2 F14): the shell owns j / k and Esc through PAGE_LIST, so a g-chord and the keys sheet
    # read the same on Today as on every other page. The page binds neither key itself.
    KEY = ("ROWS_EL.querySelectorAll().forEach(tr => { tr.scrollIntoView = () => {}; });\n"
           "const key = k => document.dispatchEvent({ type: 'keydown', key: k, target: El('main'), preventDefault() {} });\n")

    def test_the_shell_walks_the_rows_through_page_list_and_the_page_binds_no_j(self):
        out = self.run_page(self.KEY + """key('j'); R.afterJ = selected();
const L = window.PAGE_LIST, rows = [...L.rows()]; L.select(rows[1].dataset.id, rows[1]); R.sel = selected(); R.row = location.search;""")
        self.assertEqual(out["R"]["afterJ"], ["job:nightly-sync:7"], "today.js moved the row on j itself; the shell owns j")
        self.assertEqual(out["R"]["sel"], ["ahead:pushy:1"])
        self.assertEqual(out["R"]["row"], "?row=ahead%3Apushy%3A1")
        self.assertNotRegex(TODAY_JS, r"e\.key === '[jk]'")

    def test_esc_through_page_list_clears_the_source_filter_once(self):
        out = self.run_page(self.KEY + """const cell = { id: 'jobs-cell', dataset: { src: 'jobs' } };
ELS.annunciator.listeners.click[0]({ target: { closest: s => s === 'button.cell' ? cell : null } });
const ids = () => ROWS_EL.querySelectorAll().map(tr => tr.dataset.id);
R.shown = ids(); key('Escape'); R.afterEsc = ids();
R.cleared = window.PAGE_LIST.clear(); R.all = ids(); R.again = window.PAGE_LIST.clear();""")
        self.assertEqual(out["R"]["shown"], ["job:nightly-sync:7"])
        self.assertEqual(out["R"]["afterEsc"], ["job:nightly-sync:7"], "today.js cleared the filter on Esc itself; the shell sends Esc to PAGE_LIST.clear")
        self.assertEqual((out["R"]["cleared"], out["R"]["all"], out["R"]["again"]),
                         (True, ["job:nightly-sync:7", "ahead:pushy:1"], False))


class TheDecisionQueues(ReaderCase):
    def test_the_queues_line_links_each_queue_to_its_home(self):
        """sd:8013: the one Needs you line names each queue's count as a link to the page that decides it."""
        self.doc["needs"].append({"id": "triage", "kind": "triage", "rank": 4, "band": "queued", "lamp": "",
                                  "source": "queues", "what": "3 waiting on a decision", "detail": "Blog Ideas 2 · Tips 1",
                                  "links": [{"label": "Blog Ideas", "n": 2, "href": "/writing#ideas"},
                                            {"label": "Tips", "n": 1, "href": "/writing#tips"}]})
        out = self.run_page("R.rows = ELS.rows.html;")
        line = out["R"]["rows"].split('<tr data-id="triage"')[1].split("</tr>")[0]
        self.assertIn("3 waiting on a decision", line)
        self.assertIn('<a href="/writing#ideas">Blog Ideas 2</a> · <a href="/writing#tips">Tips 1</a>', line)


class TheList(ReaderCase):
    """sd:5921: one ranked list and no tabs; a group row opens to its first five members, then the rest; a lamp or an
    intent keeps only its rows; ?row= on a member opens its group."""

    def setUp(self):
        super().setUp()
        late = [work(n, due="2026-08-01", recurring=True) for n in range(1, 8)]
        self.doc["needs"] = now_screen.needs(self.doc["needs"], work=late, live=set(), today=NOW[:10], lanes=[], briefs=[])

    IDS = "const ids = () => ROWS_EL.querySelectorAll().map(tr => tr.dataset.id);\n"
    CLICK = ("const click = (el, attr, v) => ELS[el].listeners.click[0]({ target: { closest: s => s === `[data-${attr}]`"
             " ? { dataset: { [attr]: v } } : null } });\n")

    def test_today_sections_are_rail_views_and_a_lamp_shows_needs_you(self):
        """Pack sd:7084: Today's sections are views, each a view-<id> panel; a lamp filters Needs you, so it shows that
        view. Pack sd:7218: what runs now comes second. Pack sd:7234: Queue folds Queues and In motion in and keeps q."""
        page = (V2 / "today.html").read_text(encoding="utf-8")
        views = re.findall(r"\{ id: '([a-z]+)', label: '([^']+)', key: '([a-z])'", TODAY_JS)
        self.assertEqual(views, [("needs", "Needs you", "n"), ("queue", "Queue", "q"), ("digest", "Since yesterday", "y"),
                                 ("timeline", "Timeline", "t")])
        for view, _, _ in views:
            self.assertIn(f'id="view-{view}"', page)
        self.assertIn('href="#view=queue" id="lamp-running"', page)
        self.assertIn('href="#view=queue" id="lamp-sessions"', page)
        self.assertIn('href="#view=queue" id="lamp-gate"', page)
        self.assertIn("if (srcFilter) window.shell.view.show('needs');", TODAY_JS)
        self.assertNotIn("todayCount", TODAY_JS)

    def test_a_group_row_opens_to_its_first_five_members_then_the_rest(self):
        out = self.run_page(self.IDS + self.CLICK + """R.closed = ids();
click('rows', 'toggle', 'group:late'); R.open = ids(); R.html = ELS.rows.html;
click('rows', 'more', 'group:late'); R.full = ids();""")
        self.assertEqual(out["R"]["closed"], ["job:nightly-sync:7", "group:late", "ahead:pushy:1"])
        self.assertEqual(len(out["R"]["open"]), 3 + now_screen.GROUP_SHOWN)
        self.assertIn(">2 more</button>", out["R"]["html"])
        self.assertIn('class="member" data-in="group:late"', out["R"]["html"])
        self.assertEqual(sorted(i for i in out["R"]["full"] if i.startswith("item:")), [f"item:{n}" for n in range(1, 8)])

    def test_a_lamp_and_an_intent_keep_only_their_rows(self):
        out = self.run_page(self.IDS + self.CLICK + """const cell = { id: 'repos-cell', dataset: { src: 'repos' } };
ELS.annunciator.listeners.click[0]({ target: { closest: s => s === 'button.cell' ? cell : null } }); R.lamp = ids();
window.PAGE_LIST.clear(); click('intents', 'intent', 'fix'); R.fix = ids(); R.chips = ELS.intents.html; R.said = ELS.filtered.textContent;""")
        self.assertEqual(out["R"]["lamp"], ["ahead:pushy:1"])
        self.assertEqual(out["R"]["fix"], ["job:nightly-sync:7"])
        self.assertIn('data-intent="fix" aria-pressed="true">Fix <b>1</b>', out["R"]["chips"])
        self.assertEqual(out["R"]["said"], "1 of 3 shown · fix. Esc clears.")

    def test_a_member_in_the_address_opens_its_group_and_is_selected(self):
        out = self.run_page(self.IDS + "R.ids = ids(); R.sel = selected();", search="?row=item%3A7")
        self.assertIn("item:7", out["R"]["ids"])
        self.assertEqual(out["R"]["sel"], ["item:7"])


class TheCleanUp(ReaderCase):
    """sd:9759: Needs you's Clean up runs the nightly sweep's line; it asks first, then posts needs.sweep, nothing else."""

    def test_the_button_names_the_command_and_it_asks_first_then_posts_the_sweep(self):
        html = (V2 / "today.html").read_text(encoding="utf-8")
        self.assertIn('data-cmd="needs.sweep" data-obj="needs">Clean up</button>', html)
        out = self.run_page(TheConfirms.DECLINE + """const c = cmd('needs.sweep'), o = C.get('needs');
R.on = [c.on, o.type, c.risk, c.cli(o)]; decline(c, o); await flush(); R.asked = OUT.confirms.slice();
c.run(o); await flush();""")
        self.assertEqual(out["R"]["on"], ["needs list", "needs list", "confirm", "sd reports sweep"])
        self.assertEqual(out["R"]["asked"], ["needs.sweep"])
        self.assertEqual([(path, body) for path, body, _ in out["posts"]], [("/api/actions/run", {"action": "needs.sweep"})])


class TheConfirms(ReaderCase):
    """sd:5921 review: a Today act that moves state asks first where its home page does. Approve grants a manual repo's
    merge, so it asks as Queue's does; a group act on more members than the shell's bulk limit asks as a bulk act does.
    Retry runs at once, as on Queue. `decline` is the shell's run with the confirm answered Cancel."""

    ENTRY = "lane:system:5780:" + "a" * 12

    def setUp(self):
        super().setUp()
        late = [work(n, due="2026-08-01", recurring=True) for n in range(1, 32)]
        briefs = [{"id": f"b{n}", "subj": f"Brief {n}", "src": "hoa", "words": 90, "day": NOW[:10], "seen": "x"} for n in (1, 2)]
        self.needs = lambda *rows: now_screen.needs(self.base, work=late, live=set(), today=NOW[:10], briefs=briefs,
                                                    lanes=[{**lane(rows=rows), "runner_merge": "manual"}])
        self.base = self.doc["needs"]
        self.doc["needs"] = self.needs(blocked(5780))

    DECLINE = """const cmd = id => REG.find(c => c.id === id);
function decline(c, o) {
  const off = c.when ? c.when(o) : true; if (off !== true) { OUT.toasts.push({ msg: 'off: ' + off }); return; }
  if (c.risk === 'confirm' || c.fields || asksFirst(c, o)) { OUT.confirms.push(c.id); return; }
  c.run(o);
}
"""

    def test_open_in_queue_opens_the_lane_by_its_repository_key(self):
        # sd:9258 round 2: it opened the folder name made from the checkout path, not the key Queue groups by.
        out = self.run_page(self.DECLINE + f"R.key = C.get('{self.ENTRY}').repoKey;")
        self.assertEqual(out["R"]["key"], "~/repos/system")

    def test_approve_asks_first_and_posts_nothing_until_it_is_confirmed(self):
        out = self.run_page(self.DECLINE + f"""const o = C.get('{self.ENTRY}');
decline(cmd('today.lane.approve'), o); await flush(); R.said = (cmd('today.lane.approve').consequence || (() => null))(o);""")
        self.assertEqual([(path, body["action"]) for path, body, _ in out["posts"]], [])
        self.assertEqual(out["confirms"], ["today.lane.approve"])
        self.assertEqual(out["R"]["said"], "The entry is queued again at head aaaaaaaaaaaa, and the runner may merge it to"
                                           " the default branch. A merge is not taken back.")

    def test_an_entry_held_at_the_merge_names_the_head_it_merges(self):
        """sd:15387: the details and Approve named the queued head, not the pull request's, which the retry merges."""
        held = {**blocked(5780, step="merge"), "head": "e" * 12}
        self.doc["needs"] = self.needs(held)
        entry = f"lane:system:5780:{held['head']}"
        out = self.run_page(self.DECLINE + f"""const o = C.get('{entry}'), c = cmd('today.lane.approve');
ROWS_EL.listeners.click[0]({{ target: {{ closest: s => s === 'tr[data-id]' ? {{ dataset: {{ id: '{entry}' }} }} : null }} }});
R.details = ELS.details.html; R.said = c.consequence(o); R.cli = c.cli(o);""")
        self.assertIn(f"<dt>Head</dt><dd>{held['head']}</dd>", out["R"]["details"])
        self.assertIn(f"queued again at head {held['head']},", out["R"]["said"])
        self.assertIn(f"--expected-head {held['expected_head']} ", out["R"]["cli"])

    def test_retry_runs_at_once_as_on_queue(self):
        out = self.run_page(self.DECLINE + f"decline(cmd('today.lane.retry'), C.get('{self.ENTRY}')); await flush();")
        self.assertEqual(out["confirms"], [])
        self.assertEqual([(path, body["action"]) for path, body, _ in out["posts"]], [("/api/queue/move", "retry")])

    def test_a_tripped_entry_offers_release_and_no_retry(self):
        """sd:14254: Needs you lists a tripped lane entry; the lane holds it until a split or Release, so Release
        is its act and Retry and Approve are off. A blocked entry takes no Release."""
        hold = "held by the lane circuit breaker at round 6"
        for tripped, release in ((hold, True), (None, False)):
            with self.subTest(tripped=tripped):
                self.doc["needs"] = self.needs({**blocked(5780), **({"state": "tripped", "tripped": tripped} if tripped else {})})
                out = self.run_page(self.DECLINE + f"""const o = C.get('{self.ENTRY}');
R.release = cmd('today.lane.release').when(o) === true; R.retry = cmd('today.lane.retry').when(o) === true;
if (R.release) {{ decline(cmd('today.lane.release'), o); await flush(); }}""")
                self.assertEqual((out["R"]["release"], out["R"]["retry"]), (release, not release))
                self.assertEqual([body["action"] for _, body, _ in out["posts"]], ["release"] if release else [])
                for _, body, _ in out["posts"]:
                    # sd:14779 ruling 1: the server admits head only for retry and approve; a 400 failed every press.
                    queue_screen.move(body)

    def test_retry_on_a_review_blocked_entry_asks_first_until_its_review_holds_dispositions(self):
        """sd:9966 lane review: the page cannot tell whether the default branch moved, so Retry and Approve stay
        on; Retry asks first while the review holds no dispositions, which `lane retry` would reuse."""
        failure = {"code": "review_blocking", "retryable": False}
        for held, ask in ((False, True), (True, False), (None, False)):
            with self.subTest(held=held):
                self.doc["needs"] = self.needs({**blocked(5780), "failure": failure, "held": held})
                out = self.run_page(self.DECLINE + f"""const o = C.get('{self.ENTRY}');
R.retry = cmd('today.lane.retry').when(o); R.approve = cmd('today.lane.approve').when(o);
R.ask = cmd('today.lane.retry').askFirst(o);""")
                self.assertEqual((out["R"]["retry"], out["R"]["approve"], out["R"]["ask"]), (True, True, ask))

    def test_retry_at_a_head_no_commit_moved_asks_first_and_names_the_lanes_next_action(self):
        """pack sd:8584: Retry on Needs you repeated a code failure silently, as Queue's did; it asks there too."""
        failure = {"code": "merge_conflict", "retryable": False,
                   "next_action": "Run git merge origin/main, resolve the conflict, commit, then run prepare again."}
        self.doc["needs"] = self.needs({**blocked(5780), "unchanged": True, "failure": failure})
        out = self.run_page(self.DECLINE + f"""const o = C.get('{self.ENTRY}');
decline(cmd('today.lane.retry'), o); await flush(); R.said = cmd('today.lane.retry').consequence(o);""")
        self.assertEqual((out["confirms"], out["posts"]), (["today.lane.retry"], []))
        self.assertEqual(out["R"]["said"], "No commit moved the head since this failure, so Retry repeats it unless the failure"
                                           " was transient. The lane marks merge_conflict as not retryable. The lane says next:"
                                           f" {failure['next_action']}")

    STALE = "The queue changed since the page read it. Read it again, then retry."

    def test_a_stale_retry_reads_today_again_and_says_so_until_the_next_press(self):
        # pack sd:7315: a 409 left only a passing toast, and the row looked the same. Today reads again, then a lasting
        # line above the list says the queue changed and that a press acts on the fresh read; it retries nothing itself.
        # The next press clears the line, and one that lands leaves it hidden.
        out = self.run_page(self.DECLINE + f"""let answer = [409, {{ error: {json.dumps(self.STALE)}, reload: true }}];
ANSWER = (path, body) => path === '/api/queue/move' ? answer : [200, DOC0];
const said = () => [ELS['needs-said'].hidden, ELS['needs-said'].textContent];
shellRun(cmd('today.lane.retry'), C.get('{self.ENTRY}')); await flush(); await flush();
R.stale = said(); R.gets = OUT.gets.slice(); R.toast = OUT.toasts[OUT.toasts.length - 1].msg;
answer = [200, {{ ok: true }}]; shellRun(cmd('today.lane.retry'), C.get('{self.ENTRY}')); await flush(); await flush();
R.landed = said();""")
        self.assertEqual([body["action"] for _, body, _ in out["posts"]], ["retry", "retry"], "nothing retries by itself")
        self.assertEqual(out["R"]["gets"], ["/api/now", "/api/now"])
        hidden, text = out["R"]["stale"]
        self.assertFalse(hidden)
        self.assertRegex(text, r"^system: sd:5780 not queued again: The queue changed since the page read it\. "
                               r"Read again at \d\d:\d\d; a press now acts on that read\.$")
        self.assertIn("Read again at", out["R"]["toast"])
        self.assertTrue(out["R"]["landed"][0], "a press that lands hides the line")

    def test_a_stale_retry_whose_read_again_failed_claims_no_fresh_read(self):
        out = self.run_page(self.DECLINE + f"""ANSWER = (path, body) => path === '/api/queue/move' ? [409, {{ error: {json.dumps(self.STALE)}, reload: true }}]
  : OUT.gets.length > 1 ? [500, {{ error: 'fleet collection was stopped' }}] : [200, DOC0];
shellRun(cmd('today.lane.retry'), C.get('{self.ENTRY}')); await flush(); await flush();
R.said = ELS['needs-said'].textContent;""")
        self.assertEqual(out["gets"], ["/api/now", "/api/now"])
        self.assertEqual(out["R"]["said"], "system: sd:5780 not queued again: The queue changed since the page read it."
                                           " It was not read again: Read again tries it.")

    def test_a_stale_retry_whose_today_read_left_its_lane_out_claims_no_fresh_read(self):
        # Review of pack sd:7315: Today was read again, but not this repo's lane; the line claims no fresh read.
        for name, part in (("lane dark", {"sources": {**self.doc["sources"], "lane": "lane collector failed"}}),
                           ("lane partial", {"lane": {**self.doc["lane"], "unread_paths": ["/repos/system"]}})):
            with self.subTest(name):
                out = self.run_page(self.DECLINE + f"""const DOC1 = {{ ...DOC0, ...{json.dumps(part)} }};
ANSWER = (path, body) => path === '/api/queue/move' ? [409, {{ error: {json.dumps(self.STALE)}, reload: true }}]
  : OUT.gets.length > 1 ? [200, DOC1] : [200, DOC0];
shellRun(cmd('today.lane.retry'), C.get('{self.ENTRY}')); await flush(); await flush();
R.said = ELS['needs-said'].textContent;""")
                self.assertEqual(out["gets"], ["/api/now", "/api/now"])
                self.assertEqual(out["R"]["said"], "system: sd:5780 not queued again: The queue changed since the page read it."
                                                   " It was not read again: Read again tries it.")

    def test_a_retry_with_no_answer_says_its_outcome_is_not_known(self):
        out = self.run_page(self.DECLINE + f"""ANSWER = (path, body) => path === '/api/queue/move' ? [502, {{ error: 'sd-ship lane gave no answer.' }}] : [200, DOC0];
shellRun(cmd('today.lane.retry'), C.get('{self.ENTRY}')); await flush(); await flush();
R.said = [ELS['needs-said'].hidden, ELS['needs-said'].textContent];""")
        self.assertEqual(out["R"]["said"], [False, "system: not known whether sd:5780 was queued again: sd-ship lane gave no"
                                                   " answer. The lane was read again; check sd:5780 there before you act again."])

    def test_a_group_act_past_the_bulk_limit_asks_first_and_a_small_one_runs(self):
        out = self.run_page(self.DECLINE + """decline(cmd('today.group.snooze'), C.get('group:late'));
await flush();
R.said = (cmd('today.group.snooze').consequence || (() => null))(C.get('group:late'));""")
        self.assertEqual(out["confirms"], ["today.group.snooze"])
        self.assertEqual(out["posts"], [])
        self.assertEqual(out["R"]["said"], "Writes 31 snoozes, one per member; each member comes back on its own after a week"
                                           " or by Unsnooze.")


class TheTrack(ReaderCase):
    """sd:5921: the day track draws one mark per entry of the document's `track`, the same marks as a table, and the key;
    a day with no mark is one line, never an empty axis; a track that was not read says so."""

    TRACK = {"since": "2026-09-05T12:00:00Z", "until": NOW, "key": {"landed": 2, "landing": 1, "due_week": 17, "blocked": 27},
             "landed": [{"at": "2026-09-06T10:00:00Z", "id": "item:7", "item": 7, "what": "sd:7 Seven"},
                        {"at": "2026-09-06T11:00:00Z", "id": "item:8", "item": 8, "what": "sd:8 <b>Eight</b>"}],
             "jobs": [{"at": "2026-09-06T09:00:00Z", "id": "job:nightly-sync:7", "what": "nightly-sync failed with exit 7"}],
             "briefs": [], "live": [{"at": "2026-09-06T11:30:00Z", "id": "session:9:0", "item": 9, "what": "sd:9 worktree"}]}
    DRAWN = "R.plot = ELS['track-plot'].html; R.rows = ELS['track-rows'].html; R.key = ELS.flowkey.html; R.table = ELS['track-table'].hidden;"

    def test_each_entry_is_one_mark_and_one_table_row(self):
        self.doc["track"] = self.TRACK
        out = self.run_page(self.DRAWN)
        plot = out["R"]["plot"]
        self.assertEqual((plot.count('<line class="land"'), plot.count('<rect class="fail"'), plot.count('<circle class="brief"'),
                          plot.count('<rect class="sess"')), (2, 1, 0, 1))
        self.assertIn('aria-label="Last 24 hours: 2 landed, 1 job failed, 0 briefs filed, 1 session live"', plot)
        # sd:6714: each mark names the row a click selects.
        self.assertIn('<a href="?row=job%3Anightly-sync%3A7" data-id="job:nightly-sync:7">', plot)
        self.assertIn("sd:8 &lt;b&gt;Eight&lt;/b&gt;", out["R"]["rows"])
        self.assertEqual(out["R"]["rows"].count("<tr data-id="), 4)
        self.assertIn('status=blocked&amp;realm=all">Blocked</a></li><li><b>27</b>', out["R"]["key"])
        self.assertFalse(out["R"]["table"])

    def test_each_key_link_filters_tasks_on_values_tasks_accepts(self):
        """sd:5934: Landed 24h linked status=merged,delivered, which no task has, so Tasks listed none. Each key link names
        only statuses `workflow.TASK_STATUSES` holds and age buckets `reads.age_histogram` keys, and Landed keeps 24 h."""
        from urllib.parse import parse_qs, urlsplit

        from sd_db import reads, workflow

        self.doc["track"] = self.TRACK
        key = self.run_page(self.DRAWN)["R"]["key"].replace("&amp;", "&")
        links = dict((label, href) for href, label in re.findall(r'<a href="([^"]+)">([^<]+)</a>', key))
        ages = {bucket.key for bucket in reads.age_histogram([], now=NOW)}
        for label, href in links.items():
            if not href.startswith("/tasks"):
                continue
            query = parse_qs(urlsplit(href).query)
            with self.subTest(label=label):
                self.assertLessEqual(set(",".join(query.get("status", [])).split(",")) - {""}, set(workflow.TASK_STATUSES))
                self.assertLessEqual(set(",".join(query.get("age", [])).split(",")) - {""}, ages)
        landed = parse_qs(urlsplit(links["Landed 24h"]).query)
        self.assertEqual((landed["status"], landed["age"], landed["realm"]), (["done"], ["0"], ["all"]))

    def test_a_brief_mark_is_solid_with_a_24_unit_hit_area(self):
        """sd:6232: the brief mark was a hollow ring, 3.5 units, and only the ring took the pointer. It is a solid dot now,
        a shape no other lane uses, inside a clear 24 x 24 square in the same link that takes the press; at the track's
        900-unit width that square is 24 px. The square sits between the Jobs (36-44) and Live (72-75) lanes."""
        self.doc["track"] = {**self.TRACK, "briefs": [{"at": "2026-09-06T08:00:00Z", "id": "brief:3", "what": "brief 3 filed"}]}
        plot = self.run_page(self.DRAWN)["R"]["plot"]
        link = re.search(r'<a href="\?row=brief%3A3" data-id="brief:3">(.*?)</a>', plot, re.S).group(1)
        hit = re.search(r'<rect class="hit" x="([\d.]+)" y="(\d+)" width="(\d+)" height="(\d+)">', link)
        dot = re.search(r'<circle class="brief" cx="([\d.]+)" cy="(\d+)" r="([\d.]+)"', link)
        self.assertIsNotNone(hit, link)
        self.assertIsNotNone(dot, link)
        self.assertEqual((int(hit[3]), int(hit[4])), (24, 24))
        self.assertAlmostEqual(float(hit[1]) + 12, float(dot[1]), places=1)
        self.assertEqual(int(hit[2]) + 12, int(dot[2]))
        self.assertTrue(44 < int(hit[2]) and int(hit[2]) + 24 < 72, "the hit square overlaps another lane")
        self.assertGreaterEqual(float(dot[3]), 4)
        css = (V2 / "static" / "today.css").read_text(encoding="utf-8")
        brief = re.search(r"^\.daytrack \.brief \{([^}]*)\}", css, re.M).group(1)
        self.assertRegex(brief, r"fill: var\(--color-[a-z0-9-]+\)")
        self.assertIn("pointer-events: none", brief)
        self.assertRegex(css, r"(?m)^\.daytrack \.hit \{ fill: transparent; \}")

    def test_a_day_with_no_mark_is_one_line_not_an_empty_axis(self):
        self.doc["track"] = {**self.TRACK, "landed": [], "jobs": [], "live": [], "key": {**self.TRACK["key"], "landed": 0}}
        out = self.run_page(self.DRAWN)
        self.assertIn("Nothing landed, failed, was filed or ran in the last 24 hours.", out["R"]["plot"])
        self.assertNotIn("<svg", out["R"]["plot"])
        self.assertTrue(out["R"]["table"])

    def test_a_track_that_was_not_read_says_so(self):
        self.doc["track"] = {"error": "database is locked"}
        out = self.run_page(self.DRAWN)
        self.assertIn("The day track was not read: database is locked.", out["R"]["plot"])
        self.assertEqual((out["R"]["key"], out["R"]["table"]), ("", True))


class TheTimeline(ReaderCase):
    """pack sd:7681: the Timeline is one chart on one time axis: Today's Landed, Jobs, Briefs and Live lanes, then one
    lane per Activity kind, read from /api/activity?range=7d when the view first shows. The 24h / 7d tiles drive the
    whole view: its axis, its marks and its table."""

    TRACK = {"since": "2026-08-30T12:00:00Z", "day": "2026-09-05T12:00:00Z", "until": NOW,
             "key": {"landed": 1, "landing": 0, "due_week": 0, "blocked": 0},
             "landed": [{"at": "2026-09-03T10:00:00Z", "id": "item:6", "item": 6, "what": "sd:6 Three days ago"},
                        {"at": "2026-09-06T10:00:00Z", "id": "item:7", "item": 7, "what": "sd:7 Seven"}],
             "jobs": [], "briefs": [], "live": []}
    ACTIVITY = {"read": NOW, "from": "2026-08-30T12:00:00Z", "to": NOW, "kinds": ["merge", "run", "review", "command"],
                "sources": {"merge": "", "review": "database locked", "run": "", "job": "", "command": ""},
                "events": [{"id": "merge:41", "k": "merge", "at": "2026-09-06T09:30:00Z", "s": "ok", "what": "Port the page"},
                           {"id": "run:5", "k": "run", "at": "2026-09-06T08:00:00Z", "s": "warning", "what": "nightly-sync failed"},
                           {"id": "cmd:9", "k": "command", "at": "2026-09-03T09:00:00Z", "s": "ok", "what": "sd status · exit 0"}]}
    ANSWER = ("const ACT = %s;\nANSWER = path => path === '/api/activity?range=7d' ? [200, ACT] : [200, DOC0];\n"
              "const showTimeline = () => (DOC_LISTENERS['shell:view'] || []).forEach(f => f({ detail: { id: 'timeline' } }));\n"
              "const range = v => ELS['track-range'].listeners.change[0]({ target: { type: 'select-one', dataset: { pick: 'range' }, value: v }, currentTarget: { querySelectorAll: () => [...ELS['track-range'].html.matchAll(/<select [^>]*data-pick=\"(\\w+)\"/g)].map(m => ({ dataset: { pick: m[1] }, focus() { R.focus = m[1]; } })) } });\n")
    DRAWN = "R.plot = ELS['track-plot'].html; R.rows = ELS['track-rows'].html; R.tiles = ELS['track-range'].html; R.h = ELS['track-h'].textContent;"

    def run_timeline(self, body):
        self.doc["track"] = self.TRACK
        return self.run_page(body, after=self.ANSWER % json.dumps(self.ACTIVITY))

    def test_off_the_timeline_draws_no_briefs_lane(self):
        """sd:16354: with the Briefs plugin off there is no lane, and the chart's words name no brief."""
        self.doc["track"] = self.TRACK
        plot = self.run_page("R.plot = ELS['track-plot'].html;", before="window.SHELL_PAGES = { Today: '/today' };\n")["R"]["plot"]
        self.assertEqual(re.findall(r'<text class="lane-l" x="0" y="\d+">(\w+)</text>', plot)[:3], ["Landed", "Jobs", "Live"])
        self.assertIn("0 jobs failed, 0 sessions live", plot)
        self.assertNotIn("brief", plot)

    def test_off_the_timeline_draws_no_activity_lane_and_reads_none(self):
        """sd:16359: with the Activity plugin off nothing answers `/api/activity`, so its lanes go and no link names it."""
        self.doc["track"] = self.TRACK
        out = self.run_page("showTimeline(); await flush(); range('7d'); await flush();" + self.DRAWN + "R.key = ELS.flowkey.html;",
                            before="window.SHELL_PAGES = { Today: '/today', Briefs: '/briefs' };\n",
                            after=self.ANSWER % json.dumps(self.ACTIVITY))
        self.assertEqual(out["gets"], ["/api/now"])
        self.assertEqual(re.findall(r'<text class="lane-l" x="0" y="\d+">(\w+)</text>', out["R"]["plot"]), ["Landed", "Jobs", "Briefs", "Live"])
        self.assertIn('aria-label="Last 7 days: 2 landed, 0 jobs failed, 0 briefs filed, 0 sessions live"', out["R"]["plot"])
        self.assertNotIn("/activity", out["R"]["plot"] + out["R"]["rows"] + out["R"]["key"])
        self.assertIn("<li>Landed today</li>", out["R"]["key"])

    def test_the_timeline_carries_the_activity_lanes_under_todays(self):
        out = self.run_timeline("R.before = ELS['track-plot'].html; showTimeline(); await flush();" + self.DRAWN)
        self.assertEqual(out["gets"], ["/api/now", "/api/activity?range=7d"], "Activity is read once the Timeline shows")
        self.assertNotIn("tick", out["R"]["before"])
        plot = out["R"]["plot"]
        labels = re.findall(r'<text class="lane-l" x="0" y="\d+">(\w+)</text>', plot)
        self.assertEqual(labels, ["Landed", "Jobs", "Briefs", "Live", "Merges", "Runs", "Reviews", "Commands"])
        self.assertEqual(plot.count("<svg "), 1, "one chart, one time axis")
        # The 24 hours: the merge and the failed run; the command 3 days old is not drawn.
        self.assertEqual(re.findall(r'<rect class="tick (\w+)"', plot), ["ok", "warning"])
        self.assertIn('<a href="/activity?kind=merge&amp;row=merge%3A41">', plot)
        self.assertIn("▨ unknown · reviews not read: database locked", plot)
        self.assertIn('aria-label="Last 24 hours: 1 landed, 0 jobs failed, 0 briefs filed, 0 sessions live; 1 merges, 1 runs,'
                      ' reviews not read, 0 commands"', plot)
        self.assertIn("Port the page", out["R"]["rows"])
        self.assertNotIn("sd status", out["R"]["rows"])

    def test_the_range_changes_the_axis_and_the_window(self):
        out = self.run_timeline("showTimeline(); await flush(); R.day = ELS['track-plot'].html; range('7d');" + self.DRAWN
                                + " R.search = location.search;")
        day, week = out["R"]["day"], out["R"]["plot"]

        def axis(plot):
            return re.findall(r'<text class="axis"[^>]*>([^<]+)</text>', plot)

        self.assertTrue(axis(day) and all(re.fullmatch(r"\d\d:00", a) for a in axis(day)), axis(day))
        self.assertEqual(len(axis(week)), 7, axis(week))
        self.assertFalse(any(a.endswith(":00") for a in axis(week)), "the 7d axis names days, not hours")
        self.assertIn('aria-label="Last 7 days: 2 landed,', week)
        # Lane by lane: the merge, the failed run, and the command 3 days old.
        self.assertEqual(re.findall(r'<rect class="tick (\w+)"', week), ["ok", "warning", "ok"])
        self.assertIn("sd status · exit 0", out["R"]["rows"])
        self.assertIn("sd:6 Three days ago", out["R"]["rows"])
        self.assertIn('<label class="label" for="f-range">Range</label><select id="f-range" class="fsel" data-pick="range"><option value="1h">1 hour</option><option value="today">Today</option>'
                      '<option value="24h">1 day</option><option value="7d" selected>7 days</option></select>', out["R"]["tiles"])
        self.assertEqual(out["R"]["focus"], "range", "the redraw replaced the select, so the pick lost the keyboard")
        self.assertEqual(out["R"]["h"], "The last 7 days")
        self.assertTrue(out["R"]["search"].endswith("&range=7d"), "the address keeps the row and the range")

    def test_the_address_keeps_the_7_day_range(self):
        out = self.run_timeline("showTimeline(); await flush();" + self.DRAWN)
        self.assertIn("Last 24 hours", out["R"]["plot"])
        self.doc["track"] = self.TRACK
        out = self.run_page("showTimeline(); await flush();" + self.DRAWN, search="?range=7d",
                            after=self.ANSWER % json.dumps(self.ACTIVITY))
        self.assertIn('aria-label="Last 7 days:', out["R"]["plot"])

    def test_an_activity_kind_with_no_lane_here_is_left_out(self):
        """sd:15785: Activity lists notifications too; the Timeline's lanes are merges, runs, reviews and commands. An
        event of another kind inside the window drew no tick and then broke the table under the chart."""
        self.ACTIVITY = {**self.ACTIVITY, "events": [*self.ACTIVITY["events"], {
            "id": "push:pushed:alert:1", "k": "notify", "at": "2026-09-06T11:00:00Z", "s": "ok", "what": "pushed an alert"}]}
        out = self.run_timeline("showTimeline(); await flush();" + self.DRAWN)
        self.assertEqual(re.findall(r'<rect class="tick (\w+)"', out["R"]["plot"]), ["ok", "warning"])
        self.assertIn("Port the page", out["R"]["rows"])
        self.assertNotIn("pushed an alert", out["R"]["rows"])

    def test_a_plugin_pages_events_are_one_more_lane(self):
        """sd:16126: the kinds past the core's come with the document, one lane each, and the chart grows by it."""
        flags = {"id": "page:/fl", "name": "A long page name", "icon": "tag", "left_out": "2 rows left out: 2 with no usable time"}
        lost = {"id": "page:/gn", "name": "Gone", "icon": "box", "left_out": ""}
        self.ACTIVITY = {**self.ACTIVITY, "pages": [flags, lost], "sources": {**self.ACTIVITY["sources"], "page:/fl": "", "page:/gn": "no answer in 5 seconds"},
                         "events": [*self.ACTIVITY["events"], {"id": "page:/fl:a", "k": "page:/fl", "at": "2026-09-06T11:00:00Z", "s": "caution", "what": "Flag off"}]}
        out = self.run_timeline("showTimeline(); await flush();" + self.DRAWN)
        plot = out["R"]["plot"]
        self.assertEqual(re.findall(r'<rect class="tick (\w+)"', plot), ["ok", "warning", "caution"])
        self.assertIn('<text class="lane-l" x="0" y="168">A long page…<title>A long page name. 2 rows left out: 2 with no usable time</title></text>', plot)
        self.assertIn("▨ unknown · gone not read: no answer in 5 seconds", plot)
        self.assertIn('viewBox="0 0 900 226"', plot)
        self.assertIn('<a href="/activity?kind=page%3A%2Ffl&amp;row=page%3A%2Ffl%3Aa">', plot)
        self.assertIn("<td>A long page name</td>", out["R"]["rows"])

    def test_the_1_hour_pick_keeps_the_last_hour(self):
        """sd:11383: a 1 hour choice beside 1 day and 7 days; picking it keeps ?range=1h, the summary says "Last hour" and counts
        only that hour, the axis ticks every 10 minutes, and an event link carries the range."""
        self.ACTIVITY = {**self.ACTIVITY, "events": [*self.ACTIVITY["events"], {
            "id": "merge:42", "k": "merge", "at": "2026-09-06T11:40:00Z", "s": "ok", "what": "Recent merge"}]}
        self.TRACK = {**self.TRACK, "landed": [*self.TRACK["landed"], {
            "at": "2026-09-06T11:30:00Z", "id": "item:8", "item": 8, "what": "sd:8 Half an hour ago"}]}
        out = self.run_timeline("showTimeline(); await flush(); range('1h');" + self.DRAWN + " R.search = location.search;")
        plot, rows = out["R"]["plot"], out["R"]["rows"]
        self.assertIn('<option value="1h" selected>1 hour</option>', out["R"]["tiles"])
        self.assertEqual(re.findall(r'<option value="(\w+)"', out["R"]["tiles"]), ["1h", "today", "24h", "7d"])
        self.assertTrue(out["R"]["search"].endswith("&range=1h"), out["R"]["search"])
        self.assertEqual(out["R"]["h"], "The last hour")
        self.assertIn('aria-label="Last hour: 1 landed, 0 jobs failed, 0 briefs filed, 0 sessions live; 1 merges, 0 runs,', plot)
        self.assertEqual(re.findall(r'<rect class="tick (\w+)"', plot), ["ok"])
        self.assertIn('<a href="/activity?kind=merge&amp;row=merge%3A42&amp;range=1h">', plot)
        self.assertNotIn("Port the page", rows)
        self.assertNotIn("sd:7 Seven", rows)
        axis = re.findall(r'<text class="axis"[^>]*>([^<]+)</text>', plot)
        # Local time labels, one each 10 minutes from 11:00 to 12:00 UTC.
        self.assertEqual(len(axis), 7, axis)
        self.assertTrue(all(re.fullmatch(r"\d\d:\d\d", a) for a in axis), axis)

    def test_the_today_pick_draws_from_local_midnight_to_the_read(self):
        """Operator 2026-12-29: "add a range for "today" to the timeline chart". Midnight is the display zone's, on a day
        of 25 hours too, and Activity, which has no such range, opens on its 24 hours."""
        pick = "showTimeline(); await flush(); range('today');" + self.DRAWN + " R.search = location.search;"
        self.doc["zone"] = {"name": "Asia/Kolkata", "error": ""}
        self.TRACK = {**self.TRACK, "landed": [
            {"at": "2026-09-05T18:29:00Z", "id": "item:4", "item": 4, "what": "sd:4 Last night"},
            {"at": "2026-09-05T18:30:00Z", "id": "item:5", "item": 5, "what": "sd:5 At midnight"}]}
        out = self.run_timeline(pick)["R"]
        self.assertEqual(re.findall(r'<option value="(\w+)"', out["tiles"]), ["1h", "today", "24h", "7d"])
        self.assertIn('<option value="today" selected>Today</option>', out["tiles"])
        self.assertTrue(out["search"].endswith("&range=today"), out["search"])
        self.assertEqual(out["h"], "Today")
        self.assertIn('aria-label="Today: 1 landed, ', out["plot"])
        self.assertIn('<line class="land" x1="84.0"', out["plot"], "midnight is the chart's left edge")
        self.assertNotIn("sd:4 Last night", out["rows"])
        self.assertEqual(re.findall(r'<text class="axis"[^>]*>([^<]+)</text>', out["plot"]), ["00:00", "03:00", "06:00", "09:00", "12:00", "15:00"])
        self.assertIn('<a href="/activity?kind=merge&amp;row=merge%3A41">', out["plot"])
        # 25 October 2026 has 25 hours in London: midnight is 13 hours before noon.
        self.doc["zone"] = {"name": "Europe/London", "error": ""}
        self.TRACK = {**self.TRACK, "until": "2026-10-25T12:00:00Z", "landed": [
            {"at": "2026-10-24T22:59:00Z", "id": "item:4", "item": 4, "what": "sd:4 Last night"},
            {"at": "2026-10-24T23:00:00Z", "id": "item:5", "item": 5, "what": "sd:5 At midnight"}]}
        self.assertIn('<line class="land" x1="84.0"', self.run_timeline(pick)["R"]["plot"])
        self.TRACK = {**self.TRACK, "landed": []}
        self.assertIn("Nothing landed, failed, was filed or ran today.", self.run_timeline("ACT.events = []; ACT.sources = {};" + pick)["R"]["plot"])
        # A read at midnight itself has a chart, not a division by nothing.
        self.TRACK = {**self.TRACK, "until": "2026-10-24T23:00:00Z", "landed": [
            {"at": "2026-10-24T22:59:30Z", "id": "item:4", "item": 4, "what": "sd:4 Last night"}, {"at": "2026-10-24T23:00:00Z", "id": "item:5", "item": 5, "what": "sd:5 At midnight"}]}
        out = self.run_timeline(pick)["R"]
        self.assertNotIn("NaN", out["plot"])
        self.assertNotIn("sd:4 Last night", out["rows"])

    def test_todays_landings_are_counted_beside_the_chart(self):
        """Operator 2026-12-29: "also show todays landings in the right area next to the chart". The count is the day's in
        the display zone, whatever the Range, and links the wall on Activity, which opens on today."""
        self.doc["zone"] = {"name": "Asia/Kolkata", "error": ""}
        self.TRACK = {**self.TRACK, "landed": [{"at": at, "id": f"item:{n}", "item": n, "what": f"sd:{n}"} for n, at in
                                               enumerate(("2026-09-05T18:29:00Z", "2026-09-05T18:30:00Z", "2026-09-06T10:00:00Z"), 4)]}
        for pick in ("", " range('1h');"):
            key = self.run_timeline(f"showTimeline(); await flush();{pick} R.key = ELS.flowkey.html;")["R"]["key"]
            self.assertIn('<li><a href="/activity?area=all#view=timeline">Landed today</a></li><li><b>2</b></li>', key)

    def test_a_today_link_opens_on_today(self):
        self.doc["track"] = self.TRACK
        out = self.run_page("showTimeline(); await flush();" + self.DRAWN, search="?range=today",
                            after=self.ANSWER % json.dumps(self.ACTIVITY))
        self.assertEqual(out["R"]["h"], "Today")

    def test_a_1h_link_opens_on_the_last_hour(self):
        self.doc["track"] = self.TRACK
        out = self.run_page("showTimeline(); await flush();" + self.DRAWN, search="?range=1h",
                            after=self.ANSWER % json.dumps(self.ACTIVITY))
        self.assertIn('aria-label="Last hour:', out["R"]["plot"])
        self.assertIn('<option value="1h" selected>1 hour</option>', out["R"]["tiles"])

    def test_an_activity_read_that_fails_hatches_every_kind_with_the_reason(self):
        out = self.run_timeline("ACT.status = 1; ANSWER = path => path.startsWith('/api/activity') ? [500, { error: 'database is locked' }] : [200, DOC0];"
                                " showTimeline(); await flush();" + self.DRAWN)
        plot = out["R"]["plot"]
        for kind in ("merges", "runs", "reviews", "commands"):
            self.assertIn(f"▨ unknown · {kind} not read:", plot)
        self.assertNotIn('<rect class="tick', plot)

    def test_an_activity_read_that_fails_shows_even_when_no_mark_is_in_the_window(self):
        """A window with no Today mark and no event still says Activity was not read: unknown is not zero."""
        self.TRACK = {**self.TRACK, "landed": []}
        out = self.run_timeline("ANSWER = path => path.startsWith('/api/activity') ? [500, { error: 'database locked' }] : [200, DOC0];"
                                " showTimeline(); await flush();" + self.DRAWN)
        plot = out["R"]["plot"]
        self.assertNotIn("Nothing landed", plot)
        for kind in ("merges", "runs", "reviews", "commands"):
            self.assertIn(f"▨ unknown · {kind} not read: database locked", plot)
        self.assertIn("merges not read, runs not read", plot)

    def test_a_7_day_tick_and_row_open_activity_at_7_days(self):
        """Activity reads 24 hours unless asked: an older event's link carries the range, or it opens with no row."""
        out = self.run_timeline("showTimeline(); await flush(); R.day = ELS['track-plot'].html; range('7d');" + self.DRAWN)
        self.assertIn('<a href="/activity?kind=merge&amp;row=merge%3A41">', out["R"]["day"])
        self.assertIn('<a href="/activity?kind=command&amp;row=cmd%3A9&amp;range=7d">', out["R"]["plot"])
        self.assertIn('<a href="/activity?kind=command&amp;row=cmd%3A9&amp;range=7d">', out["R"]["rows"])


HELP = {
    "jobs": "Failed scheduled jobs. Press to list them in Needs you.",
    "lane": "Lane entries stuck until someone acts; merging, next and flaky heads (a gate that failed, then passed at one"
            " head) are counted under it. Press to list them in Needs you.",
    "reports": "Open job alerts and reports. Press to list them in Needs you.",
    "pulls": "Pull requests waiting on you. Press to list them in Needs you.",
    "mail": "Mail waiting for you. Press to list it in Needs you.",
    "repos": "Checkouts to tidy: ahead of origin, dirty or pinned. Press to list them in Needs you.",
    "sessions": "Work items with a live session; the small count is sessions. Press to open the Queue view.",
    "gate": "Gate slots running of the cap, and runs waiting for one; load5 is the machine load. Press to open the Queue view.",
}


class TheLamps(ReaderCase):
    """sd:4955: a fleet area the server's snapshot kept says when it was read; a stale one is unknown, never green."""

    CELLS = """const CELLS = ['repos', 'sessions'].map(src => { const c = El('div'), val = El('span');
  c.dataset = { src }; c.querySelector = () => val; c.val = val; return c; });
document.querySelectorAll = sel => sel === '.cell[data-src]' ? CELLS : [];
DOC0.observed = { repos: { at: '2026-09-06T11:31:00Z', stale: 'git did not answer' }, sessions: { at: '2026-09-06T11:58:00Z', stale: null } };
refresh(); await flush();
R.cells = CELLS.map(c => [c.dataset.src, c.dataset.state, c.title || null]);"""

    def test_a_kept_fleet_area_shows_its_read_time_and_a_stale_one_is_unknown(self):
        out = self.run_page(self.CELLS)
        self.assertEqual(out["R"]["cells"], [["repos", "unknown", HELP["repos"] + "\nobserved 11:31 UTC · stale: git did not answer"],
                                            ["sessions", "ok", HELP["sessions"] + "\nobserved 11:58 UTC"]])

    def test_a_refreshing_fleet_area_shows_its_time_and_today_reads_once_more(self):
        """sd:15865: the server answers a fleet area that aged out at once and refreshes it. The lamp says so with the
        area's time, and the page reads once more; that read waits for the refresh and draws the new document."""
        out = self.run_page(self.CELLS.split("DOC0.observed")[0] + """
const fresh = JSON.parse(JSON.stringify(DOC0)); fresh.observed = { repos: { at: '2026-09-06T11:59:00Z', stale: null } };
DOC0.observed = { repos: { at: '2026-09-06T09:15:00Z', stale: null, refreshing: true } };
let reads = 0, release = null;
ANSWER = () => ++reads === 1 ? [200, DOC0] : new Promise(ok => { release = () => ok([200, fresh]); });
refresh(); await flush();
R.first = [CELLS[0].title, reads]; release(); await flush(); R.then = [CELLS[0].title, reads];""")["R"]
        self.assertEqual(out["first"], [HELP["repos"] + "\nas of 09:15 UTC, refreshing", 2])
        self.assertEqual(out["then"], [HELP["repos"] + "\nobserved 11:59 UTC", 2])

    def test_every_lamp_says_what_it_counts_and_what_a_press_does_on_hover(self):
        # Pack sd:7383: the six source cells and the Sessions and Gate links carry a native title; a lamp's own detail follows it.
        out = self.run_page("""const CELLS = Object.keys(HELP0).filter(k => k !== 'sessions' && k !== 'gate').map(src => { const c = El('button'), val = El('span');
  c.dataset = { src }; c.querySelector = () => val; return c; });
document.querySelectorAll = sel => sel === '.cell[data-src]' ? CELLS : [];
refresh(); await flush();
R.titles = Object.fromEntries([...CELLS.map(c => [c.dataset.src, c.title]), ['sessions', ELS['lamp-sessions'].title], ['gate', ELS['lamp-gate'].title]]);""".replace(
            "Object.keys(HELP0)", json.dumps(sorted(HELP))))
        self.assertEqual(out["R"]["titles"], HELP)


class MainTree(HTMLParser):
    """today.html's <main> as (tag, id, classes, parent) rows, the parent an index into the rows, in document order."""

    VOID = {"input", "img", "br", "hr", "meta", "link", "use"}

    def __init__(self, page):
        super().__init__(convert_charrefs=True)
        self.rows, self.open = [], []
        self.feed("<main" + page.split("<main", 1)[1].split("</main>", 1)[0] + "</main>")
        self.close()

    def handle_starttag(self, tag, attrs):
        at = dict(attrs)
        self.rows.append((tag, at.get("id"), (at.get("class") or "").split(), self.open[-1] if self.open else None))
        if tag not in self.VOID:
            self.open.append(len(self.rows) - 1)

    def handle_startendtag(self, tag, attrs):
        """`<use …/>` opens nothing."""

    def handle_endtag(self, tag):
        self.open.pop()

    def children(self, of):
        return [row for row in self.rows if row[3] is not None and self.rows[row[3]][1 if of != "main" else 0] == of]


class TheViewsOfToday(ReaderCase):
    """sd:15983 (operator 2026-12-26): "remove the 9 tiles in today from the queue, since yesterday, timeline . move the
    running now section into queue". The strip and its heading are drawn on Needs you alone; the band is the Queue's."""

    PAGE = (V2 / "today.html").read_text(encoding="utf-8")
    CSS = (V2 / "static" / "today.css").read_text(encoding="utf-8")

    def drawn(self, view):
        """The children of <main> a view draws: the shell hides every other view-<id> panel (viewApply), and today.css's
        rule then takes its children of <main> off the page, with no box, tab stop or accessible node."""
        rule = re.search(r"^main:has\(> #view-needs\[hidden\]\) > (?::is\()?([^{)]+)\)? \{ display: none; \}$", self.CSS, re.M)
        assert rule is not None, "today.css hides nothing with Needs you"
        off = [part.strip().partition(".") for part in rule.group(1).split(",")] if view != "needs" else []
        return [tag_id or tag for tag, tag_id, classes, _ in MainTree(self.PAGE).children("main")
                if not (tag_id or "").startswith("view-") or tag_id == f"view-{view}"
                if not any((not tag_ or tag_ == tag) and (not cls or cls in classes) for tag_, _, cls in off)]

    def test_the_strip_is_drawn_on_needs_you_alone(self):
        for view in ("queue", "digest", "timeline", "pin-report"):
            with self.subTest(view=view):
                self.assertNotIn("annunciator-strip", self.drawn(view))
                self.assertNotIn("h2", self.drawn(view), "the strip's heading stays in the accessibility tree")
                self.assertIn("toolbar", self.drawn(view), "the filter bar stays on every view")
        self.assertEqual(self.drawn("needs")[1:3], ["h2", "annunciator-strip"])

    def test_the_running_cell_stays_seventh_and_opens_the_queue(self):
        cells = re.findall(r'<li><(?:button|a) class="cell"([^>]*)>', self.PAGE)
        self.assertEqual(len(cells), 9)
        self.assertIn('href="#view=queue" id="lamp-running"', cells[6])

    def test_running_now_is_first_in_the_queue_view(self):
        self.assertEqual([row[1] for row in MainTree(self.PAGE).children("view-queue")][:3], ["running", None, "queue-filters"])
        self.assertNotIn("running", self.drawn("needs"))
        self.assertIn("view-queue", self.drawn("queue"))

    def test_the_queue_opened_first_draws_running_now(self):
        """The band draws from the page's own read, before Needs you was ever shown."""
        first = "location.hash = '#view=queue'; window.shell.view.current = () => 'queue';\n"
        out = self.run_page("R.band = ELS.running.html; R.shown = OUT.shown;", before=first + RUNNING)["R"]
        self.assertIn("3 builders, 4 changes in the lane", out["band"])
        self.assertNotIn("needs", out["shown"])
        failed = self.run_page("R.band = ELS.running.html;", before=first + "ANSWER = () => [500, { error: 'no answer' }];\n")["R"]
        self.assertIn("<b>Running now was not read:</b> no answer.", failed["band"])

    def test_the_bars_text_leaves_running_now_alone_and_does_not_name_it(self):
        """The bar's placeholder names every table of the view, so with the folded table it read "Filter running now and
        queue": Today names what the bar covers on the two views that hold a table it filters."""
        out = self.run_page("R.was = ELS.running.html; document.dispatchEvent(new CustomEvent('shell:filter', { detail: { q: 'nothing', view: 'queue' } }));"
                            " await flush(); R.now = ELS.running.html; R.covers = window.PAGE_FILTER;", before=RUNNING)["R"]
        self.assertIn("run-track", out["now"])
        self.assertEqual(out["now"], out["was"])
        self.assertEqual(out["covers"], {"needs": "needs you", "queue": "queue"})

    def test_n_more_opens_the_table_under_the_track(self):
        """On the Queue view a link to the Queue view does nothing: N more opens the table that holds every row."""
        out = self.run_page("""const fold = { open: false }; ELS.running.querySelector = s => s === 'details' ? fold : null;
const press = on => ELS.running.listeners.click.forEach(f => f({ target: { closest: s => s === on ? {} : null } }));
press('.run-mk'); R.other = fold.open; press('.run-more'); R.more = fold.open; R.band = ELS.running.html;""", before=RUNNING)["R"]
        self.assertEqual((out["other"], out["more"]), (False, True))
        self.assertNotIn('href="#view=queue"', out["band"])

    def test_n_more_becomes_collapse_and_hides_the_table_again(self):
        """Operator 2026-12-29: "when the Running now item list is expanded, the "X more" button should change into
        "Collapse" and allow me to hide the list again". The table's own control changes the words too."""
        out = self.run_page("""const fold = { open: false }, more = { dataset: { n: '1', stage: 'Gate' }, setAttribute(k, v) { this[k] = v; } };
ELS.running.querySelector = s => s === 'details' ? fold : null; ELS.running.querySelectorAll = s => s === '.run-more' ? [more] : [];
const toggled = () => { ELS.running.listeners.toggle.forEach(f => f({ target: fold })); return [fold.open, more.textContent, more['aria-label'], more['aria-expanded']]; };
const press = () => { ELS.running.listeners.click.forEach(f => f({ target: { closest: s => s === '.run-more' ? more : null } })); return toggled(); };
R.first = press(); R.second = press(); fold.open = true; R.summary = toggled(); refresh(); await flush(); R.band = ELS.running.html;""", before=RUNNING)["R"]
        opened = [True, "Collapse", "Collapse the Running now table", "true"]
        self.assertEqual((out["first"], out["second"], out["summary"]), (opened, [False, "1 more", "1 more in Gate: open the table", "false"], opened))
        self.assertRegex(out["band"], r'<button class="linkbtn run-more"[^>]* aria-expanded="true" aria-label="Collapse the Running now table">Collapse</button>', "a refresh keeps the word")

    def test_a_run_with_no_item_is_no_link(self):
        """It linked to the Queue view, which is where it is now."""
        out = self.run_page("R.band = ELS.running.html;", before=RUNNING + "DOC0.builders.rows[0].items = [];\n")["R"]["band"]
        self.assertRegex(out, r'<li><span class="run-mk" title="sd:\? run r1, widgets: [^"]*">')
        self.assertNotIn('href="#view=queue"', out)


class TheRunningBand(ReaderCase):
    """sd:15855: Running now, the lane track and its table, from the builders, queues and lane documents /api/now holds
    (docs/work/2026-12-25-dashboard-visuals, slice 1). The data is invented: `example/widgets` and its neighbours."""

    #: Three runs and four lane entries, as the design's mock draws them. `at(m)` is m minutes from the read.
    RUNS = """const at = m => new Date(+new Date(DOC0.now) + m * 60000).toISOString();
const run = (id, item, repo, stage, start, eta, more) => ({ run: 'r' + id, repo, items: [{ item, title: 'Item ' + item, build: id }], step: stage, stage,
  started: at(start), eta: eta == null ? null : at(eta), eta_why: eta == null ? '2 done runs so far; an ETA needs 3' : 'its budget', state: 'running', ...more });
const entry = (id, repo, status, step, more) => ({ queue: 'lane', id, repo: '/srv/example/' + repo, title: 'Item ' + id, status, step, since: at(-6), detail: '-', place: null, ...more });
DOC0.zone = { name: 'UTC' };
DOC0.builders = { error: '', rows: [run(1, 431, 'widgets', 'building', -52, 38), run(2, 425, 'docs', 'review', -20, null),
  run(3, 428, 'gadgets', 'building', -117, -27, { teammate: true }), run(4, 440, 'widgets', 'lane', -30, 5)] };
DOC0.queues = { error: '', suggested: [], rows: [{ queue: 'ready', id: 500, repo: '/srv/example/widgets', title: 'Ready', status: 'ready', since: at(-9), detail: 'P2' },
  entry(411, 'widgets', 'running', 'merge'), entry(420, 'gadgets', 'held', 'prepare'), entry(419, 'widgets', 'pending', null, { place: 1 }),
  entry(409, 'docs', 'failed', 'prepare')] };
DOC0.lane = { ...DOC0.lane, landed: 7 };
"""
    DRAW = "refresh(); await flush(); R.band = ELS.running.html;"

    def band(self, more=""):
        return self.run_page(self.RUNS + more + self.DRAW)["R"]["band"]

    def stage(self, band, name):
        """The markers of one stage column, each as (item, repository, text), and the column's head."""
        column = re.search(rf'<div class="run-stage"><h3>{name} (.*?)</h3><ul>(.*?)</ul>', band, re.S)
        assert column is not None, f"the band holds no {name} stage"
        marks = re.findall(r'<span class="id">(.*?)</span><span class="repo">(.*?)</span><span class="t">(.*?)</span>', column.group(2))
        return re.sub(r"<[^>]+>", "", column.group(1)).strip(), marks

    def test_the_track_draws_each_run_and_lane_entry_at_its_stage_with_the_landed_count(self):
        band = self.band()
        self.assertIn('</button></h2><p class="run-sum">3 builders, 4 changes in the lane, '
                      '<span class="g-caution" aria-hidden="true">▲</span> 1 over budget</p>', band)
        # Build and Review hold the open runs; the run at a lane step is its lane entry's marker, and a ready item is none.
        self.assertEqual(self.stage(band, "Build"), ("2", [("sd:428", "gadgets", "+27m"), ("sd:431", "widgets", "38m")]))
        self.assertEqual(self.stage(band, "Review"), ("1", [("sd:425", "docs", "no ETA")]))
        # Gate shows two markers and opens the table for the rest; an entry at its merge step is in Merge. The lane
        # lists a stopped entry last: it is first in its stage, then a held one, so "1 more" never hides either.
        self.assertEqual(self.stage(band, "Gate"), ("3 1 more", [("sd:409", "docs", "blocked"), ("sd:420", "gadgets", "held")]))
        self.assertIn('<button class="linkbtn run-more" type="button" data-n="1" data-stage="Gate" aria-expanded="false" aria-label="1 more in Gate: open the table">1 more</button>', band)
        self.assertEqual(self.stage(band, "Merge"), ("1", [("sd:411", "widgets", "6m")]))
        self.assertIn('<a class="run-landed" href="#view=timeline"><b>7</b><span>landed today</span></a>', band)
        # A marker is a link to its item, and says in words what its ring or glyph shows.
        self.assertIn('<a class="run-mk" href="/items/431" title="sd:431 Item 431, widgets: running, 38m left, due ', band)
        # The ring holds the share of the time left at the read: 38 of 90 minutes.
        self.assertIn('<circle class="arc" cx="14" cy="14" r="11" pathLength="100" stroke-dasharray="42 100" transform="rotate(-90 14 14)"/>', band)
        self.assertIn('<a class="run-mk blocked" href="/items/409"', band)
        self.assertIn('<span class="gl g-warning" aria-hidden="true">■</span><span class="id">sd:409</span>', band)

    def test_the_table_under_the_track_holds_every_row_sorted_by_due_time(self):
        band = self.band()
        self.assertIn('<details class="run-fold"><summary>Running now as a table</summary>', band)
        self.assertEqual(re.findall(r'<th scope="col">(.*?)</th>', band), ["Item", "Repository", "Kind", "Stage", "Since", "Due", "State"])
        rows = [[re.sub(r"<[^>]+>", "", cell).strip() for cell in re.findall(r"<td>(.*?)</td>", row, re.S)]
                for row in re.findall(r"<tr><td>.*?</tr>", band, re.S)]
        self.assertEqual([(row[0], row[2], row[3], row[5]) for row in rows], [
            ("sd:428 Item 428", "teammate", "Build", "11:33"), ("sd:431 Item 431", "build", "Build", "12:38"),
            ("sd:425 Item 425", "build", "Review", "no ETA yet"),
            ("sd:409 Item 409", "lane entry", "Gate", "none: the lane records no ETA"),
            ("sd:420 Item 420", "lane entry", "Gate", "none: the lane records no ETA"),
            ("sd:411 Item 411", "lane entry", "Merge", "none: the lane records no ETA"),
            ("sd:419 Item 419", "lane entry", "Gate", "none: the lane records no ETA")])
        self.assertEqual([row[6] for row in rows], [
            "▲ over budget by 27m", "◌ running, 38m left", "◌ running, no ETA yet: 2 done runs so far; an ETA needs 3",
            "■ failed at prepare", "▲ held at prepare", "◌ running at merge", "◌ pending, place 1"])

    def test_the_tables_control_keeps_its_place_when_pressed(self):
        """Operator 2026-12-26: "the running now as a table expansion button moves around when I click it". Its summary
        went from the band's corner to under the track once open. No rule places it, or its details, by [open]."""
        css = (V2 / "static" / "today.css").read_text(encoding="utf-8")
        self.assertIn(".run-fold > summary { position: absolute; top: var(--space-2xs); right: var(--space-sm);", css)
        self.assertNotIn(".run-fold[open]", css)
        self.assertRegex(css, r"\.run-fold table \{[^}]*margin-top: var\(--space-xs\);", "the table keeps its distance itself")

    def test_the_track_says_which_part_was_not_read(self):
        band = self.band("DOC0.builders = { rows: [], error: 'no such table: runner_run' };")
        self.assertIn('<p class="run-unknown"><span class="said"><span class="g-unknown" aria-hidden="true">▨</span> '
                      '<b>The build runs were not read:</b> no such table: runner_run. The lane rows still show.</span></p>', band)
        self.assertEqual((self.stage(band, "Build"), self.stage(band, "Merge")), (("not read", []), ("1", [("sd:411", "widgets", "6m")])))
        self.assertIn('<p class="run-sum">4 changes in the lane</p>', band)
        band = self.band("DOC0.queues = { rows: [], suggested: [], error: 'database is locked' };")
        self.assertIn("<b>The lane was not read:</b> database is locked. The build runs still show.</span></p>", band)
        self.assertEqual((self.stage(band, "Review"), self.stage(band, "Gate")), (("1", [("sd:425", "docs", "no ETA")]), ("not read", [])))
        self.assertIn('<p class="run-sum">3 builders, <span class="g-caution" aria-hidden="true">▲</span> 1 over budget</p>', band)
        # With neither part read there is no track and no "Nothing is running".
        band = self.band("DOC0.builders = { rows: [], error: 'x' }; DOC0.queues = { rows: [], suggested: [], error: 'y' };")
        self.assertEqual(band.count('class="run-unknown"'), 2)
        self.assertNotIn("run-track", band)
        self.assertNotIn("Nothing is running", band)
        # One part not read and the other empty is not "Nothing is running" either.
        band = self.band("DOC0.builders = { rows: [], error: 'x' }; DOC0.queues.rows = [];")
        self.assertIn("The build runs were not read", band)
        self.assertNotIn("Nothing is running", band)

    #: The lane read (DOC.lane) failed whole, and failed for one checkout, as lane_summary writes each.
    LANE_FAILED = "DOC0.sources = { ...DOC0.sources, lane: 'read failed' }; DOC0.lane = { ...DOC0.lane, landed: 0 };"
    LANE_PART = "DOC0.lane = { ...DOC0.lane, landed: 0, unread: 1, unread_why: 'gadgets: the lane log is unreadable' };"

    def test_the_band_draws_no_landed_count_the_lane_read_does_not_back(self):
        """Batch review of sd:15969: a lane read that failed left `landed: 0`, and the band said 0 landed today."""
        for unread, why in ((self.LANE_FAILED, "read failed"), (self.LANE_PART, "gadgets: the lane log is unreadable")):
            for more in ("", "DOC0.builders.rows = []; DOC0.queues.rows = [];"):
                with self.subTest(why=why, rows=not more):
                    band = self.band(unread + more)
                    self.assertNotIn("run-landed", band)
                    self.assertNotIn("landed today.</a>", band)
                    self.assertIn(f"<b>The count landed today was not read:</b> {why}.</span></p>", band)
                    self.assertIn("Nothing is running." if more else "3 builders, 4 changes in the lane", band)

    LAMP = "refresh(); await flush(); { const c = ELS['lamp-running']; R.lamp = [c.dataset.state, c.val.html, c.title.split('\\n').slice(1)]; }"

    def lamp(self, more=""):
        return self.run_page(self.RUNS + more + self.LAMP)["R"]["lamp"]

    def test_the_running_lamp_holds_the_bands_summary(self):
        """sd:15969 (operator 2026-12-26): the Running now summary is a lamp of the strip, on Needs you (sd:15983). It
        counts what the band counts; a run past its due time turns it amber."""
        self.assertEqual(self.lamp(), ["caution", "<b>3</b> builders<small>4 in lane · 1 late · 7 landed</small>", ["1 over budget"]])
        self.assertEqual(self.lamp("DOC0.builders.rows[2].teammate = false;")[2], ["1 past its usual time"])
        self.assertEqual(self.lamp("DOC0.builders.rows = DOC0.builders.rows.slice(0, 1); DOC0.queues.rows = [];"),
                         ["ok", "<b>1</b> builder<small>0 in lane · 7 landed</small>", []])
        self.assertEqual(self.lamp("DOC0.builders.rows = []; DOC0.queues.rows = []; delete DOC0.lane.landed;"),
                         ["ok", "<b>0</b> builders<small>0 in lane</small>", []])

    def test_the_running_lamp_is_unknown_on_a_part_that_was_not_read(self):
        """Half a read is never ok: the lamp keeps the counts of the part that was read and names the part that was not."""
        self.assertEqual(self.lamp("DOC0.queues = { error: 'the lane store did not answer', rows: [] };"),
                         ["unknown", "<b>3</b> builders<small>1 late · 7 landed</small>",
                          ["The lane was not read: the lane store did not answer", "1 over budget"]])
        self.assertEqual(self.lamp("DOC0.builders = { error: 'no runs', rows: [] };"),
                         ["unknown", "<b>4</b> in lane<small>7 landed</small>", ["The build runs were not read: no runs"]])
        self.assertEqual(self.lamp("DOC0.builders = { error: 'no runs', rows: [] }; DOC0.queues = { error: 'no lane', rows: [] };"),
                         ["unknown", '<span class="ph">not read</span>', ["The build runs were not read: no runs", "The lane was not read: no lane"]])

    def test_the_running_lamp_counts_no_landed_on_a_lane_read_that_failed_or_is_partial(self):
        """Batch review of sd:15969: with the lane read failed the lamp said ok and 0 landed."""
        quiet = "DOC0.builders.rows = DOC0.builders.rows.slice(0, 1);"
        self.assertEqual(self.lamp(quiet + self.LANE_FAILED),
                         ["unknown", "<b>1</b> builder<small>4 in lane</small>", ["The count landed today was not read: read failed"]])
        self.assertEqual(self.lamp(quiet + self.LANE_PART),
                         ["unknown", "<b>1</b> builder<small>4 in lane</small>",
                          ["The count landed today was not read: gadgets: the lane log is unreadable"]])
        self.assertEqual(self.lamp(quiet + self.LANE_FAILED + "DOC0.queues = { error: 'no lane', rows: [] };")[:2], ["unknown", "<b>1</b> builder"])

    def test_a_run_past_its_budget_draws_over_budget(self):
        band = self.band()
        # First in its stage, a dashed ring with a triangle and no arc, and the summary counts it.
        self.assertIn('<a class="run-mk over" href="/items/428" title="sd:428 Item 428, gadgets: over budget by 27m, due 11:33"', band)
        self.assertIn('<svg class="run-ring over" viewBox="0 0 28 28" aria-hidden="true"><circle class="trk" cx="14" cy="14" r="11"/>'
                      '<text x="14" y="18" text-anchor="middle">▲</text></svg><span class="id">sd:428</span>', band)
        self.assertEqual(self.stage(band, "Build")[1][0], ("sd:428", "gadgets", "+27m"))
        # A headless run past its median is past its usual time: it has no budget to be over.
        band = self.band("DOC0.builders.rows[2].teammate = false;")
        self.assertIn("1 past its usual time</p>", band)
        self.assertNotIn("over budget", band)

    def test_a_run_with_no_eta_draws_no_arc(self):
        band = self.band()
        self.assertIn('<svg class="run-ring noeta" viewBox="0 0 28 28" aria-hidden="true"><circle class="trk" cx="14" cy="14" r="11"/></svg>'
                      '<span class="id">sd:425</span><span class="repo">docs</span><span class="t">no ETA</span>', band)

    #: The band in Today's shell in a web view argv[1] px wide: [text, px past its column, px of its text cut] of each
    #: item number and state, and of each column's head.
    LAYOUT = """ObjC.import('WebKit');
function run(argv) {
  const until = done => { for (let i = 0; i < 800 && !done(); i++) $.NSRunLoop.currentRunLoop.runUntilDate($.NSDate.dateWithTimeIntervalSinceNow(0.025)); };
  const view = $.WKWebView.alloc.initWithFrameConfiguration($.NSMakeRect(0, 0, Number(argv[1]), 900), $.WKWebViewConfiguration.alloc.init);
  view.loadHTMLStringBaseURL($(argv[0]), $());
  until(() => !view.loading);
  let out = null;
  view.evaluateJavaScriptCompletionHandler($(`JSON.stringify([innerWidth, [...document.querySelectorAll('.run-stage :is(.id, .t, h3)')].map(e => {
    const range = document.createRange(); range.selectNodeContents(e);
    return [e.textContent, Math.ceil(range.getBoundingClientRect().right - e.closest('.run-stage').getBoundingClientRect().right), e.scrollWidth - e.clientWidth]; })])`),
    (found, failed) => { out = found.isNil() ? 'failed: ' + failed.localizedDescription.js : found.js; });
  until(() => out !== null);
  return out;
}"""

    def test_no_state_text_crosses_its_columns_border(self):
        """sd:16148: in a 1400 px window 'blocked' in Gate ran over Merge's border. A web view lays the band out."""
        band = self.band("""DOC0.queues.rows.find(r => r.id === 409).id = 16148;
DOC0.queues.rows.push(entry(16149, 'a-repository-with-a-long-name', 'pending', 'merge', { place: 12 }));
Object.assign(DOC0.builders.rows[0], { eta: at(-1633) }); DOC0.builders.rows[0].items.push({ item: 1 }, { item: 2 });
Object.assign(DOC0.builders.rows[1].items[0], { item: 16150 });""")
        css = "".join((V2 / "static" / f"{name}.css").read_text(encoding="utf-8") for name in ("tokens", "shell", "today"))
        page = (f'<!doctype html><style>{css}</style><body><div class="shell"><div></div><main><section class="running">{band}'
                '</section></main><div></div></div>')
        for width in (1920, 1400, 1240, 1024, 900, 641, 390):
            with self.subTest(width=width):
                done = subprocess.run([OSASCRIPT, "-l", "JavaScript", "-e", self.LAYOUT, page, str(width)],
                                      capture_output=True, text=True, timeout=60, check=True)
                inner, parts = json.loads(done.stdout)
                self.assertEqual(inner, width)
                self.assertLessEqual({"blocked", "next 12", "+27h 13m", "no ETA", "sd:431+2"}, {text for text, _, _ in parts})
                self.assertEqual([part for part in parts if part[1] > 0 or part[2] > 0], [])

    def test_nothing_running_is_one_line(self):
        band = self.band("DOC0.builders.rows = []; DOC0.queues.rows = DOC0.queues.rows.slice(0, 1);")
        self.assertRegex(band, r'^<div class="run-head"><h2 id="running-h">Running now <button class="help" type="button" aria-label="Help: Running now" data-help="[^"]*"><svg [^>]*><use [^>]*/></svg></button></h2>'
                               r'<p class="run-sum">Nothing is running\. <a href="#view=timeline">7 landed today\.</a></p></div>$')

    def test_the_band_carries_its_help_whatever_was_read(self):
        """sd:15969 (operator 2026-12-26): a feature like this has a help icon. The band's heading holds the page's own
        help control with its rows, with none, and when Today was not read."""
        unread = self.run_page(self.RUNS + "ANSWER = () => [500, { error: 'no answer' }];" + self.DRAW)["R"]["band"]
        for band in (self.band(), self.band("DOC0.builders.rows = []; DOC0.queues.rows = [];"), unread):
            found = re.search(r'<h2 id="running-h">Running now <button class="help" type="button" aria-label="Help: Running now" data-help="([^"]*)">', band)
            assert found is not None, band[:300]
            for said in ("each lane entry, at its stage", "Build, Review, Gate or Merge", "time left to its due time",
                         "dashed with a triangle", "The table under the track"):
                self.assertIn(said, found.group(1))

    def test_a_today_that_was_not_read_says_running_now_was_not_read(self):
        out = self.run_page(self.RUNS + "ANSWER = () => [500, { error: 'the store did not answer' }];" + self.DRAW)["R"]["band"]
        self.assertIn("<b>Running now was not read:</b> the store did not answer.</span></p>", out)
        self.assertNotIn("run-track", out)

    def test_a_refreshing_document_draws_the_track_and_the_next_read_draws_it_again(self):
        """sd:15865: a kept fleet area that aged out is answered at once and read once more. The track draws from the
        first answer, which holds the runs, and again from the second."""
        out = self.run_page(self.RUNS + """
const fresh = JSON.parse(JSON.stringify(DOC0)); fresh.builders.rows = fresh.builders.rows.slice(0, 1);
DOC0.observed = { repos: { at: '2026-09-06T09:15:00Z', stale: null, refreshing: true } };
let reads = 0, release = null;
ANSWER = () => ++reads === 1 ? [200, DOC0] : new Promise(ok => { release = () => ok([200, fresh]); });
refresh(); await flush();
R.first = ELS.running.html; release(); await flush(); R.then = ELS.running.html; R.reads = reads;""")["R"]
        self.assertIn("3 builders, 4 changes in the lane", out["first"])
        self.assertIn("1 builder, 4 changes in the lane", out["then"])
        self.assertEqual(out["reads"], 2)


#: The runs of TheRunningBand in the page's first read, in a block: its helpers stay out of the script's own names.
RUNNING = "{\n" + TheRunningBand.RUNS + "}\n"


class TheDayDial(ReaderCase):
    """pack sd:15867: the day dial at the top of the Timeline view, a 24-hour ring of meetings, job slots and builder
    runs with the same facts as rows beside it (docs/work/2026-12-25-dashboard-visuals, slice 4). The read is 12:00 UTC
    and the data is invented: `example/widgets`, `feed-sweep` and a calendar of five meetings."""

    PLUGIN = "window.SHELL_PLUGINS = [{ label: 'Calendar', route: '/calendar' }];\n"
    DAY = """const at = m => new Date(+new Date(DOC0.now) + m * 60000).toISOString();
const aRun = (id, item, repo, start, eta, more) => ({ run: 'r' + id, repo, items: [{ item, title: 'Item ' + item, build: id }], step: 'building', stage: 'building',
  started: at(start), eta: eta == null ? null : at(eta), eta_why: eta == null ? '2 done runs so far; an ETA needs 3' : 'its budget', state: 'running', ...more });
const meet = (id, title, start, end, response) => ({ id: 'work:' + id, area: 'work', title, start: at(start), end: at(end), all_day: false, response, meet: '', link: '' });
DOC0.zone = { name: 'UTC' };
DOC0.builders = { error: '', rows: [aRun(1, 431, 'example/widgets', -37, 38), aRun(3, 428, 'example/gadgets', -117, -27, { teammate: true })] };
const ended = (build, items, kind, start, end, more) => ({ build, run: 'r' + build, items, teammate: false, repo: 'example/widgets', kind, started: at(start), ended: at(end), ...more });
DOC0.jobs_day = { error: '', rows: [
  { name: 'feed-sweep', state: 'failed', last_exit: 1, last_signal: null, per_day: 4, slots: [at(-1080), at(-360), at(0), at(360), at(1080)] },
  { name: 'backup-nightly', state: 'idle', last_exit: 0, last_signal: null, per_day: 1, slots: [at(-590), at(850)] },
  { name: 'weekly-scan', state: 'idle', last_exit: 0, last_signal: null, per_day: 0, slots: [at(1680)] },
  { name: 'ticker', state: 'idle', last_exit: 0, last_signal: null, per_day: 1440, slots: [] }] };
const AGENDA = { read: at(-1), state: 'read', reason: '', unread: [], days: 7, rows: [
  meet(1, 'Planning', -180, -150, 'accepted'), meet(2, 'Lunch walk', 0, 45, 'needsAction'), meet(3, 'Vendor sync', 180, 210, 'declined'),
  meet(4, 'Roadmap', 240, 300, ''), meet(5, 'Tomorrow', 1440, 1500, 'accepted'),
  { id: 'work:6', area: 'work', title: 'Offsite', start: '2026-09-06', end: '2026-09-07', all_day: true, response: '', meet: '', link: '' }] };
const ACT = %s;
ANSWER = path => path === '/api/calendar/agenda' ? [200, AGENDA] : path.startsWith('/api/activity') ? [200, ACT] : [200, DOC0];
const showTimeline = () => (DOC_LISTENERS['shell:view'] || []).forEach(f => f({ detail: { id: 'timeline' } }));
const point = (type, k) => ELS['dial-side'].listeners[type][0]({ target: { closest: s => s === '[data-k]' && k != null ? { dataset: { k } } : null } });
const drawn = () => { R.ring = ELS['dial-ring'].html; R.side = ELS['dial-side'].html; R.sum = ELS['dial-sum'].html; R.gets = OUT.gets.slice(); };
"""
    SHOW = "showTimeline(); await flush(); drawn();"
    QUIET = "DOC0.builders.rows = []; DOC0.jobs_day.rows = []; AGENDA.rows = [];"

    def dial(self, body="", plugin=True, before=""):
        return self.run_page(body + self.SHOW, before=before + (self.PLUGIN if plugin else ""),
                             after=self.DAY % json.dumps(TheTimeline.ACTIVITY))["R"]

    def titles(self, ring, kind):
        return [tip.split("\n")[0] for tip in re.findall(rf'<path class="{kind}" data-k="\d+" d="[^"]+" data-tip="([^"]*)"/>', ring)]

    def rows(self, html):
        return [(when, re.sub(r"\s+", " ", what), label) for when, what, label in re.findall(
            r'<time>([^<]*)</time><span class="g[^"]*" aria-hidden="true">[^<]*</span><span class="what">([^<]*)</span>'
            r'<span class="band-l">([^<]*)</span>', html)]

    def test_off_jobs_the_day_keeps_its_job_rows_and_links_none(self):
        """sd:16360: with the Jobs plugin off a job's row on the day is no link, and the key names no page for the rest."""
        side = self.dial(before="window.SHELL_PAGES = { Today: '/today' };\n")["side"]
        self.assertIn(("18:00", "feed-sweep", "job"), self.rows(side))
        self.assertIn("1 job that runs more often is not drawn", side)
        self.assertNotIn("/jobs", side)

    def test_the_day_draws_three_bands_and_the_rows_hold_the_same_facts(self):
        out = self.dial()
        ring, side = out["ring"], out["side"]
        self.assertEqual(out["gets"], ["/api/now", "/api/activity?range=7d", "/api/calendar/agenda"])
        self.assertIn('<svg class="dial" width="312" height="312"', ring, "three 28 px bands round the hub")
        self.assertEqual(ring.count('class="d-tick"'), 24)
        # The hand is the time of the read: 12:00 points straight down, and the rim is thicker up to it.
        self.assertIn('<path class="d-hand" d="M156.0 196.0L156.0 294.0"/>', ring)
        self.assertIn('<path class="d-gone" d="M156.0 24.0A132 132 0 0 1 156.0 288.0">', ring)
        self.assertIn('<text class="d-clock" x="156" y="159" text-anchor="middle">12:00</text>', ring)
        self.assertEqual(self.titles(ring, "d-meet"), ["Planning, 09:00 to 09:30", "Roadmap, 16:00 to 17:00"])
        self.assertEqual(self.titles(ring, "d-meet tent"), ["Lunch walk, 12:00 to 12:45, not answered"])
        self.assertEqual(self.titles(ring, "d-meet no"), ["Vendor sync, 15:00 to 15:30, declined"])
        # launchd keeps one result per job: the newest slot behind the hand shows it, and a slot ahead has not run.
        self.assertEqual(self.titles(ring, "d-job"), ["backup-nightly, 02:10, last run ok", "feed-sweep, 06:00",
                                                      "feed-sweep, 18:00, not run yet"])
        self.assertEqual(self.titles(ring, "d-job failed"), ["feed-sweep, 12:00, failed with exit 1"])
        self.assertEqual(self.titles(ring, "d-run"), ["sd:428, started 10:03, due 11:33", "sd:431, started 11:23, due 12:38"])
        self.assertEqual(self.titles(ring, "d-late"), ["sd:428, 27m over budget"])
        self.assertNotIn("d-unread", ring)
        self.assertNotIn("Tomorrow", ring + side)
        rest, earlier = side.split('<details class="dial-fold">')
        self.assertIn("<b>Next:</b> sd:431 is due at <time>12:38</time>, in 38m.", rest)
        self.assertEqual(self.rows(rest), [
            ("all day", "Offsite", "meeting"), ("11:33", "sd:428 over budget, example/gadgets", "teammate"),
            ("12:00", "Lunch walk, 45 min", "meeting, not answered"), ("12:38", "sd:431 due, example/widgets", "builder"),
            ("15:00", "Vendor sync, 30 min", "meeting, declined"), ("16:00", "Roadmap, 60 min", "meeting"),
            ("18:00", "feed-sweep", "job")])
        self.assertIn("<summary>Earlier today, 4 marks</summary>", earlier)
        self.assertEqual(self.rows(earlier), [
            ("02:10", "backup-nightly, last run ok", "job"), ("06:00", "feed-sweep", "job"),
            ("09:00", "Planning, 30 min", "meeting"), ("12:00", "feed-sweep, failed with exit 1", "job")])
        # Each row is a link, and a declined meeting is struck through.
        self.assertRegex(rest, r'<li class="declined"><a href="/calendar" data-k="\d+"><time>15:00</time>')
        self.assertRegex(rest, r'<a href="[^"]*431" data-k="\d+"><time>12:38</time>')
        self.assertRegex(rest, r'<a href="/jobs#view=jobs" data-k="\d+"><time>18:00</time>')
        self.assertIn("5 meetings, 4 job slots, 2 builder runs", out["sum"])
        self.assertIn('Meetings: Calendar, read <time datetime="2026-09-06T11:59:00.000Z">11:59</time>', earlier)
        self.assertIn("Jobs: launchd slots and the last result; 1 job that runs more often is on Jobs, not drawn", earlier)

    def legend(self, html):
        return re.findall(r'<li><svg class="[^"]*" width="14" height="14" aria-hidden="true"><\w+ class="([^"]+)"[^>]*/></svg>([^<]+)</li>', html)

    def test_each_chart_has_a_legend_of_the_mark_styles_it_draws(self):
        """sd:16283 (operator 2026-12-28): the outlines, dashes and hatches had no key on the page."""
        read = "R.dial = ELS['dial-marks'].html; R.track = ELS['track-marks'].html; R.plot = ELS['track-plot'].html; R.hidden = [ELS['dial-marks'].hidden, ELS['track-marks'].hidden];"
        out = self.run_page(self.SHOW + read, before=self.PLUGIN, after=self.DAY % json.dumps(TheTimeline.ACTIVITY))["R"]
        self.assertEqual(self.legend(out["dial"]), [
            ("d-meet", "Meetings"), ("d-meet tent", "Meeting, maybe or not answered"), ("d-meet no", "Declined meeting"),
            ("d-job", "Jobs"), ("d-job failed", "Failed job"), ("d-run", "Builders"),
            ("d-late", "Builder past due"), ("d-gone", "Day so far")])
        drawn = set(re.findall(r'<path class="([^"]+)" data-k=', out["ring"]))
        self.assertEqual({cls for cls, _ in self.legend(out["dial"])} - {"d-gone"}, drawn, "a style with no legend, or the reverse")
        shapes = {cls.strip() for cls, _ in self.legend(out["track"])}
        plotted = {re.sub(r" (ok|queued|unknown)$", "", cls) for cls in
                   re.findall(r'class="(land|fail|brief|sess|tick \w+)"', out["plot"])}
        self.assertTrue(plotted)
        self.assertEqual(shapes, plotted, "the chart's legend names what it draws")
        self.assertEqual(out["hidden"], [False, False])
        # A ring is named with nothing on it; a style the day does not draw is not in the legend.
        out = self.run_page(self.QUIET + self.SHOW + read, before=self.PLUGIN, after=self.DAY % json.dumps(TheTimeline.ACTIVITY))["R"]
        self.assertEqual(self.legend(out["dial"]), [("d-meet", "Meetings"), ("d-job", "Jobs"),
                                                    ("d-run", "Builders"), ("d-gone", "Day so far")])
        # With no calendar there is no meetings ring to name.
        out = self.run_page(self.QUIET + self.SHOW + read, after=self.DAY % json.dumps(TheTimeline.ACTIVITY))["R"]
        self.assertEqual(self.legend(out["dial"])[:2], [("d-job", "Jobs"), ("d-run", "Builders")])

    def test_each_ring_of_the_day_has_its_own_colour(self):
        """sd:16306 (operator 2026-12-28): the marks were three greys. The ring and its marks, so its legend swatch
        too, take one colour; a failed job and a late builder keep the state colours."""
        ring = self.dial(self.QUIET)["ring"]
        self.assertEqual(re.findall(r'<circle class="d-band" data-band="(\w+)"', ring), ["run", "job", "meet"])
        css = (V2 / "static" / "today.css").read_text(encoding="utf-8")
        for band in ("meet", "job", "run"):
            with self.subTest(band=band):
                self.assertEqual(len(re.findall(rf"--ring-{band}: light-dark\(oklch", css)), 1)
                self.assertRegex(css, rf"\.dial \.d-{band} {{ fill: var\(--ring-{band}\);")
                self.assertRegex(css, rf'\.d-band\[data-band="{band}"\] {{ stroke: color-mix\(in oklab, var\(--ring-{band}\)')
        self.assertIn(".dial .d-job.failed { fill: var(--color-warning); }", css)
        self.assertRegex(css, r"\.dial \.d-late {[^}]*stroke: var\(--color-caution\)")

    def test_a_chart_not_read_shows_no_legend(self):
        self.doc["track"] = {"error": "database is locked"}
        out = self.run_page("R.hidden = ELS['track-marks'].hidden; R.html = ELS['track-marks'].html;")["R"]
        self.assertEqual((out["hidden"], out["html"]), (True, ""))

    def test_a_marks_tip_says_why_the_job_failed_and_what_is_not_kept(self):
        """sd:16092 (operator 2026-12-27): the hover on a slot says what it was and why it may have failed."""
        out = self.dial("DOC0.jobs_day.rows[0].why = 'log written 11:58 · triage: network, no route to host';"
                        " DOC0.jobs_day.rows.push({ name: 'twin', state: 'idle', last_exit: 0, last_signal: null, per_day: 1, slots: [at(0)] });")
        tips = re.findall(r'data-k="\d+" d="[^"]+" data-tip="([^"]*)"', out["ring"])
        failed = "feed-sweep, 12:00, failed with exit 1\nWhy: log written 11:58 · triage: network, no route to host"
        self.assertEqual([tip for tip in tips if "12:00, failed" in tip], [f"{failed}\ntwin, 12:00, last run ok"] * 2,
                         "two jobs of one minute share a mark, so each tip names both")
        self.assertIn("feed-sweep, 06:00\nResult not kept: launchd holds only the last one", tips)
        self.assertIn("feed-sweep, 18:00, not run yet", tips)
        # The row beside the ring is a link, so the same reason shows on its keyboard focus.
        self.assertIn(f'data-tip="{failed}"', out["side"])
        self.assertNotIn("<title>feed-sweep", out["ring"], "the browser's own tip would show over this one")

    def test_a_full_day_folds_the_rows_after_the_next_eight(self):
        # A machine with fifty job slots a day: the list beside the ring stays short, and the fold holds the rest.
        out = self.dial("DOC0.jobs_day.rows.push({ name: 'sweeper', state: 'idle', last_exit: 0, last_signal: null, per_day: 12,"
                        " slots: Array.from({ length: 12 }, (_, i) => at(30 + 50 * i)) });")
        rest, later, earlier = out["side"].split('<details class="dial-fold">')
        self.assertEqual(len(self.rows(rest)), 8)
        self.assertIn("<summary>Later today, 11 more</summary>", later)
        self.assertEqual(len(self.rows(later)), 11)
        self.assertEqual(self.rows(later)[-1], ("21:40", "sweeper", "job"))
        self.assertIn("<summary>Earlier today, 4 marks</summary>", earlier)
        self.assertEqual(len(self.titles(out["ring"], "d-job")), 15, "every slot keeps its mark")

    RUNS = ("DOC0.builders.rows.push(aRun(5, 450, 'example/docs', -200, -10)); DOC0.runs_day = { error: '', rows: [ended(5, [450], 'ended', -200, -90),"
            " ended(6, [441, 442], 'landed', -300, -240), ended(7, [443], 'failed', -900, -600), ended(8, [444], 'blocked', -60, -50),"
            " ended(9, [445], 'cancelled', -30, -20, { teammate: true }), ended(10, [446], 'ended', -1000, -800)] };")

    def test_a_finished_run_stays_on_the_ring_as_a_past_mark(self):
        """sd:16445 (operator 2026-12-29): the ring drew the runs in progress alone, so a builder left it once it ended."""
        out = self.dial(self.RUNS)
        ring = out["ring"]
        self.assertEqual({kind: self.titles(ring, f"d-run {kind}") for kind in ("landed", "ended", "failed", "blocked", "cancelled")}, {
            "landed": ["sd:441+1, 07:00 to 08:00, landed"], "ended": ["sd:450, 08:40 to 10:30, ended"],
            "failed": ["sd:443, 21:00 to 02:00, failed"],
            "blocked": ["sd:444, 11:00 to 11:10, blocked"], "cancelled": ["sd:445, 11:30 to 11:40, cancelled"]},
            "a run that ended yesterday, sd:446, is not on the day")
        self.assertEqual(self.titles(ring, "d-run"), ["sd:428, started 10:03, due 11:33", "sd:431, started 11:23, due 12:38"],
                         "a running one as before; sd:450 ended, so its run waiting in the lane is no second arc")
        # From 07:00 to 08:00 on the inner band; a run from before midnight starts at the top.
        self.assertRegex(ring, r'<path class="d-run landed" data-k="\d+" d="M223\.6 174\.1A70 70 0 0 1 216\.6 191\.0L')
        self.assertRegex(ring, r'<path class="d-run failed" data-k="\d+" d="M156\.0 86\.0A70 70 0 0 1 191\.0 95\.4L')
        rest, earlier = out["side"].split('<details class="dial-fold">')
        self.assertEqual([row for row in self.rows(earlier) if row[2] in ("builder", "teammate")], [
            ("02:00", "sd:443 failed, started 21:00, example/widgets", "builder"),
            ("08:00", "sd:441+1 landed, started 07:00, example/widgets", "builder"),
            ("10:30", "sd:450 ended, started 08:40, example/widgets", "builder"),
            ("11:10", "sd:444 blocked, started 11:00, example/widgets", "builder"),
            ("11:40", "sd:445 cancelled, started 11:30, example/widgets", "teammate")])
        self.assertNotIn("sd:450", rest)
        self.assertRegex(earlier, r'<a href="[^"]*441" data-k="\d+"><time>08:00</time><span class="g g-ok"')
        self.assertRegex(earlier, r'<a href="[^"]*443" data-k="\d+"><time>02:00</time><span class="g g-warning"')
        self.assertIn("5 meetings, 4 job slots, 7 builder runs", out["sum"])
        self.assertIn("Builders: start to end, or to due while one runs", earlier)

    def test_a_requeued_build_shows_its_ended_run_and_its_running_one(self):
        """Review of sd:16445: the ring hid a running run whose build had an ended one, as it matched them by build."""
        ring = self.dial("DOC0.builders.rows = [aRun(5, 450, 'example/docs', -60, 30)];"
                         " DOC0.runs_day = { error: '', rows: [{ ...ended(5, [450], 'blocked', -200, -90), run: 'r4' }] };")["ring"]
        self.assertEqual(self.titles(ring, "d-run blocked"), ["sd:450, 08:40 to 10:30, blocked"])
        self.assertEqual(self.titles(ring, "d-run"), ["sd:450, started 11:00, due 12:30"])

    def test_each_end_of_a_run_has_its_own_style_and_legend_line(self):
        out = self.run_page(self.RUNS + self.SHOW + "R.legend = ELS['dial-marks'].html;", before=self.PLUGIN,
                            after=self.DAY % json.dumps(TheTimeline.ACTIVITY))["R"]
        self.assertEqual([line for line in self.legend(out["legend"]) if line[0].startswith("d-run")], [
            ("d-run", "Builders"), ("d-run landed", "Landed build"), ("d-run ended", "Build ended, not landed"),
            ("d-run failed", "Failed build"), ("d-run blocked", "Blocked build"), ("d-run cancelled", "Cancelled build")])
        css = (V2 / "static" / "today.css").read_text(encoding="utf-8")
        looks = [re.findall(rf"\.dial \.d-run\.{kind} {{ ([^}}]+)}}", css) for kind in ("landed", "ended", "failed", "blocked", "cancelled")]
        self.assertEqual([len(look) for look in looks], [1] * 5)
        self.assertEqual(len({look[0] for look in looks}), 5)
        self.assertLess(out["ring"].rindex('class="d-run cancelled"'), out["ring"].index('class="d-run" '), "a running arc lies over a finished one")

    def test_finished_runs_that_were_not_read_hatch_the_band_and_say_so(self):
        out = self.dial("DOC0.runs_day = { rows: [], error: 'database is locked' };")
        self.assertEqual(re.findall(r'<circle class="d-unread" data-band="(\w+)"', out["ring"]), ["run"])
        self.assertIn("<b>Finished builder runs were not read:</b> database is locked.", out["side"])
        self.assertIn("builder runs not read", out["sum"])
        self.assertEqual(len(self.titles(out["ring"], "d-run")), 2, "the running ones still draw")
        gone = self.dial(self.QUIET + "delete DOC0.runs_day;")
        self.assertIn("<b>Finished builder runs were not read:</b> the document carried no finished run.", gone["side"])
        self.assertNotIn("Nothing on the day yet", gone["side"])

    def test_a_run_overdue_since_yesterday_still_draws_its_overrun(self):
        out = self.dial("DOC0.builders.rows = [aRun(9, 440, 'example/docs', -1000, -800)];")
        ring = out["ring"]
        self.assertEqual(self.titles(ring, "d-run"), [], "its planned time was yesterday")
        self.assertRegex(ring, r'<path class="d-late" data-k="\d+" d="M156\.0 86\.0A70 70 0 0 1 156\.0 226\.0L[^"]+" data-tip="sd:440, 13h 20m past its usual time"/>')
        self.assertIn(("22:40", "sd:440 past its usual time, example/docs", "builder"), self.rows(out["side"]))

    def test_the_dial_asks_no_agenda_without_the_plugin(self):
        out = self.dial(plugin=False)
        self.assertEqual(out["gets"], ["/api/now", "/api/activity?range=7d"], "the page asks no agenda")
        # The ring closes up: two bands, so the rim is one band nearer the hub.
        self.assertIn('<svg class="dial" width="252" height="252"', out["ring"])
        self.assertNotIn("d-meet", out["ring"])
        self.assertNotIn('data-band="meet"', out["ring"])
        self.assertEqual(self.titles(out["ring"], "d-run")[1:], ["sd:431, started 11:23, due 12:38"])
        self.assertNotIn("Meetings", out["side"])
        self.assertNotIn("meeting", out["sum"])
        self.assertIn("4 job slots, 2 builder runs", out["sum"])

    def test_an_agenda_not_read_hatches_its_band(self):
        down = "No calendar was read: personal: the calendar was not read: TimeoutError: no answer in 20 s."
        for name, answer, why in (
                ("the read fails", "ANSWER0 = ANSWER; ANSWER = p => p === '/api/calendar/agenda' ? [502, { error: 'the plugin did not answer' }] : ANSWER0(p);",
                 "<b>Meetings were not read:</b> the plugin did not answer."),
                ("down", f"AGENDA.state = 'down'; AGENDA.reason = {json.dumps(down)}; AGENDA.unread = ['personal', 'work']; AGENDA.rows = [];",
                 f"<b>Meetings were not read:</b> {down}"),
                ("unknown", "AGENDA.state = 'unknown'; AGENDA.rows = [];", "<b>Meetings were not read:</b> the calendar answered unknown."),
                ("in part", "AGENDA.state = 'partial'; AGENDA.reason = 'Not every calendar was read: personal: no Google account is set.'; AGENDA.unread = ['personal'];",
                 "<b>Meetings, in part:</b> Not every calendar was read: personal: no Google account is set.")):
            with self.subTest(name):
                out = self.dial(answer)
                ring = out["ring"]
                self.assertEqual(ring.count('<circle class="d-unread" data-band="meet"'), 1, "the meetings band is hatched")
                self.assertIn(why, out["side"], "the key says why")
                self.assertIn("meetings not read", out["sum"])
                # The other bands draw.
                self.assertEqual(ring.count('class="d-unread"'), 1)
                self.assertEqual(len(self.titles(ring, "d-job")), 3)
                self.assertEqual(self.titles(ring, "d-run")[1:], ["sd:431, started 11:23, due 12:38"])
                self.assertNotIn("Nothing on the day yet", out["side"])
                # A calendar read in part still draws what it read, on the hatch.
                self.assertEqual(len(self.titles(ring, "d-meet")), 2 if name == "in part" else 0)

    def test_read_again_on_the_timeline_reads_the_agenda_again(self):
        """sd:15865: the agenda was asked only when the Timeline showed, so one that failed stayed "Meetings were not
        read" with the old error until the view changed: Read again read Today and the Activity lanes, never the agenda."""
        asked = "OUT.gets.filter(p => p === '/api/calendar/agenda').length"
        out = self.run_page(f"""ANSWER0 = ANSWER; ANSWER = p => p === '/api/calendar/agenda' ? [502, {{ error: 'the plugin did not answer' }}] : ANSWER0(p);
showTimeline(); await flush(); R.failed = ELS['dial-side'].html; ANSWER = ANSWER0;
window.shell.view.current = () => 'timeline'; window.PAGE_AGAIN.run(); await flush(); R.asked = {asked}; R.side = ELS['dial-side'].html;
window.shell.view.current = () => 'now'; window.PAGE_AGAIN.run(); await flush(); R.elsewhere = {asked};""",
                            before=self.PLUGIN, after=self.DAY % json.dumps(TheTimeline.ACTIVITY))["R"]
        self.assertIn("<b>Meetings were not read:</b> the plugin did not answer.", out["failed"])
        self.assertEqual(out["asked"], 2, "Read again on the Timeline asks the agenda again")
        self.assertNotIn("Meetings were not read", out["side"])
        self.assertIn("Lunch walk", out["side"])
        self.assertEqual(out["elsewhere"], 2, "Read again on another view asks no agenda")

    def test_the_palettes_read_again_on_the_timeline_asks_the_agenda_too_and_waits_for_none(self):
        """sd:15865: Today has two Read Today again, the header's and the command palette's, and only the header's asked
        the agenda again on the Timeline. Both run one function. It does not wait for the agenda: the dial draws when
        the agenda answers."""
        asked = "OUT.gets.filter(p => p === '/api/calendar/agenda').length"
        out = self.run_page(f"""ANSWER0 = ANSWER; ANSWER = p => p === '/api/calendar/agenda' ? new Promise(() => {{}}) : ANSWER0(p);
window.shell.view.current = () => 'timeline'; R.before = {asked}; R.done = false;
refresh().then(() => {{ R.done = true; }}); await flush(); R.asked = {asked};
R.same = window.PAGE_AGAIN.run === window.PAGE_COMMANDS.find(c => c.label === 'Read Today again').run;""",
                            before=self.PLUGIN, after=self.DAY % json.dumps(TheTimeline.ACTIVITY))["R"]
        self.assertEqual(out["before"], 0)
        self.assertEqual(out["asked"], 1, "the palette's Read Today again asks the agenda on the Timeline")
        self.assertTrue(out["done"], "Read again does not wait for the agenda")
        self.assertTrue(out["same"], "the header and the palette run one function")

    def test_an_agenda_still_being_read_is_hatched_and_never_a_free_day(self):
        out = self.dial(self.QUIET + "ANSWER0 = ANSWER; ANSWER = p => p === '/api/calendar/agenda' ? new Promise(() => {}) : ANSWER0(p);")
        self.assertEqual(out["ring"].count('<circle class="d-unread" data-band="meet"'), 1)
        self.assertIn("<b>Meetings were not read:</b> the calendar is being read.", out["side"])
        self.assertNotIn("Nothing on the day yet", out["side"])

    def test_the_day_chart_has_its_help_on_hover(self):
        """sd:15969 (operator 2026-12-26): "add hover help for the The day chart". The heading holds the page's own help
        control; its text says what the ring shows."""
        page = (V2 / "today.html").read_text(encoding="utf-8")
        found = re.search(r'<h2 id="dial-h">The day <button class="help" type="button" aria-label="Help: The day" data-help="([^"]*)">\s*'
                          r'<svg class="i" aria-hidden="true"><use href="#i-circle-help"/></svg></button></h2>', page)
        assert found is not None, "the day chart has no help"
        for said in ("24-hour ring, midnight at the top", "The hand is the time of the read", "when the Calendar plugin is installed",
                     "job slots", "builder runs", "was not read", "the same facts and are the links"):
            self.assertIn(said, found.group(1))

    def test_an_empty_day_says_so(self):
        out = self.dial(self.QUIET)
        ring = out["ring"]
        self.assertIn("<b>Nothing on the day yet.</b> No meeting, job slot or builder run.", out["side"])
        self.assertEqual((ring.count('class="d-tick"'), ring.count('class="d-hand"')), (24, 1), "ticks and the hand")
        for mark in ("d-meet", "d-job", "d-run", "d-late", "d-unread"):
            self.assertNotIn(mark, ring)
        self.assertNotIn("<b>Next:</b>", out["side"])
        self.assertIn("0 meetings, 0 job slots, 0 builder runs", out["sum"])

    def test_jobs_or_runs_that_were_not_read_hatch_their_band(self):
        out = self.dial("DOC0.jobs_day = { rows: [], error: 'launchctl did not answer' }; DOC0.builders = { rows: [], error: 'database is locked' };")
        self.assertEqual(re.findall(r'<circle class="d-unread" data-band="(\w+)"', out["ring"]), ["run", "job"])
        self.assertIn("<b>Job slots were not read:</b> launchctl did not answer.", out["side"])
        self.assertIn("<b>Builder runs were not read:</b> database is locked.", out["side"])
        self.assertIn("5 meetings, job slots not read, builder runs not read", out["sum"])
        self.assertEqual(len(self.titles(out["ring"], "d-meet")), 2, "the meetings still draw")

    def test_a_day_that_was_not_read_says_so(self):
        out = self.dial("ANSWER = () => [500, { error: 'the store did not answer' }]; refresh(); await flush();")
        self.assertEqual(out["ring"], "")
        self.assertIn("<b>The day was not read:</b> the store did not answer.", out["side"])

    def test_the_row_under_focus_or_the_pointer_marks_its_arc(self):
        out = self.run_page(self.SHOW + """R.before = R.ring.includes('d-sel');
const k = /<a href="[^"]*431" data-k="(\\d+)"/.exec(R.side)[1];
point('focusin', k); R.focus = ELS['dial-ring'].html; point('focusout', null); R.blur = ELS['dial-ring'].html.includes('d-sel');
point('pointerover', k); R.over = ELS['dial-ring'].html.includes('d-sel'); point('pointerout', null); R.out = ELS['dial-ring'].html.includes('d-sel'); R.k = k;""",
                            before=self.PLUGIN, after=self.DAY % json.dumps(TheTimeline.ACTIVITY))["R"]
        self.assertEqual((out["before"], out["blur"], out["over"], out["out"]), (False, False, True, False))
        self.assertEqual(out["focus"].count(f'<path class="d-sel" data-k="{out["k"]}"'), 1)

    def test_the_dial_waits_for_the_timeline_and_asks_the_agenda_each_time_it_shows(self):
        out = self.run_page("""R.first = ELS['dial-ring'] ? ELS['dial-ring'].html : null; R.early = OUT.gets.slice();
showTimeline(); await flush(); refresh(); await flush(); R.read = OUT.gets.filter(p => p === '/api/calendar/agenda').length;
R.hand = ELS['dial-ring'].html.includes('d-hand'); showTimeline(); await flush(); R.again = OUT.gets.filter(p => p === '/api/calendar/agenda').length;""",
                            before=self.PLUGIN, after=self.DAY % json.dumps(TheTimeline.ACTIVITY))["R"]
        self.assertIsNone(out["first"], "nothing is drawn while the Timeline view is hidden")
        self.assertEqual(out["early"], ["/api/now"], "the dial adds no read to the first paint")
        self.assertEqual((out["read"], out["hand"], out["again"]), (1, True, 2), "a read of Today moves the hand and asks no agenda")


class TheUnreadLamps(ReaderCase):
    """sd:5939: a source read only in part keeps its counts on its lamp but reads unknown, never ok; the Sessions lamp
    reads unknown when a live-session source was not read."""

    def setUp(self):
        super().setUp()
        self.doc["needs"] = now_screen.needs(
            [*self.doc["needs"], {**now_screen.unread_row("lane", {"pack": "sd-ship gave no answer"}), "band": "broken"},
             {**now_screen.unread_row("live", {"herdr": "herdr did not answer"}), "band": "broken"}],
            work=[], live=set(), today=NOW[:10], lanes=[lane(rows=[blocked(5780)])], briefs=[])
        self.doc["lane"] = {**self.doc["lane"], "blocked": 1, "unread": 1, "unread_why": "pack: sd-ship gave no answer"}

    def test_a_lane_read_in_part_and_an_unread_live_source_read_unknown(self):
        out = self.run_page("""const lane = El('div'), val = El('span'); lane.dataset = { src: 'lane' }; lane.querySelector = () => val;
document.querySelectorAll = sel => sel === '.cell[data-src]' ? [lane] : [];
refresh(); await flush();
R.lane = [lane.dataset.state, lane.title, val.html]; const ses = ELS['lamp-sessions']; R.ses = [ses.dataset.state, ses.title];""")
        state, title, text = out["R"]["lane"]
        self.assertEqual((state, title), ("unknown", HELP["lane"] + "\npack: sd-ship gave no answer"))
        self.assertIn("<b>1</b> stuck", text)
        self.assertEqual(out["R"]["ses"], ["unknown", HELP["sessions"] + "\nherdr: herdr did not answer"])


class TheSnoozedDarkLamps(ReaderCase):
    """sd:5954: a dark row snoozes now; a snoozed one still makes its lamp read unknown, never ok (sd:5939)."""

    def test_a_snoozed_dark_row_keeps_its_lamp_unknown(self):
        for source, lamp in (("lane", "lane"), ("live", "sessions")):
            held = {**now_screen.unread_row(source, {"pack": "no answer"}), "band": "broken", "lamp": lamp,
                    "seen": "0" * 16, "until": "2026-09-07T08:00:00Z"}
            self.doc["snoozed"] = [held]
            out = self.run_page("""const lane = El('div'), val = El('span'); lane.dataset = { src: 'lane' }; lane.querySelector = () => val;
document.querySelectorAll = sel => sel === '.cell[data-src]' ? [lane] : [];
refresh(); await flush();
R.lane = lane.dataset.state; R.ses = ELS['lamp-sessions'].dataset.state;""")
            with self.subTest(source=source):
                self.assertEqual(out["R"]["lane" if lamp == "lane" else "ses"], "unknown")


class TheFix(ReaderCase):
    """sd:3456: Fix on a work row Today lists posts /api/sessions/items/<id>/fix with the revision the Now read gave."""

    def setUp(self):
        super().setUp()
        from sd_db import workflow

        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.task = self.item("Write the brief", kind="task", status="in_progress")
        self.report = self.item("nightly: needs attention", kind="report", status="in_progress")
        jobs = JobsBackend(root.name, jobs=[("nightly-sync", "failed", 7, None)])
        self.doc = now_screen.document(self.connection, now=NOW, jobs=jobs,
                                       fleet=lambda area: fleet_document(area, repos=[repo("pushy", ahead=1)]))
        self.revisions = {n: workflow.item_state(self.connection, n)["revision"] for n in (self.task, self.report)}

    def test_fix_asks_first_names_the_session_by_the_item_kind_and_posts_the_revision(self):
        out = self.run_page(f"""ANSWER = (path, body) => path.endsWith('/fix') ? [200, {{ revision: 'e'.repeat(64), fix: {{ session: 'builder', pane: 'w9:p1' }} }}] : [200, DOC0];
R.task = cmd('work item.fix').consequence(C.get('item:{self.task}')); R.report = cmd('work item.fix').consequence(C.get('item:{self.report}'));
R.on = cmd('work item.fix').when(C.get('item:{self.task}')) === true; // a listed work row is open, so Fix is always on
shellRun(cmd('work item.fix'), C.get('item:{self.task}')); await flush();""")
        self.assertIn(f"Opens a Claude session on #{self.task} in herdr", out["R"]["task"])
        self.assertIn(f"Opens a Claude session on report #{self.report} in herdr. It finds the cause", out["R"]["report"])
        self.assertTrue(out["R"]["on"])
        self.assertEqual(out["confirms"], ["work item.fix"])
        self.assertEqual(out["posts"], [[f"/api/sessions/items/{self.task}/fix", {"revision": self.revisions[self.task]}, 64]])
        self.assertEqual(out["toasts"][-1]["msg"], f"Fix started · #{self.task} · builder session in herdr pane w9:p1")
        self.assertEqual(out["gets"], ["/api/now", "/api/now"])

    def test_fix_on_a_report_with_an_expired_login_opens_its_credentials_row(self):
        """sd:6964: a job alert whose log shows claude signed out gets Fix, first, to Health > Credentials' claude row;
        a report with no login cause keeps Acknowledge first, and Fix there is the Reports page's (pack sd:7683)."""
        from sd_db import reporting

        def report(job, text):
            return reporting.ingest(self.connection, job=job, run_id="r1", started="2026-09-06T09:00:00Z",
                                    ended="2026-09-06T09:01:00Z", exit_code=1, text=text, source_path="/tmp/x.log",
                                    attention=True, attention_basis="job exited 1")["item"]["id"]
        login = report("blog-idea-accept", "[blog-idea-accept] 2026-09-28T12:01:09-0600 agent: claude\n"
                                           "Not logged in · Please run /login\n[blog-idea-accept] FAILED rc=1\n")
        plain = report("nas-full-copy", "mirror failed\n")
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.doc = now_screen.document(self.connection, now=NOW, jobs=JobsBackend(root.name, jobs=[]),
                                       fleet=lambda area: fleet_document(area, repos=[]))
        out = self.run_page(f"""const fix = cmd('report.fix'), ack = cmd('today.report.ack'), o = C.get('report:{login}'), p = C.get('report:{plain}');
R.primary = [fix.primary(o), ack.primary(o), fix.primary(p), ack.primary(p)]; R.off = fix.when(p);
// The stand-in's href only reads; this one records where the page goes.
location = {{ search: location.search, set href(u) {{ R.href = u; }}, get href() {{ return R.href; }} }};
shellRun(fix, o); await flush();""")
        self.assertEqual(out["R"]["href"], "/jobs?area=cred&row=cred%3Aclaude#view=jobs")
        self.assertEqual(out["toasts"][-1]["msg"], "Jobs opens on claude")
        self.assertEqual((out["posts"], out["confirms"]), ([], []))
        self.assertEqual(out["R"]["primary"], [True, False, False, True])
        self.assertIs(out["R"]["off"], True)

    def test_fix_on_a_report_is_the_reports_debug_session_unless_another_session_has_it(self):
        """pack sd:7683: a report row offers Fix as Reports does, a debug session posted with the read's revision, beside
        Acknowledge; a report another session took names who has it, in the row and Details, and offers no Fix."""
        from sd_db import reporting, workflow, writes

        def report(job):
            return reporting.ingest(self.connection, job=job, run_id="r1", started="2026-09-06T09:00:00Z",
                                    ended="2026-09-06T09:01:00Z", exit_code=1, text="mirror failed\n", source_path="/tmp/x.log",
                                    attention=True, attention_basis="job exited 1")["item"]["id"]
        plain, taken = report("nas-full-copy"), report("hoa-core-bills")
        writes.transition(self.connection, taken, "in_progress", who="hub-triage", reason="triage")
        revision = workflow.item_state(self.connection, plain)["revision"]
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.doc = now_screen.document(self.connection, now=NOW, jobs=JobsBackend(root.name, jobs=[]),
                                       fleet=lambda area: fleet_document(area, repos=[]))
        out = self.run_page(ICONS + f"""ANSWER = (path, body) => path.endsWith('/fix') ? [200, {{ revision: 'e'.repeat(64), fix: {{ session: 'debug', pane: 'w9:p1' }} }}] : [200, DOC0];
refresh(); await flush();
const fix = cmd('report.fix'), o = C.get('report:{plain}'), t = C.get('report:{taken}');
R.drawn = OUT.drawn['report:{plain}']; R.plain = icons('report:{plain}'); R.taken = icons('report:{taken}');
R.off = fix.when(t); R.says = fix.consequence(o);
window.PAGE_LIST.select('report:{taken}'); R.details = ELS.details.html;
shellRun(fix, o); await flush();""")
        self.assertTrue(out["R"]["drawn"], "a report row draws its icon actions, Fix beside Acknowledge")
        self.assertEqual([c for c, _, _ in out["R"]["plain"]], ["report.fix", "today.report.ack"])
        self.assertEqual([c for c, _, _ in out["R"]["taken"]], ["today.report.ack"])
        self.assertEqual(out["R"]["off"], "hub-triage has it (in_progress): open its session in herdr, or Fix it from Reports")
        self.assertIn(f"Opens a Claude session on report #{plain} in herdr", out["R"]["says"])
        self.assertIn("hub-triage has it (in_progress)", out["R"]["details"])
        self.assertEqual(out["confirms"], ["report.fix"])
        self.assertEqual(out["posts"], [[f"/api/sessions/items/{plain}/fix", {"revision": revision}, 64]])
        self.assertEqual(out["toasts"][-1]["msg"], f"Fix started · #{plain} · debug session in herdr pane w9:p1")

    def test_a_stale_fix_reads_now_again_and_says_why(self):
        out = self.run_page("""ANSWER = (path, body) => path.endsWith('/fix') ? [409, { error: 'item changed; reload it before applying this change', reload: true }] : [200, DOC0];
shellRun(cmd('work item.fix'), C.get('item:""" + str(self.task) + """')); await flush();""")
        self.assertEqual(len(out["posts"]), 1)
        self.assertEqual(out["gets"], ["/api/now", "/api/now"])
        self.assertIn("reload it", out["toasts"][-1]["msg"])

    def test_a_pr_attention_row_opens_its_pull_in_a_new_tab_and_another_report_has_no_link(self):
        """pack sd:7776: a pr-attention row in Needs you carries its pull's address (`places.pull_url`), and the row draws
        an Open PR icon link beside its actions; a report with no pull draws none."""
        from sd_db import reporting

        url = "https://github.com/example/bench/pull/617"

        def report(job, basis):
            return reporting.ingest(self.connection, job=job, run_id="r1", started="2026-09-06T09:00:00Z",
                                    ended="2026-09-06T09:01:00Z", exit_code=0 if job == "pr-attention" else 1,
                                    text="ran\n", source_path="sd shadow sync", attention=True,
                                    attention_basis=basis)["item"]["id"]
        pull, plain = report("pr-attention", f"review_requested {url}"), report("nas-full-copy", "job exited 1")
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.doc = now_screen.document(self.connection, now=NOW, jobs=JobsBackend(root.name, jobs=[]),
                                       fleet=lambda area: fleet_document(area, repos=[]))
        rows = {row["id"]: row for row in self.doc["needs"]}
        self.assertEqual((rows[f"report:{pull}"]["pr_url"], rows[f"report:{plain}"]["pr_url"]), (url, None))
        out = self.run_page("refresh(); await flush(); R.rows = ELS.rows.html;")
        line = {i: re.search(rf'<tr data-id="report:{i}".*?</tr>', out["R"]["rows"], re.S).group(0) for i in (pull, plain)}
        self.assertIn(f'<a class="icon-btn" href="{url}" target="_blank" rel="noopener noreferrer" '
                      'aria-label="Open the pull request on GitHub"', line[pull])
        self.assertNotIn("<a class=\"icon-btn\"", line[plain])


class ThePullAttentionGroup(ReaderCase):
    """sd:14703: three open pr-attention reports are one look group row, drawn closed; it opens to each report with its
    Open PR link, the Reports lamp counts the reports, not the group, and the group's Open goes to their reports."""

    def setUp(self):
        super().setUp()
        from sd_db import reporting

        self.urls = [f"https://github.com/example/bench/pull/{n}" for n in (1, 2, 3)]
        self.items = [reporting.ingest(self.connection, job="pr-attention", run_id=f"r{n}", started="2026-09-06T09:00:00Z",
                                       ended="2026-09-06T09:01:00Z", exit_code=0, text="ran\n", source_path="sd shadow sync",
                                       attention=True, attention_basis=f"review_requested {url}")["item"]["id"]
                      for n, url in enumerate(self.urls)]
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.doc = now_screen.document(self.connection, now=NOW, jobs=JobsBackend(root.name, jobs=[]),
                                       fleet=lambda area: fleet_document(area, repos=[]))

    def test_the_group_draws_closed_and_opens_to_each_report_with_its_pull_link(self):
        out = self.run_page(TheList.CLICK + """const cell = El('div'), val = El('span'); cell.dataset = { src: 'reports' };
cell.querySelector = () => val; document.querySelectorAll = sel => sel === '.cell[data-src]' ? [cell] : [];
refresh(); await flush(); R.closed = ELS.rows.html; R.lamp = val.html;
click('rows', 'toggle', 'group:pr-attention'); R.open = ELS.rows.html;
R.type = C.get('group:pr-attention').type;
location = { search: location.search, set href(u) { R.href = u; }, get href() { return R.href; } };
REG.find(c => c.id === 'today.group.open').run({ group: 'group:pr-attention' });""")
        r = out["R"]
        self.assertIn('data-toggle="group:pr-attention" aria-expanded="false"', r["closed"])
        for item in self.items:
            self.assertNotIn(f'<tr data-id="report:{item}"', r["closed"])
        self.assertIn('data-toggle="group:pr-attention" aria-expanded="true"', r["open"])
        for item, url in zip(self.items, self.urls, strict=True):
            [line] = re.findall(rf'<tr data-id="report:{item}".*?</tr>', r["open"], re.S)
            self.assertIn(f'<a class="icon-btn" href="{url}" target="_blank"', line)
        self.assertIn("<b>3</b> open", r["lamp"])
        self.assertEqual(r["type"], "item group")
        self.assertEqual(r["href"], "/jobs?job=pr-attention#view=reports")
        # sd:16360: Open leads to Jobs' Reports for this group alone, so with that plugin off it is off and says why.
        self.assertEqual(self.run_page("R.when = ['group:pr-attention', 'group:late'].map(group => REG.find(c => c.id === 'today.group.open').when({ group }));",
                                       before="window.SHELL_PAGES = { Today: '/today' };\n")["R"]["when"],
                         ["the Jobs plugin is off, and its Reports hold these", True])

    def test_a_refresh_keeps_the_selected_report_of_an_open_group(self):
        """sd:14715: newer reports pushed the selected one past the five an open group draws, so the refresh dropped
        its row and selected the first of the list, though the report was still open."""
        chosen = f"report:{self.items[0]}"
        out = self.run_page(TheList.CLICK + f"""click('rows', 'toggle', 'group:pr-attention');
window.PAGE_LIST.select({json.dumps(chosen)}); R.before = [selected(), location.search];
const g = DOC0.needs.find(r => r.id === 'group:pr-attention'), one = g.members.find(m => m.id === {json.dumps(chosen)});
g.members = [...[1, 2, 3, 4, 5].map(n => ({{ ...one, id: 'report:9' + n }})), ...g.members.filter(m => m !== one), one];
refresh(); await flush(); R.after = [selected(), location.search]; R.rows = ELS.rows.html;""")
        wanted = [[chosen], "?row=" + chosen.replace(":", "%3A")]
        self.assertEqual(out["R"]["before"], wanted)
        self.assertEqual(out["R"]["after"], wanted)
        self.assertIn('data-toggle="group:pr-attention" aria-expanded="true"', out["R"]["rows"])


class TheSnooze(ReaderCase):
    """sd:1896: Snooze on every Today row, the snoozed rows apart with Unsnooze, and the fixed times."""

    def test_snooze_posts_the_row_and_reads_now_again(self):
        out = self.run_page("""ANSWER = (path, body) => path === '/api/now' ? [200, DOC0] : [200, { key: 'k', until: body.until }];
R.types = REG.filter(c => c.id.endsWith('.snooze')).map(c => c.on);
FIELD_VALUES.until = 'snooze-week'; shellRun(cmd('repo.snooze'), C.get('ahead:pushy:1')); await flush();
R.ahead = Date.parse(OUT.posts[0][1].until) - Date.now();""")
        self.assertEqual(out["R"]["types"], ["item group", "flaky group", "job", "pull request", "repo", "sessions", "collector",
                                            "work item", "report", "mail thread", "flaky head"])
        # The row's own fingerprint goes with it, so the snooze holds only while the row reads the same.
        seen = next(row["seen"] for row in self.doc["rows"] if row["id"] == "ahead:pushy:1")
        self.assertEqual([(path, body["page"], body["row"], body["seen"]) for path, body, _ in out["posts"]],
                         [("/api/snooze", "today", "ahead:pushy:1", seen)])
        self.assertTrue(7 * 864e5 - 60e3 <= out["R"]["ahead"] <= 7 * 864e5, out["R"]["ahead"])
        self.assertEqual(out["gets"], ["/api/now", "/api/now"])

    def test_a_snoozed_row_is_drawn_apart_with_unsnooze(self):
        row = self.doc["needs"].pop()
        self.doc["snoozed"] = [{**row, "until": "2026-09-07T08:00:00+00:00"}]
        out = self.run_page("""R.rows = ELS.rows.html; R.snoozed = ELS.snoozed.html; R.obj = C.get('snoozed:ahead:pushy:1');
R.primary = REG.filter(c => c.on === 'snoozed row').map(c => c.id);""")
        self.assertNotIn("pushy", out["R"]["rows"])
        self.assertIn("Snoozed · 1", out["R"]["snoozed"])
        self.assertIn(row["what"], out["R"]["snoozed"])
        self.assertEqual(out["R"]["obj"], {"id": "snoozed:ahead:pushy:1", "type": "snoozed row", "label": row["what"],
                                           "row": "ahead:pushy:1", "until": "2026-09-07T08:00:00+00:00", "seen": row["seen"]})
        self.assertEqual(out["R"]["primary"], ["snoozed row.unsnooze"])

    ITEM = {"id": "item:7", "kind": "item", "item": 7, "what": "#7 Write the brief", "detail": "in_progress · due 2026-09-05",
            "state": "in_progress", "due": "2026-09-05", "seen": "0123456789abcdef", "rank": 5, "band": "queued", "lamp": "",
            "source": "tasks"}

    def test_a_work_item_is_a_row_that_snoozes_under_its_own_key(self):
        """sd:3271: the items `sd today` lists get the same control as a Now row, keyed today:item:<id>."""
        self.doc["needs"].append(self.ITEM)
        out = self.run_page("""ANSWER = (path, body) => path === '/api/now' ? [200, DOC0] : [200, { key: 'k', until: body.until }];
R.rows = ELS.rows.html; R.obj = C.get('item:7');
FIELD_VALUES.until = 'snooze-hour'; shellRun(cmd('work item.snooze'), C.get('item:7')); await flush();""")
        self.assertIn('<tr data-id="item:7" data-src="">', out["R"]["rows"])
        self.assertIn("in_progress · due 2026-09-05", out["R"]["rows"])
        self.assertEqual((out["R"]["obj"]["type"], out["R"]["obj"]["seen"]), ("work item", "0123456789abcdef"))
        self.assertEqual([(path, body["page"], body["row"], body["seen"]) for path, body, _ in out["posts"]],
                         [("/api/snooze", "today", "item:7", "0123456789abcdef")])
        self.assertEqual(out["gets"], ["/api/now", "/api/now"])

    # A press on a row of a table: the click its tbody listens for, as the browser's closest() answers it.
    PRESS = "const press = (t, id) => ELS[t].listeners.click[0]({ target: { closest: s => s === 'tr[data-id]' ? { dataset: { id } } : null } });\n"
    SPY = "const SEL = []; C.select = id => SEL.push(id); R.panes = []; window.shell.openPane = p => R.panes.push(p);\n"

    def test_a_work_row_selects_into_the_details_and_a_read_keeps_it(self):
        """sd:5654: a press on a work row selects it: ?row=, the shell's selection, its Details and the pane."""
        self.doc["needs"].append({**self.ITEM, "item_kind": "task"})
        out = self.run_page(self.PRESS + self.SPY + """press('rows', 'item:7'); await flush();
R.details = ELS.details.html; R.row = location.search; R.sel = SEL.slice();
refresh(); await flush(); R.again = ELS.details.html; R.now = selected(); R.row2 = location.search;""")
        details = out["R"]["details"]
        self.assertIn('<h2><a href="/items/7">#7 Write the brief</a></h2>', details)
        for fact in ("Work item · queued", "<dt>Status</dt><dd>in_progress</dd>", "<dt>Due</dt><dd>2026-09-05</dd>",
                     "<dt>Kind</dt><dd>task</dd>", "<dt>Id</dt><dd>sd:7</dd>", '<h3>Act</h3><div class="bar"></div>'):
            self.assertIn(fact, details)
        self.assertEqual((out["R"]["row"], out["R"]["sel"], out["R"]["panes"]), ("?row=item%3A7", ["item:7"], ["tab-details"]))
        self.assertIn("#7 Write the brief", out["R"]["again"])
        self.assertEqual((out["R"]["now"], out["R"]["row2"]), (["item:7"], "?row=item%3A7"))

    def test_a_part_that_failed_is_said_under_the_list_never_an_empty_one(self):
        self.doc["work_error"], self.doc["briefs_error"] = "database is locked", "no routine_briefs"
        out = self.run_page("R.unread = [ELS.unread.hidden, ELS.unread.textContent];")
        self.assertEqual(out["R"]["unread"], [False, "Work could not be read: database is locked. Read again tries again."
                                                     " Briefs could not be read: no routine_briefs. Read again tries again."])

    def test_nothing_to_do_says_so(self):
        self.doc["needs"] = []
        out = self.run_page("R.rows = ELS.rows.html; R.unread = ELS.unread.hidden;")
        self.assertIn("Nothing needs you: every source was read and raised no row.", out["R"]["rows"])
        self.assertTrue(out["R"]["unread"])

    def test_a_snoozed_work_item_waits_under_snoozed_and_a_failed_read_retires_the_rows(self):
        self.doc["snoozed"] = [{**self.ITEM, "until": "2026-09-07T08:00:00+00:00"}]
        out = self.run_page("""R.snoozed = ELS.snoozed.html; R.obj = C.get('snoozed:item:7');""")
        self.assertIn("#7 Write the brief", out["R"]["snoozed"])
        self.assertEqual((out["R"]["obj"]["type"], out["R"]["obj"]["row"], out["R"]["obj"]["seen"]),
                         ("snoozed row", "item:7", "0123456789abcdef"))
        self.doc["needs"].append(self.ITEM)
        out = self.run_page("""ANSWER = () => [500, { error: 'fleet collection was stopped at its budget' }]; refresh(); await flush();
R.rows = ELS.rows.html; R.type = C.get('item:7').type; R.unread = ELS.unread.hidden;""")
        self.assertIn("Needs you could not be read: fleet collection was stopped at its budget", out["R"]["rows"])
        self.assertEqual((out["R"]["type"], out["R"]["unread"]), ("not listed", True))

    def test_a_snooze_read_that_failed_is_a_partial_read(self):
        self.doc["snooze_error"] = "database is locked"
        out = self.run_page("")
        self.assertEqual(out["states"][-1], {"kind": "partial", "source": "/api/now",
                                             "text": "Snoozes were not read: database is locked. Every row shows."})

    def test_the_fixed_times_and_how_a_toast_says_them(self):
        out = self.run_page("""const S = window.snooze, at = (h, m) => new Date(2026, 9, 10, h, m);
const show = d => [d.getDate(), d.getHours(), d.getMinutes()];
R.early = show(S.CHOICES[0].until(at(7, 59))); R.late = show(S.CHOICES[0].until(at(8, 0)));
R.hour = show(S.CHOICES[1].until(at(23, 30)));
R.today = S.when(at(8, 0), at(7, 0)); R.other = S.when(new Date(2026, 9, 11, 8, 0), at(7, 0));
R.keys = S.CHOICES.map(c => [c.id, c.label]);""")
        self.assertEqual(out["R"]["early"], [10, 8, 0])
        self.assertEqual(out["R"]["late"], [11, 8, 0])
        self.assertEqual(out["R"]["hour"], [11, 0, 30])
        self.assertEqual((out["R"]["today"], out["R"]["other"]), ("08:00", "Sun Oct 11 08:00"))
        self.assertEqual(out["R"]["keys"], [["snooze", "The next 08:00"], ["snooze-hour", "One hour from now"],
                                            ["snooze-week", "One week from now"]])

    def test_snooze_is_one_command_per_row_that_asks_which_time(self):
        """sd:3450: one Snooze in the row's menu, key z, whose dialog offers the three times; the next 08:00 is the default."""
        out = self.run_page("""ANSWER = (path, body) => path === '/api/now' ? [200, DOC0] : [200, { key: 'k', until: body.until }];
R.repo = REG.filter(c => c.on === 'repo' && !c.id.startsWith('today.broken.')).map(c => [c.id, c.label, c.key]);
R.fields = cmd('repo.snooze').fields(C.get('ahead:pushy:1'));
shellRun(cmd('repo.snooze'), C.get('ahead:pushy:1')); await flush();
R.until = new Date(OUT.posts[0][1].until); R.at8 = [R.until.getHours(), R.until.getMinutes()];
OUT.posts = []; FIELD_VALUES.until = 'snooze-hour'; const t0 = Date.now();
shellRun(cmd('repo.snooze'), C.get('ahead:pushy:1')); await flush();
R.hour = Date.parse(OUT.posts[0][1].until) - t0;""")
        # sd:5652: a repo row's other command is its Fix, on its own key.
        self.assertEqual(out["R"]["repo"], [["repo.fix", "Fix", "f"], ["repo.snooze", "Snooze", "z"]])
        self.assertEqual(out["R"]["fields"], [{"name": "until", "label": "Snooze until", "options": [
            {"value": "snooze", "label": "The next 08:00"}, {"value": "snooze-hour", "label": "One hour from now"},
            {"value": "snooze-week", "label": "One week from now"}]}])
        self.assertEqual(out["confirms"], ["repo.snooze", "repo.snooze"])
        self.assertEqual(out["R"]["at8"], [8, 0])
        self.assertTrue(3590e3 <= out["R"]["hour"] <= 3610e3, out["R"]["hour"])


#: Decide is a built-in plugin (sd:16357).
DECIDE = pack_library().parent / "plugins" / "decide" / "pages" / "static"
DECISIONS_JS = (DECIDE / "decisions.js").read_text(encoding="utf-8")


class TheBadge(ReaderCase):
    """Today's badge (shell.attention) is the Now read's (sd:3446); a decision waiting counts on Decide's since sd:5781.

    decisions.js runs beside today.js here, as today.html loaded it until sd:5781, so a decision waits while Now reads:
    Today's badge stays the Now document's. Decide's badge is TheDecideBadge."""

    DECISION = {"note": 7, "item": 3012, "title": "Dashboard v2", "repo": "/repos/system", "asked": "2026-10-08T21:00:00Z",
                "question": "Which shape?", "options": ["Option lines", "Free text"], "revision": "a" * 64}

    def run_badge(self, body, decisions, keep_job=False):
        self.doc["needs"] = [row for row in self.doc["needs"] if keep_job or row["kind"] != "job"]
        self.assertEqual([row["band"] for row in self.doc["needs"]], ["broken", "look"] if keep_job else ["look"])
        now = dict(self.doc, attention=now_screen._attention(self.doc["needs"]))
        script = (STAND_IN + MARKUP_JS + "\nconst mk = window.markup.html;\n" + SHELL + PAGE + SHELL_MORE + READ_SHELL
                  # As shell.js does: a page passes its badge, or sets window.PAGE_ATTENTION and passes nothing.
                  + "\nwindow.shell.attention = a => { if (a) window.PAGE_ATTENTION = a; OUT.attention.push(window.PAGE_ATTENTION); };"
                  + f"\nconst DOC0 = {json.dumps(now)}, DECISIONS = {json.dumps({'decisions': decisions})};\n"
                  + "ANSWER = (path, body) => path === '/api/now' ? [200, DOC0]"
                    " : path === '/api/decide/decisions' ? [200, DECISIONS]"
                    " : [200, { revision: 'b'.repeat(64), ruling: { id: 99, kind: 'decision', body: 'x' } }];\n"
                  + SNOOZE_JS + COMMANDS_JS + TASK_DETAILS_JS + TODAY_JS + "\n" + DECISIONS_JS
                  + "\nvar R = {};\nconst click = (note, i) => ELS.decisions.listeners.click[0]({ target: { closest: s => s === 'button[data-option]'"
                    " ? { dataset: { note: String(note), option: String(i) }, closest: () => null } : null } });\n"
                  + "(async () => { try {\n(DOC_LISTENERS.DOMContentLoaded || []).forEach(f => f());\nawait flush();\n"
                  + body + "\n} catch (e) { OUT.error = String(e) + ' ' + e.stack; } })();\n"
                  + "function run() { OUT.R = R; return JSON.stringify(OUT); }\n")
        result = subprocess.run([OSASCRIPT, "-l", "JavaScript", "-e", script],
                                capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        out = json.loads(result.stdout)
        self.assertIsNone(out["error"])
        return out

    def test_a_waiting_decision_no_longer_counts_on_today(self):
        out = self.run_badge("click(7, 0); await flush();", [self.DECISION])
        self.assertEqual(out["posts"][0][0], "/api/decisions/answer")
        self.assertEqual({tuple(sorted(a)) for a in out["attention"]}, {("n", "state", "what")})
        self.assertEqual(out["attention"][-1], {"state": "caution", "n": 1, "what": "rows to look at"})

    def test_an_unread_now_is_unknown_while_a_decision_waits(self):
        # sd:3446: the badge is the Now read's, so a failed read is unknown here as on every other page's rail.
        out = self.run_badge("ANSWER0 = ANSWER; ANSWER = (p, b) => p === '/api/now' ? [500, { error: 'stopped' }] : ANSWER0(p, b);"
                             " refresh(); await flush();", [self.DECISION])
        self.assertEqual(out["attention"][-1], {"state": "unknown", "n": 0, "what": "rows"})

    def test_a_warning_row_outranks_a_waiting_decision(self):
        """A guard: the badge counts its loudest state, and a decision is caution, as its ▲ in the section says."""
        out = self.run_badge("", [self.DECISION], keep_job=True)
        self.assertEqual(out["attention"][-1], {"state": "warning", "n": 1, "what": "broken rows"})


DECIDE_JS = (DECIDE / "decide.js").read_text(encoding="utf-8")


class TheDecideBadge(unittest.TestCase):
    """sd:5781: Decide's badge is what waits on its two tabs: the decisions still open and Scoring's open questions.

    decide.js and decisions.js run as decide.html loads them; review.js's part is its window.decideCount('scoring', n)
    call (test_v2_review runs review.js). An unread tab (n null) hides its count and adds nothing."""

    def run_page(self, body):
        decision = {**TheBadge.DECISION, "recommended": None}
        script = (STAND_IN + MARKUP_JS + "\nconst mk = window.markup.html;\n" + SHELL
                  + "\nwindow.shell.attention = a => OUT.attention.push(a);\n"
                  + f"\nvar LIST = {json.dumps({'decisions': [decision, {**decision, 'note': 8}]})};\n"
                  + "ANSWER = (path, body) => path === '/api/decide/decisions' ? [200, LIST]"
                    " : [200, { revision: 'b'.repeat(64), ruling: { id: 99, kind: 'decision', body: 'x' } }];\n"
                  + DECIDE_JS + "\n" + DECISIONS_JS
                  + "\nvar R = {};\nconst click = (note, i) => ELS.decisions.listeners.click[0]({ target: { closest: s => s === 'button[data-option]'"
                    " ? { dataset: { note: String(note), option: String(i) }, closest: () => null } : null } });\n"
                  + "(async () => { try {\n(DOC_LISTENERS.DOMContentLoaded || []).forEach(f => f());\nawait flush();\n"
                  + body + "\n} catch (e) { OUT.error = String(e) + ' ' + e.stack; } })();\n"
                  + "function run() { OUT.R = R; return JSON.stringify(OUT); }\n")
        result = subprocess.run([OSASCRIPT, "-l", "JavaScript", "-e", script],
                                capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        out = json.loads(result.stdout)
        self.assertIsNone(out["error"])
        return out

    def test_the_badge_adds_the_decisions_waiting_and_the_questions_to_score(self):
        out = self.run_page("R.read = OUT.attention.slice(-1)[0]; window.decideCount('scoring', 3); R.both = OUT.attention.slice(-1)[0];"
                            " click(7, 0); await flush(); R.ruled = OUT.attention.slice(-1)[0];"
                            " window.decideCount('scoring', null); R.unread = OUT.attention.slice(-1)[0];"
                            " click(8, 1); await flush(); R.none = OUT.attention.slice(-1)[0];")
        self.assertEqual(out["R"]["read"], {"state": "caution", "n": 2, "what": "decisions waiting"})
        self.assertEqual(out["R"]["both"], {"state": "caution", "n": 5, "what": "decisions waiting and questions open"})
        self.assertEqual(out["R"]["ruled"], {"state": "caution", "n": 4, "what": "decisions waiting and questions open"})
        self.assertEqual(out["R"]["unread"], {"state": "caution", "n": 1, "what": "decisions waiting"})
        self.assertEqual(out["R"]["none"], {"state": "ok", "n": 0, "what": "decisions or questions"})
        self.assertEqual((out["counts"]["decisions"], out["counts"]["scoring"]), (0, None))


class TheJobRow(ReaderCase):
    """sd:3449: a job row carries the commands Management and Activity give a job, from the one declaration in commands.js."""

    def test_a_job_row_runs_its_log_and_its_launchd_record(self):
        out = self.run_page("""const o = C.get('job:nightly-sync:7'), log = cmd('jobs.log'), print = cmd('jobs.print');
R.got = [log.on, log.executes, log.cli(o), print.on, print.executes, print.when(o), print.cli(o), !!print.primary(o)];
const was = ANSWER; ANSWER = (p, b) => p === '/api/actions/run' ? [200, { action: b.action, label: 'Show log', line: `local-cron-jobs/cron-jobs.sh logs ${b.job}`, exit: 0, output: 'the log <tail>', cut: false }] : was(p, b);
shellRun(log, o); shellRun(print, o); await flush();""")
        self.assertEqual(out["R"]["got"], ["job", True, "local-cron-jobs/cron-jobs.sh logs nightly-sync",
                                           "job", True, True, "launchctl print fixture/nightly-sync", False])
        # sd:5886: both run on the server from the job's name; the row's service is shown, never sent.
        self.assertEqual([post[:2] for post in out["posts"]], [["/api/actions/run", {"action": "job.log", "job": "nightly-sync"}],
                                                               ["/api/actions/run", {"action": "job.print", "job": "nightly-sync"}]])

    def test_after_exit_127_print_is_the_rows_act(self):
        self.doc["needs"][0]["exit"] = 127
        out = self.run_page("R.print = !!cmd('jobs.print').primary(C.get('job:nightly-sync:7'));")
        self.assertTrue(out["R"]["print"])


class TheRetry(ReaderCase):
    """sd:3386: a failed job's Retry posts /api/jobs/<job>/retry with the row's revision, as Management and Activity do."""

    def test_retry_posts_the_job_route_with_the_rows_revision_and_reads_now_again(self):
        row = self.doc["needs"][0]
        out = self.run_page("""ANSWER = (path, body) => path === '/api/now' ? [200, DOC0] : [200, { request: { status: 'accepted', message: 'launchctl accepted the request' } }];
R.primary = cmd('jobs.retry').primary(C.get('job:nightly-sync:7'));
shellRun(cmd('jobs.retry'), C.get('job:nightly-sync:7')); await flush();
R.cli = cmd('jobs.retry').cli(C.get('job:nightly-sync:7')); R.sends = cmd('jobs.retry').sends(C.get('job:nightly-sync:7'));""")
        self.assertEqual(out["posts"], [["/api/jobs/nightly-sync/retry", {"revision": row["revision"]}, 64]])
        self.assertEqual(out["toasts"][-1]["msg"], "Retry started · nightly-sync")
        self.assertEqual(out["gets"], ["/api/now", "/api/now"])
        self.assertEqual((out["R"]["primary"], out["R"]["cli"], out["R"]["sends"]),
                         (True, "sd jobs retry nightly-sync", "launchctl kickstart fixture/nightly-sync"))

    def test_exit_127_keeps_retry_on_and_asks_first_naming_the_exit(self):
        """sd:3392, ruled 2026-09-30: the exit is the last run's, and a path fixed outside the dashboard needs Retry to test it."""
        self.doc["needs"][0]["exit"] = 127
        out = self.run_page("""ANSWER = (path, body) => path === '/api/now' ? [200, DOC0] : [200, { request: { status: 'accepted', message: 'launchctl accepted the request' } }];
const c = cmd('jobs.retry'), o = C.get('job:nightly-sync:7');
R.on = c.when(o); R.primary = !!c.primary(o); R.ask = !!c.askFirst(o); R.says = c.consequence(o);
shellRun(c, o); await flush();""")
        self.assertEqual((out["R"]["on"], out["R"]["primary"], out["R"]["ask"]), (True, False, True))
        self.assertIn("exit 127", out["R"]["says"])
        self.assertEqual(out["confirms"], ["jobs.retry"])
        self.assertEqual([p for p, _, _ in out["posts"]], ["/api/jobs/nightly-sync/retry"])
        self.assertEqual(out["toasts"][-1]["msg"], "Retry started · nightly-sync")

    def test_another_exit_retries_without_asking(self):
        out = self.run_page("""ANSWER = (path, body) => path === '/api/now' ? [200, DOC0] : [200, { request: { status: 'accepted', message: 'launchctl accepted the request' } }];
R.ask = !!cmd('jobs.retry').askFirst(C.get('job:nightly-sync:7')); shellRun(cmd('jobs.retry'), C.get('job:nightly-sync:7')); await flush();""")
        self.assertEqual((out["R"]["ask"], out["confirms"]), (False, []))

    def test_a_retry_the_read_refuses_is_off_with_the_reason(self):
        self.doc["needs"][0]["capability"] = {"allowed": False, "reason": "an unresolved restore prevents starting jobs"}
        out = self.run_page("shellRun(cmd('jobs.retry'), C.get('job:nightly-sync:7')); await flush();")
        self.assertEqual(out["posts"], [])
        self.assertEqual(out["toasts"][-1]["msg"], "off: an unresolved restore prevents starting jobs")

    def test_a_stale_retry_writes_nothing_says_so_and_reads_now_again(self):
        out = self.run_page("""ANSWER = path => path === '/api/now' ? [200, DOC0] : [409, { error: 'state changed; refresh before trying again' }];
shellRun(cmd('jobs.retry'), C.get('job:nightly-sync:7')); await flush();""")
        self.assertEqual(len(out["posts"]), 1)
        self.assertEqual(out["toasts"][-1]["msg"], "nightly-sync failed with exit 7 not changed: state changed; refresh before trying again")
        self.assertEqual(out["gets"], ["/api/now", "/api/now"])

    def test_a_retry_with_no_answer_is_unknown_not_refused(self):
        out = self.run_page("""ANSWER = path => path === '/api/now' ? [200, DOC0] : Promise.reject(new TypeError('Load failed'));
shellRun(cmd('jobs.retry'), C.get('job:nightly-sync:7')); await flush();""")
        self.assertEqual(out["toasts"][-1]["msg"], "nightly-sync failed with exit 7 not changed: no answer (Load failed), so whether"
                         " launchd started it is not known; Today is read again")
        self.assertEqual(out["gets"], ["/api/now", "/api/now"])

    def test_a_retry_shows_launchctls_answer_when_it_did_not_accept(self):
        """sd:3386, as sd:3388 words Management's: a 200 carries launchctl's answer; only `accepted` started a retry."""
        cases = {
            "{ request: { status: 'failed', message: 'launchctl refused the request (exit 3)' } }":
                "nightly-sync not retried: launchctl refused the request (exit 3)",
            "{ request: { status: 'unknown', message: 'launchctl timed out; the request outcome is unknown' } }":
                "Not known whether nightly-sync was retried: launchctl timed out; the request outcome is unknown",
            "{}": "Not known whether nightly-sync was retried: the answer named no outcome",
        }
        for answer, said in cases.items():
            with self.subTest(said=said):
                out = self.run_page(f"""ANSWER = (path, body) => path === '/api/now' ? [200, DOC0] : [200, {answer}];
shellRun(cmd('jobs.retry'), C.get('job:nightly-sync:7')); await flush();""")
                self.assertEqual(out["toasts"][-1]["msg"], said)
                self.assertEqual(out["gets"], ["/api/now", "/api/now"])


# The row's act, as shell.js's rowActions picks it: the first live command on the row's type that is primary for it.
ACT = """const act = id => { const o = C.get(id), on = REG.filter(c => c.on === o.type && (!c.when || c.when(o) === true));
  const p = on.find(c => c.primary && c.primary(o)); return p ? [p.id, p.label, p.icon] : null; };
window.open = u => { OUT.opened = u; };
const PR = { rank: 4, kind: 'pr', id: 'pr:example/project#4:4', what: 'example/project#4 open', detail: 'Pull 4', source: 'prs', band: 'queued', lamp: 'pulls' };
const DARK = s => ({ rank: 0, kind: 'dark', id: `dark:${s}`, what: `${s} could not be read`, detail: 'no reason', source: s, band: 'broken', lamp: s === 'prs' ? 'pulls' : s });
"""


# Details' Act bar, as shell.js's bar draws it: a button per live command on the row's type, from the one registry.
BAR = """C.bar = id => { const o = C.get(id); return mk`<div class="actions">${REG.filter(c => c.on === o.type && (!c.when || c.when(o) === true)).map(c => mk`<button data-cmd="${c.id}">${c.label}</button>`)}</div>`; };
"""


# A row's icon actions, as shell.js's rowActions draws them with { icons: true }: every live command that has an icon.
ICONS = """const icons = id => { const o = C.get(id); return REG.filter(c => c.on === o.type && (!c.when || c.when(o) === true) && c.icon).map(c => [c.id, c.label, c.icon]); };
OUT.drawn = {}; C.rowActions = (id, opt) => { OUT.drawn[id] = !!(opt && opt.icons); return mk``; };
"""


class TheNowFix(ReaderCase):
    """sd:6709: one Fix, commands.fix's label and icon, always claude in herdr on the problem. A row whose act is
    something else shows that command under its own name: a job's Run now, a pull request's Open on GitHub, the pull
    request collector's Sync from GitHub. A broken row shows its icon actions, Fix among them."""

    def test_every_fix_is_the_one_fix_icon(self):
        out = self.run_page("R.fix = REG.filter(c => c.label === 'Fix').map(c => [c.id, c.icon, c.key]);")
        self.assertTrue(out["R"]["fix"])
        self.assertEqual({(icon, key) for _, icon, key in out["R"]["fix"]}, {("bot", "f")}, out["R"]["fix"])

    def test_a_job_and_a_pull_request_show_their_own_command_not_fix(self):
        # pack sd:8113: a broken row with no Fix of its own gains review-and-fix; a job's act stays Run now.
        out = self.run_page(ACT + """DOC0.needs.push(PR, DARK('prs')); refresh(); await flush();
R.fix = REG.filter(c => c.label === 'Fix' && !c.id.startsWith('today.broken.')).map(c => c.on);
R.acts = ['job:nightly-sync:7', 'pr:example/project#4:4', 'dark:prs', 'ahead:pushy:1'].map(act);""")
        self.assertNotIn("job", out["R"]["fix"])
        self.assertNotIn("pull request", out["R"]["fix"])
        self.assertEqual(out["R"]["acts"], [["jobs.retry", "Run now", "play"], ["pr.open", "Open on GitHub", "arrow-up-right"],
                                            ["collector.sync", "Sync from GitHub", "rotate-ccw"], ["repo.fix", "Fix", "bot"]])

    def test_a_broken_row_shows_fix_among_its_icon_actions(self):
        out = self.run_page(ICONS + ACT + """DOC0.needs.push(DARK('jobs'), DARK('prs')); refresh(); await flush();
R.drawn = OUT.drawn; R.jobs = icons('dark:jobs'); R.prs = icons('dark:prs');""")
        self.assertTrue(out["R"]["drawn"]["dark:jobs"], "a broken row draws its icon actions, not the primary alone")
        self.assertIn(["collector.fix", "Fix", "bot"], out["R"]["jobs"])
        self.assertNotIn("collector.fix", [c for c, _, _ in out["R"]["prs"]])
        self.assertIn(["collector.sync", "Sync from GitHub", "rotate-ccw"], out["R"]["prs"])

    def test_details_link_a_rows_source_on_the_page_and_view_that_lists_it(self):
        """sd:15772: pull requests are the Pull requests view of the GitHub page, so the link names that view, as the
        link to jobs names the Schedules view of Jobs (sd:15977). sd:15785: the GitHub page is its plugin's, at the address the
        registry gives (SHELL_PAGES); without the plugin nothing serves it, so Details shows no link."""
        body = BAR + ACT + """DOC0.needs.push(DARK('jobs'), DARK('prs')); refresh(); await flush();
const pick = id => ROWS_EL.listeners.click[0]({ target: { closest: s => s === 'tr[data-id]' ? { dataset: { id } } : null } });
pick('dark:prs'); R.prs = ELS.details.html; pick('dark:jobs'); R.jobs = ELS.details.html;"""
        out = self.run_page(body, before="window.SHELL_PAGES = { GitHub: '/github', Jobs: '/jobs' };\n")
        self.assertIn('<p><a href="/github#view=pulls">Open Pull requests in GitHub</a></p>', out["R"]["prs"])
        self.assertIn('<p><a href="/jobs#view=jobs">Open Jobs in Schedules</a></p>', out["R"]["jobs"])
        bare = self.run_page(body)
        self.assertNotIn("Open Pull requests", bare["R"]["prs"])
        self.assertNotIn("/github", bare["R"]["prs"])
        self.assertIn('<p><a href="/jobs#view=jobs">Open Jobs in Schedules</a></p>', bare["R"]["jobs"])
        # sd:16360: Jobs is a built-in plugin, so with it off that link goes too.
        off = self.run_page(body, before="window.SHELL_PAGES = { GitHub: '/github' };\n")["R"]["jobs"]
        self.assertIn("jobs could not be read", off)
        self.assertNotIn("/jobs", off)

    def test_details_link_a_repo_row_to_the_repos_page_only_where_that_page_is(self):
        """sd:15865: a repo row linked to /management ("Open Repos in Management"), which has no Repos view since Repos
        became a plugin's page. The link goes to that page, at the address the registry gives (SHELL_PAGES), and is
        absent without it, as the pull requests' link is."""
        body = BAR + ACT + """DOC0.needs.push(DARK('repos')); refresh(); await flush();
ROWS_EL.listeners.click[0]({ target: { closest: s => s === 'tr[data-id]' ? { dataset: { id: 'dark:repos' } } : null } }); R.repos = ELS.details.html;"""
        out = self.run_page(body, before="window.SHELL_PAGES = { Repos: '/gh/repos' };\n")
        self.assertIn('<p><a href="/gh/repos">Open Repos in Repos</a></p>', out["R"]["repos"])
        bare = self.run_page(body)
        self.assertNotIn("Open Repos", bare["R"]["repos"])
        self.assertNotIn("/management", bare["R"]["repos"])

    def test_today_links_to_machines_only_where_that_page_is(self):
        """sd:16361: Machines is a built-in plugin. Off, a session row's Details has no link to its Sessions view, and the
        line under the lists does not send the reader there for the findings."""
        self.assertRegex((V2 / "today.html").read_text(encoding="utf-8"),
                         r'<span id="foot-machines">[^\n]*<a href="/machines">Machines</a>[^\n]*</span>')
        spy = "document.getElementById('foot-machines').remove = () => { OUT.gone = true; };\n"
        body = BAR + ACT + """DOC0.needs.push(DARK('sessions')); refresh(); await flush();
ROWS_EL.listeners.click[0]({ target: { closest: s => s === 'tr[data-id]' ? { dataset: { id: 'dark:sessions' } } : null } }); R.details = ELS.details.html;"""
        there = self.run_page(body, before=spy + "window.SHELL_PAGES = { Machines: '/machines' };\n")
        self.assertIn('<a href="/machines#view=sessions">Open Sessions in Machines</a>', there["R"]["details"])
        self.assertNotIn("gone", there)
        off = self.run_page(body, before=spy + "window.SHELL_PAGES = { Today: '/today' };\n")
        self.assertIn("dark:sessions", off["R"]["details"])
        self.assertNotIn("/machines", off["R"]["details"])
        self.assertTrue(off.get("gone"))

    def test_the_foot_reads_whole_with_decide_or_machines_off(self):
        """sd:16361: Decide and Machines are both built-in plugins, and each takes its own part of the line with it."""
        [foot] = re.findall(r'<p class="foot" id="foot">(.*?)</p>', (V2 / "today.html").read_text(encoding="utf-8"))
        decide, machines, last = ("The decisions and review questions wait on Decide.", "The findings wait on Machines.",
                                  "sd today prints the full status.")
        for off, said in (((), [decide, machines, last]), (("decide",), [machines, last]), (("machines",), [decide, last]),
                          (("decide", "machines"), [last])):
            with self.subTest(off=off):
                left = foot
                for name in off:
                    left = re.sub(rf'<span id="foot-{name}">.*?</span>', "", left)
                self.assertEqual(re.sub(r"<[^>]+>", "", left), " ".join(said))

    def test_a_broken_row_with_no_fix_gains_one_on_the_row_and_in_details(self):
        """pack sd:8113: a broken row no Fix serves (the pull request collector) shows review-and-fix among its icons and
        in Details; one with its own Fix (another collector) shows exactly one Fix; Fix files and queues the build."""
        out = self.run_page(BAR + ICONS + ACT + TheList.CLICK + """DOC0.needs.push(DARK('jobs'), DARK('prs')); refresh(); await flush();
const pick = id => ROWS_EL.listeners.click[0]({ target: { closest: s => s === 'tr[data-id]' ? { dataset: { id } } : null } });
R.prs = icons('dark:prs'); R.jobs = icons('dark:jobs').filter(c => c[1] === 'Fix');
pick('dark:prs'); R.det = ELS.details.html; pick('dark:jobs'); R.jobsDet = ELS.details.html;
const was = ANSWER; ANSWER = (p, b) => p === '/api/items' ? [201, { item: { id: 52 }, revision: 'a'.repeat(64), existing: false, queued: [{ item: 52 }] }] : was(p, b);
R.said = await REG.find(c => c.id === 'today.broken.fix.collector').run(C.get('dark:prs'));
ANSWER = (p, b) => p === '/api/items' ? [201, { item: { id: 52 }, revision: 'a'.repeat(64), existing: true }] : was(p, b);
R.again = await REG.find(c => c.id === 'today.broken.fix.collector').run(C.get('dark:prs'));
R.posts = OUT.posts.filter(p => p[0] === '/api/items').map(p => p[1]);""")
        r = out["R"]
        self.assertIn(["today.broken.fix.collector", "Fix", "bot"], r["prs"])
        self.assertIn('data-cmd="today.broken.fix.collector"', r["det"])
        self.assertEqual(r["jobs"], [["collector.fix", "Fix", "bot"]])
        self.assertEqual(r["jobsDet"].count(">Fix<"), 1)
        first = r["posts"][0]
        self.assertEqual((first["ref"], first["build"], first["title"]), ("broken:dark:prs", True, "Review and fix: prs could not be read"))
        for words in ("What: prs could not be read", "Detail: no reason", "Source: prs"):
            self.assertIn(words, first["body"])
        self.assertEqual(r["said"], "Filed sd:52 and queued its build")
        self.assertEqual(r["again"], "sd:52 is already open for this row; nothing filed")

    def test_off_sessions_no_row_draws_a_session_fix_and_a_broken_row_files_a_task(self):
        """sd:16358: Fix goes with the Sessions plugin. A broken row it served then has no Fix of its own, so it gains
        review-and-fix, which files a task and starts no session."""
        out = self.run_page(DRAWN + ACT + """DOC0.needs.push(DARK('jobs')); refresh(); await flush();
const live = id => drawn(id).filter(c => { const k = cmd(c), w = k.when ? k.when(C.get(id)) : true; return k.label === 'Fix' && w === true; });
const look = () => ({ repo: drawn('ahead:pushy:1').filter(c => cmd(c).label === 'Fix'), jobs: live('dark:jobs') });
R.on = look(); window.SHELL_HERDR = null; R.off = look();
R.left = REG.filter(c => c.label === 'Fix' && !(c.hidden && c.hidden({}))).map(c => c.id);""")["R"]
        self.assertEqual(out["on"], {"repo": ["repo.fix", "today.broken.fix.repo"], "jobs": ["collector.fix"]})
        self.assertEqual(out["off"], {"repo": ["today.broken.fix.repo"], "jobs": ["today.broken.fix.collector"]})
        self.assertEqual([c for c in out["left"] if not c.startswith(("today.broken.fix.", "today.flaky.fix"))], [])

    def test_after_exit_127_print_stays_the_act(self):
        self.doc["needs"][0]["exit"] = 127
        out = self.run_page(ACT + "R.act = act('job:nightly-sync:7');")
        self.assertEqual(out["R"]["act"], ["jobs.print", "Print", "terminal"])

    def test_run_now_on_the_dark_pull_request_collector_runs_its_sync(self):
        out = self.run_page(ACT + """ANSWER = (path, body) => path === '/api/shadow/state' ? [200, { running: false, trackers: [] }] : path === '/api/now' ? [200, DOC0] : [202, { started: true }];
DOC0.needs.push(DARK('prs')); refresh(); await flush();
shellRun(cmd('collector.sync'), C.get('dark:prs')); await flush();""")
        self.assertEqual([p for p, _, _ in out["posts"]], ["/api/shadow/sync"])
        self.assertIn("/api/shadow/state", out["gets"])
        self.assertEqual(out["toasts"][-1]["msg"], "Shadow sync started · Today reads again when it ends")

    def test_fix_on_a_repo_row_asks_first_and_posts_the_row_for_a_herdr_session(self):
        out = self.run_page("""ANSWER = (path, body) => path === '/api/sessions/rows/fix' ? [200, { fix: { pane: 'w9:p1', checkout: '/repos/pushy', workspace: 'fix-ahead-pushy' } }] : [200, DOC0];
const c = cmd('repo.fix'), o = C.get('ahead:pushy:1'); R.says = c.consequence(o);
shellRun(c, o); await flush();""")
        self.assertEqual(out["confirms"], ["repo.fix"])
        self.assertIn("herdr", out["R"]["says"])
        self.assertEqual(out["posts"], [["/api/sessions/rows/fix", {"row": "ahead:pushy:1"}, 64]])
        self.assertEqual(out["toasts"][-1]["msg"], "Fix started · pushy has 1 unpushed commit · claude in herdr workspace fix-ahead-pushy, pane w9:p1")
        self.assertEqual(out["gets"], ["/api/now", "/api/now"])

    def test_fix_on_another_dark_collector_posts_the_row_and_a_stale_one_reads_now_again(self):
        out = self.run_page("""ANSWER = (path, body) => path === '/api/sessions/rows/fix' ? [409, { error: 'the jobs collector reads now; read Now again', reload: true }] : [200, DOC0];
DOC0.needs.push({ rank: 0, kind: 'dark', id: 'dark:jobs', what: 'jobs could not be read', detail: 'no reason', source: 'jobs', band: 'broken', lamp: 'jobs' });
refresh(); await flush(); shellRun(cmd('collector.fix'), C.get('dark:jobs')); await flush();""")
        self.assertEqual(out["posts"], [["/api/sessions/rows/fix", {"row": "dark:jobs"}, 64]])
        self.assertEqual(out["toasts"][-1]["msg"], "jobs could not be read not changed: the jobs collector reads now; read Now again")
        self.assertEqual(out["gets"][-1], "/api/now")


class TheFlakyHeads(ReaderCase):
    """pack sd:7663: the flaky heads moved from Metrics to Needs you: a look group on the Lane lamp that opens to each head;
    a head's Details name its repo, head, failures and pass, with Open item and Snooze; the group snoozes all."""

    def setUp(self):
        super().setUp()
        from test_v2_metrics import GATE, lane_run

        for item, head, repository in ((9, "1" * 40, "example/alpha"), (10, "2" * 40, "example/beta")):
            lane_run(self.connection, f"f{item}", "failed", "2026-09-04T10:00:00Z", expected=head, reason=GATE, item=item,
                     repository=repository)
            lane_run(self.connection, f"p{item}", "merged", "2026-09-04T14:00:00Z", head=head, item=item,
                     repository=repository)
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.doc = now_screen.document(self.connection, now=NOW, jobs=JobsBackend(root.name, jobs=[("nightly-sync", "failed", 7, None)]),
                                       fleet=lambda area: fleet_document(area, repos=[repo("pushy", ahead=1)]))

    ALPHA = "flaky:example/alpha:" + "1" * 40

    def test_the_group_opens_to_each_head_and_a_head_shows_its_details(self):
        out = self.run_page(TheList.IDS + TheList.CLICK + f"""R.closed = ids();
click('rows', 'toggle', 'group:flaky'); R.open = ids();
R.types = [C.get('group:flaky').type, C.get('{self.ALPHA}').type];
ROWS_EL.listeners.click[0]({{ target: {{ closest: s => s === 'tr[data-id]' ? {{ dataset: {{ id: '{self.ALPHA}' }} }} : null }} }});
R.details = ELS.details.html;
R.cmds = REG.filter(c => c.on === 'flaky head' || c.on === 'flaky group').map(c => c.id);""")
        r = out["R"]
        self.assertEqual(r["closed"], ["job:nightly-sync:7", "group:flaky", "ahead:pushy:1"])
        self.assertEqual(r["open"], ["job:nightly-sync:7", "group:flaky", self.ALPHA, "flaky:example/beta:" + "2" * 40,
                                     "ahead:pushy:1"])
        self.assertEqual(r["types"], ["flaky group", "flaky head"])
        for fact in ("Flaky head · caution", '<a href="/items/9">sd:9 Item 9</a>', "<dt>Repo</dt><dd>example/alpha</dd>",
                     "<dt>Head</dt><dd>111111111111</dd>", "<dt>Gate failed</dt><dd>2026-09-04 10:00 UTC</dd>",
                     "<dt>Passed</dt><dd>2026-09-04 14:00 UTC · merged</dd>"):
            self.assertIn(fact, r["details"])
        self.assertEqual(sorted(r["cmds"]), ["flaky head.snooze", "today.flaky.fix", "today.flaky.fix-all", "today.flaky.open",
                                             "today.flaky.snooze"])

    def test_fix_on_a_head_and_fix_all_on_the_group_show_in_details_and_post_the_heads(self):
        """pack sd:8113: a head's Details offer Fix, first; the group's offer Fix all, which asks first. Fix posts
        /api/items {fix: [row]}; an open item answers `existing`, opens, and files nothing; Fix all posts every head."""
        beta = "flaky:example/beta:" + "2" * 40
        out = self.run_page(BAR + ACT + TheList.CLICK + f"""click('rows', 'toggle', 'group:flaky');
const pick = id => ROWS_EL.listeners.click[0]({{ target: {{ closest: s => s === 'tr[data-id]' ? {{ dataset: {{ id }} }} : null }} }});
pick('{self.ALPHA}'); R.head = ELS.details.html; R.row = act('{self.ALPHA}');
pick('group:flaky'); R.group = ELS.details.html;
const was = ANSWER; ANSWER = (p, b) => p === '/api/items' ? [201, {{ filed: 0, existing: 1, failed: [], results: [{{ row: b.fix[0], item: 41, existing: true }}] }}] : was(p, b);
R.one = await REG.find(c => c.id === 'today.flaky.fix').run(C.get('{self.ALPHA}'));
ANSWER = (p, b) => p === '/api/items' ? [201, {{ filed: 1, existing: 0, failed: [{{ row: b.fix[1], error: 'no longer a flaky head of the last week' }}], results: [] }}] : was(p, b);
try {{ await REG.find(c => c.id === 'today.flaky.fix-all').run(C.get('group:flaky')); }} catch (e) {{ R.all = e.message; }}
R.ask = REG.find(c => c.id === 'today.flaky.fix-all').askFirst;
R.items = OUT.posts.filter(p => p[0] === '/api/items').map(p => p[1]);
window.SHELL_HERDR = 'herdr not installed'; R.noHerdr = REG.find(c => c.id === 'today.flaky.fix').when(C.get('{self.ALPHA}')); window.SHELL_HERDR = '';""")
        r = out["R"]
        self.assertIs(r["noHerdr"], True)  # Fix files a task, so it needs no herdr (sd:11303 review)
        self.assertIn('data-cmd="today.flaky.fix"', r["head"])
        self.assertLess(r["head"].index('data-cmd="today.flaky.fix"'), r["head"].index('data-cmd="today.flaky.open"'))
        self.assertEqual(r["row"], ["today.flaky.fix", "Fix", "bot"])
        self.assertIn('data-cmd="today.flaky.fix-all"', r["group"])
        self.assertTrue(r["ask"])
        self.assertEqual(r["items"], [{"fix": [self.ALPHA]}, {"fix": [self.ALPHA, beta]}])
        self.assertEqual(r["one"], "sd:41 is already open for this head; nothing filed")
        self.assertEqual(r["all"], "Fix all · 1 filed, 0 already open, 1 failed: example/beta:" + "2" * 40
                         + ": no longer a flaky head of the last week")

    def test_the_lane_lamp_counts_blocked_entries_apart_from_flaky_heads(self):
        out = self.run_page("""const lane = El('div'), val = El('span'); lane.dataset = { src: 'lane' }; lane.querySelector = () => val;
document.querySelectorAll = sel => sel === '.cell[data-src]' ? [lane] : [];
refresh(); await flush(); R.lane = [lane.dataset.state, val.html];""")
        state, text = out["R"]["lane"]
        self.assertEqual(state, "caution")
        # sd:9313: the headline is the reason the lamp is lit, and "blocked" is the Queue's word, not the lamp's.
        self.assertTrue(text.startswith("<b>2</b> flaky"), text)
        self.assertIn("0 stuck", text)
        self.assertNotIn("blocked", text)

    def test_snooze_all_writes_one_snooze_per_head(self):
        out = self.run_page("""REG.find(c => c.id === 'today.flaky.snooze').run(C.get('group:flaky')); await flush();""")
        self.assertEqual(sorted(body["row"] for _, body, _ in out["posts"]),
                         [self.ALPHA, "flaky:example/beta:" + "2" * 40])


# Today's pinned views (sd:14637). What this slice promises: each `TODAY_PINS` entry `/ui/sections.js` writes is one
# more Today view, after the four, with its own panel made before `shell.js` reads the panels; its frame goes in on
# the view's first show, sandboxed without `allow-same-origin`; Today's read again reloads it and shows the document's
# Last-Modified. No global, or a malformed one, leaves the four views and no frame.  `today.js` runs under
# JavaScriptCore (osascript) against the stand-in page and shell `test_v2_today_reader` uses.
# <main> as the page holds it, and a HEAD answer per call: HEADS[i] is the i-th HEAD's [status, Last-Modified].
BEFORE = r"""
var MAIN = El('main'), HEADS = [], HEAD_CALLS = [];
const QS = document.querySelector; document.querySelector = sel => sel === 'main' ? MAIN : QS(sel);
const FETCH = fetch;
fetch = (path, o) => {
  if (!o || o.method !== 'HEAD') return FETCH(path, o);
  HEAD_CALLS.push([path, o.cache, o.credentials]);
  const a = HEADS.shift() || [200, null];
  if (a instanceof Error) return Promise.reject(a);
  return Promise.resolve({ ok: a[0] < 300, status: a[0], headers: { get: k => k === 'Last-Modified' ? a[1] : null } });
};
"""
SHOW = "const show = id => document.dispatchEvent(new CustomEvent('shell:view', { detail: { id, first: true } }));\n"
BOARD = {"id": "pin-ponies-board", "label": "Board <b>", "href": "/documents/ponies/board.app.html"}
IFRAME = ('<iframe src="/documents/ponies/board.app.html" sandbox="allow-scripts allow-downloads" title="Board &lt;b&gt;"'
          ' referrerpolicy="no-referrer" loading="lazy"></iframe>')


class Pinned(ReaderCase):
    def page(self, body, pins="undefined"):
        return self.run_page(SHOW + body, before=f"window.TODAY_PINS = {pins};\n" + BEFORE)

    def test_no_pins_leave_the_four_views_and_no_frame(self):
        for pins in ("undefined", "null", "{}", "'pin-x'", "[]", json.dumps([{"id": "Pin-X", "label": "x", "href": "/documents/a/b.app.html"},
                                                                             {"id": "pin-x", "label": "", "href": "/documents/a/b.app.html"},
                                                                             {"id": "pin-y", "label": "y", "href": "https://example.test/"},
                                                                             None, 7])):
            out = self.page("R.views = window.PAGE_VIEWS.map(v => v.id); R.main = MAIN.html; R.heads = HEAD_CALLS.length;", pins)
            self.assertEqual(out["R"]["views"], ["needs", "queue", "digest", "timeline"], pins)
            self.assertIsNone(out["R"]["main"], pins)
            self.assertEqual(out["R"]["heads"], 0, pins)

    def test_a_pin_under_a_plugin_pages_route_is_no_view_of_today(self):
        """sd:16092: the list keeps it for that page, which read no pin and told the operator to add the line it had."""
        out = self.page("R.views = window.PAGE_VIEWS.map(v => v.id);",
                        json.dumps([BOARD]) + ";\nwindow.SHELL_PLUGINS = [{ label: 'Boards', route: '/ponies' }]")
        self.assertEqual(out["R"]["views"], ["needs", "queue", "digest", "timeline"])

    def test_a_pin_is_a_fifth_view_whose_frame_goes_in_on_its_first_show(self):
        pins = json.dumps([BOARD, dict(BOARD, label="Twice")])
        out = self.page("""R.views = window.PAGE_VIEWS.map(v => [v.id, v.label, v.key]); R.main = MAIN.html;
          R.before = (ELS['pin-ponies-board-frame'] || {}).html || null; R.headsBefore = HEAD_CALLS.length;
          HEADS.push([200, 'Wed, 16 Dec 2026 22:15:00 GMT']); show('pin-ponies-board'); await flush();
          R.frame = ELS['pin-ponies-board-frame'].html; R.at = ELS['pin-ponies-board-at'].textContent; R.heads = HEAD_CALLS;""", pins)
        r = out["R"]
        self.assertEqual(r["views"], [["needs", "Needs you", "n"], ["queue", "Queue", "q"], ["digest", "Since yesterday", "y"],
                                      ["timeline", "Timeline", "t"], ["pin-ponies-board", "Board <b>", "b"]])
        self.assertIn('<section class="pinned" id="view-pin-ponies-board" aria-labelledby="pin-ponies-board-h" hidden>', r["main"])
        self.assertIn('<h2 id="pin-ponies-board-h">Board &lt;b&gt;</h2>', r["main"])
        self.assertIn('<a href="/documents/ponies/board.app.html" target="_blank" rel="noopener noreferrer">Open in its own tab</a>', r["main"])
        self.assertNotIn("<iframe", r["main"])
        self.assertIsNone(r["before"])
        self.assertEqual(r["headsBefore"], 0)
        self.assertEqual(r["frame"], IFRAME)
        self.assertNotIn("allow-same-origin", r["frame"])
        self.assertEqual(r["heads"], [["/documents/ponies/board.app.html", "no-store", "same-origin"]])
        self.assertRegex(r["at"], r"^Written Dec 1[67]\D+\d\d:15 \S+\.$")

    def test_read_again_reloads_a_shown_frame_and_a_failed_head_says_why(self):
        out = self.page("""HEADS.push([200, 'Wed, 16 Dec 2026 22:15:00 GMT']); show('pin-ponies-board'); await flush();
          ELS['pin-ponies-board-frame'].html = 'old';
          HEADS.push([404, null]); refresh(); await flush();
          R.frame = ELS['pin-ponies-board-frame'].html; R.gone = ELS['pin-ponies-board-at'].textContent;
          HEADS.push(new Error('offline')); refresh(); await flush(); R.offline = ELS['pin-ponies-board-at'].textContent;
          HEADS.push([200, null]); refresh(); await flush(); R.unknown = ELS['pin-ponies-board-at'].textContent;
          R.heads = HEAD_CALLS.length;""", json.dumps([BOARD]))
        r = out["R"]
        self.assertEqual(r["frame"], IFRAME)
        self.assertEqual(r["gone"], "The document did not answer: 404.")
        self.assertEqual(r["offline"], "When it was written was not read: offline.")
        self.assertEqual(r["unknown"], "When it was written is not known.")
        self.assertEqual(r["heads"], 4)

    def test_only_the_newest_head_writes_the_time(self):
        """Two Read again presses: the first HEAD answers last, and its older time does not replace the newer one."""
        out = self.page("""const slow = []; const F2 = fetch;
          fetch = (path, o) => o && o.method === 'HEAD' && slow.length < 2 ? new Promise(ok => slow.push(ok)) : F2(path, o);
          const answer = t => ({ ok: true, status: 200, headers: { get: () => t } });
          show('pin-ponies-board'); refresh(); await flush();
          slow[1](answer('Thu, 17 Dec 2026 22:15:00 GMT')); await flush();
          slow[0](answer('Wed, 16 Dec 2026 22:15:00 GMT')); await flush();
          R.at = ELS['pin-ponies-board-at'].textContent;""", json.dumps([BOARD]))
        self.assertRegex(out["R"]["at"], r"^Written Dec 1[78]\D")

    def test_read_again_loads_no_frame_that_never_showed(self):
        out = self.page("refresh(); await flush(); R.frame = (ELS['pin-ponies-board-frame'] || {}).html || null; R.heads = HEAD_CALLS.length;",
                        json.dumps([BOARD]))
        self.assertIsNone(out["R"]["frame"])
        self.assertEqual(out["R"]["heads"], 0)


class GetStarted(ReaderCase):
    """sd:15772: on a machine with no repository yet (SHELL_FIRST_RUN, /ui/sections.js) Today leads with the four first
    steps, above its views. The panel writes nothing and stays hidden everywhere else."""

    def box(self, first):
        return self.run_page("R.html = ELS['first-run'] ? ELS['first-run'].html : null; R.hidden = ELS['first-run'] ? ELS['first-run'].hidden : null;"
                             " R.posts = OUT.posts.length;", before=f"window.SHELL_FIRST_RUN = {first};\n")["R"]

    def test_a_machine_with_no_repository_reads_the_four_steps(self):
        box = self.box("true")
        self.assertIs(box["hidden"], False)
        self.assertIn('<h2 id="first-h">Get started</h2>', box["html"])
        self.assertEqual(re.findall(r"<li><b>([^<]+)</b>", box["html"]),
                         ["Register a repository.", "File a task.", "Add what you need.", "Learn the pages."])
        self.assertIn("<code>python3 bin/sd_install.py --repo ~/code/my-repo</code>", box["html"])
        self.assertEqual(re.findall(r'<a href="([^"]+)">([^<]+)</a>', box["html"]),
                         [("/tasks", "Tasks"), ("/settings#view=plugins", "Settings, Plugins"), ("/help", "Help")])
        self.assertEqual(box["posts"], 0)

    def test_a_machine_with_a_repository_shows_no_panel(self):
        for first in ("false", "undefined", "0"):
            with self.subTest(first=first):
                self.assertEqual(self.box(first), {"html": None, "hidden": None, "posts": 0})

    def test_the_panel_is_a_labelled_hidden_section_above_the_views(self):
        html = (V2 / "today.html").read_text(encoding="utf-8")
        panel = '<section class="first-run" id="first-run" aria-labelledby="first-h" hidden></section>'
        self.assertEqual(html.count(panel), 1)
        self.assertLess(html.index('id="toolbar"'), html.index(panel))
        self.assertLess(html.index(panel), html.index('id="view-digest"'))
        # .first-run sets no display, and its own rule hides it while hidden.
        self.assertIn(".first-run[hidden] { display: none; }", (V2 / "static" / "today.css").read_text(encoding="utf-8"))
