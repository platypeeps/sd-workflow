"""Heading normalization follows prose boundaries in publication HTML."""

import html
import re
import unittest
from pathlib import Path

from sd_db.publication_render import build, draft_section
from sd_db.workflow import WorkflowError


class PublicationHeadings(unittest.TestCase):
    def render(self, markdown):
        snapshot = {
            "text": "## Draft\n" + markdown,
            "path": Path("piece/index.md"),
            "hashes": {},
        }
        return build(snapshot, {"title": "Article"}, ".")["html"]

    def headings(self, rendered):
        return re.findall(r'<h([1-6])(?: [^>]*)?>(.*?)</h\1>', rendered)

    def test_fenced_comments_do_not_change_real_heading_levels(self):
        for opening, closing in (
            ("```python", "```"),
            ("~~~python", "~~~"),
            ("````python", "````"),
            ("~~~~python", "~~~~~"),
        ):
            with self.subTest(opening=opening, closing=closing):
                code = "# comment\nprint('<value>')"
                rendered = self.render(
                    f"### Before\n\n{opening}\n{code}\n{closing}\n\n#### After"
                )
                self.assertEqual(self.headings(rendered), [
                    ("1", "Article"), ("2", "Before"), ("3", "After"),
                ])
                self.assertIn(f"<pre><code>{html.escape(code)}</code></pre>", rendered)

    def test_shorter_or_mismatched_fences_keep_comments_inside_code(self):
        for opening, inner, closing in (
            ("````text", "```", "````"),
            ("~~~~", "~~~", "~~~~~"),
            ("```", "~~~", "````"),
            ("~~~", "```", "~~~"),
            ("~~~", "~~~~ trailing text", "~~~"),
        ):
            with self.subTest(opening=opening, inner=inner):
                code = f"alpha\n{inner}\n# comment\nbeta"
                rendered = self.render(
                    f"### Before\n{opening}\n{code}\n{closing}\n#### After"
                )
                self.assertEqual(self.headings(rendered), [
                    ("1", "Article"), ("2", "Before"), ("3", "After"),
                ])
                self.assertIn(f"<pre><code>{html.escape(code)}</code></pre>", rendered)

    def test_real_heading_after_code_sets_the_global_normalization(self):
        rendered = self.render("#### Before\n```\n# comment\n```\n### After")
        self.assertEqual(self.headings(rendered), [
            ("1", "Article"), ("3", "Before"), ("2", "After"),
        ])

    def test_comment_only_document_has_no_prose_headings(self):
        rendered = self.render("~~~\n# comment\n~~~")
        self.assertEqual(self.headings(rendered), [("1", "Article")])
        self.assertIn("<pre><code># comment</code></pre>", rendered)

    def test_prose_only_heading_normalization_is_unchanged(self):
        for depth in (1, 2, 3, 4):
            with self.subTest(depth=depth):
                rendered = self.render("#" * depth + " Before\n" + "#" * (depth + 1) + " After")
                self.assertEqual(self.headings(rendered), [
                    ("1", "Article"), ("2", "Before"), ("3", "After"),
                ])

    def test_short_or_mismatched_fence_still_refuses_unclosed_code(self):
        for markdown in ("````\n# comment\n```", "~~~\n# comment\n```"):
            with self.subTest(markdown=markdown):
                with self.assertRaisesRegex(WorkflowError, "unclosed fenced code block"):
                    self.render("### Before\n" + markdown)

    def test_inline_code_at_a_line_start_is_prose(self):
        rendered = self.render("```x``` marks code.\nSame paragraph.")
        self.assertIn("marks code. Same paragraph.</p>", rendered)
        self.assertNotIn("<pre>", rendered)


