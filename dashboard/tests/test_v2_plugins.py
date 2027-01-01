"""Plugin pages (sd:12087): the dashboard builds a plugin's pages and routes from its manifest's `dashboard.pages`.

Three fixture plugins are registered through the real `bin/sd` in a temporary config: `ex` serves `/ex` and
`/api/ex/x` and one static file; `bad`'s module raises on import; `hoa`'s route collides with the core HOA page. The
dashboard serves `ex`, skips the other two, and Health names each with its reason.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sd_dashboard import (
    command_journal,
    health_screen,
    pack_library,
    places,
    server,
    v2,
)
from sd_dashboard.v2 import plugins
from support import built_ins_off  # type: ignore[import-not-found]
from test_workflow_actions import BrowserSession  # type: ignore[import-not-found]

PAGE = '''from sd_dashboard.v2.pages import Api, Page


def _x(read):
    return {{"hello": "{prefix}"}}


PAGE = Page(section="{section}", routes=("{route}",), html="{prefix}.html", item="sd:12087",
            api=(Api("/api/{prefix}/x", _x),), more=(("/{prefix}/[0-9]+", "{more}"),))
'''

#: A second page of the `ex` fixture plugin, with an `area` (sd:15772).
AREA = '''from sd_dashboard.v2.pages import Area, Page

PAGE = Page(section="Example Area", routes=("/ex/area",), html="ex.html", item="sd:15772", area={area})
'''


class TheKinds(unittest.TestCase):
    def test_install_names_the_plugin_that_declares_each_kind(self):
        """sd:15863: `places.own_area` asks which plugin declares a kind. A repository's plugins share one checkout,
        so the checkout `places.PLUGIN_KINDS` holds cannot say; the first plugin to declare a kind keeps it, as there."""
        from sd_dashboard import places

        self.addCleanup(plugins.install, [])
        plugins.install([{"prefix": "pond", "root": "/nowhere/pond", "kinds": ["pond", 3]},
                         {"prefix": "reef", "root": "/nowhere/reef", "kinds": ["pond", "reef"]},
                         {"prefix": "bare", "root": "/nowhere/bare"}])
        self.assertEqual(places.KIND_PLUGINS, {"pond": "pond", "reef": "reef"})
        plugins.install([])
        self.assertEqual(places.KIND_PLUGINS, {})


class ThePluginPages(BrowserSession):
    def setUp(self):
        super().setUp()
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(mock.patch.dict(os.environ, {"HOME": str(self.tmp / "home"),
                                                       "XDG_CONFIG_HOME": str(self.tmp / "config")}))
        built_ins_off()
        for prefix, section, route, body in (("ex", "Example", "/ex", None), ("bad", "Bad", "/bad", "raise RuntimeError('boom')\n"),
                                             ("help", "Plugin Help", "/help", None)):
            self.register(prefix, section, route, body)
        self.addCleanup(plugins.install, [])
        plugins.install()

    def register(self, prefix, section, route, body=None):
        """A fixture plugin `prefix` serving `route`, registered through the real `sd plugin add`."""
        root = self.tmp / prefix
        (root / "pages" / "static").mkdir(parents=True)
        (root / "sd-plugin.json").write_text(json.dumps({"prefix": prefix, "interface": 2, "dashboard": {"pages": "pages"}}), encoding="utf-8")
        (root / "pages" / f"{prefix}.py").write_text(body or PAGE.format(prefix=prefix, section=section, route=route, more=f"{prefix}.html"),
                                                     encoding="utf-8")
        (root / "pages" / f"{prefix}.html").write_text(f"<!doctype html><title>{prefix}</title><script src=\"/ui/{prefix}/{prefix}.js\"></script>",
                                                       encoding="utf-8")
        (root / "pages" / "static" / f"{prefix}.js").write_text(f"window.{prefix} = 1;\n", encoding="utf-8")
        added = subprocess.run([str(pack_library().parent / "bin" / "sd"), "plugin", "add", str(root)],
                               capture_output=True, text=True)
        self.assertEqual(added.returncode, 0, added.stderr)

    def test_an_eight_letter_prefix_serves_its_page(self):
        """sd:15114: the research plugin keeps `/research`; an eight-letter prefix loads, as `sd plugin add` takes it."""
        self.register("examples", "Examples", "/examples")
        plugins.install()
        self.assertNotIn("examples", [p["prefix"] for p in plugins.SKIPPED])
        status, _, body = self.request("/api/examples/x", headers={"Cookie": self.cookie})
        self.assertEqual((status, json.loads(body)), (200, {"hello": "examples"}))

    def test_a_plugin_page_and_its_api_serve_from_its_manifest(self):
        status, _, body = self.request("/ex", headers={"Cookie": self.cookie})
        self.assertEqual(status, 200)
        self.assertIn("<title>ex</title>", body)
        self.assertIn('/ui/ex/ex.js?v=', body, "its static file is linked with its digest")
        status, _, body = self.request("/api/ex/x", headers={"Cookie": self.cookie})
        self.assertEqual((status, json.loads(body)), (200, {"hello": "ex"}))
        status, _, body = self.request("/ui/ex/ex.js")
        self.assertEqual((status, body), (200, "window.ex = 1;\n"))
        self.assertEqual(v2.SECTIONS["Example"], "/ex")

    def test_a_plugin_read_answers_in_process_without_a_session(self):
        """sd:14782: `/api/<plugin>` refuses without a browser session; `plugins.read` runs the page's read itself."""
        self.assertEqual(self.request("/api/ex/x")[0], 403, "the server still wants a session")
        self.assertEqual(plugins.read(self.connection, "/api/ex/x", now="2026-09-06T12:00:00Z"), (200, {"hello": "ex"}))
        for target, why in (("/api/ex/x?a=1", "Example does not accept query parameters"),
                            ("/api/now", "no plugin page reads /api/now"),
                            ("/api/tasks", "no plugin page reads /api/tasks"),
                            ("/api/bad/x", "no plugin page reads /api/bad/x: a page module did not import"),
                            ("/ex", "is not an /api/ path"), ("//example.test/api/ex/x", "is not an /api/ path"),
                            ("/api/ex/x#top", "is not an /api/ path")):
            with self.subTest(target), self.assertRaisesRegex(ValueError, re.escape(why)):
                plugins.read(self.connection, target, now="2026-09-06T12:00:00Z")

    def test_sd_plugin_api_prints_a_plugin_read_as_json(self):
        """sd:14782: the CLI path a session uses, against the plugins `sd plugin add` registered here."""
        import sd_db

        sd_db.initialise(home=Path(os.environ["HOME"]))
        sd = pack_library().parent / "bin" / "sd"
        done = subprocess.run([sys.executable, str(sd), "plugin", "api", "/api/ex/x"], capture_output=True, text=True,
                              timeout=60)
        self.assertEqual((done.returncode, json.loads(done.stdout or "null")), (0, {"hello": "ex"}), done.stderr)
        done = subprocess.run([sys.executable, str(sd), "plugin", "api", "/api/tasks"], capture_output=True, text=True,
                              timeout=60)
        self.assertEqual((done.returncode, done.stdout), (1, ""))
        self.assertIn("sd: no plugin page reads /api/tasks", done.stderr)

    def test_sections_js_names_each_plugin_page_for_the_rail_and_no_core_page(self):
        """sd:12383: the rail and the palette are built from shell.js's GROUPS, which had no plugin entry, so a plugin
        page was reachable by URL alone. `/ui/sections.js` names each plugin page as `SHELL_PLUGINS`."""
        status, _, body = self.request("/ui/sections.js", headers={"Cookie": self.cookie})
        self.assertEqual(status, 200)
        # sd:15772: each with the views its document declares, which Settings' Sidebar view lists to order.
        self.assertIn('window.SHELL_PLUGINS = [{"label": "Example", "route": "/ex", "views": []}];', body)
        plugins.install([])
        self.assertIn("window.SHELL_PLUGINS = [];", v2.sections().decode())

    def test_sections_js_names_each_registered_plugin_for_settings_a_skipped_one_too(self):
        """sd:15772: SHELL_INSTALLED is one entry per registered plugin, `{id, label}`, each a view of Settings. The label
        is the manifest's `name`, else its one page's name, else its prefix; a skipped plugin is listed, as its view says
        why it does not serve. They read by label."""
        status, _, body = self.request("/ui/sections.js", headers={"Cookie": self.cookie})
        self.assertEqual(status, 200)
        self.assertIn('window.SHELL_INSTALLED = [{"id": "bad", "label": "bad"}, {"id": "ex", "label": "Example"}, {"id": "help", "label": "help"}];', body)
        root = self.tmp / "named"
        self.register("named", "A Page", "/named")
        (root / "sd-plugin.json").write_text(json.dumps({"prefix": "named", "interface": 2, "name": "Demo Tools", "dashboard": {"pages": "pages"}}), encoding="utf-8")
        plugins.install()
        self.assertEqual(plugins.menu(), [{"id": "bad", "label": "bad"}, {"id": "named", "label": "Demo Tools"},
                                          {"id": "ex", "label": "Example"}, {"id": "help", "label": "help"}])
        plugins.install([])
        self.assertEqual(plugins.menu(), [])
        self.assertIn("window.SHELL_INSTALLED = [];", v2.sections().decode())

    def test_sections_js_names_the_new_issue_page_of_each_plugin_pages_own_repository(self):
        """Operator 2026-12-24: the rail's Feedback link opens an issue where the page's code lives. SHELL_FEEDBACK names
        the core's repository and, by page, each plugin's whose checkout has an origin on a forge the dashboard knows."""
        from sd_dashboard import forge

        root = Path(plugins.LOADED[0]["root"])
        for args in (("init", "-q"), ("config", "remote.origin.url", "git@github.com:example/ex-plugin.git")):
            subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)
        self.addCleanup(forge.feedback_url.cache_clear)
        forge.feedback_url.cache_clear()
        declared = dict(re.findall(r"^window\.(SHELL_\w+) = (.*);$", v2.sections().decode(), re.M))
        pages = json.loads(declared["SHELL_FEEDBACK"])["pages"]
        self.assertEqual(pages, {"Example": "https://github.com/example/ex-plugin/issues/new?body=Dashboard%20page%3A%20__PAGE__%0A%0A"
                                            "What%20happened%3A%0A%0AWhat%20I%20expected%3A%0A"})
        # An origin on no forge the table names, and a folder with no origin, have no link.
        subprocess.run(["git", "-C", str(root), "config", "remote.origin.url", "https://git.example.test/example/ex-plugin.git"], check=True, capture_output=True)
        forge.feedback_url.cache_clear()
        declared = dict(re.findall(r"^window\.(SHELL_\w+) = (.*);$", v2.sections().decode(), re.M))
        self.assertEqual(json.loads(declared["SHELL_FEEDBACK"])["pages"], {})

    def test_a_plugin_with_two_pages_goes_by_its_area_pages_name_or_its_prefix(self):
        folder = Path(plugins.LOADED[0]["root"]) / "pages"
        (folder / "more.py").write_text(PAGE.format(prefix="ex", section="Example Two", route="/ex/two", more="ex.html")
                                        .replace('"/api/ex/x"', '"/api/ex/y"').replace('"/ex/[0-9]+"', '"/ex/two/[0-9]+"'), encoding="utf-8")
        plugins.install()
        self.assertEqual([p["why"] for p in plugins.SKIPPED if p["prefix"] == "ex"], [])
        self.assertIn({"id": "ex", "label": "ex"}, plugins.menu(), "two pages and no area: neither names the plugin")
        (folder / "more.py").write_text(AREA.format(area='Area(icon="box", key="x", realm="example")'), encoding="utf-8")
        plugins.install()
        self.assertEqual([p["why"] for p in plugins.SKIPPED if p["prefix"] == "ex"], [])
        self.assertIn({"id": "ex", "label": "Example Area"}, plugins.menu())

    def test_a_pages_area_goes_to_the_rail_whole_and_one_that_is_no_area_skips_the_plugin(self):
        """sd:15772: `Page.area` says where the page sits in the rail. It goes into the shell's markup, so its icon is an
        icon name, its key one letter or none and its realm a realm id, or the plugin does not serve."""
        folder = Path(plugins.LOADED[0]["root"]) / "pages"
        (folder / "more.py").write_text(AREA.format(area='Area(icon="box", key="x", realm="example", type="work", under="Files", after="Tasks")'), encoding="utf-8")
        plugins.install()
        declared = dict(re.findall(r"^window\.(SHELL_\w+) = (.*);$", v2.sections().decode(), re.M))
        self.assertEqual(json.loads(declared["SHELL_PLUGINS"]), [
            {"label": "Example", "route": "/ex", "views": []},
            {"label": "Example Area", "route": "/ex/area", "views": [],
             "area": {"icon": "box", "key": "x", "realm": "example", "type": "work", "group": "", "under": "Files", "after": "Tasks", "before": ""}}])
        self.assertEqual(json.loads(declared["SHELL_AREAS"]), [{"id": "personal", "label": "Personal", "type": "personal"}, {"id": "example", "label": "Example Area", "type": "work"}])
        for area in ('Area(icon="Box Icon")', 'Area(icon="box", key="xy")', 'Area(icon="box", key="X")', 'Area(icon="box", realm="My Realm")',
                     'Area(icon="")', '{"icon": "box"}', '"box"'):
            with self.subTest(area=area):
                (folder / "more.py").write_text(AREA.format(area=area), encoding="utf-8")
                plugins.install()
                self.assertEqual([p["why"] for p in plugins.SKIPPED if p["prefix"] == "ex"], ["its area takes an icon name, a one-letter key and a realm id"])
                self.assertIsNone(v2.page("/ex"), "the plugin is skipped whole")
                self.assertIn("window.SHELL_PLUGINS = [];", v2.sections().decode())

    def test_a_plugins_area_setting_places_its_page_for_a_request_with_a_session(self):
        """sd:16137: a page that declares no `Area` sits under the area `sd config set ex.area` names; an unknown one
        leaves it under Plugins with the reason. The setting is the operator's own, so no session means no place."""
        self.register("acme", "Acme", "/acme", AREA.format(area='Area(icon="map", realm="acme")').replace("Example Area", "Acme")
                      .replace("/ex/area", "/acme").replace("ex.html", "acme.html"))
        manifest = self.tmp / "ex" / "sd-plugin.json"
        manifest.write_text(json.dumps({"prefix": "ex", "interface": 2, "dashboard": {"pages": "pages"},
                                        "config": {"area": {"description": "The area the page sits under"},
                                                   "repos": {"description": "The area's checkouts"}}}), encoding="utf-8")
        plugins.install()
        self.assertEqual({p["prefix"]: (p["area_key"], p["repos_key"]) for p in plugins.LOADED if p["prefix"] in ("ex", "acme")},
                         {"ex": (True, True), "acme": (False, False)})
        self.assertEqual([p["why"] for p in plugins.SKIPPED if p["prefix"] in ("ex", "acme")], [])

        def listed(headers):
            places._AREA_KEYS["at"] = float("-inf")
            body = self.request("/ui/sections.js", headers=headers)[2]
            return next(row for row in json.loads(re.search(r"window\.SHELL_PLUGINS = (.*?);\n", body).group(1)) if row["label"] == "Example")

        plain, signed = {"label": "Example", "route": "/ex", "views": []}, {"Cookie": self.cookie}
        self.assertEqual(listed(signed), plain)
        for value, more in (("acme", {"area": {"icon": "package", "key": "", "realm": "", "group": "", "under": "Acme", "after": "", "before": "", "type": ""}}),
                            ("personal", {"area": {"icon": "package", "key": "", "realm": "", "group": "", "under": "Personal", "after": "", "before": "", "type": ""}}),
                            ("nowhere", {"unplaced": "ex.area names nowhere, which is no area here. The areas are: acme, personal."})):
            with self.subTest(value=value):
                done = subprocess.run([str(pack_library().parent / "bin" / "sd"), "config", "set", "ex.area", value], capture_output=True, text=True)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertEqual(listed(signed), {**plain, **more})
                self.assertEqual(listed({}), plain)

    def test_a_page_whose_area_type_is_not_work_or_personal_or_names_no_area_skips_the_plugin(self):
        """sd:16132: a misspelt type read as personal, and one on a page that stands for no area was read by nothing."""
        folder = Path(plugins.LOADED[0]["root"]) / "pages"
        for area in ('Area(icon="box", realm="example", type="Work")', 'Area(icon="box", realm="example", type=["work"])',
                     'Area(icon="box", realm="example", type=None)', 'Area(icon="box", type="work")'):
            with self.subTest(area=area):
                (folder / "more.py").write_text(AREA.format(area=area), encoding="utf-8")
                plugins.install()
                self.assertEqual([p["why"] for p in plugins.SKIPPED if p["prefix"] == "ex"],
                                 ["its area's type is work or personal, on a page that names a realm"])
                self.assertIsNone(v2.page("/ex"), "the plugin is skipped whole")

    def test_a_page_that_claims_personal_or_all_as_its_area_skips_the_plugin(self):
        """sd:15785: Personal is every row no area claims and `all` is the Area select's every area, so a plugin page
        that took either emptied Personal's own rows. `hoa` and `home` stay a plugin's to take."""
        folder = Path(plugins.LOADED[0]["root"]) / "pages"
        for realm in ("personal", "all"):
            with self.subTest(realm=realm):
                (folder / "more.py").write_text(AREA.format(area=f'Area(icon="box", realm="{realm}")'), encoding="utf-8")
                plugins.install()
                self.assertEqual([p["why"] for p in plugins.SKIPPED if p["prefix"] == "ex"], [f"its area claims the realm {realm}, which is the core's"])
                self.assertIsNone(v2.page("/ex"), "the plugin is skipped whole")
        for realm in ("hoa", "home"):
            with self.subTest(realm=realm):
                (folder / "more.py").write_text(AREA.format(area=f'Area(icon="box", realm="{realm}")'), encoding="utf-8")
                plugins.install()
                self.assertEqual([p["why"] for p in plugins.SKIPPED if p["prefix"] == "ex"], [])

    def test_the_views_a_plugin_page_declares_are_read_from_its_document_and_its_own_scripts_by_name(self):
        """sd:15772: Settings' Sidebar view orders a plugin dashboard's views, so /ui/sections.js names them: the
        `data-place-view` blocks of its document, then its own scripts' literal `window.PAGE_VIEWS`."""
        folder = Path(plugins.LOADED[0]["root"]) / "pages"
        (folder / "ex.html").write_text('<!doctype html><title>ex</title><section data-place-view="overview" hidden data-label="Overview"></section>'
                                        '<script src="/ui/shell.js"></script><script src="/ui/other/lib.js"></script>'
                                        '<script src="/ui/ex/ex.js?v=2"></script><script src="/ui/ex/gone.js"></script>', encoding="utf-8")
        (folder / "static" / "ex.js").write_text("window.PAGE_VIEWS = [{ id: 'z', label: 'Zones' }, { id: 'a', label: \"alarms\", key: 'l' },\n"
                                                 "  { id: 'b', label: 'Boards' }];\nconst other = [{ label: 'Not a view' }];\n", encoding="utf-8")
        self.assertEqual(plugins.views(str(folder / "ex.html")), ["Overview", "alarms", "Boards", "Zones"])
        plugins.install()
        self.assertIn('window.SHELL_PLUGINS = [{"label": "Example", "route": "/ex", "views": ["Overview", "alarms", "Boards", "Zones"]}];', v2.sections().decode())
        # A list the script computes is not read (the shortcut the function names), and a document that does not read has none.
        (folder / "static" / "ex.js").write_text("window.PAGE_VIEWS = LISTS.map(l => ({ id: l, label: l }));\n", encoding="utf-8")
        self.assertEqual(plugins.views(str(folder / "ex.html")), ["Overview"])
        self.assertEqual(plugins.views(str(folder / "no-such.html")), [])

    def test_the_views_are_read_once_per_file_change_and_an_edit_is_still_seen(self):
        """sd:15862: /ui/sections.js is written for every page load and read each plugin page's document and scripts
        from disk each time. A file is read again only when its modification time or its size changed."""
        folder = Path(plugins.LOADED[0]["root"]) / "pages"
        script = folder / "static" / "ex.js"
        script.write_text("window.PAGE_VIEWS = [{ id: 'a', label: 'One' }];\n", encoding="utf-8")
        self.assertEqual(plugins.views(str(folder / "ex.html")), ["One"])
        with mock.patch.object(Path, "read_text", side_effect=AssertionError("a file was read again")), \
                mock.patch.object(Path, "read_bytes", side_effect=AssertionError("a file was read again")), \
                mock.patch.object(Path, "open", side_effect=AssertionError("a file was read again")):
            self.assertEqual(plugins.views(str(folder / "ex.html")), ["One"])
            self.assertIn('"views": ["One"]', v2.sections().decode())
        # An edit that changes the size is seen, and one of the same size by its later time.
        script.write_text("window.PAGE_VIEWS = [{ id: 'a', label: 'One' }, { id: 'b', label: 'Two' }];\n", encoding="utf-8")
        self.assertEqual(plugins.views(str(folder / "ex.html")), ["One", "Two"])
        at = script.stat().st_mtime_ns
        script.write_text("window.PAGE_VIEWS = [{ id: 'a', label: 'One' }, { id: 'b', label: 'Six' }];\n", encoding="utf-8")
        os.utime(script, ns=(at + 1_000_000_000, at + 1_000_000_000))
        self.assertEqual(plugins.views(str(folder / "ex.html")), ["One", "Six"])
        # The document too: a view it gains shows, and a script it no longer loads is no longer listed.
        (folder / "ex.html").write_text('<!doctype html><title>ex</title><section data-place-view="o" hidden data-label="Overview"></section>',
                                        encoding="utf-8")
        self.assertEqual(plugins.views(str(folder / "ex.html")), ["Overview"])
        script.unlink()
        (folder / "ex.html").unlink()
        self.assertEqual(plugins.views(str(folder / "ex.html")), [])

    def test_two_plugins_with_one_script_name_each_list_their_own_views(self):
        """sd:15772: `views` finds a script by its file name in the static folder beside the page that names it, so two
        plugins that both ship a `page.js` do not read each other's views."""
        self.register("two", "Second", "/two")
        folders = {prefix: self.tmp / prefix / "pages" for prefix in ("ex", "two")}
        for prefix, label in (("ex", "Example views"), ("two", "Second views")):
            (folders[prefix] / f"{prefix}.html").write_text(f'<!doctype html><title>{prefix}</title><script src="/ui/{prefix}/page.js"></script>',
                                                             encoding="utf-8")
            (folders[prefix] / "static" / "page.js").write_text(f"window.PAGE_VIEWS = [{{ id: 'a', label: '{label}' }}];\n", encoding="utf-8")
        self.assertEqual(plugins.views(str(folders["ex"] / "ex.html")), ["Example views"])
        self.assertEqual(plugins.views(str(folders["two"] / "two.html")), ["Second views"])
        plugins.install()
        listed = json.loads(re.search(r"window\.SHELL_PLUGINS = (.*?);\n", v2.sections().decode()).group(1))
        self.assertEqual({row["label"]: row["views"] for row in listed}, {"Example": ["Example views"], "Second": ["Second views"]})

    def test_a_script_under_another_plugin_s_address_is_looked_up_by_name_in_the_page_s_own_folder(self):
        """sd:15772, pinned as it stands: the prefix in a script's address is not read. A page that loads another plugin's
        script lists that plugin's views only by accident of a file of the same name in its own static folder, and none
        without one; it never opens the other plugin's folder. No plugin loads another's script, so nothing depends on
        either answer; a plugin that starts to must declare its views on its Page (the shortcut `views` names)."""
        self.register("two", "Second", "/two")
        folders = {prefix: self.tmp / prefix / "pages" for prefix in ("ex", "two")}
        (folders["two"] / "static" / "shared.js").write_text("window.PAGE_VIEWS = [{ id: 't', label: 'From two' }];\n", encoding="utf-8")
        (folders["ex"] / "ex.html").write_text('<!doctype html><title>ex</title><script src="/ui/two/shared.js"></script>', encoding="utf-8")
        self.assertEqual(plugins.views(str(folders["ex"] / "ex.html")), [], "the other plugin's folder was opened")
        (folders["ex"] / "static" / "shared.js").write_text("window.PAGE_VIEWS = [{ id: 'e', label: 'From ex' }];\n", encoding="utf-8")
        self.assertEqual(plugins.views(str(folders["ex"] / "ex.html")), ["From ex"])

    def test_only_a_script_directly_under_a_plugin_s_address_is_read_for_views(self):
        """A core script (`/ui/shell.js`), one in a subfolder and one from another site are not opened: the first has no
        plugin folder, and the other two are not files of the page's static folder by that name."""
        folder = Path(plugins.LOADED[0]["root"]) / "pages"
        (folder / "static" / "lib").mkdir()
        for name in ("shell.js", "lib/deep.js", "deep.js", "cdn.js"):
            (folder / "static" / name).write_text(f"window.PAGE_VIEWS = [{{ id: 'x', label: 'From {name}' }}];\n", encoding="utf-8")
        (folder / "ex.html").write_text('<!doctype html><title>ex</title><script src="/ui/shell.js"></script>'
                                        '<script src="/ui/ex/lib/deep.js"></script><script src="https://example.test/ui/x/cdn.js"></script>'
                                        '<section data-place-view="b" data-label="beta"></section><section data-place-view="a" hidden data-label="Alpha"></section>',
                                        encoding="utf-8")
        self.assertEqual(plugins.views(str(folder / "ex.html")), ["Alpha", "beta"])

    def test_a_static_name_with_a_space_or_non_ascii_serves_at_its_encoded_address(self):
        """sd:12382: the browser asks for `/ui/<name>` percent-encoded, and the lookup took it raw, so it 404ed."""
        folder = Path(plugins.LOADED[0]["root"]) / "pages" / "static"
        (folder / "a b\u00e9.js").write_text("window.spaced = 1;\n", encoding="utf-8")
        plugins.install()
        status, _, body = self.request("/ui/ex/a%20b%C3%A9.js")
        self.assertEqual((status, body), (200, "window.spaced = 1;\n"))
        status, _, _ = self.request("/ui/ex/a%20b%FF.js")
        self.assertEqual(status, 404, "bytes that are not UTF-8 name no file")

    def test_loading_a_plugin_writes_no_bytecode_into_its_checkout(self):
        """Lead review of build/sd-3014: importing a plugin page wrote `__pycache__` into its checkout, and
        `sd plugin update` then refused the untracked files, so a loaded plugin could not be updated."""
        folder = Path(plugins.LOADED[0]["root"]) / "pages"
        with mock.patch.object(sys, "dont_write_bytecode", False):
            plugins.install()
        self.assertEqual(sorted(p.name for p in folder.rglob("__pycache__")), [])

    def test_a_plugin_detail_route_reads_its_html_from_the_plugin_folder(self):
        status, _, body = self.request("/ex/7", headers={"Cookie": self.cookie})
        self.assertEqual(status, 200)
        self.assertIn("<title>ex</title>", body)

    def test_a_detail_route_whose_html_is_outside_the_folder_is_skipped(self):
        folder = Path(plugins.LOADED[0]["root"]) / "pages"
        (folder / "ex.py").write_text(PAGE.format(prefix="ex", section="Example", route="/ex", more="../../today.html"),
                                      encoding="utf-8")
        plugins.install()
        self.assertEqual([p["why"] for p in plugins.SKIPPED if p["prefix"] == "ex"],
                         [f"../../today.html is not a file inside {folder.resolve()}"])

    def test_a_retired_interface_skips_that_plugin_alone(self):
        """sd:15848: the pack moved past `old`'s interface; `ex` keeps serving, and a newer plugin's unknown key does not
        hide which side to update."""
        self.register("old", "Old", "/old")
        entries = plugins.listed()
        for entry in entries:
            if entry["prefix"] == "old":
                entry.update(interfaceError="written for interface 1", manifestError="key(s) outside the closed vocabulary")
        plugins.install(entries)
        self.assertEqual([p["why"] for p in plugins.SKIPPED if p["prefix"] == "old"], ["written for interface 1"])
        self.assertIsNone(v2.page("/old"))
        status, _, body = self.request("/api/ex/x", headers={"Cookie": self.cookie})
        self.assertEqual((status, json.loads(body)), (200, {"hello": "ex"}))

    def test_a_raising_module_and_a_core_route_are_skipped_and_named_on_health(self):
        skipped = {p["prefix"]: p["why"] for p in plugins.SKIPPED}
        self.assertEqual(sorted(skipped), ["bad", "help"])
        self.assertIn("a page module did not import: RuntimeError: boom", skipped["bad"])
        self.assertEqual(skipped["help"], "route /help collides with a core page")
        self.assertNotEqual(v2.page("/help"), None, "the core Help page keeps serving")
        self.assertNotIn("Plugin HOA", v2.SECTIONS)
        self.assertIsNone(v2.page("/bad"))
        heads, rows = health_screen._plugin_rows(plugins.LOADED, plugins.SKIPPED)
        self.assertEqual(heads, "ex at no commit")
        self.assertEqual([(r["id"], r["state"], r["detail"]) for r in rows],
                         [("plugin:bad", "warning", skipped["bad"]), ("plugin:help", "warning", skipped["help"])])

    def test_a_route_or_api_outside_the_prefix_is_skipped(self):
        folder = Path(plugins.LOADED[0]["root"]) / "pages"
        (folder / "ex.py").write_text(PAGE.format(prefix="ex", section="Example", route="/tasks", more="ex.html"), encoding="utf-8")
        plugins.install()
        self.assertEqual([p["why"] for p in plugins.SKIPPED if p["prefix"] == "ex"], ["route /tasks is outside /ex"])
        self.assertIsNone(v2.api("/api/ex/x"))

    def test_an_api_and_a_badge_read_at_the_prefixs_own_address_load_and_a_longer_name_does_not(self):
        """sd:16113: `/api/<prefix>` is the plugin's, as `/<prefix>` is its page; `/api/<prefix>x` is another's."""
        folder = Path(plugins.LOADED[0]["root"]) / "pages"
        source = PAGE.format(prefix="ex", section="Example", route="/ex", more="ex.html")
        (folder / "ex.py").write_text(source.replace('"/api/ex/x"', '"/api/ex"').replace("more=", 'count="/api/ex", more='), encoding="utf-8")
        plugins.install()
        self.assertEqual([p["why"] for p in plugins.SKIPPED if p["prefix"] == "ex"], [])
        status, _, body = self.request("/api/ex", headers={"Cookie": self.cookie})
        self.assertEqual((status, json.loads(body)), (200, {"hello": "ex"}))
        for old, new, why in (('"/api/ex/x"', '"/api/exx"', "API route /api/exx is outside /api/ex"),
                              ("more=", 'count="/api/exx", more=', "badge read /api/exx is outside /api/ex")):
            (folder / "ex.py").write_text(source.replace(old, new), encoding="utf-8")
            plugins.install()
            self.assertEqual([p["why"] for p in plugins.SKIPPED if p["prefix"] == "ex"], [why])

    def test_a_badge_read_outside_the_prefix_and_a_static_name_the_core_holds_are_skipped(self):
        """sd:15862: two refusals no test named. The rail runs a page's badge read for it, so one outside
        `/api/<prefix>/` ran a core read in the plugin's name; and a static file published under a core asset's name
        would serve in its place."""
        folder = Path(plugins.LOADED[0]["root"]) / "pages"
        source = PAGE.format(prefix="ex", section="Example", route="/ex", more="ex.html")
        (folder / "ex.py").write_text(source.replace("more=", 'count="/api/tasks", more='), encoding="utf-8")
        plugins.install()
        self.assertEqual([p["why"] for p in plugins.SKIPPED if p["prefix"] == "ex"], ["badge read /api/tasks is outside /api/ex"])
        self.assertIsNone(v2.page("/ex"), "the plugin is skipped whole")
        (folder / "ex.py").write_text(source.replace("more=", 'count="/api/ex/x", more='), encoding="utf-8")
        plugins.install()
        self.assertEqual([p["why"] for p in plugins.SKIPPED if p["prefix"] == "ex"], [])
        # `load` takes the core's published names: a plugin file whose name is one of them is not served over it.
        (folder / "ex.py").write_text(source, encoding="utf-8")
        entries = plugins.listed()
        core_assets = {name: kind for name, kind in v2.ASSETS.items() if name not in v2.PLUGIN_ASSETS}
        *_, skipped = plugins.load(entries, v2.CORE, v2.TYPES, {**core_assets, "ex/ex.js": "text/javascript; charset=utf-8"})
        self.assertEqual([p["why"] for p in skipped if p["prefix"] == "ex"], ["static file ex/ex.js collides with a core asset"])
        *_, skipped = plugins.load(entries, v2.CORE, v2.TYPES, core_assets)
        self.assertEqual([p["why"] for p in skipped if p["prefix"] == "ex"], [])

    def test_a_page_route_at_a_core_detail_address_and_a_branch_outside_the_prefix_are_skipped(self):
        """Outside review (sd:15862). A page route was checked against the core's exact routes alone, and `v2.page` asks
        exact routes first: `/items/7` took the core's item page. And a prefix was read off a pattern's text, so
        `/ex/ok|/zz/page` passed for `ex` and answered another plugin's address: each branch is held to the prefix."""
        self.register("items", "Stock", "/items")
        module = Path(self.tmp / "items" / "pages" / "items.py")
        mine = PAGE.format(prefix="items", section="Stock", route="/items", more="items.html").replace('"/items/[0-9]+"', '"/items/shelf/[0-9]+"')
        module.write_text(mine.replace('routes=("/items",)', 'routes=("/items", "/items/7")'), encoding="utf-8")
        plugins.install()
        with self.subTest(route="/items/7"):
            self.assertEqual([p["why"] for p in plugins.SKIPPED if p["prefix"] == "items"], ["route /items/7 collides with a core page"])
            self.assertIsNone(v2.page("/items"), "the plugin is skipped whole")
        module.write_text(mine, encoding="utf-8")
        folder = Path(plugins.LOADED[0]["root"]) / "pages"
        source = PAGE.format(prefix="ex", section="Example", route="/ex", more="ex.html")
        for old, new, why in (
                ('"/ex/[0-9]+"', '"/ex/[0-9]+|/zz/page"', "address /ex/[0-9]+|/zz/page is outside /ex/"),
                ('Api("/api/ex/x", _x)', 'Api(pattern="/api/ex/x|/api/zz/secret", example="/api/ex/x", read=_x)',
                 "API route /api/ex/x|/api/zz/secret is outside /api/ex"),
                ("more=", 'raw=(Api(pattern="/ex/ok|/zz/secret", example="/ex/ok", read=_x),), more=', "raw route /ex/ok|/zz/secret is outside /ex/"),
                ("more=", 'raw=(Api(pattern="/ex/ok|/item/[0-9]+", example="/ex/ok", read=_x),), more=', "raw route /ex/ok|/item/[0-9]+ is outside /ex/"),
                # Closing review (sd:15862): the prefix's own slash made optional matches `/exother`, outside it.
                ('"/ex/[0-9]+"', '"/ex/?other"', "address /ex/?other is outside /ex/"),
                # sd:15897: a parenthesis in a comment, or in a class that starts with `]`, is no group: the branch after it counts.
                ('"/ex/[0-9]+"', '"/ex/ok(?#()|/zz/page"', "address /ex/ok(?#()|/zz/page is outside /ex/"),
                ('"/ex/[0-9]+"', '"/ex/[](]|/zz/page"', "address /ex/[](]|/zz/page is outside /ex/"),
                ('"/ex/[0-9]+"', '"/ex/[^](]|/zz/page"', "address /ex/[^](]|/zz/page is outside /ex/"),
                ('"/ex/[0-9]+"', '"/ex/ok(?#()|/ex/[](]"', None),
                # Every branch under the prefix, and a choice inside a group, serve.
                ('"/ex/[0-9]+"', '"/ex/[0-9]+|/ex/(shelf|bin)"', None)):
            with self.subTest(new=new):
                self.assertIn(old, source)
                (folder / "ex.py").write_text(source.replace(old, new), encoding="utf-8")
                plugins.install()
                self.assertEqual([p["why"] for p in plugins.SKIPPED if p["prefix"] == "ex"], [why] if why else [])

    def test_two_patterns_are_compared_by_each_branch_the_regex_engine_reads(self):
        """sd:15897: the branches were cut by a count of parentheses, so one after a comment or a class that holds a
        parenthesis was not compared. Each pair here with an address of both matches it; the rest share none."""
        core = "/b/[0-9]+"
        for pattern, address in (("/a/x(?#()|/b/[0-9]+", "/b/7"), ("/a/[](]|/b/[0-9]+", "/b/7"), ("/a/[^](]|/b/7", "/b/7"),
                                 ("/(?:a|b)/7", "/b/7"), ("/[ab]/7", "/b/7"), (r"/b/\d+", "/b/7"), ("/c?/b/7|/b/(?:7){1}", "/b/7"),
                                 ("(?i)/B/7", "/b/7"), ("(?i:/B)/7", "/b/7"), ("(?x) /b / 7", "/b/7"), ("(/a)?/b/7", "/b/7"),
                                 ("/a/x(?#()|/c/[0-9]+", None), ("/a/[](]|/c/7", None), ("/b/x|/b7", None), (r"/b/7\.txt", None)):
            with self.subTest(pattern=pattern):
                if address:
                    self.assertTrue(re.fullmatch(pattern, address) and re.fullmatch(core, address), address)
                self.assertEqual((plugins._overlap(pattern, core), plugins._overlap(core, pattern)), (bool(address),) * 2)
        # More choices than are worth spelling out is a pattern taken to meet any other with the same start.
        many = "/a/" + "[abcdefgh]" * 6 + "/x"
        self.assertEqual((plugins._overlap(many, "/a/[0-9]+"), plugins._overlap(many, core), plugins._within(many, "/a/")), (True, False, True))

    def test_a_plugin_route_that_answers_a_core_request_is_skipped(self):
        """sd:15785: the server asks the plugin pages before `routes.py`'s table and a raw route before a core detail
        address, so a plugin with the prefix `items` took `/api/items/<n>/...` and `/items/<n>`. Such a route skips the
        plugin; one under the same prefix that answers nothing of the core's serves."""
        self.register("items", "Stock", "/items")
        module = Path(self.tmp / "items" / "pages" / "items.py")
        mine = PAGE.format(prefix="items", section="Stock", route="/items", more="items.html").replace('"/items/[0-9]+"', '"/items/shelf/[0-9]+"')
        api = 'Api("/api/items/x", _x)'
        for route, why in (
                ('Api(pattern="/api/items/[0-9]+/capture-context", example="/api/items/7/capture-context", read=_x)',
                 "API route /api/items/[0-9]+/capture-context answers a request that is the core's"),
                ('Api("/api/items/7/status", write=_x)', "API route /api/items/7/status answers a request that is the core's"),
                # Each branch of a pattern is compared with the table's: the second is the core's status POST.
                ('Api(pattern="/api/items/x|/api/items/[0-9]+/status", example="/api/items/x", write=_x)',
                 "API route /api/items/x|/api/items/[0-9]+/status answers a request that is the core's"),
                # A branch outside the prefix is refused for that, before the table is read (outside review, sd:15862).
                ('Api(pattern="/api/items/x|/api/notes/[0-9]+/resolve", example="/api/items/x", write=_x)',
                 "API route /api/items/x|/api/notes/[0-9]+/resolve is outside /api/items")):
            with self.subTest(route=route):
                module.write_text(mine.replace(api, route), encoding="utf-8")
                plugins.install()
                self.assertEqual([p["why"] for p in plugins.SKIPPED if p["prefix"] == "items"], [why])
                self.assertIsNone(v2.page("/items"), "the plugin is skipped whole")
        module.write_text(mine.replace("more=", 'raw=(Api(pattern="/items/[0-9]+", example="/items/7", read=_x),), more='), encoding="utf-8")
        plugins.install()
        self.assertEqual([p["why"] for p in plugins.SKIPPED if p["prefix"] == "items"], ["raw route /items/[0-9]+ answers a page's address"])
        # sd:15862: a pattern was tried at its own example and at the table's examples alone, so one that takes every
        # address under the prefix passed with an example that is no core address. Two patterns are now compared by the
        # plain text each match starts with: the core's `/api/(items|notes)/<n>...` starts `/api/items/` too.
        for route, why in (
                ('Api(pattern="/api/items/.*", example="/api/items/none/at-all", write=_x)',
                 "API route /api/items/.* answers a request that is the core's"),
                ('Api(pattern="/api/items/.+/capture-context", example="/api/items/none/capture-context", read=_x)',
                 "API route /api/items/.+/capture-context answers a request that is the core's"),
                # Nothing here decides more of a pattern than its start, so one that could not meet the core's is refused too.
                ('Api(pattern="/api/items/shelf/[0-9]+", example="/api/items/shelf/7", write=_x)',
                 "API route /api/items/shelf/[0-9]+ answers a request that is the core's")):
            with self.subTest(route=route):
                module.write_text(mine.replace(api, route), encoding="utf-8")
                plugins.install()
                self.assertEqual([p["why"] for p in plugins.SKIPPED if p["prefix"] == "items"], [why])
        module.write_text(mine.replace("more=", 'raw=(Api(pattern="/items/.*", example="/items/none/at-all", read=_x),), more='), encoding="utf-8")
        plugins.install()
        self.assertEqual([p["why"] for p in plugins.SKIPPED if p["prefix"] == "items"], ["raw route /items/.* answers a page's address"])
        # An upload is asked before every other POST, and it was checked against the pages' routes alone.
        module.write_text("from sd_dashboard.v2.pages import Upload\n" + mine.replace(
            "more=", 'uploads=(Upload("/api/items/7/status", (".txt",), 10),), more='), encoding="utf-8")
        plugins.install()
        self.assertEqual([p["why"] for p in plugins.SKIPPED if p["prefix"] == "items"],
                         ["upload /api/items/7/status answers a request that is the core's"])
        # A pattern of its own under the prefix serves where the core holds no pattern for that method: GET has
        # `/api/items/<n>/capture-context` alone, which a plain address and a write elsewhere do not meet.
        module.write_text("from sd_dashboard.v2.pages import Upload\n" + mine.replace(api, 'Api("/api/items/x", _x), Api("/api/items/shelf", write=_x)')
                          .replace("more=", 'uploads=(Upload("/api/items/shelf/file", (".txt",), 10),), more='), encoding="utf-8")
        plugins.install()
        self.assertEqual([p["why"] for p in plugins.SKIPPED if p["prefix"] == "items"], [])
        module.write_text(mine, encoding="utf-8")
        plugins.install()
        self.assertEqual([p["why"] for p in plugins.SKIPPED if p["prefix"] == "items"], [])
        self.assertIsNotNone(v2.api("/api/items/x"))

    def test_a_second_plugin_page_with_a_section_name_another_holds_is_skipped(self):
        """sd:15785: the rail and SHELL_PAGES go by section name, so a second page of one name replaced the first's
        address. The plugin that comes second is skipped, in one plugin's own folder too; the first keeps serving."""
        folder = Path(plugins.LOADED[0]["root"]) / "pages"
        self.register("zed", "Example", "/zed")  # listed after `ex`
        plugins.install()
        self.assertEqual([p["why"] for p in plugins.SKIPPED if p["prefix"] == "zed"], ["section Example is another plugin page's"])
        self.assertEqual(v2.SECTIONS["Example"], "/ex")
        self.assertIsNone(v2.page("/zed"))
        (folder / "more.py").write_text(PAGE.format(prefix="ex", section="Example", route="/ex/two", more="ex.html")
                                        .replace('"/api/ex/x"', '"/api/ex/y"').replace('"/ex/[0-9]+"', '"/ex/two/[0-9]+"'), encoding="utf-8")
        plugins.install()
        self.assertEqual([p["why"] for p in plugins.SKIPPED if p["prefix"] == "ex"], ["section Example is another plugin page's"])
        # A skipped plugin's names stay free: with `ex` skipped, `zed` holds Example.
        self.assertEqual(v2.SECTIONS.get("Example"), "/zed")

    def test_a_check_that_raises_skips_that_plugin_alone(self):
        """Review of sd:12087: a typo in a plugin's API regex raised re.error out of load, so the dashboard did not
        start. Any check that raises on one plugin skips it, named on Health; core and the other plugins serve."""
        folder = Path(plugins.LOADED[0]["root"]) / "pages"
        (folder / "ex.py").write_text(PAGE.format(prefix="ex", section="Example", route="/ex", more="ex.html").replace(
            'Api("/api/ex/x", _x)', 'Api(read=_x, pattern="/api/ex/[0-9", example="/api/ex/1")'), encoding="utf-8")
        plugins.install()
        why = [p["why"] for p in plugins.SKIPPED if p["prefix"] == "ex"]
        self.assertEqual(len(why), 1, plugins.SKIPPED)
        self.assertIn("did not check: PatternError: unterminated character set", why[0])
        self.assertIsNone(v2.page("/ex"))
        self.assertIsNotNone(v2.page("/tasks"))

    def test_a_part_with_no_page_serves_its_reads_and_writes_and_lists_nowhere(self):
        """sd:16358: Sessions has no page. Its `Page` names no route and holds API routes, their journal commands, settings and messages alone; a
        write that asks for the request (`Api.post`) gets its path, principal and backends. Publishing's reads too (sd:16364)."""
        folder = Path(plugins.LOADED[0]["root"]) / "pages"
        source = """from sd_dashboard.command_journal import Command, key
from sd_dashboard.v2.pages import Api, Page{more}

PAGE = Page(section="Example", routes=(), html="", item="sd:1", {extra}
            commands=(Command(r"/api/ex/go", "Go", key("row")),),
            api=(Api("/api/ex/go", write=lambda payload, post: (post.path, post.principal, post.fleet_backend), post=True),
                 Api("/api/ex/state", read=lambda read: {{"state": "done"}})),)
"""
        (folder / "ex.py").write_text(source.format(more="", extra=""), encoding="utf-8")
        plugins.install()
        self.assertEqual([p["prefix"] for p in plugins.SKIPPED if p["prefix"] == "ex"], [])
        self.assertEqual(server.action_route("/api/ex/go", {}, principal="local", fleet_backend="fleet"), ("/api/ex/go", "local", "fleet"))
        self.assertEqual(command_journal.command("/api/ex/go")[0].label, "Go")
        self.assertEqual(plugins.read(None, "/api/ex/state", now="2026-12-26T00:00:00Z"), (200, {"state": "done"}))
        self.assertIn('window.SHELL_PARTS = ["Example"];', v2.sections().decode())
        self.assertNotIn("Example", v2.SECTIONS)
        self.assertTrue(all(page.routes for page in v2.registry.PAGES))
        self.assertEqual([row["routes"] for row in plugins.LOADED if row["prefix"] == "ex"], [[]])
        for more, extra in (("", "events=print,"), ("", 'html="ex.html",')):
            with self.subTest(extra=extra):
                text = source.format(more=more, extra=extra)
                (folder / "ex.py").write_text(text.replace('html="", ', "") if "html" in extra else text, encoding="utf-8")
                plugins.install()
                self.assertIn("has no route", next(p["why"] for p in plugins.SKIPPED if p["prefix"] == "ex"))
                self.assertIsNone(v2.action("/api/ex/go"))

    def test_a_part_that_feeds_messages_brings_its_settings_and_the_write_mark_read_posts_to(self):
        """sd:15850: Messages posts Mark read to `/api/<prefix>/read`, so a source without that write is skipped."""
        folder = Path(plugins.LOADED[0]["root"]) / "pages"
        source = """from sd_dashboard.v2.pages import Api, Page, Setting

PAGE = Page(section="Example", routes=(), html="", item="sd:1", messages={hook}, settings=(Setting("ex.x", "X"),),
            api=(Api("/api/ex/{path}", write=print),))
"""
        (folder / "ex.py").write_text(source.format(hook="print", path="read"), encoding="utf-8")
        plugins.install()
        self.assertEqual([p["why"] for p in plugins.SKIPPED if p["prefix"] == "ex"], [])
        self.assertIn("ex.x", v2.settings())
        self.assertEqual([part.prefix for part in v2.registry.PARTS], ["ex"])
        for hook, path in (("print", "go"), ('"words"', "read")):
            with self.subTest(hook=hook, path=path):
                (folder / "ex.py").write_text(source.format(hook=hook, path=path), encoding="utf-8")
                plugins.install()
                self.assertEqual([p["why"] for p in plugins.SKIPPED if p["prefix"] == "ex"],
                                 ["a part that feeds Messages takes a function, and the write /api/ex/read for Mark read"])

    def test_a_page_or_static_file_that_would_raise_at_start_is_skipped(self):
        """Lane review of build/sd-3014: three plugin shapes passed every check and then raised out of install,
        so the dashboard did not start: a page with no route (`routes[0]`), a dangling static symlink
        (`read_bytes`) and a static alias whose target has a suffix the dashboard does not serve (`TYPES`).
        Each skips its plugin alone, named on Health, and core keeps serving."""
        folder = Path(plugins.LOADED[0]["root"]) / "pages"
        source = PAGE.format(prefix="ex", section="Example", route="/ex", more="ex.html")
        static = folder / "static"

        def alias():
            (static / "data.bin").write_bytes(b"x")
            (static / "alias.js").symlink_to(static / "data.bin")

        cases = (
            ("routes=()", lambda: (folder / "ex.py").write_text(source.replace('routes=("/ex",)', "routes=()"),
                                                                encoding="utf-8"),
             "has no route"),
            ("dangling", lambda: (static / "main.css").symlink_to(static / "gone.css"), "is not a file it serves"),
            ("alias", alias, "is not a file it serves"),
        )
        for name, make, expected in cases:
            with self.subTest(name):
                (folder / "ex.py").write_text(source, encoding="utf-8")
                for extra in ("main.css", "alias.js", "data.bin"):
                    (static / extra).unlink(missing_ok=True)
                make()
                plugins.install()
                why = [p["why"] for p in plugins.SKIPPED if p["prefix"] == "ex"]
                self.assertEqual(len(why), 1, plugins.SKIPPED)
                self.assertIn(expected, why[0])
                self.assertIsNotNone(v2.page("/tasks"))

    def test_a_static_directory_linked_outside_the_plugin_is_skipped(self):
        """Lane review of sd:12211: a `static/` that links to a shared folder passed the check, which compared each
        file with the link's own target, and served a private file from outside the plugin."""
        folder = Path(plugins.LOADED[0]["root"]) / "pages"
        (folder / "ex.py").write_text(PAGE.format(prefix="ex", section="Example", route="/ex", more="ex.html"),
                                      encoding="utf-8")
        with tempfile.TemporaryDirectory() as shared:
            (Path(shared) / "private.js").write_text("secret", encoding="utf-8")
            static = folder / "static"
            moved = folder / "static.real"
            static.rename(moved)
            static.symlink_to(shared, target_is_directory=True)
            try:
                plugins.install()
            finally:
                static.unlink()
                moved.rename(static)
        why = [p["why"] for p in plugins.SKIPPED if p["prefix"] == "ex"]
        self.assertEqual(len(why), 1, plugins.SKIPPED)
        self.assertIn("resolves outside", why[0])

    def test_an_unreadable_page_or_static_file_skips_that_plugin_alone(self):
        """Lane review of build/sd-3014: an unreadable static file raised PermissionError out of install, so
        the dashboard did not start; an unreadable page HTML passed the file-type check and failed per
        request. Each skips its plugin alone at load, named on Health, and core keeps serving."""
        folder = Path(plugins.LOADED[0]["root"]) / "pages"
        for name in ("static/ex.js", "ex.html"):
            with self.subTest(name):
                path = folder / name
                path.chmod(0)
                try:
                    plugins.install()
                finally:
                    path.chmod(0o644)
                why = [p["why"] for p in plugins.SKIPPED if p["prefix"] == "ex"]
                self.assertEqual(len(why), 1, plugins.SKIPPED)
                self.assertIn("PermissionError", why[0])
                self.assertIsNone(v2.page("/ex"))
                self.assertIsNone(v2.asset("ex/ex.js"))
                self.assertIsNotNone(v2.page("/tasks"))

    def test_a_plugin_s_page_and_files_serve_as_they_were_at_load(self):
        """Lane review of build/sd-3014: routes load once at start, but the HTML and static bytes were read
        on each request, so a checkout moved under a running dashboard served a page calling routes the
        process lacks. All three load together and change together on restart."""
        folder = Path(plugins.LOADED[0]["root"]) / "pages"
        (folder / "ex.html").write_text("<!doctype html><title>moved</title>", encoding="utf-8")
        (folder / "static" / "ex.js").write_text("window.moved = 1;\n", encoding="utf-8")
        status, _, body = self.request("/ex", headers={"Cookie": self.cookie})
        self.assertEqual(status, 200)
        self.assertIn("<title>ex</title>", body)
        status, _, body = self.request("/ex/7", headers={"Cookie": self.cookie})
        self.assertIn("<title>ex</title>", body)
        status, _, body = self.request("/ui/ex/ex.js")
        self.assertEqual((status, body), (200, "window.ex = 1;\n"))
        plugins.install()
        self.assertIn("<title>moved</title>", v2.page("/ex"))
        self.assertEqual(v2.asset("ex/ex.js"), (b"window.moved = 1;\n", v2.TYPES[".js"]))

    def test_a_detail_address_that_is_not_a_regex_is_skipped(self):
        """Review of sd:12087: a `more` address is a regex `v2.page` matches on each request; a bad one loaded and
        then raised on every address no core page answers. It is checked at load and skips the plugin."""
        folder = Path(plugins.LOADED[0]["root"]) / "pages"
        (folder / "ex.py").write_text(PAGE.format(prefix="ex", section="Example", route="/ex", more="ex.html").replace(
            '"/ex/[0-9]+"', '"/ex/[0-9"'), encoding="utf-8")
        plugins.install()
        why = [p["why"] for p in plugins.SKIPPED if p["prefix"] == "ex"]
        self.assertEqual(len(why), 1, plugins.SKIPPED)
        self.assertIn("did not check: PatternError", why[0])
        self.assertIsNone(v2.page("/nowhere"))

    def test_a_list_that_was_not_read_is_one_skipped_row_and_core_serves(self):
        with mock.patch.object(plugins, "listed", side_effect=ValueError("sd plugin list exited 1: no")):
            plugins.install()
        self.assertEqual(plugins.SKIPPED, [{"prefix": "", "root": "", "why": "sd plugin list exited 1: no"}])
        self.assertIsNotNone(v2.page("/tasks"))


    # sd:14980: a plugin's static `.html` (an Archify diagram) serves at `/ui/<prefix>/<name>.html` under the
    # documents policy. v2's TYPES skipped `.html`, so the address 404ed, and the pin named one of the as-deployed
    # diagram's two inline scripts, so its runtime did not run.

    #: The two inline scripts of an as-deployed Archify diagram (the on-call plugin's architecture page, archify
    #: 3.3.x): its loader and its runtime. The JSON data block between them is not script, so it needs no hash.
    DEPLOYED = ("sha256-2bHRpy6NCJnBMLP1uWLpzCNclUMg79W5Fzj8fNLlOAI=",
                "sha256-Owbh/RlxsQsy7nJtV52x22MhJo8hs8yQjADn4emtKbk=")

    def _serve(self, text: str):
        folder = Path(plugins.LOADED[0]["root"]) / "pages" / "static"
        (folder / "diagram.html").write_text(text, encoding="utf-8")
        plugins.install()
        return self.request("/ui/ex/diagram.html")

    def test_a_static_html_serves_with_the_documents_policy(self):
        from sd_dashboard import documents

        status, headers, body = self._serve("<!doctype html><title>diagram</title>")
        self.assertEqual((status, body), (200, "<!doctype html><title>diagram</title>"))
        self.assertEqual(headers["Content-Type"], "text/html; charset=utf-8")
        self.assertEqual(headers["Content-Security-Policy"], documents.POLICY)

    def test_both_inline_scripts_of_the_deployed_diagram_are_pinned(self):
        from sd_dashboard import documents

        _, headers, _ = self._serve("<!doctype html><title>diagram</title>")
        script_src = next(part.split()[1:] for part in headers["Content-Security-Policy"].split(";")
                          if part.strip().startswith("script-src "))
        for digest in self.DEPLOYED:
            self.assertIn(digest, documents.DIAGRAM_SCRIPTS)
            self.assertIn(f"'{digest}'", script_src)

    def test_an_unpinned_inline_script_gets_no_hash(self):
        from sd_dashboard import documents

        script = b"window.unpinned = 1;"
        status, headers, _ = self._serve(f"<!doctype html><script>{script.decode()}</script>")
        self.assertEqual(status, 200)
        self.assertNotIn(documents._digest(script), headers["Content-Security-Policy"])
        self.assertNotIn("'unsafe-inline' ", headers["Content-Security-Policy"].split("script-src")[1].split(";")[0])
