"""The Markdown a mirror reads: blocks, fences and joined soft wraps (pack sd:11310)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import NamedTuple

from sd_research_publish_targets import FENCE


def source_text(path: Path) -> str:
    """The Markdown a request carries: the file's text as it stands now.

    Read once, at enqueue, and stored in the request, so the drain mirrors
    what was queued and not what the path holds when the drain gets to it.
    Decoded with replacement rather than refused: a stray byte in a brief is
    a brief with one odd character, not a brief that does not publish.
    A source that cannot be read raises (sd:8825): read as "", it queued an
    empty replacement of the mirror.
    """
    return path.read_text(encoding="utf-8", errors="replace")
LIST_ITEM = re.compile(r"^\s*([-*+]|\d{1,9}[.)])(\s+|$)")
RULE = re.compile(r"^\s*(=+|-+|(\*\s*){3,}|(_\s*){3,}|(-\s*){3,})\s*$")


class BlockKind(NamedTuple):
    """A kind of block, read on the text after a line's indent and list
    markers, with an example the tests put at every position (sd:5889)."""

    name: str
    pattern: re.Pattern[str]
    example: str


#: Every block that is its own line, so nothing joins onto it. A list item
#: is not one: its text is a paragraph that may wrap. Indented code is not
#: read here, since it depends on the indent the other kinds strip.
BLOCK_KINDS = (
    BlockKind("ATX heading", re.compile(r"#{1,6}(\s|$)"), "# Heading"),
    BlockKind("setext underline", re.compile(r"=+\s*$"), "==="),
    BlockKind("rule, asterisks", RULE, "* * *"),
    BlockKind("rule, underscores", RULE, "___"),
    BlockKind("rule, hyphens", RULE, "---"),
    BlockKind("quote", re.compile(r">"), "> quoted"),
    BlockKind("table row", re.compile(r".*\|"), "| a | b |"),
    BlockKind("link definition", re.compile(r"\[[^\]]+\]:"), "[ref]: https://example.test/"),
    BlockKind("backtick fence", FENCE, "```python"),
    BlockKind("tilde fence", FENCE, "~~~"),
    BlockKind("HTML pre", re.compile(r"<"), "<pre>"),
    BlockKind("HTML comment", re.compile(r"<"), "<!-- note"),
    BlockKind("HTML processing instruction", re.compile(r"<"), "<?x"),
    BlockKind("HTML declaration", re.compile(r"<"), "<!X"),
    BlockKind("HTML CDATA", re.compile(r"<"), "<![CDATA["),
    BlockKind("HTML block tag", re.compile(r"<"), "<div>"),
    BlockKind("HTML other tag", re.compile(r"<"), "<span>"),
)
#: Indented code, raw until the next blank line like HTML; it cannot
#: interrupt a paragraph.
CODE = re.compile(r"^(    |\t)")
#: The HTML blocks a blank line does not end, each with the text that does:
#: CommonMark's types 1 to 5 (sd:5889).
HTML_RUNS = (
    (re.compile(r"<(pre|script|style|textarea)(\s|>|$)", re.I),
     re.compile(r"</(pre|script|style|textarea)>", re.I)),
    (re.compile(r"<!--"), re.compile(r"-->")),
    (re.compile(r"<\?"), re.compile(r"\?>")),
    (re.compile(r"<![A-Za-z]"), re.compile(r">")),
    (re.compile(r"<!\[CDATA\["), re.compile(r"\]\]>")),
)
#: Two trailing spaces or a backslash: a line break the author asked for.
HARD_BREAK = re.compile(r"(  |\\)\r?$")


def front_matter_end(lines: list[str]) -> int:
    """How many leading lines are YAML front matter, fences included; 0 for none."""
    if lines[0].strip() != "---":
        return 0
    return next((i + 1 for i in range(1, len(lines)) if lines[i].strip() in ("---", "...")), 0)


def opens(text: str, code: bool) -> tuple[re.Pattern[str] | None, bool] | None:
    """`(closer, raw)` for the block `text` opens, or None when it opens none.

    `closer` ends a fence, or an HTML block a blank line does not end, on
    the line it is found in; it is None for such a block closed on its own
    line. `raw` is any other HTML block, or indented code where `code`
    allows it, which a blank line ends. A fence opens at any indent, since
    inside a list item one sits deeper than three spaces.
    """
    body = text.lstrip()
    fence = FENCE.match(text)
    if fence:
        mark = fence.group(1)
        return re.compile(r"^\s*%s{%d,}\s*$" % (re.escape(mark[0]), len(mark))), False
    for start, end in HTML_RUNS:
        found = start.match(body)
        if found:
            return (None if end.search(body, found.end()) else end), False
    if body.startswith("<") or (code and CODE.match(text)):
        return None, True
    return None


def verbatim(line: str, closer: re.Pattern[str] | None, raw: bool,
             code: bool) -> tuple[re.Pattern[str] | None, bool] | None:
    """`(closer, raw)` after `line` when it is copied as it stands, else None.

    `closer` ends the open fence or HTML block, and the line it is found
    in is the block's last; `raw` is a block a blank line ends.
    """
    if closer:
        return (None if closer.search(line) else closer), False
    if not line.strip() or raw:
        return None, raw and bool(line.strip())
    return opens(line, code)


def item_text(line: str) -> str:
    """What follows `line`'s list markers, nested ones too; "" for no item.

    Five or more spaces after a marker open indented code (sd:5889), so
    the text keeps four of them for `opens` to read.
    """
    text = line
    while (item := LIST_ITEM.match(text)) and not RULE.match(text):
        rest = text[item.end():]
        if len(item.group(2)) > 4 and rest:
            return "    " + rest
        text = rest
    return "" if text is line else text


def starts_block(line: str) -> bool:
    """Whether `line` opens a block, whatever its indent: one of
    `BLOCK_KINDS`, or a list item."""
    body = line.lstrip()
    return bool(LIST_ITEM.match(line)) or any(kind.pattern.match(body) for kind in BLOCK_KINDS)


def wrap_column(line: str) -> int | None:
    """The indent a soft-wrapped line after `line` must have to join it.

    A list item's content column, or a paragraph line's own indent. None
    when nothing may join `line`: it is a block other than a list item, or
    it ends in a hard break, which is checked on the line as written.
    """
    if HARD_BREAK.search(line) or "|" in line or RULE.match(line):
        return None
    item = LIST_ITEM.match(line)
    if item:
        # The item's text is read as a line start: `- # Heading` takes
        # no continuation (sd:5889).
        inner = item_text(line)
        return None if inner and starts_block(inner) else item.end()
    return None if starts_block(line) else len(line) - len(line.lstrip())


def soft_wraps_joined(text: str) -> str:
    """`text` with each soft-wrapped paragraph or list item on one line.

    Markdown reads a single newline inside a paragraph as a space, but a
    Notion write keeps it as a `<br />`, so a source wrapped at 100 columns
    arrived as broken lines (sd:5872). Fenced code, YAML front matter,
    HTML, indented code, headings, quotes, tables, rules and definitions
    are kept line for line, at the top level and inside a list item, as is
    a hard break. A line joins only a paragraph or list item whose text
    starts at the line's own indent. Where a line's kind is in doubt it is
    kept, which costs a `<br />` and never a changed meaning.
    """
    lines = text.split("\n")
    start = front_matter_end(lines)
    out = lines[:start]
    closer: re.Pattern[str] | None = None
    raw = False
    column: int | None = None
    for line in lines[start:]:
        kept = verbatim(line, closer, raw, column is None)
        if kept:
            out.append(line)
            closer, raw = kept
            column = None
            continue
        body = line.lstrip()
        if column == len(line) - len(body) and not starts_block(line):
            # Kept as written after its indent, so a hard break it ends in stays.
            out[-1] = out[-1].rstrip() + " " + body
            column = None if HARD_BREAK.search(line) else column
            continue
        out.append(line)
        # A list item's text can itself open a block (sd:5889).
        inner = item_text(line)
        kept = opens(inner, True) if inner else None
        closer, raw = kept or (None, False)
        column = None if kept else wrap_column(line)
    return "\n".join(out)
