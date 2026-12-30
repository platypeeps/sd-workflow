"""The v2 page registry (sd:2418).

What this slice promises: each v2 page registers itself from its own module in
`sd_dashboard/v2/pages/` (its section, routes, HTML file and API routes),
and everything shared is built from that enumeration: `PAGES`, `SECTIONS`,
`/ui/sections.js` and the server's API dispatch with its session, query and
CSRF rules. This test names no page: it enumerates the registry.
"""

from __future__ import annotations

import json
import os
import pkgutil
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from sd_dashboard import v2
from support import with_built_ins  # type: ignore[import-not-found]
from test_workflow_actions import BrowserSession

HERE = Path(__file__).resolve().parents[1]
V2 = Path(v2.__file__).resolve().parent
SHELL_JS = (V2 / "static" / "shell.js").read_text(encoding="utf-8")
#: The rail's section names, from the design source's GROUPS in shell.js: the one place the rail's order lives.
GROUP_BLOCK = re.search(r"^  const GROUPS = \[\n(.*?)^  \];$", SHELL_JS, re.S | re.M).group(1)
#: The top entries that have a `g` key.
GROUPS = re.findall(r"\['([A-Za-z ]+)', '[a-z0-9-]+', '[a-z]'\]", GROUP_BLOCK)
#: Every entry (sd:15772): one may have no key, and a fourth field names the entry it sits under.
ENTRIES = re.findall(r"\['([A-Za-z ]+)', '[a-z0-9-]+', '[a-z]?'(?:, '[A-Za-z ]+')?\]", GROUP_BLOCK)
#: The pages without the shell's Read again (sd:5638), each with its reason.
AGAIN_ALLOWED = {
    "settings": "forms, not tables: a read again would drop a list typed and not saved",
}


def registry():
    from sd_dashboard.v2 import pages

    return pages


def api_paths(page):
    """Each API route's request path: its path, or the example its pattern carries."""
    return [entry.path or entry.example for entry in page.api]


def rail_map() -> dict:
    """What `/ui/sections.js` declares on a machine with no plugin, no realm and no order of its own (sd:15772)."""
    from sd_dashboard import forge
    from sd_dashboard.v2 import plugins

    return {"SHELL_PAGES": v2.SECTIONS, "SHELL_COUNTS": {"pages": {}}, "SHELL_REALMS": [], "SHELL_HERDR": v2.herdr(), "SHELL_PARTS": [], "SHELL_PLUGINS": [],
            "SHELL_VIEWS": {page.section: found for page in v2.CORE if (found := plugins.page_views(v2.HERE / page.html))},
            "SHELL_INSTALLED": [], "SHELL_AREAS": [{"id": "personal", "label": "Personal", "type": "personal"}], "SHELL_ORDER": {}, "SHELL_FIRST_RUN": False,
            "SHELL_PREVIEW": None,
            "SHELL_SAMPLE": False,
            # The feedback link: the new-issue page of this checkout's origin, or none where it has none.
            "SHELL_FEEDBACK": {"core": forge.feedback_url(str(HERE.parent)), "pages": {}}}


class Registers:
    """A page test's own registration check: its module registers the section, address and API paths the test names."""

    page = section = route = ""
    api: tuple[str, ...] = ()

    def test_the_page_registers_itself(self):
        found = {page.name: page for page in registry().PAGES}[self.page]
        self.assertEqual((found.section, found.routes[0], tuple(api_paths(found))), (self.section, self.route, self.api))
        self.assertEqual(v2.SECTIONS[self.section], self.route)


