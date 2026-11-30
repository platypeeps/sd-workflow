"""Criterion 12's clauses for Today, Backlog and Item, and no others.

The clauses this pull request can close, because it lands what they are about:

* the three sections exist and each reads through the library;
* task controls name their equivalent command, while filters remain GET;
* the stylesheet's two palettes, dark under one media query, no toggle;
* no build step -- one CSS file, one JavaScript file, and no `package.json`,
  `node_modules` or bundler config under this folder;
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
        # Classic Today was retired in sd:3402; every server-drawn screen draws in the v2 shell (sd:3586).
        for path, stylesheet in (("/classic/contributions", "/ui/shell.css"), ("/item/1", "/ui/shell.css"),
                                 ("/operations", "/ui/shell.css")):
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



class DeliberateWriteControls(ScreenCase):
    """Writes are explicit forms; filters remain GET and unsafe controls stay absent."""

    def setUp(self):
        super().setUp()
        self.repo()
        self.id = self.item("an item", repo="/repos/system")
        self.note(self.id, "a followup")
        self.build(self.id, status="queued")

    def pages(self):
        return {
            "/operations": self.render("/operations"),
            f"/item/{self.id}": self.render(f"/item/{self.id}"),
        }

    def test_every_write_form_has_a_named_api_and_visible_command(self):
        for path, page in self.pages().items():
            for form in re.findall(r"<form\b.*?</form>", page):
                if 'method="get"' in form:
                    self.assertNotIn("data-workflow-form", form)
                    continue
                self.assertIn('method="post"', form, path)
                self.assertIn('action="/api/', form, path)
                self.assertIn('data-workflow-form', form, path)
                # The palette form shows the registered command it runs; the CLI that mirrored it went with the runner (sd:3041).
                # No pack verb sets a bill cap, so a cap form would name none (Metrics' Cap says so, pack sd:7524).
                if "data-palette-form" not in form and "/cap\"" not in form:
                    self.assertRegex(form, r'data-cli="sd (task|note|work|writing|builds|providers) ', path)
                self.assertNotIn('<code class="command">', form)
            if path.startswith("/item/"):
                self.assertIn('<summary>CLI equivalents</summary>', page)

    def test_a_run_form_is_bound_to_current_revisions_and_a_real_api(self):
        for path, page in self.pages().items():
            for form in re.findall(r"<form\b.*?</form>", page):
                if 'name="items"' in form:
                    self.assertIn('action="/api/run"', form, path)
                    self.assertIn('data-item-revision="', form, path)
            self.assertNotIn('onclick=', page)

    def test_no_inline_handler_anywhere(self):
        for path, page in self.pages().items():
            self.assertIsNone(
                re.search(r"<[^>]+\son[a-z]+\s*=", page), f"{path}: an inline handler"
            )
            self.assertNotIn("<script>", page)
            self.assertNotIn("javascript:", page)


class NoBuildStep(unittest.TestCase):
    def test_one_javascript_file(self):
        served = sorted(path.name for path in STATIC.iterdir() if path.is_file())
        self.assertEqual([name for name in served if name.endswith(".js")], ["dashboard.js"])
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

    def test_the_script_is_the_only_script_and_builds_no_markup_from_a_string(self):
        script = (STATIC / "dashboard.js").read_text(encoding="utf-8")
        for needle in ("innerHTML", "outerHTML", "document.write", "eval(",
                       "new Function", "insertAdjacentHTML"):
            self.assertNotIn(needle, script)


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
    would show up. Five responses: three screens, the script, and a 404.
    Classic Today was retired in sd:3402, so Operations stands in as a classic screen.
    """

    def setUp(self):
        super().setUp()
        self.id = self.item("a <b>live</b> item")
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
            ("/", 200), ("/operations", 200), ("/classic/today", 404), ("/classic/backlog", 404), (f"/item/{self.id}", 200),
            ("/static/dashboard.js", 200), ("/static/dashboard.css", 404),
            ("/item/999999", 404), ("/nowhere", 404),
        ):
            status, headers, _ = self.fetch(path)
            self.assertEqual(status, expected, path)
            self.assertEqual(headers.get("Content-Security-Policy"), server.CSP, path)
            self.assertIn("frame-ancestors 'none'", headers.get("Content-Security-Policy"))
            self.assertEqual(headers.get("X-Frame-Options"), "DENY", path)

    def test_a_title_reaches_the_browser_escaped(self):
        _, _, body = self.fetch(f"/item/{self.id}")
        self.assertIn("&lt;b&gt;live&lt;/b&gt;", body)
        self.assertNotIn("<b>live</b>", body)

    def test_the_navigation_holds_no_link_to_a_404(self):
        """Every `href` a page renders for itself resolves.

        Found by this test: `Item` was a nav entry pointing at `/item`, which
        is not a screen -- the Item screen is one item and is reached from a
        row. A section is not the same thing as a destination.

        sd:3402 retired classic Today, so Operations is the classic page whose
        links are followed. Any page that reads launchd reads an empty
        fixture here, not this Mac's. Sessions and Services moved to
        Management in pack sd:7517, so this page starts no fleet collector.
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
            _, _, body = self.fetch("/operations")
            for href in set(re.findall(r'href="(/[^"]*)"', body)):
                status, _, _ = self.fetch(href.replace("&amp;", "&"))
                self.assertEqual(status, 200, href)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
