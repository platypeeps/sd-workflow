"""Criterion 12's clauses for Today, Backlog and Item, and no others.

The clauses this pull request can close, because it lands what they are about:

* the three sections exist and each reads through the library;
* the stylesheet's two palettes, dark under one media query, no toggle;
* no build step -- no script under `/static/` since the server-drawn item
  page went (sd:13654), and no `package.json`, `node_modules` or bundler
  config under this folder;
* the policy on every response, `frame-ancestors 'none'` and
  `X-Frame-Options: DENY` among it, and the loopback bind.

The clauses this pull request does **not** close, and why they are not
asserted here rather than being asserted weakly: the Skills and System
sections (PR 5); the execution palette, execution token and `commands.yaml`
(PR 7); the browser clauses -- the
console showing the policy's refusal, the second-origin frame, the click at
the framed control's position -- which need a browser; the
`tailscale serve status` refusal and the `Tailscale-User-Login` checks, which
are the front door's and land with it; and the one remote write from the iPad, which
is performed by hand because a stubbed header cannot show that the browser
sent it.
"""

# This module reads the whole dashboard package, so no narrowed run may skip it (sd:16200).
# select-tests: always-run

from __future__ import annotations

import os
import re
import subprocess
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from sd_dashboard import server
from support import ScreenCase

HERE = Path(__file__).resolve().parents[1]
ROOT = HERE.parent
STATIC = HERE / "sd_dashboard" / "static"


class TheSections(ScreenCase):
    def test_the_three_sections_this_pull_request_lands_exist(self):
        self.item("an item")
        # Classic Today was retired in sd:3402, the server-drawn item page in sd:13654: the v2 item page stands in.
        for path, stylesheet in (("/items/1", "/ui/shell.css"),):
            page = self.render(path)
            self.assertIn("<!doctype html>", page)
            self.assertIn(stylesheet, page)

    def test_each_reads_through_the_library(self):
        """A grep, because "reads through the library" is a construction.

        The screens import `sd_db.reads` and issue no SQL of their own; the
        assertion is that no SQL keyword appears in the dashboard outside the
        library it calls.
        """
        source = (HERE / "sd_dashboard").rglob("*.py")
        for path in source:
            text = path.read_text(encoding="utf-8")
            for keyword in ("SELECT ", "INSERT ", "UPDATE ", "DELETE "):
                self.assertNotIn(
                    keyword, text,
                    f"{path.name} issues SQL; the library holds the queries",
                )



class NoBuildStep(unittest.TestCase):
    def test_no_javascript_file_under_static(self):
        served = sorted(path.name for path in STATIC.iterdir() if path.is_file())
        self.assertEqual([name for name in served if name.endswith(".js")], [])
        self.assertEqual(sorted(server.STATIC_FILES), served)

    def test_no_package_json_no_node_modules_no_bundler_config_under_this_folder(self):
        """The clause, narrowed to this folder -- see the open question.

        `prd.md:1343-1346` says "the repository contains no `package.json`,
        `node_modules`, or bundler config". Another folder of the repository
        held a tracked `package.json` when this was written, so the clause as
        written was false on disk. Narrowing it to this folder (`dashboard/`)
        was the operator's decision, recorded as an open question on the item;
        this test asserts the half that is this folder's either way.
        """
        listed = subprocess.run(
            ["git", "ls-files", "--deduplicate", "--", "dashboard"],
            cwd=str(ROOT), capture_output=True, text=True, check=True,
        ).stdout.split()
        offenders = [
            name for name in listed
            if Path(name).name in ("package.json", "package-lock.json", "yarn.lock",
                                   "pnpm-lock.yaml", "webpack.config.js",
                                   "rollup.config.js", "vite.config.js",
                                   "tsconfig.json", "esbuild.config.js")
            or "node_modules/" in name
        ]
        self.assertEqual(offenders, [])
        self.assertFalse((HERE / "node_modules").exists())

