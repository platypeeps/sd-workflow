"""The built-in Vault plugin (sd:15850): the Learning page, the vault's areas and, on Notes, each day's daily note."""

from __future__ import annotations

import html
import json
import os
import re
import runpy
import subprocess
import types
import unittest
from unittest import mock

from sd_dashboard import (
    notes_screen,
    pack_library,
    pack_module,
    places,
    server,
    source_intake,
    v2,
)
from sd_dashboard.v2 import plugins
from sd_db import create_item, records, writes
from support import NOW, ScreenCase, built_ins_off, with_built_ins
from test_run_actions import Run
from test_v2_documents import (
    COMMANDS_JS,
    MARKUP_JS,
    OSASCRIPT,
    READ_SHELL,
    SHELL,
    SHELL_MORE,
    STAND_IN,
    VIEW_SHELL,
    Refused,
)
from test_v2_shell_shared import TheRail
from test_workflow_actions import BrowserSession

PLUGIN = pack_library().parent / "plugins" / "vault" / "pages"
LEARNING_JS = (PLUGIN / "static" / "learning.js").read_text(encoding="utf-8")
#: The page's module, read as a file: no test of its reads needs the plugin served.
PAGE = types.SimpleNamespace(**runpy.run_path(str(PLUGIN / "learning.py")))


class TheSwitch(BrowserSession):
    """Vault on, then off as Settings turns it off: from the next start its addresses and its entry are gone."""

    def setUp(self):
        super().setUp()
        with_built_ins(self)

    def off(self):
        """Every built-in plugin turned off, and the dashboard started again."""
        built_ins_off()
        plugins.install()

    def test_off_each_address_the_page_declares_answers_404(self):
        """The addresses are the page's own: its route, its reads and its script."""
        [page] = [page for page in v2.registry.PAGES if page.section == "Learning"]
        assets = re.findall(r'"(/ui/[^"?]*learning\.js)', self.request(page.routes[0])[2])
        self.assertEqual(len(assets), 1)
        reads = [*page.routes, *(entry.path for entry in page.api), *assets]

        def answers():
            return [self.request(path, headers={"Cookie": self.cookie})[0] for path in reads]

        with mock.patch("sd_dashboard.reports_screen.collect", return_value={"sections": []}):
            self.assertEqual(answers(), [200] * len(reads))
            self.off()
            self.assertEqual(answers(), [404] * len(reads))

    def test_the_older_addresses_answer_404(self):
        """Design of sd:15816: an address moves to its plugin's prefix, and the old one is gone with no redirect."""
        for path in ("/learning", "/books", "/videos", "/api/documents/learning", "/api/documents/books", "/api/documents/videos",
                     "/api/notes/vault"):
            with self.subTest(path=path):
                self.assertEqual(self.request(path, headers={"Cookie": self.cookie})[0], 404)

    def test_the_page_answers_under_the_shared_policy_and_every_file_it_names_is_served(self):
        status, headers, body = self.request("/vault/learning")
        self.assertEqual((status, headers["Content-Security-Policy"]), (200, server.CSP))
        self.assertIn("<title>Learning · system</title>", body)
        self.assertEqual(Refused(body).found, [])
        for path in re.findall(r'(?:src|href)="(/ui/[^"]+)"', body):
            self.assertEqual(self.request(path)[0], 200, path)

    def test_the_vault_s_areas_are_the_vault_tile_and_need_a_session(self):
        with mock.patch("sd_dashboard.reports_screen.collect", return_value={"sections": []}) as collect:
            self.assertEqual(self.request("/api/vault/areas")[0], 403)
            status, _, body = self.request("/api/vault/areas", headers={"Cookie": self.cookie})
        self.assertEqual((status, json.loads(body)), (200, {"sections": []}))
        collect.assert_called_once_with("vault")

    def test_off_the_rail_draws_no_learning_entry(self):
        def rail():
            _, nav = TheRail().rail(before=self.request("/ui/sections.js")[2])
            return re.findall(r'<a href="([^"]*)" data-section="(Learning)"', nav)

        self.assertEqual(rail(), [("/vault/learning", "Learning")])
        self.off()
        self.assertEqual(rail(), [])

    def test_off_add_book_refuses_as_unknown(self):
        """The action keeps its name in the core, as `idea.capture` does, and goes with Learning."""
        def add():
            with mock.patch("sd_dashboard.pack_call", return_value={"id": 7, "path": "learning/a.md"}) as added:
                status, _, out = self.post("/api/actions/run", {"action": "learning.add", "view": "books",
                                                               "url": "https://press.example.test/new", "title": "A New Book"})
            return status, out, added.call_count

        status, out, added = add()
        self.assertEqual((status, added), (200, 1), out)
        self.off()
        status, out, added = add()
        self.assertEqual((status, added), (400, 0), out)
        self.assertRegex(out["error"], r"^Choose one of .*; nothing ran\.$")
        self.assertNotIn("learning.add", out["error"])

    def test_off_a_day_carries_no_daily_note_and_the_vault_is_not_read(self):
        """Notes reads the vault's daily notes only while Vault is on."""
        def days():
            status, _, body = self.request("/api/notes", headers={"Cookie": self.cookie})
            self.assertEqual(status, 200, body)
            return ["daily" in day for day in json.loads(body)["days"].values()]

        with mock.patch.object(notes_screen, "daily_notes", wraps=notes_screen.daily_notes) as read, \
                mock.patch.dict(os.environ, {"OBSIDIAN_VAULT": self.tmp.name}):
            self.assertEqual((days(), read.call_count), ([True] * notes_screen.DAYS, 1))
            pack = pack_module("sd_main_plugin")
            plugins.install([pack.describe(root) for name, root in pack.shipped().items() if name != "vault"])
            self.assertEqual((days(), read.call_count), ([False] * notes_screen.DAYS, 1))


