"""The design documents: the renderer, and the pin the served policy rests on.

Two things here can go wrong quietly. The markdown subset is hand-written --
nothing on this machine ships python-markdown and the CI job installs no
extras -- so a construct the documents use but the converter does not support
would render as literal asterisks on a published page. And the diagram pages'
script digests are *pinned* in `documents.py` rather than derived per file, so
an archify upgrade silently leaves them inert unless the pin moves.

Nothing here needs archify, a pack checkout, or a network call: the tests that
would depend on one use a fixture instead of skipping, because a skipped test
fails CI in this repository.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import io
import os
import re
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

import design_docs
from sd_dashboard import documents

#: foundation/theme.js, verbatim. The research plugin pins its copy (THEME_JS in
#: its sd_research_tokens.py) by SHA-256; this one ties the digest in documents.py
#: to the same text without the plugin.
THEME_JS = """// Theme control for foundation UIs: dark (default), light or system.
// Load it in <head> without defer, so the stored choice applies before first paint.
// Any element with data-theme-choice="dark|light|system" becomes a control;
// the selected one gets aria-pressed="true".
(() => {
  const KEY = 'theme';
  const CHOICES = ['dark', 'light', 'system'];
  const root = document.documentElement;

  const read = () => {
    try { const v = localStorage.getItem(KEY); return CHOICES.includes(v) ? v : 'dark'; }
    catch { return 'dark'; }
  };
  const mark = (choice) => {
    document.querySelectorAll('[data-theme-choice]').forEach((el) =>
      el.setAttribute('aria-pressed', String(el.dataset.themeChoice === choice)));
  };
  const apply = (choice) => {
    root.dataset.theme = choice;
    try { localStorage.setItem(KEY, choice); } catch { /* storage blocked: choice lasts this page */ }
    mark(choice);
  };

  root.dataset.theme = read();
  document.addEventListener('DOMContentLoaded', () => mark(root.dataset.theme));
  document.addEventListener('click', (e) => {
    const el = e.target.closest('[data-theme-choice]');
    if (el && CHOICES.includes(el.dataset.themeChoice)) apply(el.dataset.themeChoice);
  });
})();
"""


@contextlib.contextmanager
def house(css: str = ":root{--color-paper:oklch(96% 0.006 250)}", fonts: str = "@font-face{}"):
    """The research plugin's two style modules (sd:13594), as a registered plugin leaves them loaded.

    Each has a file of its own name, as the plugin's do: a check that tells the
    plugin's inputs from the page's reads that name (sd:15326).
    """
    tokens, embedded = types.ModuleType("sd_research_tokens"), types.ModuleType("sd_research_fonts")
    tokens.TOKENS_CSS, tokens.THEME_JS, embedded.FONTS_CSS = css, THEME_JS, fonts
    with tempfile.TemporaryDirectory() as lib:
        for module in (tokens, embedded):
            module.__file__ = str(Path(lib) / f"{module.__name__}.py")
            Path(module.__file__).write_text("")
        with mock.patch.dict(sys.modules, {"sd_research_tokens": tokens, "sd_research_fonts": embedded}):
            yield


@contextlib.contextmanager
def no_research_plugin():
    """A machine with no research plugin registered: none loaded, none in its config."""
    with tempfile.TemporaryDirectory() as config, \
            mock.patch.dict("os.environ", {"XDG_CONFIG_HOME": config}), \
            mock.patch.dict(sys.modules):
        for name in design_docs.HOUSE:
            sys.modules.pop(name, None)
        yield


def setUpModule():
    unittest.enterModuleContext(house())


class Inline(unittest.TestCase):
    """Spans, and the order they have to be applied in."""

    def test_code_span_is_not_markup(self):
        # The reason code is stashed first: these asterisks are content.
        self.assertEqual(design_docs.inline("`**x**`"), "<code>**x**</code>")

    def test_double_backtick_span_may_hold_backticks(self):
        # The citation-anchor form the repository guide spells out.
        rendered = design_docs.inline("`` `a`, in `b` of `c` ``")
        self.assertEqual(rendered, "<code>`a`, in `b` of `c`</code>")
        self.assertEqual(rendered.count("<code>"), 1)

    def test_emphasis_and_strong(self):
        self.assertEqual(design_docs.inline("**a** and *b*"),
                         "<strong>a</strong> and <em>b</em>")

    def test_link_href_is_escaped_and_text_is_rendered(self):
        self.assertEqual(design_docs.inline("[a b](x.html)"),
                         '<a href="x.html">a b</a>')

    def test_angle_brackets_outside_code_are_escaped(self):
        self.assertIn("&lt;script&gt;", design_docs.inline("<script>"))

    def test_angle_brackets_inside_code_are_escaped_too(self):
        self.assertEqual(design_docs.inline("`<b>`"), "<code>&lt;b&gt;</code>")

    def test_underscores_are_not_emphasis(self):
        # Identifiers carry them; treating them as markup would eat names.
        self.assertEqual(design_docs.inline("JOB_SCHEDULE"), "JOB_SCHEDULE")


class Blocks(unittest.TestCase):
    def render(self, text):
        return design_docs.markdown_to_html(text)

    def test_heading_ids_are_unique(self):
        html, headings = self.render("## One\n\ntext\n\n## One\n")
        self.assertEqual([h["id"] for h in headings], ["one", "one-2"])
        self.assertIn('<h2 id="one-2">', html)

    def test_only_headings_are_reported_with_their_level(self):
        _, headings = self.render("# A\n\n## B\n\n### C\n")
        self.assertEqual([(h["level"], h["name"]) for h in headings],
                         [(1, "A"), (2, "B"), (3, "C")])

    def test_table_head_and_body(self):
        html, _ = self.render("| A | B |\n|---|---|\n| 1 | 2 |\n")
        self.assertIn("<th>A</th>", html)
        self.assertIn("<td>1</td>", html)
        self.assertEqual(html.count("<tr>"), 2)

    def test_a_pipe_line_without_a_separator_is_not_a_table(self):
        html, _ = self.render("| not | a table |\n")
        self.assertNotIn("<table>", html)

    def test_lists(self):
        html, _ = self.render("- a\n- b\n")
        self.assertEqual(html, "<ul><li>a</li><li>b</li></ul>")
        html, _ = self.render("1. a\n2. b\n")
        self.assertEqual(html, "<ol><li>a</li><li>b</li></ol>")

    def test_fenced_code_keeps_its_content_verbatim(self):
        html, _ = self.render("```sh\n# **not** bold\n```\n")
        self.assertIn('<code class="language-sh">', html)
        self.assertIn("# **not** bold", html)

    def test_a_heading_inside_a_fence_is_not_a_heading(self):
        html, headings = self.render("```\n## no\n```\n")
        self.assertEqual(headings, [])
        self.assertNotIn("<h2", html)

    def test_blockquote_and_rule(self):
        html, _ = self.render("> quoted\n\n---\n")
        self.assertIn("<blockquote><p>quoted</p></blockquote>", html)
        self.assertIn("<hr>", html)

    def test_diagram_placeholder_survives_conversion(self):
        # build_page substitutes the figure into this after conversion; a
        # paragraph wrapper around it would put the SVG inside a <p>.
        html, _ = self.render("<!--DIAGRAM:x-->\n")
        self.assertEqual(html, "<!--DIAGRAM:x-->")


class Directives(unittest.TestCase):
    def test_diagram_directive_is_replaced(self):
        notes = []
        body = design_docs.expand_diagrams("@diagram x\n", {"x": "<figure/>"}, notes,
                                           design_docs.repo_root(), [])
        self.assertIn("<!--DIAGRAM:x-->", body)
        self.assertEqual(notes, [])

    def test_a_missing_diagram_is_reported_not_raised(self):
        notes, failures = [], []
        body = design_docs.expand_diagrams("@diagram gone\n", {}, notes,
                                           design_docs.repo_root(), failures)
        self.assertNotIn("<!--DIAGRAM:gone-->", body)
        self.assertEqual(len(notes), 1)
        self.assertIn("gone", notes[0])

    def test_a_diagram_with_no_spec_behind_it_fails_the_build(self):
        # Reported but not fatal was the old shape, and it let a document cite
        # a diagram nobody had written while the build exited 0 (#471).
        notes, failures = [], []
        design_docs.expand_diagrams("@diagram gone\n", {}, notes,
                                    design_docs.repo_root(), failures)
        self.assertEqual(failures, ["gone"])

    def test_a_spec_that_exists_but_did_not_render_is_not_counted_twice(self):
        # It was already counted where it failed, and on a machine with no
        # archify nothing failed at all -- the prose still renders there.
        notes, failures = [], []
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / design_docs.SOURCES / "diagrams").mkdir(parents=True)
            (root / design_docs.SOURCES / "diagrams" / "flow.json").write_text("{}")
            design_docs.expand_diagrams("@diagram flow\n", {}, notes, root, failures)
        self.assertEqual(failures, [])

    def test_a_directive_inside_a_fence_is_left_alone(self):
        # Documentation of the directive must not invoke it.
        notes = []
        body = design_docs.expand_diagrams("```\n@diagram x\n```\n", {"x": "<figure/>"},
                                           notes, design_docs.repo_root(), [])
        self.assertIn("@diagram x", body)
        self.assertNotIn("<!--DIAGRAM:x-->", body)

    def test_jobs_directive_inside_a_fence_is_left_alone(self):
        notes = []
        body = design_docs.expand_jobs("```\n@jobs\n```\n", design_docs.repo_root(), notes)
        self.assertIn("@jobs", body)
        self.assertNotIn("| Job |", body)


class JobsTable(unittest.TestCase):
    """The table is generated from the filesystem, which is the whole point.

    These read a fixture folder; the system checkout checks its own examples (sd:6044).
    """

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        examples = self.root / "local-cron-jobs" / "examples"
        examples.mkdir(parents=True)
        (examples / "nightly.job").write_text('JOB_SCHEDULE="0 2 * * *"\nJOB_COMMAND="true"\n')
        (examples / "digest.job").write_text('JOB_SCHEDULE="0 6 * * *"\nJOB_PROMPT="Write the digest"\n')
        self.jobs = sorted(examples.glob("*.job"))

    def test_every_job_file_gets_a_row(self):
        table = design_docs.jobs_table(self.root)
        for job in self.jobs:
            self.assertIn(f"`{job.stem}`", table,
                          f"{job.stem} has no row; the table is generated, so this "
                          f"means jobs_table stopped reading the directory")
        self.assertEqual(table.count("\n|") - 1, len(self.jobs))

    def test_the_stated_count_matches_the_directory(self):
        table = design_docs.jobs_table(self.root)
        self.assertIn(f"*{len(self.jobs)} example job files,", table)

    def test_each_row_names_its_verb(self):
        table = design_docs.jobs_table(self.root)
        for line in table.splitlines():
            if not line.startswith("| `") or "Schedule" in line:
                continue
            self.assertRegex(line, r"\| (agent|shell) \|",
                             f"a job that sets neither verb would be a load failure "
                             f"at run time, not a blank cell: {line}")

    def test_a_checkout_without_the_jobs_folder_skips(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(design_docs.Skip):
                design_docs.jobs_table(Path(tmp))


class ShellValues(unittest.TestCase):
    """The job table reads shell `NAME=value` lines, and nearly-right parsing showed.

    `strip('"')` published `0 6 * * 6"   # Saturdays` as a schedule, and
    reading a key without its value called every shell job that clears
    `JOB_PROMPT` an agent job (#471, found in review).
    """

    def test_a_comment_after_the_value_is_not_part_of_it(self):
        self.assertEqual(design_docs.shell_value('"0 6 * * 6"   # Saturdays'),
                         "0 6 * * 6")

    def test_an_unquoted_value_ends_at_its_comment(self):
        self.assertEqual(design_docs.shell_value("nightly  # every night"), "nightly")

    def test_an_escaped_quote_stays_inside_the_value(self):
        self.assertEqual(design_docs.shell_value('"\\"a b\\" c"'), '"a b" c')

    def test_an_empty_value_is_empty(self):
        self.assertEqual(design_docs.shell_value('""'), "")


class JobVerb(unittest.TestCase):
    def rows(self, text):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "local-cron-jobs" / "examples").mkdir(parents=True)
            (root / "local-cron-jobs" / "examples" / "one.job").write_text(text)
            return [line for line in design_docs.jobs_table(root).splitlines()
                    if line.startswith("| `one`")]

    def test_a_cleared_prompt_does_not_make_a_shell_job_an_agent_job(self):
        # agent-meter's shape: a real command, and JOB_PROMPT set to nothing.
        row = self.rows('JOB_SCHEDULE="0 * * * *"\nJOB_COMMAND="/bin/true"\nJOB_PROMPT=""\n')
        self.assertIn("| shell |", row[0])

    def test_a_prompt_job_reads_as_an_agent_job(self):
        row = self.rows('JOB_SCHEDULE="0 * * * *"\nJOB_PROMPT="/digest"\n')
        self.assertIn("| agent |", row[0])

    def test_the_schedule_carries_no_comment(self):
        row = self.rows('JOB_SCHEDULE="0 6 * * 6"   # Saturdays\nJOB_COMMAND="/bin/true"\n')
        self.assertIn("| `0 6 * * 6` |", row[0])


class SharedInputs(unittest.TestCase):
    """A page is out of date when the code that rendered it changes, too.

    `--check` compared a page against its markdown alone, so a tree built by
    last month's renderer read as current (#471, found in review).
    """

    def test_the_renderer_is_an_input_to_every_page(self):
        self.assertIn(Path(design_docs.__file__).resolve(), design_docs.shared_inputs())

    def test_only_files_that_are_here_are_named(self):
        for path in design_docs.shared_inputs(diagram=True):
            self.assertTrue(path.is_file(), f"{path} is named but absent")

    def test_a_page_depends_on_the_renderer(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / design_docs.SOURCES).mkdir(parents=True)
            page = root / design_docs.SOURCES / "one.md"
            page.write_text("---\ntitle: One\n---\n\nprose\n")
            self.assertIn(Path(design_docs.__file__).resolve(),
                          design_docs.dependencies(page, root))

    def test_an_input_outside_the_checkout_is_named_absolutely(self):
        # There is no repo-relative name for the pack, and the record is a
        # build artefact beside the pages, never shared between machines.
        outside = Path("/somewhere/else/tokens.py")
        self.assertEqual(design_docs.label(outside, Path("/repo")), str(outside))
        self.assertEqual(design_docs.label(Path("/repo/a/b.md"), Path("/repo")), "a/b.md")


class Frontmatter(unittest.TestCase):
    def test_keys_and_body_are_separated(self):
        meta, body = design_docs.frontmatter("---\ntitle: A\n---\nbody\n")
        self.assertEqual(meta["title"], "A")
        self.assertEqual(body.strip(), "body")

    def test_a_document_without_frontmatter_keeps_all_of_it(self):
        meta, body = design_docs.frontmatter("body\n")
        self.assertEqual(meta, {})
        self.assertEqual(body.strip(), "body")


class DiagramType(unittest.TestCase):
    def write(self, text):
        path = Path(self.tmp.name) / "d.json"
        path.write_text(text)
        return path

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_a_known_type_is_returned(self):
        self.assertEqual(design_docs.diagram_type(
            self.write('{"diagram_type": "workflow"}')), "workflow")

    def test_an_unknown_type_is_broken_and_names_the_allowed_list(self):
        # `Broken`, because a spec declaring no schema is wrong everywhere --
        # and `Skip` here was the one malformation the build did not fail on.
        with self.assertRaises(design_docs.Broken) as caught:
            design_docs.diagram_type(self.write('{"diagram_type": "chart"}'))
        for kind in design_docs.TYPES:
            self.assertIn(kind, str(caught.exception))

    def test_the_old_key_is_not_accepted(self):
        # archify names it diagram_type; "type" was this renderer's own bug.
        with self.assertRaises(design_docs.Broken):
            design_docs.diagram_type(self.write('{"type": "workflow"}'))


class ServedPolicy(unittest.TestCase):
    """What documents.py sends for a page in docs/dashboard/."""

    def test_the_policy_names_every_pinned_digest(self):
        self.assertTrue(documents.DIAGRAM_SCRIPTS)
        for digest in documents.DIAGRAM_SCRIPTS:
            self.assertIn(f"'{digest}'", documents.POLICY)

    def test_every_pin_is_a_sha256_digest(self):
        for digest in documents.DIAGRAM_SCRIPTS:
            self.assertRegex(digest, r"^sha256-[A-Za-z0-9+/]{43}=$")

    def test_script_is_allowed_by_digest_and_by_nothing_else(self):
        directive = re.search(r"script-src ([^;]+);", documents.POLICY)
        self.assertIsNotNone(directive, "the policy must name a script-src")
        sources = directive.group(1).split()
        self.assertEqual(sorted(sources),
                         sorted(f"'{d}'" for d in (*documents.DIAGRAM_SCRIPTS,
                                                   documents.THEME_SCRIPT)),
                         "a script source that is not one of the pinned digests "
                         "would let a served document authorize its own script")

    def test_the_foundation_theme_script_is_pinned(self):
        # The research and design pages carry theme.js inline. Unpinned, the
        # policy blocked it and the page hid its Dark/Light/System control.
        self.assertEqual(documents.THEME_SCRIPT,
                         "sha256-PUz0/EtUwWghIyXRLF1gtUh/7ueDKRMcnk6hfQKbOiQ=")
        self.assertIn(f"'{documents.THEME_SCRIPT}'", documents.POLICY)
        self.assertEqual(documents._digest(THEME_JS.encode()), f"'{documents.THEME_SCRIPT}'")

    def test_nothing_else_is_loosened(self):
        self.assertIn("default-src 'none'", documents.POLICY)
        self.assertIn("frame-ancestors 'none'", documents.POLICY)
        self.assertIn("base-uri 'none'", documents.POLICY)
        self.assertIn("form-action 'none'", documents.POLICY)

    def test_images_allow_data_and_blob_only(self):
        # blob: is the diagram's PNG export building an object URL.
        directive = re.search(r"img-src ([^;]+);", documents.POLICY)
        self.assertEqual(sorted(directive.group(1).split()), ["blob:", "data:"])


class FoundationPage(unittest.TestCase):
    """The page shell wears the foundation: its tokens, its theme control, no colour of its own."""

    TOKENS = ":root{--color-paper:oklch(96% 0.006 250)}"

    def page(self, theme_js: str = THEME_JS) -> str:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        source = Path(tmp.name) / "one.md"
        source.write_text("---\ntitle: One\n---\n\n## Part\n\ntext\n")
        return design_docs.build_page(source, {}, self.TOKENS, "", theme_js, [], [],
                                      Path(tmp.name), [])

    def test_diagram_figure_names_foundation_tokens_and_no_colour(self):
        css = design_docs.DIAGRAM_CSS
        self.assertNotRegex(css, r"#[0-9a-fA-F]{3,8}\b|rgba?\(|hsla?\(|oklch\(")
        self.assertNotRegex(css, r"var\([^)]*,", "a var() fallback is a second palette")
        for name in re.findall(r"var\((--[a-z0-9-]+)\)", css):
            self.assertRegex(name, r"^--(color|font|text|space|radius|rule)-", name)

    def test_no_stylesheet_of_its_own_stands_in_for_the_pack(self):
        self.assertFalse(hasattr(design_docs, "FALLBACK_CSS"))

    def test_a_machine_without_the_research_plugin_skips_instead_of_rendering_plain(self):
        config = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.dict("os.environ", {"XDG_CONFIG_HOME": config}))
        self.enterContext(mock.patch.dict(sys.modules))
        del sys.modules["sd_research_tokens"]
        with self.assertRaisesRegex(design_docs.Skip, "ships with the research plugin, which is not registered here"):
            design_docs.house_css()
        self.assertEqual(design_docs.shared_inputs(), [Path(design_docs.__file__).resolve()])

    def test_house_css_hands_over_the_plugins_style_fonts_and_theme_script(self):
        with house(self.TOKENS, "@font-face{font-family:x}"):
            self.assertEqual(design_docs.house_css(), (self.TOKENS, "@font-face{font-family:x}", THEME_JS))

    def test_the_page_carries_the_theme_script_the_policy_allows(self):
        page = self.page()
        scripts = re.findall(r"<script>(.*?)</script>", page, re.S)
        self.assertEqual(len(scripts), 1)
        self.assertLess(page.index("<script>"), page.index("<style>"),
                        "in <head> before the styles, so the choice applies before first paint")
        self.assertIn(documents._digest(scripts[0].encode()), documents.POLICY)

    def test_the_page_offers_the_three_theme_choices(self):
        page = self.page()
        for choice in ("dark", "light", "system"):
            self.assertIn(f'data-theme-choice="{choice}"', page)

    def test_a_pack_without_a_theme_script_gets_no_dead_control(self):
        page = self.page(theme_js="")
        self.assertNotIn("<script", page)
        self.assertNotIn("data-theme-choice", page)


class Hashes(unittest.TestCase):
    """`--hashes` is what says where to move the pin; it must actually measure."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.out = self.root / design_docs.PUBLISHED
        self.out.mkdir(parents=True)

    def digest(self, body):
        return "sha256-" + base64.b64encode(hashlib.sha256(body.encode()).digest()).decode()

    def page(self, name, *bodies, extra=""):
        (self.out / name).write_text(
            '<html><script type="application/json">{"a":1}</script>'
            + "".join(f"<script>{body}</script>" for body in bodies) + f"{extra}</html>")

    def pinned(self, *bodies):
        """Stand in for `documents.DIAGRAM_SCRIPTS`, which is what `--hashes` answers to."""
        return mock.patch.object(documents, "DIAGRAM_SCRIPTS",
                                 tuple(self.digest(b) for b in bodies))

    def builds(self, *builds):
        """Stand in for `documents.DIAGRAM_BUILDS`, each build's scripts, and the pin they make."""
        digests = tuple(tuple(self.digest(b) for b in build) for build in builds)
        stack = contextlib.ExitStack()
        stack.enter_context(mock.patch.object(documents, "DIAGRAM_BUILDS", digests, create=True))
        stack.enter_context(mock.patch.object(documents, "DIAGRAM_SCRIPTS",
                                              tuple(dict.fromkeys(d for build in digests for d in build))))
        return stack

    def test_pages_of_one_pinned_build_pass_beside_another_build(self):
        """sd:14980 review: two Archify builds are pinned while served diagrams carry both. Pages of one
        build named the other build's runtime as "pinned and on no page" and exited 1."""
        self.page("diagram-a.html", "let x=1;", "let y=2;")
        self.page("diagram-b.html", "let x=1;", "let y=2;")
        with self.builds(("let x=1;", "let y=2;"), ("let x=1;", "let z=3;")), self.captured() as printed:
            self.assertEqual(design_docs.hashes(self.root), 0, printed.text)

    def test_pages_that_match_no_whole_build_still_fail(self):
        # One script of a build is no build: archify dropped one, and the other pin matches nothing.
        self.page("diagram-a.html", "let x=1;")
        self.page("diagram-b.html", "let x=1;")
        with self.builds(("let x=1;", "let y=2;"), ("let x=1;", "let z=3;")), self.captured() as printed:
            self.assertEqual(design_docs.hashes(self.root), 1)
        self.assertIn(self.digest("let y=2;"), printed.text)

    def test_the_pinned_scripts_on_every_page_exit_zero(self):
        self.page("diagram-a.html", "let x=1;", "let y=2;")
        self.page("diagram-b.html", "let x=1;", "let y=2;")
        with self.pinned("let x=1;", "let y=2;"), self.captured() as printed:
            code = design_docs.hashes(self.root)
        self.assertEqual(code, 0, printed.text)
        self.assertIn(self.digest("let x=1;"), printed.text)
        self.assertIn("2 distinct script(s) over 2 page(s); 2 shared by all",
                      printed.text)

    def test_the_real_pin_is_what_is_read(self):
        # No stand-in: pages carrying scripts nobody pinned cannot pass.
        self.page("diagram-a.html", "let x=1;", "let y=2;")
        self.page("diagram-b.html", "let x=1;", "let y=2;")
        with self.captured():
            self.assertEqual(design_docs.hashes(self.root), 1)

    def test_a_page_with_its_own_script_fails(self):
        self.page("diagram-a.html", "let x=1;")
        self.page("diagram-b.html", "let x=2;")
        with self.pinned("let x=1;", "let x=2;"), self.captured():
            self.assertEqual(design_docs.hashes(self.root), 1)

    def test_pages_with_no_inline_script_fail(self):
        # Zero digests are trivially "shared by every page"; that exited 0
        # and left the pin pointing at scripts no page carries any more.
        self.page("diagram-a.html")
        self.page("diagram-b.html")
        with self.pinned("let x=1;", "let y=2;"), self.captured() as printed:
            self.assertEqual(design_docs.hashes(self.root), 1)
        self.assertIn("0 distinct script(s)", printed.text)

    def test_one_shared_script_is_not_the_pinned_pair(self):
        # archify dropping one of its two scripts: consistent across the set,
        # and still a pin with a digest in it that nothing matches.
        self.page("diagram-a.html", "let x=1;")
        self.page("diagram-b.html", "let x=1;")
        with self.pinned("let x=1;", "let y=2;"), self.captured() as printed:
            self.assertEqual(design_docs.hashes(self.root), 1)
        self.assertIn(self.digest("let y=2;"), printed.text)

    def test_consistent_scripts_the_pin_does_not_name_fail(self):
        # An archify upgrade: identical on every page, and every page inert
        # under the served policy until the pin moves.
        self.page("diagram-a.html", "let x=3;", "let y=4;")
        self.page("diagram-b.html", "let x=3;", "let y=4;")
        with self.pinned("let x=1;", "let y=2;"), self.captured() as printed:
            self.assertEqual(design_docs.hashes(self.root), 1)
        self.assertIn(self.digest("let x=3;"), printed.text)
        self.assertIn("DIAGRAM_SCRIPTS", printed.text)

    def test_a_script_repeated_on_one_page_is_not_on_every_page(self):
        # Counting occurrences rather than pages read two copies on one page
        # as "2/2 pages" while the other page had none.
        self.page("diagram-a.html", "let x=1;", "let x=1;", "let y=2;")
        self.page("diagram-b.html", "let y=2;")
        with self.pinned("let x=1;", "let y=2;"), self.captured() as printed:
            self.assertEqual(design_docs.hashes(self.root), 1)
        self.assertIn("1/2 pages", printed.text)

    def test_a_json_block_is_never_counted(self):
        self.page("diagram-a.html", "let x=1;")
        with self.captured() as printed:
            design_docs.hashes(self.root)
        self.assertNotIn(self.digest('{"a":1}'), printed.text)

    def test_no_rendered_pages_is_reported_not_raised(self):
        with self.captured():
            self.assertEqual(design_docs.hashes(self.root), 3)

    # -- a tiny stdout capture, so these tests assert on what the verb prints,
    #    which is the whole product of `--hashes`: a line to paste into the pin.
    class _Captured:
        def __init__(self):
            self.text = ""

    def captured(self):
        import contextlib
        import io

        captured = self._Captured()
        outer = self

        class Capture:
            def __enter__(self):
                self.buffer = io.StringIO()
                self.error = io.StringIO()
                self.stack = contextlib.ExitStack()
                self.stack.enter_context(contextlib.redirect_stdout(self.buffer))
                self.stack.enter_context(contextlib.redirect_stderr(self.error))
                return captured

            def __exit__(self, *exception):
                self.stack.close()
                captured.text = self.buffer.getvalue() + self.error.getvalue()
                return False

        del outer
        return Capture()


class Freshness(unittest.TestCase):
    """What `--check` has to notice, which is more than the markdown changing.

    It compared each page against its own `.md` and nothing else, so editing a
    diagram spec or a job file left the page reporting fresh with a stale
    diagram and a stale schedule inside it -- and a diagram page that was never
    written at all passed too, because nothing looked for it (#471, found in
    review). The dependency set is read from the document's directives rather
    than listed anywhere, so it follows an edit that adds or drops one.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.base = time.time()
        (self.root / design_docs.SOURCES / "diagrams").mkdir(parents=True)
        (self.root / "local-cron-jobs" / "examples").mkdir(parents=True)
        (self.root / design_docs.PUBLISHED).mkdir(parents=True)

    def write(self, rel, text=""):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def source(self, stem, body):
        return self.write(f"{design_docs.SOURCES}/{stem}.md",
                          f"---\ntitle: {stem}\n---\n\n{body}\n")

    def touch(self, path, when):
        """`when` orders the fixtures; the clock keeps them after the renderer.

        Every page now depends on `design_docs.py` as well as its markdown, and
        a fixture timestamped in 1970 is older than the checkout -- which is
        the right answer for a real page and the wrong one for a fixture whose
        point is that it is current.
        """
        import os
        os.utime(path, (self.base + when, self.base + when))

    def test_a_diagram_spec_is_a_dependency_of_the_page_that_names_it(self):
        page = self.source("one", "@diagram shape")
        spec = self.write(f"{design_docs.SOURCES}/diagrams/shape.json", "{}")
        self.assertIn(spec, design_docs.dependencies(page, self.root))

    def test_a_diagram_inside_a_fence_is_not_a_dependency(self):
        # A document explaining the syntax prints it, and printing it is not use.
        page = self.source("one", "```\n@diagram shape\n```")
        spec = self.write(f"{design_docs.SOURCES}/diagrams/shape.json", "{}")
        deps = design_docs.dependencies(page, self.root)
        self.assertIn(page, deps)
        self.assertNotIn(spec, deps)

    def test_the_jobs_directive_depends_on_the_files_it_enumerates(self):
        page = self.source("jobs", "@jobs")
        job = self.write("local-cron-jobs/examples/nightly.job", "JOB_SCHEDULE=1\n")
        deps = design_docs.dependencies(page, self.root)
        self.assertIn(job, deps)

    def test_a_page_whose_diagram_spec_moved_ahead_of_it_is_stale(self):
        page = self.source("one", "@diagram shape")
        spec = self.write(f"{design_docs.SOURCES}/diagrams/shape.json", "{}")
        out = self.write(f"{design_docs.PUBLISHED}/one.html", "<html>")
        self.write(f"{design_docs.PUBLISHED}/diagram-shape.html", "<html>")
        self.touch(page, 1000)
        self.touch(out, 2000)
        self.touch(spec, 3000)
        self.assertEqual(design_docs.render(self.root, check=True), 1)

    def test_a_missing_diagram_page_is_stale_even_when_every_document_is_current(self):
        # The failure the old check could not see: exit 0 with the interactive
        # page the document links to absent from the output entirely.
        page = self.source("one", "@diagram shape")
        spec = self.write(f"{design_docs.SOURCES}/diagrams/shape.json", "{}")
        out = self.write(f"{design_docs.PUBLISHED}/one.html", "<html>")
        self.touch(page, 1000)
        self.touch(spec, 1000)
        self.touch(out, 2000)
        targets = dict(design_docs.outputs(self.root, [page]))
        self.assertIn(self.root / design_docs.PUBLISHED / "diagram-shape.html", targets)
        self.assertEqual(design_docs.render(self.root, check=True), 1)

    def test_everything_current_is_not_stale(self):
        page = self.source("one", "@diagram shape")
        spec = self.write(f"{design_docs.SOURCES}/diagrams/shape.json", "{}")
        self.build([page])
        self.touch(page, 1000)
        self.touch(spec, 1000)
        self.assertEqual(design_docs.render(self.root, check=True), 0)

    def build(self, sources):
        """A rendered state: the outputs the manifest says were built."""
        pairs = design_docs.outputs(self.root, sources)
        for target, _ in pairs:
            self.write(f"{design_docs.PUBLISHED}/{target.name}", "<html>")
        names = {target.name for target, _ in pairs}
        design_docs.write_manifest(self.root, self.root / design_docs.PUBLISHED, sources,
                                   names, names)
        self.assertTrue(all(e["complete"] for e in design_docs.read_manifest(
            self.root / design_docs.PUBLISHED).values()))
        for target, _ in pairs:
            self.touch(target, 9000)

    def test_a_deleted_job_file_is_stale_although_every_survivor_is_older(self):
        # The case no comparison of surviving files can reach: the page still
        # lists a job nobody runs, and nothing on disk is newer than the page.
        page = self.source("jobs", "@jobs")
        job = self.write("local-cron-jobs/examples/nightly.job", "JOB_SCHEDULE=1\n")
        self.write("local-cron-jobs/examples/weekly.job", "JOB_SCHEDULE=2\n")
        self.build([page])
        job.unlink()
        self.assertEqual(design_docs.render(self.root, check=True), 1)

    def test_a_new_job_file_is_stale_too(self):
        page = self.source("jobs", "@jobs")
        self.write("local-cron-jobs/examples/nightly.job", "JOB_SCHEDULE=1\n")
        self.build([page])
        self.touch(self.write("local-cron-jobs/examples/weekly.job", "JOB_SCHEDULE=2\n"), 1000)
        self.assertEqual(design_docs.render(self.root, check=True), 1)

    def test_a_build_with_no_manifest_is_stale_rather_than_assumed_fresh(self):
        page = self.source("one", "prose\n")
        self.touch(page, 1000)
        self.touch(self.write(f"{design_docs.PUBLISHED}/one.html", "<html>"), 2000)
        self.assertEqual(design_docs.render(self.root, check=True), 1)

    def test_an_unreadable_manifest_is_read_as_nothing_not_as_a_crash(self):
        self.write(f"{design_docs.PUBLISHED}/{design_docs.MANIFEST}", "{ not json")
        self.assertEqual(design_docs.read_manifest(self.root / design_docs.PUBLISHED), {})

    def test_the_manifest_cannot_be_served(self):
        # The published folder is served by name, and this file is not a page.
        self.assertIsNone(documents.NAME.fullmatch(design_docs.MANIFEST))

    def test_a_withdrawn_document_leaves_a_stale_orphan(self):
        # It stayed published and served for good: the check walked the pages a
        # build would write, so the one nobody writes any more was never looked
        # at, and a rebuild left it alone.
        page = self.source("one", "prose\n")
        self.source("two", "prose\n")
        self.build([page, self.root / design_docs.SOURCES / "two.md"])
        (self.root / design_docs.SOURCES / "two.md").unlink()
        self.assertEqual(design_docs.render(self.root, check=True), 1)

    def test_a_rebuild_withdraws_the_orphan(self):
        page = self.source("one", "prose\n")
        self.build([page, self.source("two", "prose\n")])
        (self.root / design_docs.SOURCES / "two.md").unlink()
        design_docs.render(self.root)
        self.assertFalse((self.root / design_docs.PUBLISHED / "two.html").exists())
        self.assertTrue((self.root / design_docs.PUBLISHED / "one.html").exists())
        self.assertEqual(design_docs.render(self.root, check=True), 0)

    def test_a_page_skipped_for_want_of_the_plugin_is_still_withdrawn_later(self):
        # A skipped page was dropped from the record, so nobody owned it and
        # withdrawing its source left it published for good (sd:13594).
        two = self.source("two", "prose\n")
        self.build([self.source("one", "prose\n"), two])
        published = self.root / design_docs.PUBLISHED
        before = design_docs.read_manifest(published)
        with mock.patch.object(design_docs, "house_css", side_effect=design_docs.Skip("no plugin")):
            design_docs.render(self.root)
            self.assertEqual(design_docs.read_manifest(published), before)
            two.unlink()
            design_docs.render(self.root)
        self.assertFalse((published / "two.html").exists())
        self.assertTrue((published / "one.html").exists())

    def test_only_a_page_the_manifest_named_is_ever_removed(self):
        # The folder is somebody's published tree. A build withdraws what it
        # recorded writing, and nothing else in there is its business.
        page = self.source("one", "prose\n")
        self.build([page])
        stranger = self.write(f"{design_docs.PUBLISHED}/by-hand.html", "<html>")
        design_docs.render(self.root)
        self.assertTrue(stranger.exists())

    def test_withdrawing_every_document_withdraws_every_page(self):
        # The one way to leave a page published for good: the run that should
        # have swept it exited first, on "nothing to render".
        page = self.source("one", "prose\n")
        self.build([page])
        page.unlink()
        self.assertEqual(design_docs.render(self.root, check=True), 1)
        design_docs.render(self.root)
        self.assertFalse((self.root / design_docs.PUBLISHED / "one.html").exists())
        self.assertEqual(design_docs.render(self.root, check=True), 3)

    def test_removing_the_source_folder_withdraws_them_too(self):
        page = self.source("one", "prose\n")
        self.build([page])
        import shutil
        shutil.rmtree(self.root / design_docs.SOURCES)
        design_docs.render(self.root)
        self.assertFalse((self.root / design_docs.PUBLISHED / "one.html").exists())

    def test_nothing_to_render_and_nothing_published_is_still_three(self):
        import shutil
        shutil.rmtree(self.root / design_docs.PUBLISHED)
        self.assertEqual(design_docs.render(self.root), 3)
        self.assertEqual(design_docs.render(self.root, check=True), 3)

    def test_a_document_naming_a_diagram_that_is_gone_is_stale(self):
        page = self.source("one", "@diagram shape")
        spec = self.write(f"{design_docs.SOURCES}/diagrams/shape.json", "{}")
        self.build([page])
        self.touch(page, 1000)
        spec.unlink()
        self.assertEqual(design_docs.render(self.root, check=True), 1)


class FailedBuildCannotCertifyItself(unittest.TestCase):
    """A build that exits 1 must not leave a `--check` that exits 0.

    It did: the manifest recorded what the build set out to write, so a
    document published without its diagram had a current record, a file that
    existed, and a timestamp beating its inputs. Exit 1 then exit 0, and the
    gate a job runs is the second one (#471, found in review).
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        (self.root / design_docs.SOURCES / "diagrams").mkdir(parents=True)
        (self.root / design_docs.SOURCES / "one.md").write_text(
            "---\ntitle: One\n---\n\n@diagram shape\n")
        self.spec = self.root / design_docs.SOURCES / "diagrams" / "shape.json"
        self.spec.write_text('{"diagram_type": "workflow"}')

    def archify(self, writes):
        """Stand in for the renderer: `writes` decides whether it leaves a page.

        `has_archify` is stubbed with it, because the two answer one question
        between them: a class that supplies a renderer is a machine that has
        one, and leaving the real probe in made every assertion here depend on
        whether the machine running the suite had archify installed.
        """
        def run(*args):
            if writes:
                Path(args[3]).write_text("<html>no svg here</html>")
        original = design_docs.archify
        design_docs.archify = run
        self.addCleanup(setattr, design_docs, "archify", original)
        probe = design_docs.has_archify
        design_docs.has_archify = lambda: True
        self.addCleanup(setattr, design_docs, "has_archify", probe)

    def test_a_build_that_failed_leaves_a_check_that_fails(self):
        # `lift` rejects the page archify wrote, which is the shape that let
        # both a written file and a fresh timestamp exist for a failed output.
        self.archify(writes=True)
        self.assertEqual(design_docs.render(self.root), 1)
        self.assertEqual(design_docs.render(self.root, check=True), 1)

    def test_the_page_is_still_written_and_says_what_is_missing(self):
        self.archify(writes=True)
        design_docs.render(self.root)
        page = self.root / design_docs.PUBLISHED / "one.html"
        self.assertTrue(page.exists())
        self.assertIn("shape", page.read_text())

    def test_the_rejected_diagram_page_is_not_left_behind(self):
        self.archify(writes=True)
        design_docs.render(self.root)
        self.assertFalse(
            (self.root / design_docs.PUBLISHED / "diagram-shape.html").exists())

    def test_the_partial_page_is_owned_but_not_complete(self):
        # Two facts, kept apart. Owned, so withdrawing the source withdraws the
        # page; not complete, so `--check` refuses to certify it. Recording
        # only completeness lost the first and left a page published for good.
        self.archify(writes=True)
        design_docs.render(self.root)
        recorded = design_docs.read_manifest(self.root / design_docs.PUBLISHED)
        self.assertIn("one.html", recorded)
        self.assertFalse(recorded["one.html"]["complete"])
        self.assertNotIn("diagram-shape.html", recorded)

    def test_withdrawing_the_source_of_a_partial_page_withdraws_the_page(self):
        self.archify(writes=True)
        design_docs.render(self.root)
        (self.root / design_docs.SOURCES / "one.md").unlink()
        (self.root / design_docs.SOURCES / "two.md").write_text(
            "---\ntitle: Two\n---\n\nprose\n")
        design_docs.render(self.root)
        self.assertFalse((self.root / design_docs.PUBLISHED / "one.html").exists())

    def test_an_older_manifest_without_the_flag_still_reads_as_owned(self):
        out = self.root / design_docs.PUBLISHED
        out.mkdir(parents=True, exist_ok=True)
        (out / design_docs.MANIFEST).write_text('{"one.html": ["docs/design/one.md"]}')
        recorded = design_docs.read_manifest(out)
        self.assertEqual(recorded["one.html"]["inputs"], ["docs/design/one.md"])
        self.assertTrue(recorded["one.html"]["complete"])


class BuildStatus(unittest.TestCase):
    """A diagram that cannot be built has to reach the exit status.

    It printed FAILED and exited 0, so a malformed spec published its document
    without its diagram and every gate above it stayed green (#471, found in
    review). `Skip` keeps its old meaning and its old exit code, because a
    machine without archify rendering the prose is a complete answer.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        (self.root / design_docs.SOURCES / "diagrams").mkdir(parents=True)
        (self.root / design_docs.SOURCES / "one.md").write_text(
            "---\ntitle: One\n---\n\nprose\n")

    def diagrams(self, raiser):
        notes, failures = [], []
        original = design_docs.archify
        design_docs.archify = raiser
        self.addCleanup(setattr, design_docs, "archify", original)
        embeds = design_docs.build_diagrams(
            self.root, self.root / design_docs.PUBLISHED, notes, failures)
        return embeds, notes, failures

    def spec(self, text='{"diagram_type": "workflow"}'):
        (self.root / design_docs.SOURCES / "diagrams" / "shape.json").write_text(text)

    def test_a_rejected_spec_is_a_failure(self):
        self.spec()
        _, notes, failures = self.diagrams(
            lambda *a: (_ for _ in ()).throw(design_docs.Broken("archify render failed")))
        self.assertEqual(failures, ["shape"])
        self.assertIn("FAILED", notes[0])

    def test_unparseable_json_is_a_failure(self):
        self.spec("{ not json")
        _, _, failures = self.diagrams(lambda *a: None)
        self.assertEqual(failures, ["shape"])

    def test_a_spec_declaring_no_schema_is_a_failure(self):
        # Valid JSON, wrong contents. It raised `Skip`, so the one
        # malformation the type check exists to catch was the one that
        # published a document without its diagram and exited 0.
        self.spec('{"diagram_type": "typo"}')
        _, _, failures = self.diagrams(lambda *a: None)
        self.assertEqual(failures, ["shape"])

    def test_a_machine_without_archify_is_not_a_failure(self):
        self.spec()
        _, notes, failures = self.diagrams(
            lambda *a: (_ for _ in ()).throw(design_docs.Skip("archify not found")))
        self.assertEqual(failures, [])
        self.assertIn("SKIP", notes[0])

    def test_the_build_exits_nonzero_when_a_diagram_failed(self):
        self.spec("{ not json")
        code = design_docs.render(self.root)
        self.assertEqual(code, 1)

    def test_the_build_exits_zero_when_nothing_failed(self):
        self.assertEqual(design_docs.render(self.root), 0)


class Palette(unittest.TestCase):
    """Which of archify's palette blocks reach the one element being lifted.

    Substring tests read `[data-preset="editorial"][data-theme="light"]` as a
    light block, and archify writes its presets last, so every published
    diagram came out in the editorial palette (#471, found in audit).
    """

    CSS = (':root,[data-theme="dark"]{--bg:#020617}\n'
           '[data-theme="light"]{--bg:#f8fafc}\n'
           '[data-preset="editorial"][data-theme="light"]{--bg:#f2eee5}')

    def light(self, preset):
        return design_docs.palette_of(
            self.CSS, lambda sel: design_docs.governs(sel, preset, "light"))

    def test_a_preset_block_does_not_supply_another_preset_s_palette(self):
        self.assertEqual(self.light("signal-flow"), {"--bg": "#f8fafc"})

    def test_a_preset_block_does_supply_its_own(self):
        self.assertEqual(self.light("editorial"), {"--bg": "#f2eee5"})

    def test_the_dark_palette_is_the_dark_one(self):
        dark = design_docs.palette_of(
            self.CSS, lambda sel: design_docs.governs(sel, "signal-flow", "dark"))
        self.assertEqual(dark, {"--bg": "#020617"})

    def test_a_comma_list_matches_on_any_arm(self):
        self.assertTrue(design_docs.governs(':root,[data-theme="dark"]', "x", "light"))
        self.assertFalse(design_docs.governs('[data-theme="light"]', "x", "dark"))

    def test_a_selector_qualifying_nothing_relevant_does_not_govern(self):
        self.assertFalse(design_docs.governs(".c-mask", "x", "light"))


#: Archify-shaped pages that are tracked, so `lift` has something to work on in
#: CI. `docs/dashboard/` is gitignored build output: a test that reads only it
#: loops over nothing on a clean checkout and passes having checked nothing.
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "archify"


def lift_pages() -> list[Path]:
    """The tracked fixtures, plus any diagram pages this checkout has built.

    The fixtures come first and are required; the built pages are a bonus on a
    machine that has archify, and CI is not one.
    """
    fixtures = sorted(FIXTURES.glob("diagram-*.html"))
    published = design_docs.repo_root() / design_docs.PUBLISHED
    return fixtures + sorted(published.glob("diagram-*.html"))


class LiftFixtures(unittest.TestCase):
    """The fixture set itself: an empty set would make every loop below vacuous."""

    def test_the_tracked_fixtures_are_there(self):
        fixtures = sorted(FIXTURES.glob("diagram-*.html"))
        self.assertGreaterEqual(len(fixtures), 2, f"no archify fixtures in {FIXTURES}")
        self.assertTrue(set(fixtures) <= set(lift_pages()))


class Lift(unittest.TestCase):
    """The path every embedded diagram takes: a page archify wrote, made portable."""

    def figure(self, name):
        return design_docs.lift((FIXTURES / name).read_text())

    def light(self, figure):
        return figure.split("@media (prefers-color-scheme:dark)", 1)[0]

    def test_a_figure_wraps_the_svg_and_its_own_stylesheet(self):
        figure = self.figure("diagram-signal.html")
        self.assertTrue(figure.startswith('<figure class="diagram"><style>'))
        self.assertTrue(figure.endswith("</svg></figure>"))
        self.assertIn('<svg class="diagram-svg" preserveAspectRatio="xMidYMid meet"', figure)
        self.assertEqual(figure.count("<svg"), 1)

    def test_every_variable_is_resolved_to_a_literal(self):
        for name in ("diagram-signal.html", "diagram-editorial.html"):
            self.assertNotIn("var(", self.figure(name), name)

    def test_the_light_palette_is_inline_and_the_dark_one_is_guarded(self):
        figure = self.figure("diagram-signal.html")
        self.assertIn(".diagram .t-primary{fill: #0f172a;}", self.light(figure))
        self.assertIn(':root:not([data-theme="light"]) .diagram .t-primary{fill: #ffffff;}',
                      figure)
        self.assertIn(':root[data-theme="dark"] .diagram .t-primary{fill: #ffffff;}', figure)

    def test_a_chain_and_a_fallback_both_resolve(self):
        # `--label` is `var(--text-muted)`, which the light block overrides;
        # `--font-sans` is defined nowhere, so its fallback is what is left.
        light = self.light(self.figure("diagram-signal.html"))
        self.assertIn(".diagram .t-muted, .diagram .t-label{fill: #475569; font-family: system-ui;}",
                      light)

    def test_the_diagram_s_own_preset_decides_its_palette(self):
        signal = self.light(self.figure("diagram-signal.html"))
        editorial = self.light(self.figure("diagram-editorial.html"))
        self.assertIn(".diagram .a-default{stroke: #0e7490;", signal)
        self.assertNotIn("#2b2118", signal, "another preset's palette reached the diagram")
        self.assertIn(".diagram .t-primary{fill: #2b2118;}", editorial)
        self.assertNotIn("#0e7490", editorial)

    def test_the_print_palette_does_not_reach_the_screen(self):
        figure = self.figure("diagram-signal.html")
        self.assertNotIn("#000001", figure)
        self.assertNotIn("#fffffe", figure)

    def test_rules_for_classes_the_svg_does_not_use_are_left_behind(self):
        figure = self.figure("diagram-signal.html")
        self.assertNotIn("toolbar", figure.split("<svg", 1)[0])
        self.assertNotIn("box-sizing", figure)
        self.assertNotIn("background", figure)

    def test_a_class_with_no_rule_is_refused(self):
        page = (FIXTURES / "diagram-signal.html").read_text().replace(
            'class="c-mask"', 'class="c-mask c-unstyled"')
        with self.assertRaises(design_docs.Broken) as caught:
            design_docs.lift(page)
        self.assertIn("c-unstyled", str(caught.exception))


class Scoping(unittest.TestCase):
    """What `lift` emits has to stay inside `.diagram` and honour both themes."""

    def setUp(self):
        self.pages = lift_pages()
        # Every test below is a loop over these, and a loop over nothing passes.
        self.assertTrue(self.pages, "no diagram pages to lift")

    def test_every_dark_rule_carries_a_guard(self):
        # The prefix used to be prepended to the joined block, so it attached
        # to the first rule of thirty-five and the rest were unconditional.
        for page in self.pages:
            figure = design_docs.lift(page.read_text())
            dark = re.search(r"@media \(prefers-color-scheme:dark\)\{(.*?)\}\n", figure, re.S)
            self.assertIsNotNone(dark, f"{page.name} emits no dark block")
            rules = [r for r in dark.group(1).split("}") if r.strip()]
            for rule in rules:
                self.assertIn(':root:not([data-theme="light"])', rule,
                              f"{page.name}: an unguarded rule in the dark block")

    def test_the_explicit_dark_trigger_is_emitted_too(self):
        for page in self.pages:
            self.assertIn(':root[data-theme="dark"] .diagram',
                          design_docs.lift(page.read_text()),
                          f"{page.name} honours the OS preference only")

    def test_no_rule_escapes_the_diagram_scope(self):
        # `.diagram a, b{...}` scopes `a` and leaves `b` loose in the page.
        for page in self.pages:
            figure = design_docs.lift(page.read_text())
            style = re.search(r"<style>(.*?)</style>", figure, re.S).group(1)
            # `[^{}@]+` stops at an at-rule's prelude, so the media query's
            # own text is not a selector to check.
            for selector in re.findall(r"(?:^|\}|\{)\s*([^{}@]+?)\s*\{", style):
                for arm in selector.split(","):
                    arm = arm.strip()
                    if not arm:
                        continue
                    self.assertIn(".diagram", arm,
                                  f"{page.name}: `{arm}` is not scoped")


class Injection(unittest.TestCase):
    """A source document may not put raw HTML on a published page."""

    def test_a_line_that_merely_starts_and_ends_as_a_comment_is_escaped(self):
        html, _ = design_docs.markdown_to_html(
            "<!-- --><script>alert(1)</script><!-- -->")
        self.assertNotIn("<script>", html)
        self.assertIn("&lt;script&gt;", html)

    def test_only_the_renderer_s_own_token_survives(self):
        html, _ = design_docs.markdown_to_html("<!--DIAGRAM:x-->")
        self.assertEqual(html, "<!--DIAGRAM:x-->")

    def test_a_source_cannot_forge_the_token(self):
        # It would have a figure substituted into it, twice for a diagram the
        # page already carries.
        body = design_docs.expand_diagrams("<!--DIAGRAM:x-->\n", {"x": "<figure/>"},
                                           [], design_docs.repo_root(), [])
        self.assertNotIn("<!--DIAGRAM:x-->", body)


class Tables(unittest.TestCase):
    def test_an_escaped_pipe_is_content_and_not_a_separator(self):
        rendered = design_docs.table(["| Job | What |", "|---|---|", "| `x` | a \\| b |"])
        self.assertEqual(rendered.count("<td>"), 2)
        self.assertIn("a | b", rendered)

    def test_a_code_span_may_contain_a_pipe(self):
        rendered = design_docs.table(["| A | B |", "|---|---|", "| `a|b` | c |"])
        self.assertEqual(rendered.count("<td>"), 2)

    def test_a_blurb_is_not_cut_at_a_semicolon(self):
        self.assertEqual(
            design_docs.SENTENCE.split("Advance ideas; then stop. Next.", 1)[0],
            "Advance ideas; then stop.")

    def test_a_link_url_is_escaped_once(self):
        self.assertEqual(design_docs.inline("[q](a.html?x=1&y=2)"),
                         '<a href="a.html?x=1&amp;y=2">q</a>')


class Cycles(unittest.TestCase):
    def test_a_variable_defined_in_terms_of_itself_returns(self):
        # It used to loop for ever, and say nothing while it did.
        out = design_docs.resolve_vars("color:var(--a)",
                                       {"--a": "var(--b)", "--b": "var(--a)"})
        self.assertIn("var(", out)  # unresolved, and `lift` refuses it

    def test_a_real_chain_still_resolves(self):
        self.assertEqual(
            design_docs.resolve_vars("color:var(--a)",
                                     {"--a": "var(--b)", "--b": "#fff"}),
            "color:#fff")


class Ownership(unittest.TestCase):
    """Which published files a build may claim, and which it may not.

    Five of these are the audit's: a case-only rename deleting the page just
    written, a build claiming a file it never wrote, a page recorded complete
    without its job table, a document colliding with a diagram page, and a
    source nobody can read crashing both modes (#471).
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        (self.root / design_docs.SOURCES / "diagrams").mkdir(parents=True)
        (self.root / design_docs.PUBLISHED).mkdir(parents=True)

    def source(self, stem, body="prose\n"):
        path = self.root / design_docs.SOURCES / f"{stem}.md"
        path.write_text(f"---\ntitle: {stem}\n---\n\n{body}\n")
        return path

    def published(self, name):
        return self.root / design_docs.PUBLISHED / name

    def test_a_case_only_rename_does_not_delete_the_page_just_written(self):
        page = self.source("Alpha")
        design_docs.render(self.root)
        self.assertTrue(self.published("Alpha.html").exists())
        page.rename(self.root / design_docs.SOURCES / "alpha.md")
        design_docs.render(self.root)
        written = sorted(p.name for p in (self.root / design_docs.PUBLISHED).glob("*.html"))
        self.assertEqual(len(written), 1, f"published: {written}")
        self.assertEqual(design_docs.render(self.root, check=True), 0)

    def test_a_file_this_build_did_not_write_is_never_claimed(self):
        self.source("one")
        stranger = self.published("diagram-x.html")
        stranger.write_text("<html>somebody else's</html>")
        (self.root / design_docs.SOURCES / "diagrams" / "x.json").write_text("{}")
        design_docs.render(self.root)
        recorded = design_docs.read_manifest(self.root / design_docs.PUBLISHED)
        self.assertNotIn("diagram-x.html", recorded)

    def test_a_page_missing_its_job_table_is_not_recorded_complete(self):
        # There is no `local-cron-jobs` here, so `@jobs` cannot be filled.
        self.source("jobs", "@jobs")
        design_docs.render(self.root)
        recorded = design_docs.read_manifest(self.root / design_docs.PUBLISHED)
        self.assertFalse(recorded["jobs.html"]["complete"])
        self.assertEqual(design_docs.render(self.root, check=True), 1)

    def test_a_document_may_not_claim_a_diagram_page_s_name(self):
        self.source("one")
        self.source(f"{design_docs.RESERVED}foo")
        self.assertEqual(design_docs.render(self.root), 1)
        self.assertFalse(self.published(f"{design_docs.RESERVED}foo.html").exists())

    def test_a_source_that_cannot_be_read_is_a_finding_not_a_traceback(self):
        self.source("one")
        (self.root / design_docs.SOURCES / "broken.md").symlink_to(
            self.root / design_docs.SOURCES / "nowhere.md")
        self.assertEqual(design_docs.render(self.root), 1)
        self.assertTrue(self.published("one.html").exists())
        self.assertEqual(design_docs.render(self.root, check=True), 1)


class WithoutArchify(unittest.TestCase):
    """The build and the check have to agree on a machine that has no archify.

    The build exited 0, as the `Skip` contract says it should, and the check
    exited 1 over the same tree on every run (#471, found in audit).
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        (self.root / design_docs.SOURCES / "diagrams").mkdir(parents=True)
        (self.root / design_docs.SOURCES / "one.md").write_text(
            "---\ntitle: One\n---\n\n@diagram shape\n")
        (self.root / design_docs.SOURCES / "diagrams" / "shape.json").write_text(
            '{"diagram_type": "workflow"}')
        original = design_docs.ARCHIFY
        design_docs.ARCHIFY = self.root / "no-archify-here"
        self.addCleanup(setattr, design_docs, "ARCHIFY", original)

    def test_the_build_still_succeeds(self):
        self.assertEqual(design_docs.render(self.root), 0)

    def test_the_check_says_not_configured_rather_than_stale(self):
        design_docs.render(self.root)
        self.assertEqual(design_docs.render(self.root, check=True), 3)

    def test_has_archify_reports_the_absence(self):
        self.assertFalse(design_docs.has_archify())

    def test_the_note_names_the_real_cause(self):
        # It said the spec was missing while the spec was on disk.
        notes = []
        design_docs.expand_diagrams("@diagram shape\n", {}, notes, self.root, [])
        self.assertIn("did not render", notes[0])


class Siblings(unittest.TestCase):
    """Every page carries the other documents' titles, so they are its inputs.

    `--check` read only a page's own directives, so withdrawing or retitling
    one document left every other page published with navigation naming a page
    that is gone -- and certified (#473, found in review).
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        (self.root / design_docs.SOURCES / "diagrams").mkdir(parents=True)

    def source(self, stem, body="prose"):
        path = self.root / design_docs.SOURCES / f"{stem}.md"
        path.write_text(f"---\ntitle: {stem}\n---\n\n{body}\n")
        return path

    def test_a_document_depends_on_its_siblings(self):
        one, two = self.source("one"), self.source("two")
        deps = design_docs.dependencies(one, self.root)
        self.assertIn(two, deps)
        self.assertEqual(deps.count(one), 1)

    def test_a_document_alone_depends_on_no_sibling(self):
        one = self.source("one")
        self.assertEqual([d for d in design_docs.dependencies(one, self.root)
                          if d.suffix == ".md"], [one])

    def test_a_page_this_renderer_writes_is_not_a_sibling(self):
        # `diagram-*.md` is refused by name, and must not become an input either.
        one = self.source("one")
        (self.root / design_docs.SOURCES / "diagram-shape.md").write_text("x")
        self.assertNotIn(self.root / design_docs.SOURCES / "diagram-shape.md",
                         design_docs.dependencies(one, self.root))

    def test_the_recorded_inputs_of_a_page_name_its_siblings(self):
        # The record is what `--check` compares against, so a sibling that is
        # not in it is a sibling no later run can miss.
        self.source("one"), self.source("two")
        design_docs.render(self.root)
        recorded = design_docs.read_manifest(self.root / design_docs.PUBLISHED)
        self.assertIn(f"{design_docs.SOURCES}/two.md", recorded["one.html"]["inputs"])

    def test_withdrawing_a_sibling_makes_the_survivor_stale(self):
        # A control: the orphan sweep already answered 1 for this one, because
        # the withdrawn document leaves its own page behind. It is here so the
        # two paths to the same verdict stay separable.
        self.source("one")
        two = self.source("two")
        self.assertEqual(design_docs.render(self.root), 0)
        two.unlink()
        self.assertEqual(design_docs.render(self.root, check=True), 1)


class CheckWithoutArchifyStillJudges(unittest.TestCase):
    """"Not configured here" may not swallow a finding archify cannot cause.

    The first answer to the build/check contradiction returned 3 for any tree
    holding a diagram spec. CI has no archify, so four real findings came back
    as "not configured" and the leg went green over them (#473, found in CI).
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        (self.root / design_docs.SOURCES / "diagrams").mkdir(parents=True)
        (self.root / design_docs.SOURCES / "one.md").write_text(
            "---\ntitle: One\n---\n\n@diagram shape\n")
        (self.root / design_docs.SOURCES / "diagrams" / "shape.json").write_text(
            '{"diagram_type": "workflow"}')
        original = design_docs.ARCHIFY
        design_docs.ARCHIFY = self.root / "no-archify-here"
        self.addCleanup(setattr, design_docs, "ARCHIFY", original)

    def test_an_unrecorded_page_is_a_verdict_and_not_an_excuse(self):
        # The page is on disk with no manifest entry: archify explains neither.
        out = self.root / design_docs.PUBLISHED
        out.mkdir(parents=True)
        (out / "one.html").write_text("<html>")
        self.assertEqual(design_docs.render(self.root, check=True), 1)

    def test_a_document_claiming_a_reserved_name_is_a_verdict(self):
        design_docs.render(self.root)
        (self.root / design_docs.SOURCES / "diagram-shape.md").write_text(
            "---\ntitle: X\n---\n\nprose\n")
        self.assertEqual(design_docs.render(self.root, check=True), 1)

    def test_only_the_diagram_findings_answer_not_configured(self):
        self.assertEqual(design_docs.render(self.root), 0)
        self.assertEqual(design_docs.render(self.root, check=True), 3)


class WithoutTheResearchPlugin(unittest.TestCase):
    """A tree built with the research plugin, then read or built without it.

    The check called every page stale ("inputs changed: -sd_research_tokens.py")
    and exited 1 without naming the plugin (sd:15326); the build is checked to
    keep its ownership of the pages it cannot redraw (sd:15176).
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        (self.root / design_docs.SOURCES / "diagrams").mkdir(parents=True)
        for stem in ("one", "two"):
            self.source(stem)
        self.assertEqual(design_docs.render(self.root), 0)

    def source(self, stem):
        path = self.root / design_docs.SOURCES / f"{stem}.md"
        path.write_text(f"---\ntitle: {stem}\n---\n\nprose\n")
        return path

    def check(self):
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = design_docs.render(self.root, check=True)
        return code, err.getvalue()

    def test_the_check_answers_not_configured_and_names_the_plugin(self):
        with no_research_plugin():
            code, err = self.check()
        self.assertEqual(code, 3)
        self.assertIn("research plugin", err)

    def test_a_real_finding_still_outranks_the_missing_plugin(self):
        # An orphan is no plugin's doing: it stays a verdict.
        (self.root / design_docs.SOURCES / "two.md").unlink()
        with no_research_plugin():
            code, _ = self.check()
        self.assertEqual(code, 1)

    def test_an_edited_source_is_still_stale(self):
        page = self.root / design_docs.SOURCES / "one.md"
        later = time.time() + 1000
        os.utime(page, (later, later))
        with no_research_plugin():
            code, _ = self.check()
        self.assertEqual(code, 1)

    def test_with_the_plugin_the_same_tree_is_current(self):
        self.assertEqual(self.check()[0], 0)

    def test_a_build_without_the_plugin_keeps_the_pages_and_the_record(self):
        published = self.root / design_docs.PUBLISHED
        record = (published / design_docs.MANIFEST).read_text()
        pages = {p.name: p.read_bytes() for p in published.glob("*.html")}
        with no_research_plugin(), contextlib.redirect_stdout(io.StringIO()):
            design_docs.render(self.root)
        self.assertEqual((published / design_docs.MANIFEST).read_text(), record)
        self.assertEqual({p.name: p.read_bytes() for p in published.glob("*.html")}, pages)
        (self.root / design_docs.SOURCES / "two.md").unlink()
        design_docs.render(self.root)
        self.assertFalse((published / "two.html").exists())
        self.assertTrue((published / "one.html").exists())
        self.assertEqual(self.check()[0], 0)


class ABrokenSpecKeepsBothModesRed(unittest.TestCase):
    """The rebuttal to "a malformed spec deletes an existing target".

    It does, and that is the intent: `diagram-*.html` is this renderer's own
    name, refused to any document, and `docs/dashboard/` is untracked output
    rebuilt from source. What matters is that neither mode certifies the tree
    afterwards, which is what this pins.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        (self.root / design_docs.SOURCES / "diagrams").mkdir(parents=True)
        (self.root / design_docs.SOURCES / "one.md").write_text(
            "---\ntitle: One\n---\n\n@diagram shape\n")
        self.spec = self.root / design_docs.SOURCES / "diagrams" / "shape.json"
        self.spec.write_text('{"diagram_type": "workflow"}')
        def run(*args):
            Path(args[3]).write_text("<html><svg></svg></html>")
        original = design_docs.archify
        design_docs.archify = run
        self.addCleanup(setattr, design_docs, "archify", original)
        probe = design_docs.has_archify
        design_docs.has_archify = lambda: True
        self.addCleanup(setattr, design_docs, "has_archify", probe)

    def test_a_spec_that_stops_parsing_fails_the_build_and_the_check(self):
        design_docs.render(self.root)
        self.spec.write_text("{ not json")
        self.assertEqual(design_docs.render(self.root), 1)
        self.assertEqual(design_docs.render(self.root, check=True), 1)


# -- the documents this repository ships (sd:13545, moved from the system checkout with its checks)

def tree_sources(root):
    return sorted((root / design_docs.SOURCES).glob("*.md"))


def title_problems(root):
    return [f"{path.name} has no title" for path in tree_sources(root)
            if not design_docs.frontmatter(path.read_text())[0].get("title")]


def status_problems(root):
    return [f"{path.name} states nothing about what was verified" for path in tree_sources(root)
            if "## Status" not in design_docs.frontmatter(path.read_text())[1]]


#: A construct the converter's subset does not support, reaching a page as literal punctuation.
LEAKS = ((r"\*\*", "bold markers"), (r"^\s*[-*] ", "a list marker"),
         (r"^\s*\|", "a table row"), (r"^#{1,6} ", "a heading marker"))


def leak_problems(root):
    found = []
    for path in tree_sources(root):
        body = design_docs.frontmatter(path.read_text())[1]
        # The `@jobs` table is the system checkout's; a placeholder row keeps the check off the machine.
        body = re.sub(r"^@jobs\s*$", "| `job` | `0 2 * * *` | shell | Runs. |", body, flags=re.M)
        body = design_docs.expand_diagrams(body, {}, [], root, [])
        html, _ = design_docs.markdown_to_html(body)
        outside = re.sub(r"<pre><code.*?</code></pre>", "", html, flags=re.S)
        outside = re.sub(r"<code>.*?</code>", "", outside, flags=re.S)
        found += [f"{path.name} leaks {what} into the rendered page"
                  for pattern, what in LEAKS if re.search(pattern, outside, re.M)]
    return found


def diagram_problems(root):
    diagrams = root / design_docs.SOURCES / "diagrams"
    return [f"{path.name} names diagram {match.group(1)}, which has no json"
            for path in tree_sources(root)
            for line in design_docs.frontmatter(path.read_text())[1].split("\n")
            if (match := design_docs.DIAGRAM.match(line))
            and not (diagrams / f"{match.group(1)}.json").is_file()]


def link_problems(root):
    stems = {path.stem for path in tree_sources(root)}
    return [f"{path.name} links {target}.html, which no source produces"
            for path in tree_sources(root)
            for target in re.findall(r"\]\(([A-Za-z0-9._-]+)\.html\)", path.read_text())
            if target not in stems]


def citation_problems(root):
    return [f"{path.name} cites {hit}; cite an anchor instead"
            for path in tree_sources(root)
            for hit in re.findall(r"[\w./-]+\.(?:py|sh|js|yml):\d+", path.read_text())]


def paragraphs(path):
    """Each paragraph of a source with its first line number; a fenced block is one paragraph."""
    found: list[tuple[int, str]] = []
    lines: list[str] = []
    start, fenced = 1, False
    for number, line in enumerate(path.read_text().split("\n") + [""], 1):
        if line.lstrip().startswith("```"):
            fenced = not fenced
        if line.strip() or fenced:
            if not lines:
                start = number
            lines.append(line)
        elif lines:
            found.append((start, "\n".join(lines)))
            lines = []
    return found


#: The checkout the documents came from, whose tools they still describe (sd:13545).
ELSEWHERE = "system checkout"
#: A backticked repo-relative file or folder: a slash, then a name with an extension, or a trailing slash.
PATH_SPAN = re.compile(r"`((?:\.?[\w-]+/)+(?:[\w.-]+\.[a-z]+|))[`\s]")


def command_problems(root):
    """A work-item filing the reader copies must run: `sd task add` refuses a task with no priority."""
    return [f"{path.name}:{start} files a work item with no --priority"
            for path in tree_sources(root) for start, text in paragraphs(path)
            for line in text.split("\n")
            if re.search(r"sd task add [\"<-]", line) and "--kind idea" not in line
            and not re.search(r"--priority [1-4N]\b", line)]


def path_problems(root):
    """A path this checkout does not hold is named with the checkout that does; a research repo's numbered
    folder (`10-sources/`) is no path of this checkout."""
    return [f"{path.name}:{start} names {span}, which this checkout does not hold"
            for path in tree_sources(root) for start, text in paragraphs(path)
            for span in PATH_SPAN.findall(text)
            if not (root / span).exists() and not span.startswith(("docs/dashboard/", "docs/work/"))
            and not re.match(r"(\d\d|NN)-", span)
            and ELSEWHERE not in " ".join(text.split())]


def place_problems(root):
    """`this repository` is this pack: a paragraph about a system tool names the system checkout."""
    return [f"{path.name}:{start} says this repository beside a system checkout tool"
            for path in tree_sources(root) for start, text in paragraphs(path)
            if re.search(r"[Tt]his\s+repository", text) and re.search(r"local-[a-z]|adversarial-gate", text)]


CHECKS = (title_problems, status_problems, leak_problems, diagram_problems, link_problems,
          citation_problems, command_problems, path_problems, place_problems)


class TheShippedDocuments(unittest.TestCase):
    """What this repository ships, rendered from this checkout (sd:13545)."""

    def test_the_renderer_reads_this_checkout(self):
        self.assertEqual(design_docs.repo_root(), design_docs.PACK_ROOT)
        names = {path.name for path in tree_sources(design_docs.PACK_ROOT)}
        self.assertTrue({"overview.md", "jobs.md", "coding-workflow.md"} <= names, names)
        self.assertTrue(list((design_docs.PACK_ROOT / design_docs.SOURCES / "diagrams").glob("*.json")))

    def test_the_jobs_table_still_reads_the_system_checkout(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict("os.environ", {"SYSTEM_TOOLS_ROOT": tmp}):
            self.assertEqual(design_docs.jobs_dir(design_docs.PACK_ROOT),
                             Path(tmp) / "local-cron-jobs" / "examples")
            self.assertEqual(design_docs.jobs_dir(Path(tmp) / "fixture"),
                             Path(tmp) / "fixture" / "local-cron-jobs" / "examples")

    def test_every_check_passes(self):
        for check in CHECKS:
            with self.subTest(check=check.__name__):
                self.assertEqual(check(design_docs.PACK_ROOT), [])


class PlantedDocumentFaults(unittest.TestCase):
    """Each check names a fault planted in a temporary tree, so one that stopped looking fails here."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.design = self.root / design_docs.SOURCES
        (self.design / "diagrams").mkdir(parents=True)

    def doc(self, name, text):
        (self.design / name).write_text(text)

    def test_a_clean_tree_has_no_problem(self):
        self.doc("good.md", "---\ntitle: Good\n---\n\n# Good\n\nProse.\n\n@jobs\n\n"
                 "Run `sd task add \"<title>\" --priority 3`; `sd task add` files it.\n\n"
                 "The system checkout runs `tests/gone.sh`.\n\n## Status\n\nChecked.\n")
        for check in CHECKS:
            with self.subTest(check=check.__name__):
                self.assertEqual(check(self.root), [])

    def test_each_fault_is_named(self):
        for name, text, check, problem in (
                ("bare.md", "---\ntitle: Bare\n---\n\nProse only.\n", status_problems,
                 "bare.md states nothing about what was verified"),
                ("untitled.md", "# Untitled\n\n## Status\n", title_problems, "untitled.md has no title"),
                ("d.md", "---\ntitle: D\n---\n\n@diagram nowhere\n\n## Status\n", diagram_problems,
                 "d.md names diagram nowhere, which has no json"),
                ("l.md", "---\ntitle: L\n---\n\nSee [it](gone.html).\n\n## Status\n", link_problems,
                 "l.md links gone.html, which no source produces"),
                ("c.md", "---\ntitle: C\n---\n\nSee tool.sh:42 for it.\n\n## Status\n", citation_problems,
                 "c.md cites tool.sh:42; cite an anchor instead"),
                ("m.md", "---\ntitle: M\n---\n\nA **never closed.\n\n## Status\n", leak_problems,
                 "m.md leaks bold markers into the rendered page"),
                ("a.md", "---\ntitle: A\n---\n\n```sh\nsd task add \"<title>\"\n```\n\n## Status\n",
                 command_problems, "a.md:5 files a work item with no --priority"),
                ("p.md", "---\ntitle: P\n---\n\nIt runs `tests/gone.sh` first.\n\n## Status\n",
                 path_problems, "p.md:5 names tests/gone.sh, which this checkout does not hold"),
                ("w.md", "---\ntitle: W\n---\n\n`local-bin-links` links this\nrepository's tools.\n",
                 place_problems, "w.md:5 says this repository beside a system checkout tool")):
            with self.subTest(name=name):
                for old in self.design.glob("*.md"):
                    old.unlink()
                self.doc(name, text)
                self.assertEqual(check(self.root), [problem])


if __name__ == "__main__":
    unittest.main()
