"""A brief's Markdown draws the same on both renderers (class pass of sd:11229).

`item-view.js`'s `markdown` is `markup.markdown` ported whole: the item page and Briefs' Details draw a brief with it,
where `/item/<n>` drew it on the server. A partial copy drew links as text, twice in review, so this test draws one
corpus through both and fails on any difference: neither renderer moves alone. The corpus is the subset's every
construct and its extreme inputs. Three server quirks are left out by name, since the port does the plain thing:
a construct nested in another's content (the server leaves its placeholder), a refused link holding a character
that escapes (the server escapes it twice), and a NUL in the text.
"""

from __future__ import annotations

import json
import re
import subprocess
import unittest
from pathlib import Path

from sd_dashboard import markup, v2
from test_v2_today import OSASCRIPT  # type: ignore[import-not-found]

STATIC = Path(v2.__file__).resolve().parent / "static"
JS = "".join((STATIC / name).read_text(encoding="utf-8") for name in ("markup.js", "item-view.js"))

LINKS = ["[ok](https://example.test/a?b=1&c=2)", "[plain](http://example.test)", "[path](/items/7)",
         "[note](obsidian://open?vault=V&file=Briefs%2Fx)", "[upper](OBSIDIAN://OPEN?vault=V)",
         "[enc](obsidian://open?v%61ult=V)", "[blank](obsidian://open?vault)", "[hash](obsidian://open?vault=V#)",
         "[js](javascript:alert(1))", "[data](data:text/html,x)", "[host](//evil.example.test)",
         "[slash](/\\evil.example.test)", "[write](obsidian://open?vault=V&append=x)", "[frag](obsidian://open?vault=V#x)",
         "[new](obsidian://new?vault=V)", "[none](obsidian://open?)", "[mail](mailto:a@example.test)", "[empty]()",
         "[](https://example.test/nolabel)", "[rel](items/7)", "[JS](JAVASCRIPT:alert(1))", "[q](https://example.test/?a=\"b\"&c='d')"]

#: A refused link holding `&`: the server escapes it twice, the port once; `test_a_link_opens_only_...` still reads it.
TWICE = {"[write](obsidian://open?vault=V&append=x)"}

CORPUS = [
    "", "   \n\n  ", "One line.", "Two lines\nof one paragraph.\n\nA second paragraph.",
    "A label [split\nover lines](https://example.test/wrapped) links once its lines join.",
    "# One\n## Two\n### Three\n#### Four\n##### Five\n###### Six\n####### Seven\n#NoSpace\n  # indented",
    "# See [ok](https://example.test/h) and `code`",
    "- a\n- b [li](https://example.test/l)\n* c\n+ d\n1. one\n2) two\n- back",
    "1. one\n```\nrun\n```\n2. two\n\n3) three\n4. four", "0. zero", "007. seven", "1. a\n   - b\n2. c", "9" * 9 + ". x",
    "9" * 10 + ". x", "\uff13. a fullwidth digit",
    "Text then\n- a bullet with no blank line\nand text after it",
    "> quoted [q](https://example.test/q)\n> more\nnot quoted\n>> deep",
    "```\n[not](https://example.test/in-fence) **raw** <b>\n```\nafter\n```python\nopen and never closed",
    "Inline `[not](https://example.test/in-code)` stays code, **strong** and *em* and a*b*c and 2 * 3 * 4.",
    "**unclosed and *lone and `tick", "<script>alert(1)</script> & \"quotes\" 'single' <b>bold</b>",
    "é ñ 你好 😀 *é* **你好** [你好](https://example.test/你好)", "x" * 5000, "word " * 2000,
    "\t\ttabs\r\nwindows\r\n\r\nlines\r\n", "---\nseries: x\nsource: https://example.test/s\n---\n\n# After frontmatter\n\nBody.",
    "---\nnot closed\n\nBody stays.", "-\n- \n1.\n#\n>\n```",
    *(link for link in LINKS if link not in TWICE), " ".join(LINKS[:8]), "\n".join(f"- {link}" for link in LINKS[:12]),
]