def learning(connection, title, stage, **fields):
    """One `sdw.learning` base row, as the vault import files it: an idea item of source vault whose fields name its kind."""
    return create_item(connection, kind="idea", title=title, status={"queued": "planning", "in-progress": "ready"}.get(stage, "done"),
                       source="vault", external_id=f"learning:Learning/{title}.md", path=f"Learning/{title}.md", stage=stage,
                       fields={"kind": "learning", "dateCreated": "2026-01-06", **fields}, body={"markdown": ""})


def seed_learning(connection):
    """A book, an article with a URL that is no link, a book with only a URL, a video, a video only its title names,
    and a course."""
    return {
        "book": learning(connection, "Agile Retrospectives", "in-progress", **{"content-type": "book", "author": ["A. Writer", "B. Writer"],
                         "subtitle": "Making Good Teams Great", "url": "https://books.example.test/retro", "published-date": "2006",
                         "total-pages": "170", "isbn": "9780000000000", "description": "Retrospectives that work.",
                         "category": "Teams & Facilitation"}),
        "article": learning(connection, "On Queues", "queued", **{"content-type": "article", "publisher": "Example Weekly",
                            "url": "javascript:alert(1)", "category": ["Computers"]}),
        "bare": learning(connection, "A Bare Book", "done", **{"content-type": "book", "url": "https://press.example.test/bare"}),
        "video": learning(connection, "2016-06-06 - YouTube - Example Channel - A Talk", "in-progress",
                          **{"content-type": "youtube", "channel": "Example Channel", "url": "https://www.youtube.com/watch?v=x",
                             "published-date": "2016-06-06T10:00:00Z", "duration": "534", "category": ["Coding"]}),
        "named": learning(connection, "2024-02-03 - YouTube - Other Channel - Queues - A Primer", "queued",
                          **{"url": "https://www.youtube.com/watch?v=y"}),
        "course": learning(connection, "A Course", "queued", **{"content-type": "course", "url": "https://course.example.test"}),
    }


class TheBooks(ScreenCase):
    """sd:6260: `books` lists the learning rows that are books or articles, each with its title, author or
    source, URL and read state, and nothing else."""

    def test_a_book_row_says_its_title_author_or_source_url_and_read_state(self):
        ids = seed_learning(self.connection)
        rows = {r["id"]: r for r in PAGE.books(self.connection, now=NOW)["rows"]}
        # sd:10634: a course is in Books, the one learning list, rather than in no view at all.
        self.assertEqual(sorted(rows), sorted([ids["book"], ids["article"], ids["bare"], ids["course"]]), "a video is no book")
        self.assertEqual(rows[ids["course"]]["kind"], "course")
        book = rows[ids["book"]]
        self.assertEqual((book["title"], book["by"], book["url"], book["host"], book["stage"], book["state"], book["kind"]),
                         ("Agile Retrospectives", "A. Writer, B. Writer", "https://books.example.test/retro", "books.example.test",
                          "in-progress", "reading", "book"))
        self.assertEqual((book["subtitle"], book["published"], book["pages"], book["isbn"], book["added"]),
                         ("Making Good Teams Great", "2006", "170", "9780000000000", "2026-01-06"))
        # The source is the publisher when no author is named, else the URL's host.
        article, bare = rows[ids["article"]], rows[ids["bare"]]
        self.assertEqual((article["by"], article["state"], article["kind"]), ("Example Weekly", "to read", "article"))
        self.assertEqual((bare["by"], bare["state"]), ("press.example.test", "done"))
        # A URL that is not http or https is no link: the page shows its text.
        self.assertEqual((article["url"], article["url_text"]), ("", "javascript:alert(1)"))

    def test_a_malformed_url_is_text_and_the_other_rows_still_read(self):
        """sd:6280: a URL urlsplit refuses no longer fails the whole read; its row shows the text, unlinked."""
        ids = seed_learning(self.connection)
        broken = learning(self.connection, "Broken Link", "queued", **{"content-type": "book", "url": "https://[broken"})
        wide = learning(self.connection, "Wide Colon", "queued", **{"content-type": "article", "url": "https://example.com\uff1a80"})
        rows = {r["id"]: r for r in PAGE.books(self.connection, now=NOW)["rows"]}
        self.assertEqual((rows[broken]["url"], rows[broken]["host"], rows[broken]["url_text"]), ("", "", "https://[broken"))
        self.assertEqual((rows[wide]["url"], rows[wide]["url_text"]), ("", "https://example.com\uff1a80"))
        self.assertEqual(rows[ids["book"]]["url"], "https://books.example.test/retro")

    def test_each_view_names_its_categories_and_each_row_its_category(self):
        """pack sd:7669: each view sends its fixed category set; a row's category is its `category` field as text,
        and a value off the set is still sent, so the page files it under Other."""
        ids = seed_learning(self.connection)
        doc = PAGE.books(self.connection, now=NOW)
        self.assertEqual(doc["categories"], list(PAGE.CATEGORIES["books"]))
        rows = {r["id"]: r for r in doc["rows"]}
        self.assertEqual((rows[ids["book"]]["category"], rows[ids["article"]]["category"], rows[ids["bare"]]["category"]),
                         ("Teams & Facilitation", "Computers", ""))
        doc = PAGE.videos(self.connection, now=NOW)
        self.assertEqual(doc["categories"], list(PAGE.CATEGORIES["videos"]))
        self.assertEqual({r["id"]: r["category"] for r in doc["rows"]}, {ids["video"]: "Coding", ids["named"]: ""})
        self.assertTrue(all(2 < len(set(c)) <= 6 for c in PAGE.CATEGORIES.values()))

    def test_a_row_files_under_the_first_value_its_view_names_whatever_the_case(self):
        """pack sd:7695: a list-valued category went to Other, as its joined text names no category. A row files under
        the first of its values the view's set names, in the set's spelling, compared case-insensitively; else Other ("")."""
        seed_learning(self.connection)
        made = {title: learning(self.connection, title, "queued", **{"content-type": "book", "category": value})
                for title, value in (("Listed", ["Computers", "communication", "Learning"]), ("Lower", "teams & facilitation"),
                                     ("Off", ["Computers", "Math"]), ("Odd", [None, 3, " Learning "]))}
        rows = {r["id"]: r for r in PAGE.books(self.connection, now=NOW)["rows"]}
        self.assertEqual({title: rows[made[title]]["filed"] for title in made},
                         {"Listed": "Communication", "Lower": "Teams & Facilitation", "Off": "", "Odd": "Learning"})
        self.assertEqual(rows[made["Listed"]]["category"], "Computers, communication, Learning", "Details keeps every value")


