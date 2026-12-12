"""The three screens: Today, Backlog and Item.

Criterion 12's clauses for these three sections, and requirement 5's readings.
Every assertion runs the router directly -- rows in, markup out -- because a
test that has to start a socket to read a page is a test that flakes.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sd_dashboard.server import NotFound, route
from sd_db import reads, transition, upsert_shadow
from sd_db.writes import record_cost
from support import ScreenCase

DASHBOARD = Path(__file__).resolve().parents[1] / "sd_dashboard"


def maintenance_children(checkout):
    """The maintenance or gc children one commit in `checkout` starts, from trace2.

    An unconfigured repository starts `git maintenance run --auto --detach`
    after a commit. That child holds `.git/objects/maintenance.lock` while it
    runs, and a `copytree` of the checkout races it (sd:1454).
    """
    with tempfile.TemporaryDirectory() as scratch:
        trace = Path(scratch) / "trace.json"
        subprocess.run(["git", "-C", str(checkout), "commit", "--allow-empty", "-qm", "probe"],
                       check=True, capture_output=True,
                       env={**os.environ, "GIT_TRACE2_EVENT": str(trace)})
        events = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
    return [event["argv"] for event in events if event.get("event") == "child_start"
            and {"maintenance", "gc"} & set(event.get("argv", []))]


class Backlog(ScreenCase):
    def setUp(self):
        super().setUp()
        self.repo()
        self.ids = []
        for index in range(6):
            item = self.item(f"backlog {index}", repo="/repos/system", priority=index % 4)
            self.ids.append(item)
        transition(self.connection, self.ids[1], "ready_to_send", who="a test")
        transition(self.connection, self.ids[2], "blocked", who="a test")
        transition(self.connection, self.ids[3], "in_progress", who="a test")

    def test_urgency_is_derived_exactly_as_the_prd_says(self):
        rows = {row["id"]: row for row in reads.backlog_items(self.connection, now=self.now)}
        soon = self.item("due in three days", due="2026-09-08")
        rows = {row["id"]: row for row in reads.backlog_items(self.connection, now=self.now)}
        self.assertTrue(reads.is_urgent(rows[soon], now=self.now))
        self.assertFalse(reads.is_urgent(rows[self.ids[0]], now=self.now))


class Item(ScreenCase):
    def setUp(self):
        super().setUp()
        self.repo()
        self.id = self.item("an item with a history", repo="/repos/system")

    def test_notes_in_order(self):
        self.note(self.id, "first")
        self.note(self.id, "second", kind="decision")
        page = self.render(f"/item/{self.id}")
        self.assertLess(page.index("first"), page.index("second"))

    def test_builds_and_their_cost(self):
        one = self.build(self.id, status="done", provider="opus")
        record_cost(self.connection, source="run", provider="opus", build=one, usd=1.5)
        record_cost(self.connection, source="bound", provider="opus", build=one, usd=0.5)
        page = self.render(f"/item/{self.id}")
        self.assertIn("$2.00", page)
        self.assertIn("estimated", page)

    def test_the_shadow_when_it_has_one(self):
        from sd_db import set_item_fields

        set_item_fields(self.connection, self.id, source="github",
                        external_id="https://example.invalid/i/1")
        upsert_shadow(self.connection, tracker="github",
                      url="https://example.invalid/i/1", state="open", title="an issue")
        page = self.render(f"/item/{self.id}")
        self.assertIn("External context", page)
        self.assertIn("Sync health", page)
        self.assertIn("Last successful sync", page)
        self.assertIn("https://example.invalid/i/1", page)

    def test_the_artifact_is_rendered_through_the_subset(self):
        from sd_db import set_item_fields

        set_item_fields(self.connection, self.id, repo=None, path=None, source="docs/work",
                        body="# Heading\n\n<script>x</script>\n")
        page = self.render(f"/item/{self.id}")
        self.assertIn("<h3>Heading</h3>", page)
        self.assertNotIn("<script>x</script>", page)

    def test_a_missing_item_is_a_404_and_not_a_stack_trace(self):
        with self.assertRaises(NotFound):
            route(self.connection, "/item/9999", {}, now=self.now)
        with self.assertRaises(NotFound):
            route(self.connection, "/item/../../etc/passwd", {}, now=self.now)

    def test_the_page_renders_inside_the_v2_shell(self):
        """sd:3586 PR 1: the item page is a v2 shell page under Tasks, on foundation tokens, with no classic chrome."""
        self.note(self.id, "a followup")
        page = self.render(f"/item/{self.id}")
        self.assertIn('<body data-page="Tasks" data-scope="tasks">', page)
        self.assertIn('<div class="shell"><main id="main" class="classic">', page)
        for asset in ("fonts.css", "tokens.css", "theme.js", "markup.js", "shell.css", "classic.css", "icons.js", "shell.js"):
            self.assertRegex(page, rf'"/ui/{re.escape(asset)}\?v=[0-9a-f]{{16}}"', asset)
        self.assertNotIn("/static/dashboard.css", page)
        self.assertNotIn('class="nav"', page)
        self.assertNotIn("page-footer", page)
        # The forms still post through dashboard.js, loaded before shell.js, which runs last; Details is the shell's last child.
        scripts = re.findall(r'<script src="([^"?]+)', page)
        self.assertEqual(scripts[-3:], ["/ui/sections.js", "/static/dashboard.js", "/ui/shell.js"])
        self.assertNotIn(" defer", page)
        self.assertRegex(page, r'<div class="details" id="details"><p class="note">[^<]+</p></div></div><script')
        self.assertEqual(page.count("<h1>"), 1)
        self.assertIn('data-palette-open aria-keyshortcuts="p"', page)
        self.assertIn('<form method="post" action="/api/items/', page)
        self.assertIn("<summary>CLI equivalents</summary>", page)

    def test_its_stylesheet_names_foundation_tokens(self):
        """sd:3586 PR 1: classic.css has no colour literal and names only declared tokens."""
        def strip(text):
            return re.sub(r"/\*.*?\*/", "", text, flags=re.S)
        css = strip((DASHBOARD / "v2/static/classic.css").read_text(encoding="utf-8"))
        self.assertIsNone(re.search(r"#[0-9a-fA-F]{3,8}\b|\b(rgba?|hsla?|oklch|oklab|lab|lch|color)\(", css))
        declared = set(re.findall(r"(--[\w-]+)\s*:", (DASHBOARD / "v2/static/tokens.css").read_text(encoding="utf-8")))
        self.assertEqual(sorted(set(re.findall(r"var\((--[\w-]+)", css)) - declared), [])

    def test_the_title_is_escaped(self):
        nasty = self.item("<script>window.pwned=1</script>")
        page = self.render(f"/item/{nasty}")
        self.assertNotIn("<script>window.pwned", page)
        self.assertIn("&lt;script&gt;", page)


#: dashboard.js under a stand-in document: one filter field, no palette dialog, the shell's chord state settable.
KEYS_HARNESS = r"""
var window = this, OUT = { focused: 0, prevented: [] }, LISTENERS = {}, STATE = { chording: false, dialog: false };
window.shell = { chording: () => STATE.chording };
var field = { focus() { OUT.focused += 1; } };
var document = {
  querySelectorAll: () => [],
  querySelector: selector => /data-listing|#shift/.test(selector) ? field
    : selector === "dialog[open]" ? (STATE.dialog ? {} : null) : null,
  getElementById: () => null,
  addEventListener: (type, listener) => (LISTENERS[type] = LISTENERS[type] || []).push(listener),
};
var location = { pathname: "/item/1", search: "" };
SCRIPT
function press(key, target) {
  var event = { key, target: target || { tagName: "BODY" }, preventDefault() { OUT.prevented.push(key); } };
  (LISTENERS.keydown || []).forEach(listener => listener(event));
}
press("j"); press("k"); press("Enter"); press("?"); press("Escape");
OUT.afterShellKeys = OUT.focused;
press("/"); OUT.afterSlash = OUT.focused;
press("/", { tagName: "INPUT" }); OUT.whileTyping = OUT.focused;
STATE.chording = true; press("/"); STATE.chording = false; OUT.whileChording = OUT.focused;
STATE.dialog = true; press("/"); STATE.dialog = false; OUT.underADialog = OUT.focused;
OUT.pageKeys = window.PAGE_KEYS;
JSON.stringify(OUT);
"""


class TheServerDrawnScreensKeys(unittest.TestCase):
    """sd:3586 PR 6: every server-drawn screen is a shell page, so dashboard.js keeps only p for the shell."""

    def test_the_shell_keys_and_slash_stay_the_shells(self):
        script = (DASHBOARD / "static/dashboard.js").read_text(encoding="utf-8")
        result = subprocess.run(["/usr/bin/osascript", "-l", "JavaScript", "-e", KEYS_HARNESS.replace("SCRIPT", script)],
                                capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        out = json.loads(result.stdout)
        # j, k, Enter, ?, Escape and / are shell.js's (/ is its one bar, sd:5539): this script neither acts on them nor
        # swallows them.
        self.assertEqual(out["afterShellKeys"], 0)
        self.assertEqual(out["prevented"], [])
        self.assertEqual([out["afterSlash"], out["whileTyping"], out["whileChording"], out["underADialog"]], [0, 0, 0, 0])
        self.assertEqual(out["pageKeys"], [["p", "run a registered command"]])
        self.assertNotRegex(script, r"keymap|data-active|\bshelled\b|data-listing-filter")


class TheServerDrawnScreensBar(ScreenCase):
    """sd:5539 (operator, note 25755): a server-drawn screen with a table or a list has the shell's one bar, not a Filter
    form per list; Enter in the bar's filter mode loads the page with the text in each list's key."""

    def test_an_item_page_marks_row_one_for_the_bar_and_draws_no_filter_form(self):
        self.repo()
        item = self.item("an item with notes", repo="/repos/system")
        self.note(item, "first")
        page = self.render(f"/item/{item}", {"q": ["first"]})
        self.assertEqual(page.count("data-shift"), 1)
        self.assertIn('<div class="toolbar" id="toolbar" data-shift></div>', page)
        self.assertNotIn('role="search"', page)
        self.assertNotIn("listing-go", page)
        self.assertIn('data-listing-q="q"', page)

    def test_a_page_with_no_table_and_no_list_has_no_bar(self):
        from sd_dashboard.markup import tag
        from sd_dashboard.pages import shell_page

        page = shell_page("Plain", "Today", tag("p", "no rows here"), subtitle="s", note="n", screen="today")
        self.assertNotIn("data-shift", page)

    def test_the_shell_sets_every_lists_key_and_drops_its_page(self):
        js = (DASHBOARD / "v2/static/shell.js").read_text(encoding="utf-8")
        self.assertIn("const LISTS = [...main.querySelectorAll('[data-listing-q]')].map(el => el.dataset.listingQ);", js)
        self.assertIn("LISTS.forEach(k => { v ? p.set(k, v) : p.delete(k); p.delete(k.replace(/q$/, 'page')); });", js)
        self.assertIn("if (e.key === 'Enter' && shiftMode === 'filter' && LISTS.length && v !== listQ.trim()) { e.preventDefault(); listGo(v); }", js)
        self.assertNotIn(".listing-form", js)


class TheItemPageUnderASecondHome(ScreenCase):
    """sd:1439 criterion 4: a row written under `HOME=A` and read under `B`.

    The item's artifact is read with `git -C <repo> show`. The row holds the
    `~/` key, so the page reads the checkout under this process's home; a
    site that opened the stored value as a path would fall back to the row's
    body, which here says so.
    """

    def setUp(self):
        super().setUp()
        root = Path(self.tmp.name).resolve()
        first = root / "a"
        checkout = first / "repos/one"
        prd = checkout / "docs/work/2026-09-24-x/prd.md"
        prd.parent.mkdir(parents=True)
        prd.write_text("# Read from git\n", encoding="utf-8")
        # No background maintenance: its lock file races the copytree below (sd:1454).
        for argv in (["init", "-q", "-b", "main"], ["config", "maintenance.auto", "false"],
                     ["config", "gc.auto", "0"], ["config", "user.email", "fixture@example.invalid"],
                     ["config", "user.name", "Fixture"], ["add", "-A"], ["commit", "-qm", "x"]):
            subprocess.run(["git", "-C", str(checkout), *argv], check=True, capture_output=True)
        second = root / "b"
        shutil.copytree(first, second, symlinks=True)
        shutil.rmtree(first)
        patcher = mock.patch.dict(os.environ, {"HOME": str(second)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.repo("~/repos/one")
        # A row a `docs/work` folder landed, a `work` row before migration 060 (sd:11977).
        self.id = self.item("an item from the other home", repo="~/repos/one", source="docs/work",
                            path="docs/work/2026-09-24-x/prd.md", body="the row's own body")

    def test_the_fixture_checkout_starts_no_background_maintenance(self):
        # sd:1454: a detached `git maintenance` held objects/maintenance.lock
        # while `copytree` walked this fixture, and CI raised shutil.Error.
        self.assertEqual(maintenance_children(Path(os.environ["HOME"]) / "repos/one"), [])

    def test_the_artifact_is_read_from_the_checkout_under_this_home(self):
        page = self.render(f"/item/{self.id}")
        self.assertIn("Read from git", page)
        self.assertNotIn("the row&#x27;s own body", page)
        self.assertNotIn("the row's own body", page)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
