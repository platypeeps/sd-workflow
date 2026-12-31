"""The classic screens whose controls moved are retired (sd:3402, slice 10 of sd:1333).

What this slice promises: each retired address answers 404, and no page, script or server module links to it. A link
built from a variable (`/operations?area=${...}`) counts as a link to a retired area. sd:11307 removed the last ones:
Contributions (classic), Protection and Operations' moved list (`test_default_routes`).
Commands retired because Activity reads the same journal, `runner_exec.execution_journal` under the same cap, as
`runner_exec.executions`, which the classic area listed; the last test holds that.
"""

# This module reads every page, script and server module of the dashboard, so no narrowed run may skip it (sd:16619).
# select-tests: always-run

from __future__ import annotations

import http.client
import json
import re
import unittest
from pathlib import Path

from sd_dashboard import activity_screen, server
from sd_db import runner_exec
from support import NOW, ScreenCase, page_files
from test_workflow_actions import BrowserSession

PACKAGE = Path(server.__file__).resolve().parent

RETIRED_CLASSIC = ("contributions", "designs", "documents", "skills", "today", "writing")
RETIRED_AREAS = ("jobs", "ports", "progress", "repos", "reports", "commands")


def sources():
    """Every server module, page template and page script: where a link to a retired screen could live."""
    yield from PACKAGE.rglob("*.py")
    yield from page_files("html")
    yield from page_files("js")


class TheRetiredScreens(ScreenCase):
    def test_each_retired_address_answers_404(self):
        for name in RETIRED_CLASSIC:
            with self.subTest(path=f"/classic/{name}"), self.assertRaises(server.NotFound):
                self.render(f"/classic/{name}")
        for area in RETIRED_AREAS:
            with self.subTest(area=area), self.assertRaises(server.NotFound):
                self.render("/operations", {"area": [area]})

    def test_no_page_script_or_module_links_to_a_retired_address(self):
        # A bare "/classic/" or "?area=" names no screen. No Operations area is kept (pack sd:7525).
        found = []
        for path in sources():
            text, name = path.read_text(encoding="utf-8"), path.name
            for match in re.finditer(r"/classic/([A-Za-z0-9_${}-]+)", text):
                found.append(f"{name}: {match[0]}")
            for match in re.finditer(r"/operations\?area=([^\"'&#\s`).]+)", text):
                found.append(f"{name}: {match[0]}")
        self.assertEqual(found, [])

    def test_no_page_links_or_points_to_an_address_sd_11307_removed(self):
        # A link (`href="/protection"`, `'/queue'`) or a line that says an old address still serves a page.
        link = re.compile(r"""[\"'`=(]/(?:protection|operations|queue|backlog|review)\b(?![\w/-])""")
        serves = re.compile(r"/(?:protection|operations|queue|backlog|review)\b[^.\n]*\b(?:serves|opens|answers 301)")
        found = []
        for path in sources():
            text, name = path.read_text(encoding="utf-8"), path.name
            for number, line in enumerate(text.splitlines(), 1):
                if link.search(line) or serves.search(line):
                    found.append(f"{name}:{number}")
        self.assertEqual(found, [])


class TheServerDrawnItemPageIsGone(ScreenCase):
    """sd:13654: the last server-drawn v1 page, /item/<id>, and its modules are gone; its address opens the v2 item
    page, /items/<id>, which task-details.js draws."""

    RETIRED = ("screens.py", "controls.py", "pages.py", "palette.py", "listing.py", "static/dashboard.js",
               "static/dashboard.css", "v2/static/classic.css")

    def test_the_v1_modules_and_script_are_gone(self):
        self.assertEqual([name for name in self.RETIRED if (PACKAGE / name).exists()], [])
        self.assertEqual(server.STATIC_FILES, ("icon.svg", "icon-warning.svg", "icon-32.png",
                                               "apple-touch-icon.png", "favicon.ico"))

    def test_nothing_names_a_retired_file(self):
        # Whole names: `dashboard.json`, the service's config, is no `dashboard.js`.
        names = re.compile(r"(?<![\w-])(?:dashboard\.js|dashboard\.css|classic\.css)(?![\w-])")
        found = [f"{path.relative_to(PACKAGE).as_posix()}: {match[0]}"
                 for path in PACKAGE.rglob("*") if path.is_file() and "__pycache__" not in path.parts
                 for match in names.finditer(path.read_text(encoding="utf-8", errors="replace"))]
        self.assertEqual(found, [])

    def test_an_item_address_moves_to_the_v2_item_page(self):
        for tail, where in (("7", "/items/7"), ("7/", "/items/7"), ("123456789", "/items/123456789")):
            with self.subTest(tail=tail):
                with self.assertRaises(server.Moved) as moved:
                    self.render(f"/item/{tail}")
                self.assertEqual(moved.exception.location, where)
        for tail in ("", "0", "x", "-1", "1/notes", "%31", "1" * 20, "\u0661"):
            with self.subTest(tail=tail), self.assertRaises(server.NotFound):
                self.render(f"/item/{tail}")

    def test_an_error_page_escapes_its_message_and_links_today(self):
        body = server.error_page(404, "Nothing at <script>x</script>.")
        self.assertIn("&lt;script&gt;", body)
        self.assertNotIn("<script>", body)
        self.assertIn('href="/"', body)


class AnItemAddressRedirects(BrowserSession):
    """sd:13654: the server answers /item/<id> with a 308 to /items/<id>, and a bad tail with the 404 page."""

    def answer(self, path):
        connection = http.client.HTTPConnection(self.base.removeprefix("http://"), timeout=self.http_timeout)
        self.addCleanup(connection.close)
        connection.request("GET", path, headers={"Accept": "text/html"})
        found = connection.getresponse()
        return found.status, found.getheader("Location"), found.read().decode("utf-8")

    def test_an_item_address_answers_308_to_the_v2_item_page(self):
        status, location, _ = self.answer("/item/42")
        self.assertEqual((status, location), (308, "/items/42"))
        status, location, body = self.answer("/item/x")
        self.assertEqual((status, location), (404, None))
        self.assertIn("Nothing at", body)


class ActivityTakesCommands(ScreenCase):
    """Activity lists every execution the classic Commands area listed, so that area could go."""

    def test_activity_lists_every_execution_the_classic_area_listed(self):
        # Finished, failed, unfinished, and one a month older than Activity's 24-hour window.
        item = self.item("Run fixture")
        for started, ended, code in ((NOW, NOW, 0), (NOW, NOW, 2), (NOW, None, None),
                                     ("2026-08-06T12:00:00Z", "2026-08-06T12:00:00Z", 0)):
            note = self.note(item, "{}", kind="exec", started=started, ended=ended, exit_code=code, session="dashboard")
            body = json.dumps({"version": 1, "note": note, "command": ["sd-check"], "scope": "repo"})
            # The library stamps a note at the real clock; the fixture's clock is NOW.
            self.connection.execute("UPDATE note SET body = ?, timestamp = ? WHERE id = ?", (body, started, note))
        self.connection.commit()
        listed = {row["id"] for row in runner_exec.executions(self.connection)}
        shown = {event["note"] for event in activity_screen.document(self.connection, now=NOW, jobs_backend=None)["events"]
                 if event["k"] == "command"}
        self.assertEqual(len(listed), 4)
        self.assertEqual(shown, listed)


if __name__ == "__main__":
    unittest.main()
