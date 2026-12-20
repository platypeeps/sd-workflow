"""The Documents screen: what it lists, and what it refuses to serve.

Serving a file from disk under the dashboard's own origin is the part of this
screen that can go wrong quietly, so most of these tests are about addresses
that must not resolve rather than about the page that renders when one does.
"""

from __future__ import annotations

import io
import json
import os
import random
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sd_dashboard import documents
from test_workflow_actions import BrowserSession


class Roots(unittest.TestCase):
    """The config file's own half. `self.repos` is empty, so nothing is found."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.conf = self.dir / "documents.conf"
        self.repos = self.dir / "repos"
        self.repos.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, text):
        self.conf.write_text(text, encoding="utf-8")
        return self.conf

    def read(self, text):
        return documents.roots(self.write(text), self.repos)

    def test_a_root_is_read(self):
        found = self.read("root|civic|Civic Reports|/tmp/reports\n")
        self.assertEqual([(r.key, r.label) for r in found], [("civic", "Civic Reports")])

    def test_comments_and_blank_lines_are_not_roots(self):
        found = self.read("# a note\n\nroot|a|A|/tmp/a\n")
        self.assertEqual([r.key for r in found], ["a"])

    def test_a_malformed_line_is_skipped_not_guessed(self):
        found = self.read("root|a|/tmp/a\nroot|b|B|/tmp/b\n")
        self.assertEqual([r.key for r in found], ["b"])

    def test_a_repeated_key_keeps_the_first(self):
        found = self.read("root|a|First|/tmp/1\nroot|a|Second|/tmp/2\n")
        self.assertEqual([(r.key, r.label) for r in found], [("a", "First")])

    def test_a_key_that_could_not_sit_in_a_url_is_refused(self):
        found = self.read("root|../etc|E|/tmp/e\nroot|ok|O|/tmp/o\n")
        self.assertEqual([r.key for r in found], ["ok"])

    def test_a_tilde_is_the_home_directory(self):
        found = self.read("root|a|A|~/reports\n")
        self.assertEqual(found[0].path, Path.home() / "reports")

    def test_a_missing_config_is_no_roots_not_a_crash(self):
        self.assertEqual(documents.roots(self.dir / "absent.conf", self.repos), [])


class Enumerated(unittest.TestCase):
    """The inventory comes off the disk. A list of repositories drifts; this cannot.

    Every assertion here is made against a tree with no config file at all, so
    a root that appears was found and not declared.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name).resolve()
        self.repos = self.dir / "repos"
        self.absent = self.dir / "absent.conf"

    def tearDown(self):
        self.tmp.cleanup()

    def publish(self, relative, gitignored=False):
        """A checkout that publishes into docs/dashboard, as the real ones do."""
        repo = self.repos / relative
        (repo / "docs" / "dashboard").mkdir(parents=True)
        if gitignored:
            (repo / ".gitignore").write_text("docs/dashboard/\n", encoding="utf-8")
        return repo

    def link(self, relative, target):
        """A checkout whose `docs/dashboard` is a symlink to somewhere."""
        repo = self.repos / relative
        (repo / "docs").mkdir(parents=True)
        os.symlink(target, repo / "docs" / "dashboard")
        return repo

    def keys(self):
        return [r.key for r in documents.roots(self.absent, self.repos)]

    def test_a_repository_that_publishes_is_a_root_without_a_config_line(self):
        """The regression: onboarding is a directory, never a line somebody remembers."""
        self.publish("research/beta-research")
        self.publish("work/gamma-simulator")
        self.assertEqual(self.keys(), ["beta-research", "gamma-simulator"])

    def test_a_gitignored_directory_is_still_found(self):
        """`docs/dashboard` is built, not tracked. Git must not be consulted."""
        self.publish("research/alpha-research", gitignored=True)
        self.assertEqual(self.keys(), ["alpha-research"])

    def test_a_checkout_directly_under_the_root_is_found(self):
        self.publish("solo")
        self.assertEqual(self.keys(), ["solo"])

    def test_a_repository_without_the_directory_is_not_a_root(self):
        """delta-tool has docs/ and no docs/dashboard. It is not onboarded."""
        (self.repos / "research" / "delta-tool" / "docs").mkdir(parents=True)
        self.assertEqual(self.keys(), [])

    def test_a_file_named_like_the_directory_is_not_a_root(self):
        repo = self.repos / "research" / "odd" / "docs"
        repo.mkdir(parents=True)
        (repo / "dashboard").write_text("not a directory", encoding="utf-8")
        self.assertEqual(self.keys(), [])

    def test_a_label_comes_from_the_directory_name(self):
        self.publish("research/mcp-research")
        found = documents.roots(self.absent, self.repos)
        self.assertEqual(found[0].label, "Mcp Research")

    def test_a_config_line_overrides_a_found_root(self):
        """The one reason to write a line: a label the directory name cannot give."""
        self.publish("research/mcp-research")
        conf = self.dir / "documents.conf"
        conf.write_text("root|mcp-research|MCP|/tmp/elsewhere\n", encoding="utf-8")
        found = documents.roots(conf, self.repos)
        self.assertEqual([(r.key, r.label) for r in found], [("mcp-research", "MCP")])

    def test_a_label_line_is_no_longer_read_and_is_kept_for_the_page_to_name(self):
        """sd:3986: a root's name is its view row, set on the Documents page; the file's line renames nothing."""
        self.publish("research/mcp-research")
        conf = self.dir / "documents.conf"
        conf.write_text("label|mcp-research|MCP\n", encoding="utf-8")
        found = documents.roots(conf, self.repos)
        self.assertEqual([(r.key, r.label) for r in found], [("mcp-research", "Mcp Research")])
        self.assertEqual(found[0].path,
                         self.repos / "research" / "mcp-research" / "docs" / "dashboard")
        self.assertEqual(documents.file_labels(conf), {"mcp-research": "MCP"})

    def test_a_label_line_for_nothing_found_is_inert(self):
        """It never invents a root, least of all a pathless one."""
        conf = self.dir / "documents.conf"
        conf.write_text("label|delta-tool|Delta Tool\n", encoding="utf-8")
        self.assertEqual(documents.roots(conf, self.repos), [])

    def test_a_label_line_does_not_settle_a_contest(self):
        """It says nothing about which directory is meant, which is the question."""
        self.publish("org-a/reports")
        self.publish("org-b/reports")
        conf = self.dir / "documents.conf"
        conf.write_text("label|reports|Reports\n", encoding="utf-8")
        self.assertEqual([r.key for r in documents.roots(conf, self.repos)], [])
        self.assertEqual(sorted(documents.unresolved(conf, self.repos)), ["reports"])

    def test_a_root_line_keeps_its_own_label(self):
        self.publish("research/mcp-research")
        conf = self.dir / "documents.conf"
        conf.write_text("root|mcp-research|From the root line|/tmp/elsewhere\n"
                        "label|mcp-research|From the label line\n", encoding="utf-8")
        found = documents.roots(conf, self.repos)
        self.assertEqual([(r.key, r.label) for r in found],
                         [("mcp-research", "From the root line")])

    def test_a_skip_line_withholds_a_found_root(self):
        self.publish("research/group-research")
        self.publish("research/alpha-research")
        conf = self.dir / "documents.conf"
        conf.write_text("skip|group-research\n", encoding="utf-8")
        self.assertEqual([r.key for r in documents.roots(conf, self.repos)],
                         ["alpha-research"])

    def test_a_three_part_skip_line_withholds_one_file_from_the_list_and_the_server(self):
        # sd:1904: one stale page leaves the tab without deleting it from the checkout.
        repo = self.publish("research/alpha-research")
        for name in ("old.html", "new.html"):
            (repo / "docs" / "dashboard" / name).write_text("<h1>hi</h1>", encoding="utf-8")
        conf = self.dir / "documents.conf"
        conf.write_text("skip|alpha-research|old.html\n", encoding="utf-8")
        found = documents.roots(conf, self.repos)
        self.assertEqual([r.key for r in found], ["alpha-research"])
        self.assertEqual([d["name"] for d in documents.documents(found[0])], ["new.html"])
        self.assertIsNone(documents.resolve("alpha-research", "old.html", conf, self.repos))
        self.assertIsNotNone(documents.resolve("alpha-research", "new.html", conf, self.repos))

    def test_a_retired_base_mirror_page_is_neither_listed_nor_served(self):
        """Lane review of sd:11254: the vault mirror no longer writes
        `base-<kind>.html`, so a page it left freezes; its rows read as
        current. Its own title marks it; any other page stays served."""
        repo = self.publish("research/alpha-research")
        pages = repo / "docs" / "dashboard"
        mirror = ('<!doctype html>\n<html lang="en"><head><meta charset="utf-8">'
                  '<title>Inbox · base mirror</title><style>p{}</style></head>'
                  '<body><h1>Inbox</h1></body></html>\n')
        (pages / "base-tip.html").write_text(mirror, encoding="utf-8")
        (pages / "base-plan.html").write_text("<title>Base plan</title>", encoding="utf-8")
        (pages / "notes.html").write_text(mirror, encoding="utf-8")
        conf = self.dir / "documents.conf"
        conf.write_text("", encoding="utf-8")
        found = documents.roots(conf, self.repos)
        self.assertEqual(sorted(d["name"] for d in documents.documents(found[0])),
                         ["base-plan.html", "notes.html"])
        self.assertIsNone(documents.resolve("alpha-research", "base-tip.html", conf, self.repos))
        self.assertIsNotNone(documents.resolve("alpha-research", "base-plan.html", conf, self.repos))

    def test_a_three_part_skip_line_keeps_a_space_in_the_file_name(self):
        conf = self.dir / "documents.conf"
        conf.write_text("skip|alpha-research| my old report.html \n", encoding="utf-8")
        self.assertEqual(documents._configured(conf).files, {"alpha-research": {"my old report.html"}})

    def test_a_three_part_skip_line_neither_drops_nor_restores_a_root(self):
        # The two-part line still drops the whole root, and a file line for it changes nothing; a file line settles no contest.
        self.publish("research/group-research")
        self.publish("research/alpha-research")
        self.publish("org-a/reports")
        self.publish("org-b/reports")
        conf = self.dir / "documents.conf"
        conf.write_text("skip|group-research\nskip|group-research|a.html\nskip|reports|a.html\n", encoding="utf-8")
        self.assertEqual([r.key for r in documents.roots(conf, self.repos)], ["alpha-research"])
        self.assertEqual(list(documents.unresolved(conf, self.repos)), ["reports"])

    def test_an_absent_repo_root_is_no_roots_not_a_crash(self):
        self.assertEqual(documents.roots(self.absent, self.dir / "nowhere"), [])

    def test_two_checkouts_claiming_one_key_serve_neither(self):
        """The regression: a basename in two groups must not quietly pick one.

        First-wins made the winner depend on glob order, so a new checkout
        sorting earlier repointed an address that already worked.
        """
        self.publish("org-a/reports")
        self.publish("org-b/reports")
        self.assertEqual(self.keys(), [])
        contest = documents.unresolved(self.absent, self.repos)
        self.assertEqual(sorted(contest), ["reports"])
        self.assertEqual(contest["reports"], [
            self.repos / "org-a" / "reports" / "docs" / "dashboard",
            self.repos / "org-b" / "reports" / "docs" / "dashboard",
        ])

    def test_a_top_level_checkout_does_not_quietly_win_the_key(self):
        """`groups` puts the root first, so first-wins handed it the key."""
        self.publish("reports")
        self.publish("org-b/reports")
        self.assertEqual(self.keys(), [])
        self.assertEqual(sorted(documents.unresolved(self.absent, self.repos)),
                         ["reports"])

    def test_a_contest_leaves_the_other_roots_alone(self):
        self.publish("org-a/reports")
        self.publish("org-b/reports")
        self.publish("research/alpha-research")
        self.assertEqual(self.keys(), ["alpha-research"])

    def test_a_root_line_settles_a_contest(self):
        self.publish("org-a/reports")
        self.publish("org-b/reports")
        conf = self.dir / "documents.conf"
        conf.write_text("root|reports|Reports|%s\n"
                        % (self.repos / "org-b" / "reports" / "docs" / "dashboard"),
                        encoding="utf-8")
        self.assertEqual([r.key for r in documents.roots(conf, self.repos)], ["reports"])
        self.assertEqual(documents.unresolved(conf, self.repos), {})

    def test_a_skip_line_settles_a_contest(self):
        self.publish("org-a/reports")
        self.publish("org-b/reports")
        conf = self.dir / "documents.conf"
        conf.write_text("skip|reports\n", encoding="utf-8")
        self.assertEqual([r.key for r in documents.roots(conf, self.repos)], [])
        self.assertEqual(documents.unresolved(conf, self.repos), {})

    def test_a_published_directory_symlinked_out_of_the_checkout_is_not_a_root(self):
        """The regression: enumeration must not grant what nobody asked for.

        Serving a directory outside a checkout is a thing somebody says with a
        `root|` line. A symlink is not somebody saying it, and `within()`
        cannot tell the difference -- it resolves the link and trusts the
        result, which is right for a declared root and no rule for a found one.
        """
        outside = self.dir / "private-reports"
        outside.mkdir()
        (outside / "secret.html").write_text("<h1>not yours</h1>", encoding="utf-8")
        self.link("research/leaky", outside)
        self.assertEqual(self.keys(), [])
        self.assertIsNone(
            documents.resolve("leaky", "secret.html", self.absent, self.repos))

    def test_a_published_directory_symlinked_inside_the_checkout_is_still_a_root(self):
        """The boundary is the checkout, not the literal directory."""
        repo = self.repos / "research" / "tidy"
        built = repo / "build"
        built.mkdir(parents=True)
        (built / "brief.html").write_text("<h1>hi</h1>", encoding="utf-8")
        self.link("research/tidy", built)
        self.assertEqual(self.keys(), ["tidy"])
        self.assertEqual(
            documents.resolve("tidy", "brief.html", self.absent, self.repos),
            (built / "brief.html").resolve())

    def test_a_declared_root_outside_any_checkout_still_resolves(self):
        """`civic` publishes into `reports`. The rule is about found roots only."""
        outside = self.dir / "reports"
        outside.mkdir()
        (outside / "brief.html").write_text("<h1>hi</h1>", encoding="utf-8")
        conf = self.dir / "documents.conf"
        conf.write_text("root|civic|Civic Reports|%s\n" % outside, encoding="utf-8")
        self.assertEqual([r.key for r in documents.roots(conf, self.repos)], ["civic"])
        self.assertEqual(documents.resolve("civic", "brief.html", conf, self.repos),
                         outside / "brief.html")

    def test_a_found_root_resolves_a_file(self):
        """Found and declared roots are the same shape, so serving is unchanged."""
        repo = self.publish("research/gamma-research")
        published = repo / "docs" / "dashboard" / "brief.html"
        published.write_text("<h1>hi</h1>", encoding="utf-8")
        self.assertEqual(
            documents.resolve("gamma-research", "brief.html", self.absent, self.repos),
            published)