class DraftSection(unittest.TestCase):
    """sd:16747: the draft starts at the first standalone heading outside code; the writing pages use the same rule."""

    def build(self, text):
        return build({"text": text, "path": Path("piece/index.md"), "hashes": {}}, {"title": "Article"}, ".")

    def test_an_inline_mention_or_a_fenced_example_publishes_no_notes(self):
        notes = "## Notes\r\nKeep `## Draft` private.\r\n```md\r\n## Draft\r\nsecret\r\n```\r\n"
        built = self.build(notes + "## Draft \r\n\r\nThe prose.\r\n")
        self.assertIn("The prose.", built["html"])
        self.assertNotIn("secret", built["html"])
        self.assertEqual(built["words"], 2)
        for missing in ("", notes, "```x``` is ## Draft", "    ## Draft\n\nIndented code.", "## Draft", "## Draft\n \n"):
            with self.subTest(text=missing), self.assertRaisesRegex(WorkflowError, "nonempty Draft section"):
                self.build(missing)

    def test_only_spaces_and_tabs_close_a_fence_or_make_a_blank_line(self):
        """sd:16842: a no-break space was stripped, so a code line read as the closing fence and notes got out."""
        for space in ("\u00a0", "\u2003", "\u3000", "\x0c", "\x1f"):
            for example in (f"```md\n```{space}\n## Draft\nsecret\n```\n",
                            f"Text\n{space}\n2. more\n   ```md\n## Draft\nsecret\n   ```\n"):
                with self.subTest(space=space, example=example):
                    self.assertIsNone(draft_section(example), "the example is no draft")
                    self.assertEqual(draft_section(example + "\n## Draft\n\nThe prose."), "\nThe prose.")
        self.assertEqual(draft_section("```md\nx\n``` \t\n## Draft\nThe prose."), "The prose.")

    def test_only_spaces_and_tabs_may_follow_the_heading(self):
        """sd:16842: a no-break space after `## Draft` was stripped, so a notes line read as the heading."""
        for space in ("\u00a0", "\u2003", "\u3000", "\x0c", "\x1f"):
            notes = f"## Draft{space}\nsecret\n"
            with self.subTest(space=space):
                self.assertIsNone(draft_section(notes), "the notes line is no draft heading")
                self.assertEqual(draft_section(notes + "\n## Draft\n\nThe prose."), "\nThe prose.")
        for heading in ("## Draft", "## Draft  ", "## Draft\t", "## Draft \t ", "## Draft\r"):
            with self.subTest(heading=heading):
                self.assertEqual(draft_section(f"Notes.\n{heading}\nThe prose."), "The prose.")

    def test_a_fence_that_opens_on_a_list_marker_hides_only_its_example(self):
        for marker in ("- ", "* ", "+ ", "1. ", "10) ", "  - ", "- - ", "-\t"):
            pad = " " * len(marker.expandtabs(4))
            example = f"{marker}```md\n{pad}## Draft\n\n{pad}secret\n{pad}```\n"
            with self.subTest(marker=marker):
                self.assertEqual(draft_section(example + "\n## Draft\n\nThe prose."), "\nThe prose.")
                self.assertIsNone(draft_section(example), "the example is no draft")
        # A line left of the item's text ends the item, and its open fence with it.
        self.assertEqual(draft_section("- ```md\n  example\n\n## Draft\n\nThe prose."), "\nThe prose.")

    def test_a_fence_on_a_list_continuation_ends_with_its_item(self):
        """sd:16747 review: the fence kept no indent, so one left open hid the real heading below the list."""
        for item, indent in (("- item", 2), ("1. item", 3), ("10) item", 4), ("- a\n  - b", 4), ("- a\n  - b", 2),
                             ("- - a", 2), ("- a\n  - b\n    - c", 6), ("-", 2), ("-      code", 2), ("- item\n", 2)):
            pad = " " * indent
            for end in ("", f"{pad}```\n"):
                example = f"{item}\n{pad}```md\n{pad}## Draft\n\n{pad}secret\n{end}"
                with self.subTest(item=item, indent=indent, closed=bool(end)):
                    self.assertEqual(draft_section(example + "\n## Draft\n\nThe prose."), "\nThe prose.")
                    self.assertIsNone(draft_section(example), "the example is no draft")
        # Below the list, or a rule of spaced dashes, an indented fence is the document's own, not an item's.
        for above in ("- item\n\nText.\n", "- - -\n", "* * *\n"):
            with self.subTest(above=above):
                self.assertIsNone(draft_section(above + "  ```md\n## Draft\nsecret\n  ```\n"))

    def test_a_line_that_opens_no_list_item_gives_a_fence_no_indent(self):
        """sd:16747 review: a Setext underline read as an empty item, so a fenced heading below it read as the draft."""
        fenced = "```md\n## Draft\nsecret\n"
        for above, pad in (("Title\n-", 2), ("Title\n  -", 3), ("Text\n*", 2), ("Text\n+", 2), ("Text\n1.", 3),
                           ("Text\n2. more", 3), ("-\n", 2), ("1.\n", 3), ("Text\n    more\n-", 2)):
            example = f"{above}\n{' ' * pad}{fenced}{' ' * pad}```\n"
            with self.subTest(above=above):
                self.assertIsNone(draft_section(example), "the example is no draft")
                self.assertEqual(draft_section(example + "\n## Draft\n\nThe prose."), "\nThe prose.")
        # Each of these does open an item, and the item's open fence ends with it.
        for above, pad in (("Text\n- item", 2), ("Text\n1. item", 3), ("Title\n\n-", 2), ("# Title\n-", 2),
                           ("Title\n===\n-", 2), ("Title\n-\n-", 2), ("```\ncode\n```\n-", 2), ("- item\n-", 2),
                           ("2. item", 3), ("> quote\n-", 2), ("* * *\n-", 2), ("Text\n# Title\n-", 2),
                           ("Text\n> quote\n-", 2), ("    code\n-", 2)):
            with self.subTest(above=above):
                item = f"{above}\n{' ' * pad}```md\n{' ' * pad}example\n"
                self.assertEqual(draft_section(item + "\n## Draft\n\nThe prose."), "\nThe prose.")

    def test_a_numbered_item_below_a_continued_one_hides_only_its_example(self):
        """sd:16810: an unindented line that continues an item read as the document's text, so `2.` opened no item."""
        for above, pad in (("1. item\ncontinued\n2. ", 3), ("- item\ncontinued\n2. ", 3),
                           ("- a\n  - b\ncontinued\n2. ", 3), ("1. item\n\n   text\ncontinued\n2. ", 3),
                           ("1. item\n   ```\n   code\n   ```\n   text\ncontinued\n2. ", 3),
                           ("- a\n  - b\n  2. ", 5), ("1. item\ncontinued\n   ", 3), ("<!-- note -->\n2. ", 3),
                           ("1. item\n<https://example.test>\n2. ", 3), ("1. item\n<em>more</em>\n2. ", 3)):
            example = f"{above}```md\n{' ' * pad}## Draft\n{' ' * pad}secret\n"
            with self.subTest(above=above):
                self.assertIsNone(draft_section(example + " " * pad + "```\n"), "the example is no draft")
                for end in (" " * pad + "```\n", ""):  # an item's open fence ends with the item
                    self.assertEqual(draft_section(example + end + "\n## Draft\n\nThe prose."), "\nThe prose.")
        # The example's closing fence read as an opening one, so the document's next fence showed its notes.
        self.assertIsNone(draft_section("1. item\ncontinued\n2. ```\n   x\n   ```\n```\n## Draft\nsecret\n```\n"))
        # Here the unindented line continues no item, so `2.` is its text and the fence is the document's.
        for above in ("1. item\n\ntext\n2. more", "1. # Title\ntext\n2. more", "1. ```\n   code\ntext\n2. more",
                      "1. ***\ntext\n2. more", "1.\ntext\n2. more", "1.     code\ntext\n2. more"):
            with self.subTest(above=above):
                self.assertIsNone(draft_section(above + "\n   ```md\n## Draft\nsecret\n   ```\n"))

    def test_an_html_block_hides_its_lines(self):
        """sd:16864: a list in a comment read as the document's, and so did a heading in it."""
        for block in ("<!-- a\n- item\n-->\n  ```md\n## Draft\nsecret\n  ```\n", "<!--\n\n## Draft\nsecret\n-->\n",
                      "<div>\n## Draft\nsecret\n</div>\n", "<pre>\n\n## Draft\nsecret\n</pre>\n",
                      '<img src="x">\n## Draft\nsecret\n', "</span>\n<!--\n\n```md\n-->\n## Draft\nsecret\n```\n",
                      "<\u212a>\n```md\n\n## Draft\nsecret\n```\n"):  # the Kelvin sign is no ASCII letter
            with self.subTest(block=block):
                self.assertIsNone(draft_section(block), "the lines in the block are no draft")
                self.assertEqual(draft_section(block + "\n## Draft\n\nThe prose."), "\nThe prose.")

    def test_a_lower_case_cdata_line_opens_no_html_block(self):
        """sd:16864 review: it read as a block that took the fence below it, so the fenced notes got out."""
        for line in ("<![cdata[", "<![CData["):
            with self.subTest(line=line):
                example = f"{line}\n```md\n]]>\n\n## Draft\nsecret\n```\n\n    ```\n"
                self.assertIsNone(draft_section(example), "the example is no draft")
                built = self.build(example + "\n## Draft\n\nThe prose.")
                self.assertIn("The prose.", built["html"])
                self.assertNotIn("secret", built["html"])
        self.assertEqual(draft_section("<![CDATA[\n```md\n]]>\n## Draft\nThe prose."), "The prose.")

    def test_a_lone_self_closed_pre_tag_gives_no_draft(self):
        """sd:16864 review: text by CommonMark 4.6, a block to its parsers, and each wrong guess let notes out."""
        for tag in ("<pre/>", "<script/>", "<STYLE/>", "<textarea/>", "- <pre/>"):
            for notes in ("## Draft\nsecret\n", "```md\n\n## Draft\nsecret\n```\n\n    ```\n"):
                with self.subTest(tag=tag, notes=notes), self.assertRaisesRegex(WorkflowError, "nonempty Draft section"):
                    self.build(f"{tag}\n{notes}\n## Draft\n\nThe prose.")
        for tag in ("text\n<pre/>", "</pre>", "<pre-x/>"):
            with self.subTest(tag=tag):
                self.assertEqual(draft_section(f"{tag}\n\n## Draft\nThe prose."), "The prose.")

    def test_a_lone_tag_below_a_quote_gives_no_draft(self):
        """sd:16864: the tag is the quote's text or opens a block, and each wrong guess let notes out."""
        for quote in ("> text", "> text\n>     more", "> text\n    more", "> ---", "> ```md", "> # Title", ">", "- > text"):
            for notes in ("## Draft\nsecret\n", "```md\n\n## Draft\nsecret\n```\n"):
                with self.subTest(quote=quote, notes=notes):
                    self.assertIsNone(draft_section(f"{quote}\n<span>\n{notes}\n## Draft\n\nThe prose."))
        self.assertEqual(draft_section("> text\n\n<span>\n\n## Draft\nThe prose."), "The prose.")

    def test_an_html_block_below_an_item_ends_it(self):
        """sd:16864: it read as the item's text, so the fence below it was the item's and notes got out."""
        for block in ("<!-- private\n-->", "<div>", "</div>", "<hr/>", "<PRE></PRE>", "<!DOCTYPE html>", "<?php ?>"):
            example = f"- item\n{block}\n  ```md\n## Draft\nsecret\n  ```\n"
            with self.subTest(block=block):
                self.assertIsNone(draft_section(example), "the example is no draft")
                self.assertEqual(draft_section(example + "\n## Draft\n\nThe prose."), "\nThe prose.")