class TheVideos(ScreenCase):
    """sd:6261: `videos` lists the learning rows that are videos, by content-type or by the
    "YYYY-MM-DD - YouTube - <channel> - <title>" name, each with its title, channel, date, URL and watched state."""

    def test_a_video_row_says_its_title_channel_date_url_and_watched_state(self):
        ids = seed_learning(self.connection)
        rows = {r["id"]: r for r in PAGE.videos(self.connection, now=NOW)["rows"]}
        self.assertEqual(sorted(rows), sorted([ids["video"], ids["named"]]), "a book or a course is no video")
        video = rows[ids["video"]]
        self.assertEqual((video["title"], video["channel"], video["date"], video["url"], video["host"], video["stage"], video["state"],
                          video["duration"]),
                         ("A Talk", "Example Channel", "2016-06-06", "https://www.youtube.com/watch?v=x", "www.youtube.com", "in-progress",
                          "watching", "534"))
        # A row with no content-type or channel is a video by its name, which gives the channel, the date and the title.
        named = rows[ids["named"]]
        self.assertEqual((named["title"], named["channel"], named["date"], named["state"]), ("Queues - A Primer", "Other Channel", "2024-02-03", "to watch"))


class TheMovedRows(ScreenCase):
    """pack sd:6262: a row `sd db records documents` moved is in its own view and no other, whatever its content type."""

    def test_a_moved_row_shows_only_in_its_own_view(self):
        ids = seed_learning(self.connection)
        bare = learning(self.connection, "A Listed Note", "queued")
        listed = [bare, ids["video"]]
        plan = records.plan_documents(self.connection, books=listed)
        records.move_documents(self.connection, books=listed, plan=plan.digest, who="operator")
        books = {r["id"] for r in PAGE.books(self.connection, now=NOW)["rows"]}
        videos = {r["id"] for r in PAGE.videos(self.connection, now=NOW)["rows"]}
        # The note with no content type shows in Books; the listed video moved to Books and leaves Videos.
        self.assertEqual(books, {ids["book"], ids["article"], ids["bare"], ids["course"], bare, ids["video"]})
        self.assertEqual(videos, {ids["named"]})