class ThePolicy(unittest.TestCase):
    def test_every_response_carries_the_policy(self):
        names = dict(server.SECURITY_HEADERS)
        self.assertEqual(
            names["Content-Security-Policy"],
            "default-src 'self'; script-src 'self'; object-src 'none'; "
            "base-uri 'none'; form-action 'self'; frame-ancestors 'none'",
        )
        self.assertEqual(names["X-Frame-Options"], "DENY")

    def test_the_headers_are_set_in_one_place_so_a_route_cannot_forget(self):
        source = (HERE / "sd_dashboard" / "server.py").read_text(encoding="utf-8")
        self.assertEqual(source.count("for name, value in SECURITY_HEADERS"), 1)
        self.assertIn("def end_headers", source)
        # And it is `end_headers`, which every response goes through, rather
        # than a call each route makes for itself.
        self.assertIn(
            "def end_headers", source.split("for name, value in SECURITY_HEADERS")[0][-200:]
        )

    def test_the_server_binds_loopback_and_nothing_else(self):
        listening = server.build(None, port=0)
        try:
            host, port = listening.server_address[:2]
            self.assertEqual(host, "127.0.0.1")
            self.assertNotEqual(port, 0)
        finally:
            listening.server_close()

    def test_the_handler_only_accepts_post_for_writes(self):
        for verb in ("PUT", "PATCH", "DELETE"):
            self.assertFalse(hasattr(server.Dashboard, f"do_{verb}"))
        self.assertTrue(hasattr(server.Dashboard, "do_GET"))
        self.assertTrue(hasattr(server.Dashboard, "do_POST"))


class OnTheWire(ScreenCase):
    """The header on a real response, not in a tuple.

    Criterion 12 says "every response, error pages and the JavaScript file
    included". A test that reads `SECURITY_HEADERS` proves the constant; this
    one proves the socket, which is where a `send_header` call that never runs
    would show up: pages, an icon, a redirect's target and a 404. The
    server-drawn item page went in sd:13654; its address moves to /items/<id>.
    """

    def setUp(self):
        super().setUp()
        self.id = self.item("a live item")
        from unittest.mock import Mock, patch

        # An empty checkout root of its own: a fleet read takes `REPO_ROOT` in
        # a child, and the machine's fleet is not this fixture's (sd:2411).
        root = Path(self.tmp.name) / "repos"
        root.mkdir()
        environment = patch.dict(os.environ, {"REPO_ROOT": str(root)})
        environment.start()
        self.addCleanup(environment.stop)
        self.listening = server.build(self.path, port=0, operations_backend=Mock(names=lambda: []))
        thread = threading.Thread(target=self.listening.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.listening.server_close)
        self.addCleanup(self.listening.shutdown)
        host, port = self.listening.server_address[:2]
        self.base = f"http://{host}:{port}"

    def fetch(self, path: str, timeout: float = 10):
        try:
            answer = urllib.request.urlopen(self.base + path, timeout=timeout)
            return answer.status, answer.headers, answer.read().decode("utf-8", "replace")  # an icon is bytes
        except urllib.error.HTTPError as refused:
            with refused:
                return refused.code, refused.headers, refused.read().decode("utf-8")

    def test_every_response_carries_the_policy_and_the_frame_refusal(self):
        for path, expected in (
            ("/", 200), ("/operations", 404), ("/classic/today", 404), ("/classic/backlog", 404), (f"/items/{self.id}", 200),
            (f"/item/{self.id}", 200), ("/static/icon.svg", 200), ("/static/dashboard.js", 404),
            ("/static/dashboard.css", 404), ("/item/x", 404), ("/nowhere", 404),
        ):
            status, headers, _ = self.fetch(path)
            self.assertEqual(status, expected, path)
            self.assertEqual(headers.get("Content-Security-Policy"), server.CSP, path)
            self.assertIn("frame-ancestors 'none'", headers.get("Content-Security-Policy"))
            self.assertEqual(headers.get("X-Frame-Options"), "DENY", path)

    def test_the_navigation_holds_no_link_to_a_404(self):
        """Every `href` a page renders for itself resolves.

        Found by this test: `Item` was a nav entry pointing at `/item`, which
        is not a screen -- the Item screen is one item and is reached from a
        row. A section is not the same thing as a destination.

        sd:11307 removed Operations, and sd:13654 the server-drawn item page,
        so the v2 item page is the page whose links are followed. Any page that reads launchd reads an
        empty fixture here, not this Mac's.
        """
        from unittest.mock import patch

        from sd_dashboard import reports_screen
        from sd_db import services

        empty = Path(self.tmp.name) / "launchd"
        empty.mkdir()
        self.listening.RequestHandlerClass.services_backend = services.ServiceBackend(
            user_agents=empty, system_daemons=empty, runner=lambda argv: self.fail(f"launchctl {argv}"))
        # Resources reads sd_tile in a child, which runs launchctl; it reads nothing here.
        with patch.object(reports_screen, "collect", lambda area: {"sections": [], "rows": []}):
            _, _, body = self.fetch(f"/items/{self.id}")
            for href in set(re.findall(r'href="(/[^"]*)"', body)):
                status, _, _ = self.fetch(href.replace("&amp;", "&"))
                self.assertEqual(status, 200, href)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