class TheRegistry(unittest.TestCase):
    def test_the_groups_are_read_from_the_shell(self):
        self.assertIn("Today", GROUPS)
        self.assertEqual(len(GROUPS), len(set(GROUPS)))
        # Every entry is read: as many names as the block has entries, each once, the keyed ones among them.
        self.assertEqual(len(ENTRIES), len(re.findall(r"\['[A-Za-z ]+', '[a-z0-9-]+', '", GROUP_BLOCK)))
        self.assertEqual(len(ENTRIES), len(set(ENTRIES)))
        self.assertLess(set(GROUPS), set(ENTRIES))
        for name in ("Files", "Learning", "Jobs", "Machines"):
            self.assertIn(name, ENTRIES)

    def test_each_page_module_registers_one_page(self):
        pages = registry()
        modules = sorted(name for _, name, _ in pkgutil.iter_modules(pages.__path__))
        self.assertEqual(sorted(page.name for page in pages.PAGES), modules)
        self.assertTrue(modules)

    def test_a_page_module_without_a_page_fails_the_enumeration(self):
        pages = registry()
        with tempfile.TemporaryDirectory() as directory:
            package = Path(directory) / "example_pages"
            package.mkdir()
            (package / "__init__.py").write_text("")
            (package / "lost.py").write_text("NOT_A_PAGE = 1\n")
            sys.path.insert(0, directory)
            try:
                with self.assertRaisesRegex(ImportError, "lost"):
                    pages.collect([str(package)], "example_pages")
            finally:
                sys.path.remove(directory)

    def test_no_route_section_or_api_path_is_claimed_twice(self):
        pages = registry().PAGES
        routes = [route for page in pages for route in page.routes]
        self.assertEqual(len(routes), len(set(routes)), routes)
        sections = [page.section for page in pages]
        self.assertEqual(len(sections), len(set(sections)), sections)
        paths = [path for page in pages for path in api_paths(page)]
        self.assertEqual(len(paths), len(set(paths)), paths)

    def test_every_section_is_a_rail_section(self):
        for page in registry().PAGES:
            if page.section == "Places":
                # sd:5663, sd:15772: the place page is the Areas group's Personal entry, which shell.js adds with its address;
                # a realm with a plugin page is that page's entry instead.
                self.assertIn("const AREA_ITEMS = PAGES.Personal || plugin.has('Personal') ? [] : [['Personal', 'user', '']];", SHELL_JS)
                self.assertIn("if (AREA_ITEMS.length) PAGES.Personal = '/places?realm=personal';", SHELL_JS)
                self.assertIn("GROUPS.splice(GROUPS.findIndex(([g]) => g === 'Fleet'), 0, ['Areas', AREA_ITEMS]);", SHELL_JS)
                continue
            self.assertIn(page.section, ENTRIES, f"{page.name} names {page.section!r}, which GROUPS in shell.js does not hold")

    def test_every_html_file_exists_and_each_route_serves_it(self):
        for page in registry().PAGES:
            self.assertTrue((V2 / page.html).is_file(), page.html)
            for route in page.routes:
                self.assertEqual(v2.PAGES[route], page.html)
        self.assertEqual(set(v2.PAGES), {route for page in registry().PAGES for route in page.routes})

    def test_every_page_has_its_page_document(self):
        """sd:3527 (review 2026-10-12): Queue, Management, Review and Settings shipped with no `docs/pages/<page>.md`."""
        missing = sorted(page.html for page in registry().PAGES
                         if not (HERE / "docs" / "pages" / page.html.replace(".html", ".md")).is_file())
        self.assertEqual(missing, [], "add docs/pages/<page>.md: the README promises one file per page")

    def test_a_pattern_route_carries_an_example_it_matches(self):
        for page in registry().PAGES:
            for entry in page.api:
                self.assertEqual(bool(entry.path), not entry.pattern, (page.name, entry))
                self.assertEqual(bool(entry.read), not entry.write, (page.name, entry))
                if entry.pattern:
                    self.assertRegex(entry.example, f"^(?:{entry.pattern})$", (page.name, entry))
                found = v2.api(entry.path or entry.example) if entry.read else v2.action(entry.path or entry.example)
                self.assertIs(found[1] if entry.read else found, entry)

    def test_the_maps_and_sections_js_come_from_the_registry(self):
        pages = registry().PAGES
        self.assertEqual(v2.SECTIONS, {page.section: page.routes[0] for page in pages})
        body = v2.sections().decode()
        declared = dict(re.findall(r"^window\.(SHELL_\w+) = (.*);$", body, re.M))
        self.assertEqual({key: json.loads(value) for key, value in declared.items()}, rail_map())

    def test_sections_js_carries_the_operators_order_and_the_first_run(self):
        """sd:15772: SHELL_ORDER is the dashboard.rail_order row, by group, and SHELL_FIRST_RUN says the machine has no
        repository yet, so Today leads with Get started."""
        order = {"Work": ["Tickets", "Tasks"], "Activity": ["Reports"]}
        body = v2.sections(order=order, first=True).decode()
        self.assertIn(f"window.SHELL_ORDER = {json.dumps(order)};", body)
        self.assertIn("window.SHELL_FIRST_RUN = true;", body)
        self.assertIn("window.SHELL_FIRST_RUN = false;", v2.sections(first=False).decode())

    def test_the_order_rows_lines_read_as_group_then_entries_and_a_bad_line_is_a_problem(self):
        found, problems = v2.parse_rail_order("order|Work| Tickets ,Tasks,,\n\n# a note\norder|Files|Studio\norder|Work|Queue\n")
        self.assertEqual((found, problems), ({"Work": ["Queue"], "Files": ["Studio"]}, []), "a group named twice keeps its last line")
        found, problems = v2.parse_rail_order("order|Work\nsort|Work|Tasks\norder||Tasks\norder|Work|\norder|Now|Today\n")
        self.assertEqual(found, {"Now": ["Today"]})
        self.assertEqual(problems, ["line 1: not order|<group>|<entry>, <entry>: order|Work", "line 2: not order|<group>|<entry>, <entry>: sort|Work|Tasks",
                                    "line 3: not order|<group>|<entry>, <entry>: order||Tasks", "line 4: not order|<group>|<entry>, <entry>: order|Work|"])
        self.assertEqual(v2.parse_rail_order(""), ({}, []))

    def test_the_area_pick_names_personal_then_each_area_page_by_name(self):
        """sd:15772: SHELL_AREAS is each dashboard's Area pick: Personal, the framework's own, then each plugin page that
        stands for a realm (pages.Area `realm`), by the page's name, each with its type (sd:16132). A realm an area page stands for goes by that name."""
        from types import SimpleNamespace
        from unittest import mock

        from sd_dashboard.v2.pages import Area

        def page(section, route, area):
            return SimpleNamespace(section=section, routes=(route,), html="/nonexistent/page.html", area=area)

        more = [page("Writing", "/sdw", Area(icon="pen-line", realm="sdw", type="work")), page("3D-Printing", "/print", Area(icon="box", key="p", realm="print")),
                page("Board", "/bd", Area(icon="package", group="Work")), page("Plain", "/pl", None)]
        with mock.patch.object(v2.registry, "PAGES", [*v2.registry.PAGES[:len(v2.CORE)], *more]):
            body = v2.sections(realms=[{"id": "print", "label": "print"}, {"id": "home", "label": "Home", "place": "house"}]).decode()
        declared = {key: json.loads(value) for key, value in re.findall(r"^window\.(SHELL_\w+) = (.*);$", body, re.M)}
        self.assertEqual(declared["SHELL_AREAS"], [{"id": "personal", "label": "Personal", "type": "personal"}, {"id": "print", "label": "3D-Printing", "type": "personal"},
                                                   {"id": "sdw", "label": "Writing", "type": "work"}])
        self.assertEqual(declared["SHELL_REALMS"], [{"id": "print", "label": "3D-Printing", "place": None}, {"id": "home", "label": "Home", "place": "house"}])
        self.assertEqual(declared["SHELL_PLUGINS"], [
            {"label": "Writing", "route": "/sdw", "views": [], "area": {"icon": "pen-line", "key": "", "realm": "sdw", "type": "work", "group": "", "under": "", "after": "", "before": ""}},
            {"label": "3D-Printing", "route": "/print", "views": [], "area": {"icon": "box", "key": "p", "realm": "print", "type": "", "group": "", "under": "", "after": "", "before": ""}},
            {"label": "Board", "route": "/bd", "views": [], "area": {"icon": "package", "key": "", "realm": "", "type": "", "group": "Work", "under": "", "after": "", "before": ""}},
            {"label": "Plain", "route": "/pl", "views": []}])

    def test_sections_js_names_the_views_of_every_page_a_core_one_too(self):
        """sd:15969: the rail lists an entry's own views on the pages under it, where the entry's script does not run. They are
        read from the document and the scripts it loads; a view whose panel is on another page is that page's."""
        with_built_ins(self, "issues")
        declared = {key: json.loads(value) for key, value in re.findall(r"^window\.(SHELL_\w+) = (.*);$", v2.sections().decode(), re.M)}
        named = {section: {v["id"]: v["label"] for v in found} for section, found in declared["SHELL_VIEWS"].items()}
        self.assertEqual(named["Today"], {"needs": "Needs you", "queue": "Queue", "digest": "Since yesterday", "timeline": "Timeline"})
        self.assertEqual(named["Tickets"], {"issues": "Your tickets", "intake": "Ticket Intake"}, "github.js's own views have no panel on this page")
        for page in registry().PAGES:
            html = (V2 / page.html).read_text(encoding="utf-8")
            for id_ in named.get(page.section, {}):
                with self.subTest(page=page.section, view=id_):
                    self.assertIn(f'id="view-{id_}"', html)

    def test_a_pin_is_todays_view_unless_its_folder_is_a_plugin_pages(self):
        """sd:15772: a pin of a document root named as a plugin page's route is that page's view, not Today's. sd:15969:
        the server says so once, for Today and for the rail of the pages under it."""
        from types import SimpleNamespace
        from unittest import mock

        pins = [{"id": "pin-board", "label": "Board", "href": "/documents/bd/board.html"}, {"id": "pin-mine", "label": "Mine", "href": "/documents/mine/a.html"}]
        page = SimpleNamespace(section="Boards", routes=("/bd",), html="/nonexistent/page.html", area=None)
        with mock.patch.object(v2.registry, "PAGES", [*v2.CORE, page]):
            body = v2.sections(pins=pins).decode()
        declared = {key: json.loads(value) for key, value in re.findall(r"^window\.(\w+) = (.*);$", body, re.M)}
        self.assertEqual(declared["TODAY_PINS"], pins, "the plugin's page reads its own pin here (sd:16092)")
        self.assertEqual([v["label"] for v in declared["SHELL_VIEWS"]["Today"]][-1], "Mine")
        self.assertNotIn("Board", [v["label"] for v in declared["SHELL_VIEWS"]["Today"]])

    def test_sections_js_says_when_herdr_is_missing(self):
        """sd:11306: a checkout with no local-herdr/herdr.sh turns the herdr commands off with that reason."""
        from unittest import mock

        from sd_dashboard import fix_session

        with_built_ins(self)  # the herdr commands go with Sessions (sd:16358)
        with tempfile.TemporaryDirectory() as root:
            with mock.patch.object(fix_session, "HERDR", Path(root) / "local-herdr" / "herdr.sh"):
                self.assertEqual(v2.herdr(), "herdr not installed: local-herdr/herdr.sh is missing")
            script = Path(root) / "herdr.sh"
            script.write_text("#!/bin/sh\n")
            script.chmod(0o755)
            with mock.patch.object(fix_session, "HERDR", script):
                self.assertEqual(v2.herdr(), "")

    def test_every_page_declares_read_again_or_says_why_not(self):
        """sd:5638: every page's tables read again from one head button, the shell's (again:start in shell.js)."""
        missing, declared, twice = [], set(), []
        for page in registry().PAGES:
            html = (V2 / page.html).read_text(encoding="utf-8")
            scripts = re.findall(r'<script src="/ui/([\w-]+\.js)"></script>', html)
            if any(re.search(r"(?m)^\s*window\.PAGE_AGAIN = \{", (V2 / "static" / s).read_text(encoding="utf-8"))
                   for s in scripts if s != "shell.js" and (V2 / "static" / s).is_file()):  # sections.js is served, not a file
                declared.add(page.name)
            elif page.name not in AGAIN_ALLOWED:
                missing.append(page.name)
            if 'id="reload"' in html:
                twice.append(page.name)
        self.assertEqual(missing, [], "set window.PAGE_AGAIN = { title, run } in the page's script, or name it in AGAIN_ALLOWED")
        self.assertEqual(twice, [], "the rail's whole-page reload is #reload: a page button with that id is a second one")
        self.assertEqual(declared & set(AGAIN_ALLOWED), set(), "a page in AGAIN_ALLOWED declares PAGE_AGAIN: drop its entry")
        self.assertLessEqual(set(AGAIN_ALLOWED), {page.name for page in registry().PAGES}, "an AGAIN_ALLOWED entry names no page")

    def test_no_page_draws_its_own_read_again(self):
        """sd:5750: every Read again is the shell's (again:start), one label and icon; Home drew its own (#refresh)."""
        drawn = []
        for page in registry().PAGES:
            html = (V2 / page.html).read_text(encoding="utf-8")
            scripts = [s for s in re.findall(r'<script src="/ui/([\w-]+\.js)"></script>', html)
                       if s != "shell.js" and (V2 / "static" / s).is_file()]
            for name, text in [(page.html, html)] + [(s, (V2 / "static" / s).read_text(encoding="utf-8")) for s in scripts]:
                if re.search(r"<button\b(?:(?!</button>).)*Read again", text, re.S):
                    drawn.append(f"{page.name}: {name}")
        self.assertEqual(drawn, [], "set window.PAGE_AGAIN and let the shell draw the button")

    def test_each_page_names_its_item(self):
        for page in registry().PAGES:
            self.assertRegex(page.item, r"^sd:[1-9][0-9]*$", page.name)

    def test_dashboard_sh_pages_prints_every_section_from_the_registry(self):
        result = subprocess.run(["sh", str(HERE / "dashboard.sh"), "pages"], capture_output=True, text=True, timeout=60,
                                env={**os.environ, "PYTHONPATH": str(HERE)}, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = result.stdout.splitlines()
        for page in registry().PAGES:
            self.assertTrue(any(line.split("\t")[:3] == [page.section, page.routes[0], "new"] for line in lines), page.section)


class TheRoutes(BrowserSession):
    def test_every_api_route_refuses_a_request_without_a_session(self):
        for page in registry().PAGES:
            for entry in page.api:
                path = entry.path or entry.example
                if entry.read:
                    status, _, body = self.request(path)
                    self.assertEqual(status, 403, path)
                    self.assertEqual(json.loads(body), {"error": f"Reload the page to read {page.section}: its session ended, as it does after an hour or when the dashboard restarts."}, path)

    def test_every_api_route_that_takes_no_query_refuses_one(self):
        for page in registry().PAGES:
            for entry in page.api:
                if entry.read and not entry.query:
                    path = (entry.path or entry.example) + "?example=1"
                    status, _, body = self.request(path, headers={"Cookie": self.cookie})
                    self.assertEqual(status, 400, path)
                    self.assertEqual(json.loads(body), {"error": f"{page.section} does not accept query parameters."}, path)

    def test_every_write_refuses_a_request_without_its_csrf_token(self):
        for page in registry().PAGES:
            for entry in page.api:
                if entry.write:
                    status, _, body = self.post(entry.path or entry.example, {}, **{"X-SD-CSRF": ""})
                    self.assertEqual(status, 403, entry)
                    self.assertIn("Open the dashboard again before saving", body["error"])

    def test_every_page_route_serves_its_page(self):
        for page in registry().PAGES:
            for route in page.routes:
                # A browser's navigation asks for HTML first: the server answers any other client's /health with its JSON check (sd:11304).
                status, _, body = self.request(route, headers={"Accept": "text/html,*/*;q=0.8"})
                self.assertEqual(status, 200, route)
                self.assertIn(" · system</title>", body, route)

    #: sd:15977 (operator 2026-12-26): no redirect. The pages behind these are views of Jobs, Machines and Metrics.
    GONE = ("/health", "/management", "/reports", "/briefs/cadence")

    def test_a_removed_address_answers_404_to_a_browser(self):
        for route in self.GONE:
            self.assertEqual(self.request(route, headers={"Accept": "text/html,*/*;q=0.8"})[0], 404, route)

    def test_no_file_of_the_pack_links_to_a_removed_address(self):
        """An address in quotes, in a Markdown link or behind a host, with or without a query or a view. /health alone stays the
        service's own JSON check, which the runtime and the scripts read; no file opens it as a page."""
        gone = "|".join(route[1:] for route in self.GONE)
        link = re.compile(rf"""(?:["'`(=]|:\d{{2,5}}|example\.test)/({gone})(?=[?#"'`)\s])""")
        found = []
        for name in subprocess.run(["git", "-C", str(HERE.parent), "ls-files", "-z", "--deduplicate"], capture_output=True, text=True, check=True).stdout.split("\0"):
            path = HERE.parent / name
            if not name or name.startswith("docs/work/") or "/tests/" in f"/{name}" or path.suffix not in {".py", ".js", ".html", ".md", ".sh", ".json", ""} or not path.is_file():
                continue
            for number, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                found += [f"{name}:{number}: {line.strip()[:160]}" for match in link.finditer(line)
                          if match[1] != "health" or line[match.end():match.end() + 1] in "?#"]
                # sd:15977: Topics left Briefs for /briefs/topics.
                found += [f"{name}:{number}: {line.strip()[:160]}"] if "#view=topics" in line else []
        self.assertEqual(found, [])



class ScriptViews(unittest.TestCase):
    def test_a_list_over_several_lines_is_read_and_ends_at_its_own_bracket(self):
        """A plugin may write one entry per line, with a comma after the last. No later list of the script joins it."""
        with tempfile.TemporaryDirectory() as folder:
            script = Path(folder) / "page.js"
            script.write_text('window.PAGE_VIEWS = [\n  { id: "list", label: "List" },\n  { id: "map", label: "Map" }, // last\n];\n'
                              "const OTHER = [{ id: 'other', label: 'Other' }];\n", encoding="utf-8")
            self.assertEqual(v2.plugins._script_views(*v2.plugins._stamp(script)), (("list", "List"), ("map", "Map")))

    def test_a_list_that_ends_with_computed_entries_keeps_its_literal_ones(self):
        """Settings ends its list with one view per plugin; the literal ones before them still name the page's views."""
        self.assertEqual([view["label"] for view in v2.plugins.page_views(V2 / "settings.html")], ["General", "Plugins", "Sidebar"])


if __name__ == "__main__":
    unittest.main()