class TheLearning(ScreenCase):
    """sd:15772, operator 2026-12-24: `/api/vault/learning` is the books, articles, courses and videos as one list,
    each row with its kind and its area."""

    def read(self):
        return PAGE._read(types.SimpleNamespace(connection=self.connection, now=NOW))

    def test_the_one_list_holds_each_book_and_video_with_its_kind_who_it_is_by_and_its_date(self):
        ids = seed_learning(self.connection)
        doc = PAGE.learning(self.connection, now=NOW)
        rows = {r["id"]: r for r in doc["rows"]}
        self.assertEqual(sorted(rows), sorted(ids.values()))
        self.assertEqual({name: (rows[ids[name]]["kind"], rows[ids[name]]["by"], rows[ids[name]]["date"]) for name in ids}, {
            "book": ("book", "A. Writer, B. Writer", "2006"), "article": ("article", "Example Weekly", ""),
            "bare": ("book", "press.example.test", ""), "course": ("course", "course.example.test", ""),
            # A video's kind is video whatever its content type; it is by its channel, the one its name gives when no field does.
            "video": ("video", "Example Channel", "2016-06-06"), "named": ("video", "Other Channel", "2024-02-03")})
        self.assertEqual((rows[ids["book"]]["state"], rows[ids["video"]]["state"]), ("reading", "watching"))
        self.assertEqual(doc["kinds"], [*PAGE.BOOK_KINDS, "video"])
        books, videos = PAGE.CATEGORIES["books"], PAGE.CATEGORIES["videos"]
        self.assertEqual(doc["categories"], [*books, *(name for name in videos if name not in books)])
        self.assertEqual(len(doc["categories"]), len(set(doc["categories"])), "a category both sets name is listed once")
        self.assertEqual(doc["read"], NOW)

    def test_a_video_with_no_channel_is_by_its_host(self):
        made = learning(self.connection, "A Clip", "queued", **{"content-type": "video", "url": "https://media.example.test/clip"})
        [row] = [r for r in PAGE.learning(self.connection, now=NOW)["rows"] if r["id"] == made]
        self.assertEqual((row["kind"], row["by"]), ("video", "media.example.test"))

    def test_a_rows_area_is_its_own_then_its_first_context_else_personal(self):
        ids = seed_learning(self.connection)
        made = {name: learning(self.connection, name, "queued", **{"content-type": "book", **fields}) for name, fields in (
            ("Own", {"area": "Mail", "contexts": ["Personal"]}), ("Context", {"contexts": ["Mail", "Personal"]}),
            ("Word", {"contexts": "mail"}), ("Vault", {"contexts": ["Personal"]}), ("Unknown", {"area": "Nowhere"}),
            ("Empty", {"contexts": []}))}
        # An area is a realm the operator lists, or HOA or Home, that a registered plugin page stands for.
        writes.set_setting(self.connection, "dashboard.realms", "realm|mail|Mail|/srv/mail/*\n")
        with mock.patch.object(places, "plugin_areas", return_value={"mail": "Mail"}):
            rows = {r["id"]: r for r in self.read()["rows"]}
        self.assertEqual({name: rows[made[name]]["area"] for name in made},
                         {"Own": "mail", "Context": "mail", "Word": "mail", "Vault": "personal", "Unknown": "personal", "Empty": "personal"})
        self.assertEqual({rows[ids[name]]["area"] for name in ids}, {"personal"})
        # The page reads the area; what it came from stays on the server.
        self.assertFalse({"own", "repo"} & set(rows[ids["book"]]))
        # Without the plugin there is no such area: its rows are Personal's.
        rows = {r["id"]: r for r in self.read()["rows"]}
        self.assertEqual({rows[made[name]]["area"] for name in made}, {"personal"})