class Shipped(unittest.TestCase):
    """The committed `documents.conf.example`, read through the real parser.

    `documents.conf` itself is gitignored; the example beside it shows a
    `root|vault` line. A vault is not a checkout under `REPO_ROOT`, so the
    enumeration never finds it, and this line is the only way it is served
    (sd:1674). The path has a `~` and spaces, which both have to survive.
    """

    def test_the_vault_is_a_configured_root(self):
        with tempfile.TemporaryDirectory() as empty:
            example = Path(documents.__file__).resolve().parents[1] / "documents.conf.example"
            found = {r.key: r for r in documents.roots(example, Path(empty))}
        self.assertIn("vault", found)
        self.assertEqual(found["vault"].label, "Vault")
        self.assertEqual(found["vault"].path,
                         Path.home() / "Documents" / "My Vault" / "docs" / "dashboard")


class Resolving(unittest.TestCase):
    """Every one of these must come back None. A None is a 404."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        # Resolved here because macOS makes /var a symlink to /private/var, and
        # the module compares resolved paths on purpose.
        self.dir = Path(self.tmp.name).resolve()
        self.reports = self.dir / "reports"
        self.reports.mkdir()
        (self.reports / "brief.html").write_text("<h1>hi</h1>", encoding="utf-8")
        self.outside = self.dir / "secret.html"
        self.outside.write_text("<h1>not yours</h1>", encoding="utf-8")
        self.conf = self.dir / "documents.conf"
        self.conf.write_text("root|civic|Civic|%s\n" % self.reports, encoding="utf-8")
        self.repos = self.dir / "repos"
        self.repos.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def get(self, key, name):
        return documents.resolve(key, name, self.conf, self.repos)

    def test_a_configured_file_resolves(self):
        self.assertEqual(self.get("civic", "brief.html"), self.reports / "brief.html")

    def test_an_unconfigured_root_does_not(self):
        self.assertIsNone(self.get("other", "brief.html"))

    def test_a_traversal_does_not(self):
        self.assertIsNone(self.get("civic", "../secret.html"))
        self.assertIsNone(self.get("civic", "..%2Fsecret.html"))

    def test_a_separator_in_the_name_does_not(self):
        self.assertIsNone(self.get("civic", "sub/brief.html"))
        self.assertIsNone(self.get("civic", "/etc/passwd"))

    def test_a_file_that_is_not_html_does_not(self):
        (self.reports / "notes.md").write_text("x", encoding="utf-8")
        self.assertIsNone(self.get("civic", "notes.md"))

    def test_a_dotfile_does_not(self):
        (self.reports / ".hidden.html").write_text("x", encoding="utf-8")
        self.assertIsNone(self.get("civic", ".hidden.html"))

    def test_a_directory_named_like_a_page_does_not(self):
        (self.reports / "folder.html").mkdir()
        self.assertIsNone(self.get("civic", "folder.html"))

    def test_a_symlink_out_of_the_root_does_not(self):
        """The name is clean and the parent is right until the link resolves."""
        os.symlink(self.outside, self.reports / "escape.html")
        self.assertIsNone(self.get("civic", "escape.html"))

    def test_an_absent_file_does_not(self):
        self.assertIsNone(self.get("civic", "nothing.html"))

    def test_an_empty_name_does_not(self):
        self.assertIsNone(self.get("civic", ""))


class Listing(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name).resolve()
        self.reports = self.dir / "reports"
        self.reports.mkdir()
        for name, age in (("old.html", 400), ("new.html", 10)):
            path = self.reports / name
            path.write_text("<h1>%s</h1>" % name, encoding="utf-8")
            stamp = os.stat(path).st_mtime - age
            os.utime(path, (stamp, stamp))
        (self.reports / "README.md").write_text("not html", encoding="utf-8")
        self.conf = self.dir / "documents.conf"
        self.conf.write_text("root|civic|Civic Reports|%s\n" % self.reports, encoding="utf-8")
        self.repos = self.dir / "repos"
        self.repos.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def test_newest_first(self):
        root = documents.roots(self.conf, self.repos)[0]
        self.assertEqual([d["name"] for d in documents.documents(root)],
                         ["new.html", "old.html"])

    def test_only_what_would_be_served_is_listed(self):
        """A listing that offers a link the server then refuses is a lie."""
        root = documents.roots(self.conf, self.repos)[0]
        self.assertNotIn("README.md", [d["name"] for d in documents.documents(root)])

    def test_an_unreadable_root_is_empty_not_an_exception(self):
        root = documents.Root("gone", "Gone", self.dir / "absent")
        self.assertEqual(documents.documents(root), [])


class Policy(unittest.TestCase):
    def test_a_served_document_may_run_only_a_pinned_script(self):
        """The prohibition was absolute until a document needed a diagram (#471).

        An archify diagram page is interactive -- zoom, pan, PNG export -- and
        that is two inline scripts, byte-identical on every such page whatever
        the diagram. So the blanket `no script-src` became `script-src` naming
        those two digests and nothing else (since sd:3593 the foundation's theme
        script is a third), which is a weaker rule than the one
        it replaced and a far stronger one than `'self'`: a document may run the
        script the renderer put there, and no other, because any edit to it
        changes the digest and the browser refuses it.

        Pinned rather than derived per file on purpose. Hashing whatever a
        served page happens to contain would let the page authorize its own
        script, which is the same as not having a policy. Re-measure the pins
        with `dashboard.sh docs --hashes` when archify's bundle changes.
        """
        self.assertIn("default-src 'none'", documents.POLICY)
        sources = [d for d in documents.POLICY.split(";")
                   if d.strip().startswith("script-src ")][0].split()[1:]
        self.assertEqual(sources,
                         [f"'{digest}'" for digest in (*documents.DIAGRAM_SCRIPTS,
                                                       documents.THEME_SCRIPT)])
        for source in sources:
            self.assertRegex(source, r"^'sha256-[A-Za-z0-9+/]{43}='$")

    def test_a_served_document_may_carry_its_own_stylesheet(self):
        """Without this the report renders unstyled, which is the whole point of it."""
        self.assertIn("style-src 'unsafe-inline'", documents.POLICY)

    def test_it_cannot_be_framed_or_post_anywhere(self):
        self.assertIn("frame-ancestors 'none'", documents.POLICY)
        self.assertIn("form-action 'none'", documents.POLICY)


class PerResponsePolicy(unittest.TestCase):
    """A policy belongs to one response, not to the connection that carried it.

    `BaseHTTPRequestHandler` reuses one instance for every request on a
    kept-alive connection. A policy left on `self` would then apply to the next
    page down the same socket: a report's policy governing the dashboard, and
    that policy forbids the dashboard's own script.

    These drive the real `_send` and the real `end_headers`, writing into a
    buffer in place of the socket, so what is asserted is the bytes a browser
    would receive rather than a restatement of the loop.
    """

    def headers(self, policy=None):
        from sd_dashboard.server import Dashboard

        handler = object.__new__(Dashboard)
        handler.command = "HEAD"
        handler.request_version = "HTTP/1.1"
        # `send_response` logs the request line; the handler silences the log
        # but the base class still reads the attribute.
        handler.requestline = "HEAD /documents/civic/brief.html HTTP/1.1"
        handler.client_address = ("127.0.0.1", 0)
        handler.wfile = io.BytesIO()
        handler._headers_buffer = []
        Dashboard._send(handler, 200, b"body", "text/html", policy=policy)
        sent = {}
        for line in handler.wfile.getvalue().decode("latin-1").split("\r\n"):
            name, sep, value = line.partition(":")
            if sep:
                sent[name.strip()] = value.strip()
        return sent

    def test_a_document_response_carries_the_document_policy(self):
        from sd_dashboard.documents import POLICY

        self.assertEqual(self.headers(POLICY)["Content-Security-Policy"], POLICY)

    def test_an_ordinary_response_carries_the_shared_policy(self):
        from sd_dashboard.server import CSP

        self.assertEqual(self.headers()["Content-Security-Policy"], CSP)

    def test_the_next_response_on_the_same_handler_does_not_inherit_it(self):
        from sd_dashboard.documents import POLICY
        from sd_dashboard.server import CSP, Dashboard

        handler = object.__new__(Dashboard)
        handler.command = "HEAD"
        handler.request_version = "HTTP/1.1"
        handler.requestline = "GET / HTTP/1.1"
        handler.client_address = ("127.0.0.1", 0)
        for expected, policy in ((POLICY, POLICY), (CSP, None)):
            handler.wfile = io.BytesIO()
            handler._headers_buffer = []
            Dashboard._send(handler, 200, b"body", "text/html", policy=policy)
            self.assertIn(expected, handler.wfile.getvalue().decode("latin-1"))

    def test_the_other_security_headers_are_untouched(self):
        from sd_dashboard.documents import POLICY

        sent = self.headers(POLICY)
        self.assertEqual(sent["X-Frame-Options"], "DENY")
        self.assertEqual(sent["X-Content-Type-Options"], "nosniff")


#: An opted-in page as an interactive map is built: a pinned library by integrity, a data block, and its own inline script.
APP_PAGE = (
    b'<html><head><script src="https://cdnjs.cloudflare.com/ajax/libs/x/1/x.min.js" integrity="sha256-AAAA"'
    b' crossorigin="anonymous"></script>\r\n<script id="data" type="application/json">{"a": 1}</script>'
    b'</head><body><script>\r\nrender(document.body);\r\n</script></body></html>'
)


def directives(value):
    """A policy as `{directive: [sources]}`, so a test asserts the whole list a directive allows."""
    parsed = {}
    for part in value.split(";"):
        words = part.split()
        if words:
            parsed[words[0]] = words[1:]
    return parsed


class AppPolicy(unittest.TestCase):
    """sd:1502. A `*.app.html` page runs its own script in a sandbox; every other page keeps `POLICY`."""

    def setUp(self):
        self.root = documents.Root("civic", "Civic", Path("/nowhere"), images=("tiles.example.test",))

    def test_an_opted_in_page_runs_in_a_sandbox_without_its_origin(self):
        policy = directives(documents.policy(self.root, "map.app.html", APP_PAGE))
        self.assertEqual(policy["sandbox"], ["allow-scripts", "allow-downloads"])
        self.assertEqual(policy["default-src"], ["'none'"])
        self.assertEqual(policy["connect-src"], ["'none'"])
        self.assertEqual(policy["form-action"], ["'none'"])
        self.assertEqual(policy["frame-ancestors"], ["'none'"])

    def test_its_script_is_the_pinned_host_and_its_own_inline_script_by_digest(self):
        import base64
        import hashlib

        # The parser hands the script LF where the file has CRLF; the digest has to be of what the browser hashes.
        inline = base64.b64encode(hashlib.sha256(b"\nrender(document.body);\n").digest()).decode()
        data = base64.b64encode(hashlib.sha256(b'{"a": 1}').digest()).decode()
        policy = directives(documents.policy(self.root, "map.app.html", APP_PAGE))
        self.assertEqual(sorted(policy["script-src"]),
                         sorted(["https://cdnjs.cloudflare.com", f"'sha256-{inline}'", f"'sha256-{data}'"]))

    def test_its_images_come_from_the_hosts_its_root_names(self):
        policy = directives(documents.policy(self.root, "map.app.html", APP_PAGE))
        self.assertEqual(policy["img-src"],
                         ["data:", "blob:", "https://cdnjs.cloudflare.com", "https://tiles.example.test"])

    def test_any_other_page_keeps_the_no_script_policy_whatever_it_carries(self):
        for name in ("brief.html", "app.html", "map.app.htm.html", "mapapp.html"):
            self.assertEqual(documents.policy(self.root, name, APP_PAGE), documents.POLICY, name)

    def test_an_img_line_names_a_host_and_a_malformed_one_names_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            conf = Path(tmp) / "documents.conf"
            conf.write_text("root|civic|Civic|/tmp/reports\n"
                            "img|civic|tiles.example.test\nimg|civic|tiles.example.test\n"
                            "img|civic|https://evil.example.test\nimg|civic|a.example.test/path\n"
                            "img|civic|*.example.test\nimg|civic|nodot\nimg|civic|b.example.test x\n",
                            encoding="utf-8")
            (root,) = documents.roots(conf, Path(tmp))
        self.assertEqual(root.images, ("tiles.example.test",))


class Pins(unittest.TestCase):
    """sd:14637: a `pin|<key>|<file>|<label>` line pins one opted-in page to Today, and only that page may be framed."""

    def conf(self, text):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        reports = base / "reports"
        reports.mkdir()
        for name in ("board.app.html", "other.app.html", "board.html"):
            (reports / name).write_bytes(APP_PAGE)
        conf = base / "documents.conf"
        conf.write_text(f"root|civic|Civic|{reports}\n" + text, encoding="utf-8")
        return conf, base / "repos"

    def test_every_accepted_pin_line_is_a_bounded_opted_in_page_and_every_other_line_pins_nothing(self):
        """A property test over generated lines: extreme, empty, long, non-ASCII, markup, NUL and traversal fields."""
        rng = random.Random(14637)
        keys = ["civic", "", "Civic", "a" * 200, "../x", "ci/vic", "civic\x00", "ćivic", ".civic", "c<b>", "1", "civic "]
        files = ["board.app.html", "board.html", "", "../board.app.html", "a/board.app.html", "board.app.htm", ".app.html",
                 "BOARD.APP.HTML", "b" * 300 + ".app.html", "board\x00.app.html", "bøard.app.html", "<i>.app.html", "x.app.html"]
        labels = ["Board", "", "x" * 60, "x" * 61, "Bo\x00ard", "Bo\nard", "<script>alert(1)</script>", "Café ☕",
                  " ", " ", "a" * 10000, "Board\x7f"]
        lines = []
        for _ in range(600):
            parts = ["pin", rng.choice(keys), rng.choice(files), rng.choice(labels)]
            lines.append("|".join(parts[:rng.choice([1, 2, 3, 4, 4, 4, 4, 5])]))
        accepted = 0
        for line in lines:
            with tempfile.TemporaryDirectory() as tmp:
                conf = Path(tmp) / "documents.conf"
                conf.write_bytes(line.encode("utf-8", "surrogatepass") + b"\n")
                pins = documents._configured(conf).pins
            # The oracle reads the line as the file does: a newline or U+2028 in a label ends the line there.
            expected = []
            for each in line.splitlines():
                fields = [f.strip() for f in each.split("|")]
                if (len(fields) == 4 and fields[0] == "pin" and documents.NAME.fullmatch(fields[1] + ".html")
                        and documents.NAME.fullmatch(fields[2]) and fields[2].endswith(documents.APP_SUFFIX)
                        and 0 < len(fields[3]) <= documents.PIN_LABEL and fields[3].isprintable()):
                    expected.append(tuple(fields[1:]))
            self.assertEqual(pins, expected[:1], repr(line))
            for key, name, label in pins:
                accepted += 1
                self.assertTrue(documents.NAME.fullmatch(name) and name.endswith(".app.html"), repr(line))
                self.assertTrue(0 < len(label) <= 60 and "\x00" not in label and "|" not in label, repr(line))
                self.assertNotIn("/", key + name)
        self.assertGreater(accepted, 0)

    def test_a_repeated_pin_keeps_the_first_label(self):
        conf, repos = self.conf("pin|civic|board.app.html|Board\npin|civic|board.app.html|Second\n")
        self.assertEqual(documents._configured(conf).pins, [("civic", "board.app.html", "Board")])
        self.assertEqual(documents.pinned(conf, repos),
                         [{"id": "pin-civic-board", "label": "Board", "href": "/documents/civic/board.app.html"}])

    def test_only_the_pinned_opted_in_page_is_framed(self):
        conf, repos = self.conf("pin|civic|board.app.html|Board\npin|civic|board.html|Plain\n")
        (root,) = documents.roots(conf, repos)
        self.assertEqual(root.pins, frozenset({"board.app.html"}))
        self.assertTrue(documents.framed(root, "board.app.html"))
        for name in ("other.app.html", "board.html", "Board.app.html"):
            self.assertFalse(documents.framed(root, name), name)
        self.assertEqual(directives(documents.policy(root, "board.app.html", APP_PAGE))["frame-ancestors"], ["'self'"])
        self.assertEqual(directives(documents.policy(root, "other.app.html", APP_PAGE))["frame-ancestors"], ["'none'"])
        self.assertEqual(documents.policy(root, "board.html", APP_PAGE), documents.POLICY)

    def test_a_skipped_or_missing_page_or_an_unknown_key_is_no_view(self):
        for text in ("pin|civic|board.app.html|Board\nskip|civic|board.app.html\n", "pin|civic|gone.app.html|Gone\n",
                     "pin|nowhere|board.app.html|Board\n"):
            conf, repos = self.conf(text)
            self.assertEqual(documents.pinned(conf, repos), [], text)

    def test_a_malformed_config_or_root_pins_none_and_raises_nothing(self):
        """Review of build 4332: `pinned()` runs on every signed-in page's `/ui/sections.js`, so no config it can be
        handed may raise there. Each line or file below raised from `pinned()` before; a bad root drops its own pin."""
        conf, repos = self.conf("pin|civic|board.app.html|Board\n")
        good = [{"id": "pin-civic-board", "label": "Board", "href": "/documents/civic/board.app.html"}]
        head = conf.read_bytes()
        for tail, expected in ((b"root|bad|Bad|/tmp/a\x00b\npin|bad|board.app.html|Bad\n", good),
                               (b"root|bad|Bad|~nosuchuser-example/x\n", []),
                               (b"label|civic|\xff\xfe\n", [])):
            conf.write_bytes(head + tail)
            self.assertEqual(documents.pinned(conf, repos), expected, tail)

    def test_two_pins_whose_ids_slug_alike_keep_the_first(self):
        conf, repos = self.conf("pin|civic|board.app.html|Board\n")
        reports = conf.parent / "reports"
        (reports / "Board.app.html").write_bytes(APP_PAGE)
        conf.write_text(conf.read_text(encoding="utf-8") + "pin|civic|Board.app.html|Upper\n", encoding="utf-8")
        self.assertEqual([p["label"] for p in documents.pinned(conf, repos)], ["Board"])


class AppServing(BrowserSession):
    """The served bytes: the header a browser receives, and what `/api/` answers a sandboxed page."""

    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        reports = base / "reports"
        reports.mkdir()
        (reports / "map.app.html").write_bytes(APP_PAGE)
        (reports / "brief.html").write_bytes(APP_PAGE)
        conf = base / "documents.conf"
        conf.write_text(f"root|civic|Civic|{reports}\nimg|civic|tiles.example.test\n", encoding="utf-8")
        for name, value in (("CONFIG", conf), ("REPO_ROOT", base / "repos")):
            patcher = patch.object(documents, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_an_opted_in_page_is_served_in_the_sandbox_and_sets_no_cookie(self):
        status, headers, _ = self.request("/documents/civic/map.app.html")
        self.assertEqual(status, 200)
        self.assertTrue(headers["Content-Security-Policy"].startswith("sandbox allow-scripts allow-downloads;"))
        self.assertNotIn("allow-same-origin", headers["Content-Security-Policy"])
        self.assertNotIn("Set-Cookie", headers)

    def test_any_other_page_is_served_under_the_no_script_policy(self):
        status, headers, _ = self.request("/documents/civic/brief.html")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Security-Policy"], documents.POLICY)

    def test_api_refuses_a_sandboxed_origin_even_with_a_valid_session(self):
        # The control first: the same cookie, without an Origin, reads.
        self.assertEqual(self.request("/api/contributions", headers={"Cookie": self.cookie})[0], 200)
        for origin in ("null", "http://other.example.test"):
            for method in ("GET", "HEAD"):
                status, _, _ = self.request("/api/contributions", method=method,
                                            headers={"Cookie": self.cookie, "Origin": origin})
                self.assertEqual(status, 403, (origin, method))

    def pin(self, text="pin|civic|map.app.html|Map\n"):
        conf = documents.CONFIG
        conf.write_text(conf.read_text(encoding="utf-8") + text, encoding="utf-8")

    def test_a_pinned_page_may_be_framed_by_the_dashboard_alone(self):
        self.pin()
        status, headers, _ = self.request("/documents/civic/map.app.html")
        self.assertEqual(status, 200)
        self.assertEqual(headers["X-Frame-Options"], "SAMEORIGIN")
        self.assertEqual(directives(headers["Content-Security-Policy"])["frame-ancestors"], ["'self'"])
        self.assertTrue(headers["Content-Security-Policy"].startswith("sandbox allow-scripts allow-downloads;"))
        self.assertRegex(headers["Last-Modified"], r"^[A-Z][a-z]{2}, \d{2} [A-Z][a-z]{2} \d{4} \d{2}:\d{2}:\d{2} GMT$")

    def test_every_other_document_response_under_a_pinned_root_refuses_framing(self):
        self.pin()
        (Path(documents.CONFIG).parent / "reports" / "other.app.html").write_bytes(APP_PAGE)
        for path, code in (("/documents/civic/other.app.html", 200), ("/documents/civic/brief.html", 200),
                           ("/documents/civic/gone.app.html", 404), ("/documents/civic/map.app.html/", 404)):
            status, headers, _ = self.request(path)
            self.assertEqual(status, code, path)
            self.assertEqual(headers["X-Frame-Options"], "DENY", path)
            self.assertNotIn("Last-Modified", headers, path)
            self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"], path)

    def test_an_unpinned_opted_in_page_refuses_framing(self):
        status, headers, _ = self.request("/documents/civic/map.app.html")
        self.assertEqual(status, 200)
        self.assertEqual(headers["X-Frame-Options"], "DENY")
        self.assertEqual(directives(headers["Content-Security-Policy"])["frame-ancestors"], ["'none'"])

    def today_pins(self, cookie=True):
        status, _, body = self.request("/ui/sections.js", headers={"Cookie": self.cookie} if cookie else None)
        self.assertEqual(status, 200)
        line = next(line for line in body.splitlines() if line.startswith("window.TODAY_PINS = "))
        return json.loads(line[len("window.TODAY_PINS = "):].rstrip(";"))

    def test_sections_names_each_served_pin_to_a_signed_in_page(self):
        self.assertEqual(self.today_pins(), [])
        self.pin("pin|civic|map.app.html|Map <b>\npin|civic|gone.app.html|Gone\n")
        self.assertEqual(self.today_pins(), [{"id": "pin-civic-map", "label": "Map <b>", "href": "/documents/civic/map.app.html"}])
        self.assertEqual(self.today_pins(cookie=False), [])

    def test_a_skipped_pin_is_no_view_and_its_address_refuses_framing(self):
        self.pin("pin|civic|map.app.html|Map\nskip|civic|map.app.html\n")
        self.assertEqual(self.today_pins(), [])
        status, headers, _ = self.request("/documents/civic/map.app.html")
        self.assertEqual((status, headers["X-Frame-Options"]), (404, "DENY"))

    def test_a_config_that_is_not_utf8_leaves_sections_answering(self):
        self.pin()
        documents.CONFIG.write_bytes(documents.CONFIG.read_bytes() + b"label|civic|\xff\xfe\n")
        self.assertEqual(self.today_pins(), [])

    def test_a_config_that_cannot_be_read_as_data_is_a_404_not_a_raise(self):
        """sd:14649: `located` raised ValueError or RuntimeError out of the route; each is a 404 now."""
        for tail in (b"label|civic|\xff\xfe\n", b"root|bad|Bad|~nosuchuser-example/x\n"):
            documents.CONFIG.write_bytes(documents.CONFIG.read_bytes() + tail)
            status, _, _ = self.request("/documents/civic/map.app.html")
            self.assertEqual(status, 404, tail)
            documents.CONFIG.write_bytes(documents.CONFIG.read_bytes().removesuffix(tail))

    def test_an_unreadable_config_pins_nothing(self):
        self.pin()
        os.chmod(documents.CONFIG, 0)
        self.addCleanup(os.chmod, documents.CONFIG, 0o600)
        self.assertEqual(self.today_pins(), [])

    def test_api_still_reads_with_the_dashboards_own_origin(self):
        status, _, _ = self.request("/api/contributions", headers={"Cookie": self.cookie, "Origin": self.base})
        self.assertEqual(status, 200)


if __name__ == "__main__":
    unittest.main()