class OneRule(unittest.TestCase):
    def test_both_renderers_draw_the_corpus_alike(self):
        script = ("var window = globalThis;\n" + JS + "\nfunction run() { return JSON.stringify("
                  + json.dumps(CORPUS) + ".map(t => window.itemView.markdown(t).text)); }\n")
        result = subprocess.run([OSASCRIPT, "-l", "JavaScript", "-e", script], capture_output=True, text=True, timeout=60,
                                check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        drawn = json.loads(result.stdout)
        self.assertEqual(len(drawn), len(CORPUS))
        for text, mine in zip(CORPUS, drawn, strict=True):
            with self.subTest(text=text[:60]):
                theirs = str(markup.markdown(re.sub(r"\A---\r?\n.*?\r?\n---(?:\r?\n|$)", "", text, count=1, flags=re.S))).replace("&#x27;", "&#39;")
                self.assertEqual(mine, theirs)

    def test_a_link_opens_only_what_the_server_opens(self):
        """The corpus proves parity; this names what must hold whatever the two agree on."""
        script = ("var window = globalThis;\n" + JS + "\nfunction run() { return JSON.stringify("
                  + json.dumps(LINKS) + ".map(t => window.itemView.markdown(t).text)); }\n")
        result = subprocess.run([OSASCRIPT, "-l", "JavaScript", "-e", script], capture_output=True, text=True, timeout=60,
                                check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        linked = [link.split("]")[0][1:] for link, html in zip(LINKS, json.loads(result.stdout), strict=True) if "<a " in html]
        self.assertEqual(linked, ["ok", "plain", "path", "note", "upper", "enc", "blank", "hash", "", "q"])

    def test_a_link_destination_keeps_its_own_text(self):
        """Ruling round on sd:11229: inline code, strong and emphasis ran before links, so a destination holding
        `**3**`, `*b*` or a backtick pair took a placeholder for its text and the link opened another address. A
        destination is the brief's own text, whatever it looks like. (The server's page has the same fault; this
        leaves its corpus, as its nested constructs do.) A label's own `]` inside strong, emphasis or code still
        links: running links first ended such a label at that `]` and drew the link as text."""
        cases = {"[search](https://example.test/search?q=2**3**4)": "https://example.test/search?q=2**3**4",
                 "[em](https://example.test/?a=*b*)": "https://example.test/?a=*b*",
                 "[code](https://example.test/`x`/y)": "https://example.test/`x`/y",
                 "[both](https://example.test/**a`b`c**)": "https://example.test/**a`b`c**",
                 "**[in strong](https://example.test/s)**": "https://example.test/s",
                 "[**a]b**](https://example.test/strong)": "https://example.test/strong",
                 "[*a]b*](https://example.test/em)": "https://example.test/em",
                 "[`a]b`](https://example.test/code)": "https://example.test/code"}
        script = ("var window = globalThis;\n" + JS + "\nfunction run() { return JSON.stringify("
                  + json.dumps(list(cases)) + ".map(t => window.itemView.markdown(t).text)); }\n")
        result = subprocess.run([OSASCRIPT, "-l", "JavaScript", "-e", script], capture_output=True, text=True, timeout=60,
                                check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        for (text, href), drawn in zip(cases.items(), json.loads(result.stdout), strict=True):
            with self.subTest(text=text):
                self.assertIn(f'<a href="{href}" rel="noopener noreferrer nofollow">', drawn)
                self.assertNotIn("\x00", drawn)


    def test_empty_frontmatter_drops_only_itself(self):
        """Lead review of sd:11216: the brief writer accepts empty frontmatter; the strip skipped its closing
        delimiter and ate the body through the next `---` divider, so the first section never showed."""
        cases = ["---\n---\n# Brief\nFirst result.\n\n---\n\nSecond result.\n",
                 "---\r\n---\r\nFirst result.\r\n"]
        script = ("var window = globalThis;\n" + JS + "\nfunction run() { return JSON.stringify("
                  + json.dumps(cases) + ".map(t => window.itemView.markdown(t).text)); }\n")
        result = subprocess.run([OSASCRIPT, "-l", "JavaScript", "-e", script], capture_output=True, text=True, timeout=60,
                                check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        for drawn in json.loads(result.stdout):
            with self.subTest(drawn=drawn):
                self.assertIn("First result.", drawn)

if __name__ == "__main__":
    unittest.main()