class TheLearningScript(ScreenCase):
    """sd:6260, sd:15772: learning.js draws the Learning list, one list of the books, articles, courses and videos, with the
    shell's own search bar and Details pane."""

    #: The shell fires shell:view once for the shown view; its bar's text comes as shell:filter, and shell.filter(q) sets it.
    FIRST = ("{ const shown = window.shell.view.current(), api = window.PAGE_VIEWS.find(v => v.id === shown).api;\n"
             "  document.dispatchEvent(new CustomEvent('shell:view', { detail: { id: shown, first: true, api } })); }\nawait flush();\n")
    BAR = ("window.shell.view.panel = () => window.shell.view.current();\n"
           "window.shell.filter = q => { OUT.shift = q; document.dispatchEvent(new CustomEvent('shell:filter', { detail: { q, view: 'learning' } })); };\n")

    def run_view(self, body, docs, search="", before="", wrap="", after=""):
        """learning.js with the shell's view switch and Area pick; each read answers from `docs`, through `wrap` when a test
        changes an answer. `after` runs once learning.js has loaded, before the page starts."""
        script = (STAND_IN + f"location.origin = 'http://dash.example.test'; location.pathname = '/vault/learning'; location.search = {json.dumps(search)};\n"
                  + "var ROW = null;\n" + MARKUP_JS + "\nconst mk = window.markup.html;\n" + SHELL + SHELL_MORE + before + VIEW_SHELL + self.BAR + READ_SHELL
                  + f"\nANSWER = p => ({json.dumps(docs)})[p] || [404, {{ error: 'no ' + p }}];\n" + wrap + COMMANDS_JS + LEARNING_JS + after
                  + "\nvar R = {};\n(async () => { try {\n(DOC_LISTENERS.DOMContentLoaded || []).forEach(f => f());\nawait flush();\n" + self.FIRST
                  + body + "\n} catch (e) { OUT.error = String(e) + ' ' + e.stack; } })();\n"
                  + "function run() { OUT.R = R; OUT.toasts = OUT.toasts.map(t => [t.msg, !!t.undo]); return JSON.stringify(OUT); }\n")
        result = subprocess.run([OSASCRIPT, "-l", "JavaScript", "-e", script], capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        out = json.loads(result.stdout)
        self.assertIsNone(out["error"])
        return out

    def learning(self):
        """The seeded Learning base as `/api/vault/learning` answers it, each row with its area."""
        seed_learning(self.connection)
        return {"/api/vault/learning": [200, PAGE._read(types.SimpleNamespace(connection=self.connection, now=NOW))]}

    PICK = ("const pick = (key, value) => ELS['learning-filters'].listeners.change[0]({ currentTarget: ELS['learning-filters'],"
            " target: { dataset: { pick: key }, type: 'select-one', value, getAttribute: () => null } });\n")
    STATE = "ELS['learning-filters'].listeners.click[0]({ target: { closest: s => s === '[data-f=\"state\"]' ? { dataset: { f: 'state', v: '%s' } } : null } });"

    def test_learning_is_a_page_of_its_own_that_reads_one_list_and_no_documents(self):
        out = self.run_view("""R.views = window.PAGE_VIEWS.map(v => [v.id, v.label, v.api || null]);
R.rows = ELS['learning-rows'].html; R.head = ELS['learning-head'].html; R.filters = ELS['learning-filters'].html; R.details = ELS.details.html;
R.tally = ELS['learning-tally'].html; R.areas = window.PAGE_AREAS;""", self.learning())
        r = out["R"]
        self.assertEqual(r["views"], [["learning", "Learning", "/api/vault/learning"]])
        self.assertEqual(out["gets"], ["/api/vault/learning"], "Learning reads its own list and not the documents")
        self.assertEqual(r["areas"], "learning")
        rows = r["rows"]
        # Title with its kind, author or channel, date, URL and state, each row; a book and a video in one list.
        self.assertIn("<button type=\"button\">Agile Retrospectives</button><span class=\"file\">book · Making Good Teams Great</span>", rows)
        self.assertIn("<button type=\"button\">A Talk</button><span class=\"file\">video</span>", rows)
        self.assertIn("<button type=\"button\">A Course</button><span class=\"file\">course</span>", rows)
        self.assertIn(">A. Writer, B. Writer</td>", rows)
        self.assertIn(">Example Channel</td>", rows)
        self.assertIn('<td class="num">2016-06-06</td>', rows)
        self.assertIn('<a class="ext" href="https://books.example.test/retro" target="_blank" rel="noopener noreferrer">books.example.test</a>', rows)
        # A row's state is in its kind's words: a book is read, a video watched.
        for said in ("reading", "to read", "watching", "to watch"):
            self.assertIn(f'<td class="kind">{said}</td>', rows)
        self.assertIn(">Example Weekly</td>", rows)
        self.assertNotIn('href="javascript', rows)
        self.assertIn('<td class="mod">javascript:alert(1)</td>', rows)
        self.assertEqual(re.findall(r'data-sort="([a-z]+)"', r["head"]), ["title", "by", "date", "state", "host"])
        self.assertIn("Author or channel", r["head"])
        self.assertIn('data-f="state" data-v="in-progress" aria-pressed="false" title="under way: 2"', r["filters"])
        self.assertEqual(r["tally"], "6 titles")
        self.assertEqual(out["counts"]["learning"], 6)
        # The first row by title shows in the one Details pane, with its kind, its facts and its item link.
        self.assertIn("done · book</p>", r["details"])
        self.assertIn("<h2>A Bare Book</h2>", r["details"])
        self.assertIn("<dt>Item</dt><dd><a href=\"/items/", r["details"])

    def test_the_kind_pick_is_the_media_type_filter(self):
        """sd:15772: one list, and Kind picks a media type: book, article, course or video, each with its count.
        sd:10634: courses were in no view; the pick leads to them."""
        out = self.run_view(self.PICK + """R.filters = ELS['learning-filters'].html;
pick('kind', 'video'); R.videos = ELS['learning-rows'].html; R.count = OUT.counts.learning; R.picked = ELS['learning-filters'].html;
pick('kind', 'course'); R.courses = ELS['learning-rows'].html;
pick('kind', ''); R.all = ELS['learning-rows'].html;""", self.learning())
        r = out["R"]
        self.assertIn('<label class="label" for="f-kind">Kind</label><select id="f-kind" class="fsel" data-pick="kind"><option value="" selected>All</option>'
                      '<option value="book">book · 2</option><option value="article">article · 1</option><option value="course">course · 1</option>'
                      '<option value="video">video · 2</option></select>', r["filters"])
        self.assertNotIn('data-f="kind"', r["filters"], "Kind is a pick, not a row of tiles")
        titles = lambda rows: sorted(re.findall(r'<button type="button">([^<]+)</button>', rows))  # noqa: E731
        self.assertEqual(titles(r["videos"]), ["A Talk", "Queues - A Primer"])
        self.assertEqual(r["count"], 2)
        self.assertIn('<option value="video" selected>video · 2</option>', r["picked"])
        self.assertEqual(titles(r["courses"]), ["A Course"])
        self.assertEqual(len(titles(r["all"])), 6)

    def test_a_kind_in_the_address_opens_on_that_kind(self):
        """sd:15772: `?kind=video` opens the list on the videos."""
        out = self.run_view("R.rows = ELS['learning-rows'].html; R.picked = ELS['learning-filters'].html;", self.learning(), search="?kind=video")
        self.assertEqual(sorted(re.findall(r'<button type="button">([^<]+)</button>', out["R"]["rows"])), ["A Talk", "Queues - A Primer"])
        self.assertIn('<option value="video" selected>video · 2</option>', out["R"]["picked"])

    def test_a_search_in_the_address_filters_the_first_draw(self):
        """sd:15850: shell.js sends the `?q=` text while it still loads, so before `window.shell` exists."""
        early = ("\n{ const kept = window.shell; window.shell = undefined;\n"
                 "  document.dispatchEvent(new CustomEvent('shell:filter', { detail: { q: 'retro', view: 'learning' } }));\n"
                 "  window.shell = kept; }\n")
        out = self.run_view("R.rows = ELS['learning-rows'].html;", self.learning(), search="?q=retro", after=early)
        self.assertEqual(re.findall(r'<button type="button">([^<]+)</button>', out["R"]["rows"]), ["Agile Retrospectives"])

    def test_the_state_filter_and_the_search_fields_words_narrow_the_list(self):
        """The shell's search bar (sd:5539) sends its text, and every word of it narrows the list."""
        out = self.run_view((self.STATE % "queued") + """ R.queued = ELS['learning-rows'].html;
ELS['learning-filters'].listeners.click[0]({ target: { closest: s => s === '[data-fclear]' ? {} : null } });
window.shell.filter('writer retro'); await flush(); R.text = ELS['learning-rows'].html;""", self.learning())
        r = out["R"]
        self.assertIn("On Queues", r["queued"])
        self.assertIn("Queues - A Primer", r["queued"], "a video to watch is queued as a book to read is")
        self.assertNotIn("Agile Retrospectives", r["queued"])
        self.assertIn("Agile Retrospectives", r["text"])
        self.assertNotIn("On Queues", r["text"])

    def test_the_category_pick_names_each_category_then_other_and_narrows_the_list(self):
        """pack sd:7669: one Category choice per category of the list's set, then Other for a row off the set or with
        none; a choice narrows the rows to it, and Details names the row's category. sd:15772: a pick, so the bar is one row."""
        out = self.run_view(self.PICK + """R.filters = ELS['learning-filters'].html;
pick('category', 'Teams & Facilitation'); R.teams = ELS['learning-rows'].html;
window.PAGE_LIST.select([...OBJ.values()].find(o => o.type === 'book' && o.title === 'Agile Retrospectives').id); R.details = ELS.details.html;
pick('category', 'other'); R.other = ELS['learning-rows'].html;""", self.learning())
        r = out["R"]
        [named] = re.findall(r'<select id="f-category" class="fsel" data-pick="category">(.*?)</select>', r["filters"])
        choices = [html.unescape(v) for v in re.findall(r'<option value="([^"]*)"', named)]
        books, videos = PAGE.CATEGORIES["books"], PAGE.CATEGORIES["videos"]
        self.assertEqual(choices, ["", *books, *(name for name in videos if name not in books), "other"])
        self.assertNotIn('data-f="category"', r["filters"], "Category is a pick, not a row of tiles")
        self.assertIn('<option value="other">Other · 4</option>', r["filters"])
        self.assertIn("Agile Retrospectives", r["teams"])
        self.assertNotIn("On Queues", r["teams"])
        self.assertIn("<dt>Category</dt><dd>Teams &amp; Facilitation</dd>", r["details"])
        self.assertIn("On Queues", r["other"])
        self.assertIn("A Bare Book", r["other"])
        self.assertNotIn("Agile Retrospectives", r["other"])

    def test_a_listed_category_counts_under_its_choice_not_other(self):
        """pack sd:7695: a row whose category is a list, one value in the set, counts under that value's choice; the page
        files by the read's `filed`, not by the joined text."""
        learning(self.connection, "Listed Book", "queued", **{"content-type": "book", "category": ["Computers", "communication"]})
        out = self.run_view(self.PICK + """R.filters = ELS['learning-filters'].html;
pick('category', 'Communication'); R.rows = ELS['learning-rows'].html;""", self.learning())
        r = out["R"]
        self.assertIn('<option value="Communication">Communication · 1</option>', r["filters"])
        self.assertIn('<option value="other">Other · 4</option>', r["filters"])
        self.assertIn("Listed Book", r["rows"])
        self.assertNotIn("On Queues", r["rows"])

    def test_clear_filters_in_the_empty_list_clears_the_search_too(self):
        """sd:6285: the empty state's Clear filters cleared the read state only, so a search that matched nothing stayed."""
        out = self.run_view("""window.shell.filter('nothing-matches-this'); await flush();
R.before = ELS['learning-rows'].html;
ELS['learning-empty'].listeners.click[0]({ target: { closest: s => s === '[data-fclear]' ? {} : null } }); await flush();
R.after = ELS['learning-rows'].html; R.shift = OUT.shift;""", self.learning())
        r = out["R"]
        self.assertNotIn("Agile Retrospectives", r["before"])
        self.assertIn("Agile Retrospectives", r["after"])
        self.assertEqual(r["shift"], "", "the search field kept its text")

    def test_open_link_and_open_item_run_on_a_book_and_on_a_video(self):
        out = self.run_view("""const book = [...OBJ.values()].find(o => o.type === 'book' && o.title === 'Agile Retrospectives');
const article = [...OBJ.values()].find(o => o.type === 'book' && o.title === 'On Queues');
const video = [...OBJ.values()].find(o => o.type === 'video' && o.title === 'A Talk');
R.reg = REG.filter(c => c.on === 'book' || c.on === 'video').map(c => [c.id, c.on, c.label, c.key, c.risk]);
R.types = [...OBJ.values()].filter(o => o.title).map(o => [o.title, o.type]).sort();
C.run(cmd('book.open'), book); C.run(cmd('book.open'), article); C.run(cmd('video.open'), video); R.cli = cmd('book.item').cli(book);""", self.learning())
        self.assertEqual(out["R"]["reg"], [["book.open", "book", "Open link", "o", "safe"], ["book.item", "book", "Open item", "i", "safe"],
                                           ["video.open", "video", "Open link", "o", "safe"], ["video.item", "video", "Open item", "i", "safe"]])
        # An article and a course are books to the commands; a video is a video.
        self.assertEqual(out["R"]["types"], [["A Bare Book", "book"], ["A Course", "book"], ["A Talk", "video"], ["Agile Retrospectives", "book"],
                                             ["On Queues", "book"], ["Queues - A Primer", "video"]])
        self.assertEqual(out["opened"], [["https://books.example.test/retro", "_blank", "noopener"],
                                         ["https://www.youtube.com/watch?v=x", "_blank", "noopener"]])
        self.assertIn(["off: no http or https URL on this row", False], out["toasts"])
        self.assertRegex(out["R"]["cli"], r"^sd task show \d+$")

    def test_add_book_and_add_video_post_the_url_typed_and_read_the_list_again(self):
        """pack sd:7081: the list's head carries both Adds; each posts learning.add with its view and reads the list again."""
        docs = {**self.learning(),
                "/api/actions/run": [200, {"action": "learning.add", "label": "Add", "line": "sd store add", "exit": 0, "output": ""}]}
        out = self.run_view("""FIELD_VALUES = { url: 'https://press.example.test/new', title: '' }; C.run(cmd('book.add'), OBJ.get('books')); await flush();
FIELD_VALUES = { url: 'https://youtu.be/abc', title: 'A Talk' }; C.run(cmd('video.add'), OBJ.get('videos')); await flush();
R.reg = REG.filter(c => c.id.endsWith('.add')).map(c => [c.id, c.label, c.on]); R.lists = ['books', 'videos'].map(id => [OBJ.get(id).type, OBJ.get(id).label]);""", docs)
        self.assertEqual(out["R"]["reg"], [["book.add", "Add book", "book list"], ["video.add", "Add video", "video list"]])
        self.assertEqual(out["R"]["lists"], [["book list", "Books and courses"], ["video list", "Videos"]])
        self.assertEqual([p[:2] for p in out["posts"]], [
            ["/api/actions/run", {"action": "learning.add", "view": "books", "url": "https://press.example.test/new", "title": ""}],
            ["/api/actions/run", {"action": "learning.add", "view": "videos", "url": "https://youtu.be/abc", "title": "A Talk"}]])
        self.assertEqual(out["gets"].count("/api/vault/learning"), 3, out["gets"])
        page = (PLUGIN / "learning.html").read_text(encoding="utf-8")
        head = page[page.index('<section id="view-learning"'):]
        tools = head[head.index('<div class="tools">'):head.index("<table")]
        for view, noun in (("books", "book"), ("videos", "video")):
            self.assertIn(f'<button class="btn quiet" type="button" data-cmd="{noun}.add" data-obj="{view}">Add {noun}…</button>', tools)

    def test_a_video_row_carries_channel_date_and_watched_state_and_sorts_by_date(self):
        click = "ELS['learning-head'].listeners.click[0]({ target: { closest: s => s === 'button[data-sort]' ? { dataset: { sort: 'date' } } : null } });"
        out = self.run_view(self.PICK + f"""pick('kind', 'video'); R.rows = ELS['learning-rows'].html; {click} {click} R.newest = ELS['learning-rows'].html;
const v = [...OBJ.values()].find(o => o.type === 'video' && o.title === 'A Talk'); window.PAGE_LIST.select(v.id); R.details = ELS.details.html;""", self.learning())
        r = out["R"]
        for cell in ('>Example Channel</td>', '<td class="num">2016-06-06</td>', '<td class="kind">watching</td>', '<td class="kind">to watch</td>',
                     '<a class="ext" href="https://www.youtube.com/watch?v=x" target="_blank" rel="noopener noreferrer">www.youtube.com</a>'):
            self.assertIn(cell, r["rows"])
        # By title first; the Date column sorts, and its second press puts the newest first (sd:6261).
        self.assertLess(r["rows"].index("A Talk"), r["rows"].index("Queues - A Primer"))
        self.assertLess(r["newest"].index("Queues - A Primer"), r["newest"].index("A Talk"))
        self.assertIn("watching · video</p>", r["details"])
        self.assertIn("<dt>Channel</dt><dd>Example Channel</dd><dt>Kind</dt><dd>video</dd><dt>Date</dt><dd>2016-06-06</dd>", r["details"])
        self.assertIn("<dt>State</dt><dd>watching <span class=\"why\">(stage in-progress)</span></dd>", r["details"])

    def test_a_videos_duration_reads_as_minutes(self):
        out = self.run_view("""const v = [...OBJ.values()].find(o => o.title === 'A Talk');
ELS['learning-rows'].listeners.click[0]({ target: { closest: s => s === 'tr[data-id]' ? { dataset: { id: v.id } } : null } });
R.details = ELS.details.html;""", self.learning())
        self.assertIn("<h2>A Talk</h2>", out["R"]["details"])
        self.assertIn("<dt>Duration</dt><dd>8:54</dd>", out["R"]["details"])

    def test_read_again_reads_the_list_so_a_failed_first_read_recovers(self):
        """sd:6280: Read again on Learning reads the list again."""
        out = self.run_view("""R.failed = ELS['learning-rows'].html;
await window.PAGE_AGAIN.run(); await flush(); R.rows = ELS['learning-rows'].html;""", self.learning(),
                            wrap="{ const A = ANSWER; let n = 0;"
                                 " ANSWER = (p, b) => p === '/api/vault/learning' && !n++ ? [500, { error: 'database is locked' }] : A(p, b); }\n")
        self.assertNotIn("Agile Retrospectives", out["R"]["failed"])
        self.assertIn("Agile Retrospectives", out["R"]["rows"])
        self.assertEqual(out["gets"], ["/api/vault/learning", "/api/vault/learning"])

    def test_a_failed_read_says_so_and_selects_nothing(self):
        out = self.run_view("""R.details = ELS.details.html; R.rows = ELS['learning-rows'].html; R.count = OUT.counts.learning;""",
                            {"/api/vault/learning": [500, {"error": "no such table: item"}]})
        self.assertIn({"kind": "error", "text": "The books, articles, courses and videos were not read: no such table: item. Reload retries it.", "source": "/api/vault/learning"},
                      out["states"])
        self.assertIn("The titles were not read, so nothing is selected.", out["R"]["details"])
        self.assertEqual((out["R"]["rows"], out["R"]["count"]), ("", None), "a list that was not read counts nothing")

    def test_the_area_pick_narrows_the_list_and_counts_each_area(self):
        """sd:15772: each row carries its area, its own or its repo's; the Area pick keeps one area's rows."""
        docs = self.learning()
        rows = docs["/api/vault/learning"][1]["rows"]
        self.assertEqual({row["area"] for row in rows}, {"personal"}, "a vault row with no area of its own is Personal")
        next(row for row in rows if row["title"] == "A Talk")["area"] = "mail"
        out = self.run_view("""R.areas = JSON.parse(JSON.stringify(OUT.areaCounts)); window.shell.view.areaSet('mail'); await flush();
R.rows = ELS['learning-rows'].html; R.count = OUT.counts.learning; R.tally = ELS['learning-tally'].html;
window.shell.view.areaSet('personal'); await flush(); R.own = ELS['learning-rows'].html; R.ownCount = OUT.counts.learning;""", docs,
                            before="window.SHELL_AREAS = [{ id: 'personal', label: 'Personal' }, { id: 'mail', label: 'Mail' }];\n")
        r = out["R"]
        titles = lambda rows: re.findall(r'<button type="button">([^<]+)</button>', rows)  # noqa: E731
        self.assertEqual(r["areas"], {"learning": {"all": 6, "mail": 1, "personal": 5}})
        self.assertEqual((titles(r["rows"]), r["count"]), (["A Talk"], 1))
        self.assertEqual((len(titles(r["own"])), r["ownCount"]), (5, 5))
        self.assertNotIn("A Talk", r["own"])


class TheAddActions(Run):
    """Add book and Add video (pack sd:7081): a URL becomes a to-read or to-watch learning row through `sd store add`."""

    def setUp(self):
        super().setUp()
        with_built_ins(self)
        self.title = self.enterContext(mock.patch.object(source_intake, "_title", return_value="Fetched Title - YouTube"))
        self.ids = seed_learning(self.connection)
        self.connection.commit()

    def test_add_book_files_a_book_row_with_the_typed_title(self):
        status, body = self.run_("learning.add", view="books", url="https://press.example.test/new", title="A New Book")
        self.assertEqual((status, body["exit"], body["label"]), (200, 0, "Add"), body)
        [(kind, title, fields, _)] = self.added
        self.assertEqual((kind, title, fields[:2]),
                         ("sdw.learning", "A New Book", [(False, "content-type=book"), (False, "url=https://press.example.test/new")]))
        self.assertEqual(self.title.call_count, 0, "a typed title fetched the page")

    def test_add_video_reads_the_pages_title_and_names_a_youtube_link_youtube(self):
        status, body = self.run_("learning.add", view="videos", url="https://youtu.be/abc", title="")
        self.assertEqual((status, body["exit"]), (200, 0), body)
        self.assertEqual((self.added[-1][1], self.added[-1][2][0]), ("Fetched Title", (False, "content-type=youtube")))
        self.run_("learning.add", view="videos", url="https://media.example.test/talk", title="A Talk")
        self.assertEqual(self.added[-1][2][0], (False, "content-type=video"))

    def test_add_refuses_a_bad_url_a_known_url_or_another_view(self):
        for ids, said in (({"view": "books", "url": "javascript:alert(1)", "title": ""}, "http or https URL"),
                          ({"view": "books", "url": "https://example.test/a b", "title": ""}, "no spaces"),
                          ({"view": "books", "url": "https://books.example.test/retro", "title": ""}, "already in Learning"),
                          ({"view": "courses", "url": "https://example.test", "title": ""}, "books or videos"),
                          ({"view": "books", "url": "https://example.test", "title": "a/b"}, "Name the"),
                          ({"view": "books", "url": "https://example.test"}, "takes title, url, view")):
            with self.subTest(ids=ids):
                status, _, body = self.post("/api/actions/run", {"action": "learning.add", **ids})
                self.assertEqual(status, 400, body)
                self.assertIn(said, body["error"])
        self.assertEqual(self.added, [])


if __name__ == "__main__":
    unittest.main()
