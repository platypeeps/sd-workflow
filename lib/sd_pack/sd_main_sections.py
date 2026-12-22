"""`sd store`'s Markdown: rendering values, reading headings and editing one section (pack sd:11310)."""

from __future__ import annotations

import math
import pathlib
import re

from sd_main_base import Refusal, UsageError

# --- rows as notes ---------------------------------------------------------
#
# `get` and `list --full` print a row as a note: its fields
# as a frontmatter block, then the body. The block is rendered by the line, never
# round-tripped through a parser, so a value that needs quoting is quoted.


#: A value needing quotes to survive a YAML reader: one holding a colon-space,
#: opening a wikilink, a flow collection or a comment, or bounded by spaces.
#: The corpus quotes exactly these, so writing them bare is what breaks it.
# Every shape that changes meaning, or stops parsing, when written bare.
#
# Three halves are deliberately not folded into the character class. `- ` and
# `? ` need their following space: they open a sequence entry and a complex
# key, while `-3` and `?x` are ordinary scalars, and quoting a bare leading
# dash would turn every negative number in the vault into a string. `^[-?=]$`
# is the same three characters standing alone, which *is* an indicator. `:$` is
# a trailing colon, which makes the whole value read as a mapping key.
#
# This list was not derived by reading the specification. Two hand-written
# enumerations of it were each incomplete -- the second still missed a leading
# `'`, a trailing `:`, and an embedded tab -- so it is derived by brute force
# instead: `test_no_short_value_over_the_yaml_indicators_breaks_a_real_parser`
# renders every string up to length three over the indicator alphabet, plus a
# random sample of longer ones, and parses each with PyYAML.
NEEDS_QUOTING = re.compile(
    r":\s|:$|\s#|\t|^[-?]\s|^[-?=]$|^[,\]}\[{>|&*!%@`#']|^\s|\s$")


def render_value(value: str) -> str:
    """A scalar as a note's frontmatter spells it.

    Quoting is not cosmetic here. `source-brief: [[2026-08-15 - Daily Intel
    Brief]]` and a `description:` holding a sentence colon both stop parsing
    when emitted bare.

    Two classes are **refused** rather than encoded, because this writer's
    counterpart is `frontmatter()`, which strips quotes without unescaping
    anything. A value it could not read back is a value this must not write:

    * A control character -- a newline above all. A value carrying `\n` would
      make its line two, silently inserting a physical line into the block.
    * A double quote. The quoted form would be `\\"`, and the reader's
      `.strip('"')` hands back the backslash. Refusing beats writing a value
      the store cannot read back; the corpus quotes plenty of scalars and none
      of them nest a quote.
    """

    for bad, why in (('"', "a double quote, which the reader strips without unescaping"),):
        if bad in value:
            raise Refusal(f"the value holds {why}; it cannot be stored and read back unchanged")
    control = next((c for c in value if c == "\n" or c == "\r" or (ord(c) < 32 and c != "\t")), None)
    if control is not None:
        raise Refusal(
            f"the value holds {control!r}, a control character;"
            " a frontmatter scalar is one line and this would make it two")
    if value == "" or not NEEDS_QUOTING.search(value):
        # A plain scalar takes a backslash literally, so an unquoted value may
        # carry one and does.
        return value
    if "\\" in value:
        # Inside double quotes YAML processes escapes, so `"a \\ b"` reaches a
        # real parser as an invalid escape and `"a \\b"` as a backspace. This
        # writer's own reader would hand the value back unchanged, which is
        # what made the case look safe -- but the vault is read by Obsidian and
        # by every other tool pointed at it, and emitting YAML only this reader
        # can parse is a failure.
        raise Refusal(
            "the value needs quoting and holds a backslash; inside quotes YAML reads"
            " that as an escape, so the note would not parse for anything but this reader")
    return '"' + value + '"'


def frontmatter_span(text: str) -> tuple[list[str], int, int]:
    """`(lines, first, close)` -- the block's line indices, ends excluded.

    `first` is the index after the opening `---` and `close` the index of the
    closing one, so `lines[first:close]` is the block and `lines[close]` is the
    fence. Refuses rather than guesses: a note with no block is a note `add`
    should have written, and inventing a block on `set` would turn an edit into
    a creation.
    """

    lines = text.splitlines(keepends=True)
    if not lines or lines[0].rstrip() != "---":
        raise Refusal("the note has no `---` frontmatter block to edit")
    for index in range(1, len(lines)):
        # `rstrip()` of all trailing whitespace, never `strip()`. Trailing
        # space is tolerated deliberately, and a test pins it: what makes a
        # fence a fence is where it starts, not what follows it. An **indented**
        # `---` is content inside a block scalar, not the closing fence: YAML
        # indents a block scalar's body, so a `---` within one is always
        # indented and a fence never is. Matching `.strip()` closed the block
        # at the wrong line, and a field write then inserted a new `key: value`
        # into the middle of the note's prose while leaving the real field in
        # place -- a corrupted note carrying a duplicate key.
        if lines[index].rstrip() == "---":
            return lines, 1, index
    raise Refusal("the note's frontmatter block is never closed")


#: A `{{name}}` placeholder in a template. Matched greedily enough to catch a
#: misspelling, because the failure this prevents is a typo shipping literal
#: `{{titel}}` into every note a plugin ever adds.
PLACEHOLDER = re.compile(r"\{\{([^{}]*)\}\}")

#: A line of a note as a renderer splits it: CommonMark ends a line at `\n`,
#: `\r\n` or `\r`. `str.splitlines` also breaks at a form feed, U+0085,
#: U+2028 and five more, so the scan read `text<FF>```` as a fence opener a
#: renderer never sees, and a write turned the character into a line end.
NOTE_LINE = re.compile(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+")

#: CommonMark's whitespace on a line, with the line's own ending. `str.strip`
#: and `\s` also take NBSP and every Unicode space, which a renderer reads as
#: text: a fence run followed by one closes nothing, a line holding one is
#: not blank.
MARKDOWN_SPACE = " \t\r\n"


def renderer_lines(text: str, *, keepends: bool = False) -> list[str]:
    """`text` by the line, split where a renderer splits it (`NOTE_LINE`)."""

    lines = NOTE_LINE.findall(text)
    return lines if keepends else [line.rstrip("\r\n") for line in lines]


def blank_line(line: str) -> bool:
    return not line.strip(MARKDOWN_SPACE)


#: A Markdown H2 as a *renderer* sees it: CommonMark permits up to three
#: leading spaces, and ends the `##` with a space, a tab or the line's end
#: (sd:10962: `##\tScore` and a bare `##` render as headings). `body_headings`
#: deliberately reads column 0 only; this is the pattern that refuses section
#: text and that `note_heading_lines` finds headings by, so the two agree.
SMUGGLED_HEADING = re.compile(r"^ {0,3}##(?:[ \t]|[\r\n]*$)")

#: A fence run on a line that does not start with it: an indented fence, one
#: on a list marker's or a quote's line. A renderer reads such a fence by the
#: block it sits in, which a line scan does not model (sd:10962).
NESTED_FENCE = re.compile(r"^[ \t>*+\-0-9.)]*?[ \t>*+\-0-9.)](?:`{3,}|~{3,})")

#: A code span: a backtick run closed by a run of the same length. Its text
#: is literal, so a `%%`, `$$` or fence run inside one opens nothing.
CODE_SPAN = re.compile(r"(?<!`)(`+)(?!`).*?(?<!`)\1(?!`)")

#: CommonMark's kind 6 HTML block: a block-level tag name, open or closing.
HTML_BLOCK_TAG = re.compile(
    r"^ {0,3}</?(?:address|article|aside|base|basefont|blockquote|body|caption"
    r"|center|col|colgroup|dd|details|dialog|dir|div|dl|dt|fieldset|figcaption"
    r"|figure|footer|form|frame|frameset|h[1-6]|head|header|hr|html|iframe"
    r"|legend|li|link|main|menu|menuitem|nav|noframes|ol|optgroup|option|p"
    r"|param|search|section|source|summary|table|tbody|td|tfoot|th|thead|title"
    r"|tr|track|ul)(?:[\s>]|/>|$)", re.IGNORECASE)

#: CommonMark's kind 7: any complete open or closing tag alone on its line.
#: An autolink (`<https://x>`) or a `<` in prose is neither kind.
HTML_LONE_TAG = re.compile(
    r"^ {0,3}(?:<[A-Za-z][A-Za-z0-9-]*"
    r"(?:\s+[A-Za-z_:][A-Za-z0-9_.:-]*(?:\s*=\s*(?:[^\s\"'=<>`]+|'[^']*'|\"[^\"]*\"))?)*"
    r"\s*/?>|</[A-Za-z][A-Za-z0-9-]*\s*>)\s*$")


#: A math block's opener: `$$` at the start of a line, as CommonMark indents a
#: block. A `$$` later in prose (`pay $$ for it`) is text, never an opener.
MATH_OPENER = re.compile(r"^ {0,3}\$\$")


def outside_code_spans(line: str) -> str:
    return CODE_SPAN.sub("", line)


#: An HTML block's start, and what ends it, as CommonMark reads them: a comment,
#: a `script`/`pre`/`style`/`textarea` block, a processing instruction, CDATA and
#: a declaration end at their marker, any other tag at a blank line ("").
RAW_HTML_STARTS = (
    (re.compile(r"^ {0,3}<!--"), "-->"),
    (re.compile(r"^ {0,3}<(script|pre|style|textarea)(?=[\s>]|$)", re.IGNORECASE), "</{0}>"),
    (re.compile(r"^ {0,3}<\?"), "?>"),
    (re.compile(r"^ {0,3}<!\[CDATA\["), "]]>"),
    (re.compile(r"^ {0,3}<![A-Za-z]"), ">"),
    (HTML_BLOCK_TAG, ""),
    (HTML_LONE_TAG, ""),
)


def raw_html_start(line: str) -> tuple[re.Match[str], str] | None:
    """The HTML block `line` starts, as `(match, end)`; `None` for inline HTML."""

    for start, end in RAW_HTML_STARTS:
        if match := start.match(line):
            return match, end
    return None


def raw_block_start(line: str) -> tuple[str, int] | None:
    """The raw block `line` opens and leaves open: `(what ends it, where to look)`.

    The end is a marker searched from that column on, `""` for a blank line,
    or `%%`/`$$` for an Obsidian comment or a math block, which an odd count
    on one line leaves open; a math block only on a `MATH_OPENER` line. `None` when the line opens none, or closes the
    one it opens (`<!-- x -->`, `%%c%%`).
    """

    if html := raw_html_start(line):
        match, end = html
        end = end.format(*match.groups()).lower()
        if end and end in line[match.end():].lower():
            return None
        return end, match.end()
    rest = outside_code_spans(line)
    tokens = ("%%", "$$") if MATH_OPENER.match(line) else ("%%",)
    toggles = sorted((rest.find(token), token) for token in tokens if rest.count(token) % 2)
    return (toggles[0][1], 0) if toggles else None


def raw_block_ends(line: str, end: str, at: int) -> bool:
    """Whether `line`, from column `at`, ends the raw block `raw_block_start` named.

    `raw_block_start` reads the opening line itself, so a later line is read whole.
    """

    if not end:
        return blank_line(line)
    if end in ("%%", "$$"):
        return line[at:].count(end) % 2 == 1
    return end in line[at:].lower()


#: A fenced code block's delimiter: three or more backticks or tildes, indented
#: by up to three spaces, with an optional info string. The **run length** is
#: the part that matters and the part a `startswith` check throws away: a
#: ```` fence is closed only by four or more backticks, which is exactly how a
#: tip quotes a ``` block inside one. Treating every run as equivalent closed
#: the outer fence on the inner one and left `note_heading_lines` reading a
#: fenced `## Score` as the real heading.
CODE_FENCE = re.compile(r"^ {0,3}(?P<marker>`{3,}|~{3,})(?P<info>.*)$")


def refuse_protected(kind: dict[str, object], field: str, verb: str) -> None:
    """The verb is passed in because both write verbs call this.

    A refusal from `sd store add` that said "not writable through `sd store
    set`" named a command the caller had not run.
    """

    protected = kind.get("protected-fields") or []
    assert isinstance(protected, list)
    if field in protected:
        raise Refusal(
            f"`protected-fields` declares {field!r};"
            f" it is not writable through `sd store {verb}`")


def refuse_below_floor(kind: dict[str, object], field: str, value: str) -> None:
    """`floor`, checked on the write and never on the read.

    A floor enforced at read time would leave the under-floor note on disk and
    call the store clean, which is the shape of a filter pretending to be a
    gate.
    """

    floors = kind.get("floor") or {}
    assert isinstance(floors, dict)
    if field not in floors:
        return
    try:
        number = float(value)
    except ValueError:
        raise Refusal(
            f"`floor` bounds {field!r}, so its value must be a number, not {value!r}") from None
    # `float` accepts `nan`, `inf` and `-inf`, and `nan` compares False against
    # everything -- so a floor of 6 lets `nan` through while refusing 5. A
    # bound that any value can step over by spelling itself strangely is the
    # vacuous shape this rollout keeps finding, so the non-finite values are
    # refused by name rather than compared.
    if not math.isfinite(number):
        raise Refusal(
            f"`floor` bounds {field!r}, so its value must be a finite number, not {value!r}")
    if number < floors[field]:
        raise Refusal(f"`floor` puts {field!r} at {floors[field]} or above; {value!r} is under it")


def refuse_human_only(kind: dict[str, object], status: str, remedy: str) -> None:
    """A status the manifest reserves for a person.

    There is deliberately no `--force`: it would make the key decorative and
    read in every review as though it protected something; the person is the
    operator on the dashboard. `set --approval` lifts nothing: the operator
    made the decision there, and `records.move_approved` checks it (sd:14364).
    """

    actions = kind.get("human-only") or {}
    assert isinstance(actions, dict)
    for action, reserved in actions.items():
        if reserved == status:
            raise Refusal(
                f"`human-only` reserves {action!r} (status {status!r}) for a person; {remedy}")


def check_title(title: str) -> str:
    """A title names one file directly in its kind's base, and nowhere else.

    Containment is the whole check, not a list of forbidden characters: a
    title whose `.md` file would not sit directly in the base is refused, so
    `a/b`, `../escaped` and the three degenerate names exit 2 before any write.
    The library refuses them too, as a refusal rather than a usage error.
    """

    base = pathlib.PurePosixPath("base")
    if title in {"", ".", ".."} or (base / f"{title}.md").parent != base:
        raise UsageError(f"{title!r} is not a note title")
    return title


def declared_sections(kind: dict[str, object]) -> list[str]:
    sections = kind.get("sections") or {}
    assert isinstance(sections, dict)
    order = sections.get("order") or []
    assert isinstance(order, list)
    return [str(title) for title in order]


def body_headings(body: str) -> list[str]:
    return [line[3:].strip() for line in renderer_lines(body) if line.startswith("## ")]


def fence_step(line: str, fence: str) -> str | None:
    """The fence state after `line`, from `fence` before it; `None` when it is no fence line.

    A closing fence must match the marker that opened it, and be at least as
    long, with no info string.
    """

    if not (match := CODE_FENCE.match(line)):
        return None
    run, info = match.group("marker"), match.group("info")
    if not fence:
        # A backtick fence's info string may not itself hold a backtick;
        # that line is not an opener at all.
        return fence if run[0] == "`" and "`" in info else run
    # Only spaces and tabs may follow a closing run; an NBSP there is an info string.
    if run[0] == fence[0] and len(run) >= len(fence) and blank_line(info):
        return ""
    return fence


def raw_block_headings(lines: list[str], start: int,
                       outside: set[int]) -> tuple[list[tuple[int, int]], list[int]]:
    """Each `## ` line inside a raw block, with the line that opened the block;
    and each block's opening line whose block holds a fence line.

    A block opens only on a line read `outside` a fence, and not on the line
    that ends the block before it. A renderer reads a fence line inside the
    block as the block's text, where the scan opens or closes a fence by it;
    a block that ends before any fence line is one they read alike.
    """

    found: list[tuple[int, int]] = []
    fenced: list[int] = []
    raw: tuple[str, int, int] | None = None     # (end, column, line) of an open raw block
    for index in range(start, len(lines)):
        line = lines[index]
        if raw is not None:
            if SMUGGLED_HEADING.match(line):
                found.append((index, raw[2]))
            if CODE_FENCE.match(line) and raw[2] not in fenced:
                fenced.append(raw[2])
            if raw_block_ends(line, raw[0], 0):
                raw = None
            continue
        if index in outside and (opened := raw_block_start(line)):
            raw = (*opened, index)
    return found, fenced


def indent_of(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def indented_fence_reads_alike(lines: list[str], index: int) -> bool:
    """Whether a renderer ends the fence an indented opener at `index` starts
    where the scan does: at its closer, every line before it blank or indented
    as far as the opener, and no other fence run among them.

    Such a fence ends at its closer whether it sits in a list item, which a
    less indented line would end, or at the top level.
    """

    fence = fence_step(lines[index], "") or ""
    for line in lines[index + 1:]:
        if blank_line(line):
            continue
        if indent_of(line) < indent_of(lines[index]):
            return False
        if fence_step(line, fence) == "":
            return True
        if line.lstrip()[:3] in ("```", "~~~"):
            return False
    return False


def note_heading_lines(lines: list[str], start: int) -> list[tuple[int, str]]:
    """Every `## ` heading in a note, by line index, with fenced ones skipped.

    `body_headings` reads a *template*, where a fence holding a `## ` line is
    not a case that arises: a template is written by the plugin author and
    checked against `sections.order`. This reads a *note*, whose sections hold
    whatever anyone put there -- and a tip is prose about commands, so a fenced
    block is the normal case rather than the exotic one. A splice that mistook
    a fenced `## ` for a heading would end the section early and write the rest
    of somebody's code sample into the section after it.

    The corpus carries no such line today (207 notes across the four bases, all
    clear). That is why this is written now rather than after one appears:
    nothing stops Obsidian or a hand edit from adding one, and the failure is
    silent and destroys a note.

    A closing fence must match the marker that opened it, so a ``` block
    quoting a ~~~ line stays one block.

    `SMUGGLED_HEADING`, not `startswith("## ")`: CommonMark renders a heading
    indented by up to three spaces, so `   ## Score` reaches Obsidian as a
    heading. A column-zero scan does not see it, and the two disagreeing is the
    whole failure -- the reader would miss the section and `set-section` would
    then *create* a second `## Score` below the one already on screen.
    `parse_sections` refuses the same wider shape in incoming text for exactly
    this reason.


    A heading this scan reads as code is trusted only where no renderer can
    end the fence sooner (sd:10962): a section edit ends at the next heading
    it finds, so a heading it missed is overwritten with the section above.
    A fence in a list item ends with the item, and an HTML block, a math
    block or an Obsidian comment takes fence lines as its own text. This is
    a line scan, not a renderer, so when the note holds a fenced heading
    line after such a block (`NESTED_FENCE`, an indented opener a renderer
    may end sooner, a raw block holding a fence line), it refuses and names
    the line rather than guess. A block that ends before any fence line,
    and an indented fence that closes in place, read alike to both.

    The other direction too (review of sd:10962): a `## ` line inside a raw
    block -- an HTML comment or block, a `%%` comment, a `$$` math block --
    renders as text, and an edit of it as a section would replace the
    block's closer and hide the rest of the note. The block is followed by
    `raw_block_start` and `raw_block_ends`, which end it no sooner than a
    renderer would, and a heading line inside one refuses.
    """

    found: list[tuple[int, str]] = []
    hidden: list[int] = []          # heading lines read as code
    risky: list[int] = []           # lines a renderer may read another way
    outside: set[int] = set()       # lines read outside a fence
    fence = ""                      # the exact opening run, "" when outside one
    for index in range(start, len(lines)):
        line = lines[index]
        if not fence:
            outside.add(index)
        if (after := fence_step(line, fence)) is not None:
            # An indented opener whose fence a list item may end sooner; an
            # indented closer ends a column-0 fence for a renderer too.
            if not fence and after and line[:1] == " " and not indented_fence_reads_alike(lines, index):
                risky.append(index)
            fence = after
            # A fence line is never a heading, opener, closer or neither.
            continue
        # A fence run the scan does not read as one, outside a fence: on a list
        # marker's line or past three spaces. A quote's line is never a fence or
        # a heading to the scan, and its fence ends with the quote.
        if not fence and NESTED_FENCE.match(outside_code_spans(line)) and not line.lstrip().startswith(">"):
            risky.append(index)
        if SMUGGLED_HEADING.match(line):
            if fence:
                hidden.append(index)
            else:
                found.append((index, line.lstrip()[2:].strip()))
    raw_headings, fenced_blocks = raw_block_headings(lines, start, outside)
    risky = sorted([*risky, *fenced_blocks])
    if raw_headings:
        heading, block = raw_headings[0]
        raise Refusal(
            f"line {heading + 1} reads as a `## ` heading inside the raw block"
            f" line {block + 1} opens (an HTML comment or block, `%%` or `$$`),"
            " which renders it as text; refusing to guess where the section"
            " ends: edit the note by hand")
    # Only a block before a heading read as code can change how it reads.
    if hidden and risky and risky[0] < hidden[-1]:
        raise Refusal(
            f"line {hidden[0] + 1} reads as a `## ` heading inside a code fence,"
            f" and line {risky[0] + 1} starts a block a renderer may end that"
            " fence by (an indented or list-item fence, an HTML, `$$` or `%%`"
            " block); refusing to guess where the section ends: edit the note"
            " by hand so each fence starts at column 0")
    return found


def ends_outside_a_fence(lines: list[str]) -> bool:
    """Whether the reader is outside every code fence after `lines`: a heading below them is read.

    The probe heading follows a blank line, as every write sets one before
    the next heading: an HTML block the blank line ends is not open.
    """

    return (len(lines) + 1, "end") in note_heading_lines([*lines, "", "## end"], 0)


def fenced_headings_only(lines: list[str]) -> bool:
    """Whether every `## ` line of section text is code wherever the note renders (sd:10784).

    A line scan is not the renderer, so the text passes only where the two
    cannot disagree (last-round class pass); anything else refuses:

    - an indented fence line, anywhere: it may sit in a list item, whose end
      closes its fence, or close a fence the scan would hold open;
    - outside a fence, a line starting `<`, `$$` or `%%`: an HTML block, a
      math block or an Obsidian comment takes the fence lines below it as
      its own text, and what follows them renders as a heading;
    - a `## ` line outside a fence, or a fence the text leaves open, which
      would hide the note's later headings.

    A column-0 fence line outside those blocks opens or closes a top-level
    fence for the renderer as for `note_heading_lines`: a list item or a
    quote continues only by indentation or `>`. The risky lines are read
    as headings and one sentinel heading follows the text, so the text
    passes only when the sentinel is the one heading found.
    """

    if any(line[:1] == " " and CODE_FENCE.match(line) for line in lines):
        return False
    marked = ["## risky" if line.lstrip().startswith(("<", "$$", "%%")) else line for line in lines]
    return note_heading_lines([*marked, "", "## end"], 0) == [(len(lines) + 1, "end")]


def refuse_moved_headings(before: str, after: str, created: list[str]) -> None:
    """Refuse a write that changes which lines of a body read as `## ` headings.

    `parse_sections` vets each section's text alone, but a fence is read with
    the whole body: a fence one section leaves open hides the headings below
    it, and the next section's opener closes it, so that section's fenced
    `## ` line reads as a heading and a later edit deletes the real one
    (final-round class pass, sd:10784). `created` names the headings the
    write adds itself.
    """

    was, now = (sorted(title for _, title in note_heading_lines(renderer_lines(body), 0)) for body in (before, after))
    if now != sorted([*was, *created]):
        raise Refusal(
            "the section text would change which lines read as `## ` headings:"
            " a code fence is left open, or closes another section's;"
            " close each fence in the section that opens it")


def edit_sections(body: str, filled: dict[str, str], order: list[str]) -> str:
    """`body` with each section of `filled` edited, its headings where the reader found them."""

    held = {title for _, title in note_heading_lines(renderer_lines(body), 0)}
    # An edited section starts at a heading the reader found, so outside a fence. A created one may be
    # appended, and a row stored before the fence check can end inside a fence (ruling round).
    if any(section not in held for section in filled) and not ends_outside_a_fence(renderer_lines(body)):
        raise Refusal(
            "the row's body ends inside an open code fence, so no section can be added below it;"
            " close the fence in the section that opens it first")
    edited = body
    for section, text in filled.items():
        edited = edit_section(edited, section, text, order)
    refuse_moved_headings(body, edited, [section for section in filled if section not in held])
    return edited


def section_span(lines: list[str], headings: list[tuple[int, str]],
                 name: str) -> tuple[int, int] | None:
    """`(heading, end)` for one section, ends excluded, or `None` when absent.

    `end` is the next heading's line or the end of the note, so
    `lines[heading + 1:end]` is the section's body and `lines[heading]` is its
    `## ` line.

    A name carried by two headings is refused rather than resolved, for the
    reason a duplicated key is refused: picking the first of two is
    a silent choice wearing the clothes of a fix, and it would leave the note's
    reader and the note's writer disagreeing about which one won.
    """

    hits = [i for i, (_, title) in enumerate(headings) if title == name]
    if len(hits) > 1:
        raise Refusal(
            f"the note carries `## {name}` on {len(hits)} lines"
            f" ({', '.join(str(headings[i][0] + 1) for i in hits)});"
            " refusing to guess which one is meant")
    if not hits:
        return None
    at = hits[0]
    start = headings[at][0]
    end = headings[at + 1][0] if at + 1 < len(headings) else len(lines)
    return start, end


def insertion_point(lines: list[str], headings: list[tuple[int, str]],
                    name: str, order: list[str]) -> int:
    """Where a declared section that the note does not carry should go.

    `pack.py` anchored each new section on a *named* neighbour -- `## Feeds`
    before `## Provenance`, `## Ground truth` before `## Feeds` -- and died
    when the anchor was missing (`sd-writing/scripts/pack.py:1082`). The
    backbone does not need that knowledge and must not hold it: `sections.order`
    already declares where every section sits, so the position is read from the
    manifest and a note missing some other section is no longer a failure.

    The first heading the note *does* carry that sorts after `name` wins.
    Headings the manifest does not declare are not positions -- they cannot be
    ordered against `name` -- so they are stepped over rather than guessed at.
    """

    rank = order.index(name)
    for index, title in headings:
        if title in order and order.index(title) > rank:
            return index
    return len(lines)


def line_ending(line: str) -> str:
    r"""The line's own ending, or a newline when it has none.

    Hardcoding "\n" is how a CRLF note came back carrying both endings in one
    file. `fill_sections` works this rule out inline; a second copy inside the
    section editor is where it would drift, so it is named once here.
    """

    return line[len(line.rstrip("\r\n")):] or "\n"


def section_lines(body: str, ending: str) -> list[str]:
    """A section's text as note lines: a blank line, then the text.

    The blank line is what separates a `## ` heading from its body in every
    template the kinds ship, so a section written without one would render
    differently from one `add` filled in.
    """

    if not body.strip():
        # An empty section is its heading and one blank line. Adding the usual
        # trailing blank on top of that leaves two, which reads as a gap the
        # writer did not ask for.
        return [ending]
    return [ending] + [line + ending for line in renderer_lines(body.rstrip("\r\n"))]


def edit_section(text: str, name: str, body: str, order: list[str]) -> str:
    """One `## ` section's body of a row, replacing those lines and nothing else.

    The body is spliced by the line and never parsed and written back, and
    holds no frontmatter block.
    """

    lines = renderer_lines(text, keepends=True)
    headings = note_heading_lines(lines, 0)

    span = section_span(lines, headings, name)
    if span is None:
        # The heading is being created, so it has no line ending of its own to
        # copy; the first line is the body's own.
        ending = line_ending(lines[0]) if lines else "\n"
        at = insertion_point(lines, headings, name, order)
        filled = section_lines(body, ending)
        block = [f"## {name}{ending}"] + filled
        if at == len(lines):
            # Appending past the last section. The note may not end in a
            # newline, and a heading must not land on the tail of somebody's
            # last sentence.
            if lines and not lines[-1].endswith(("\n", "\r")):
                lines[-1] += ending
            block.insert(0, ending)
        elif body.strip():
            block.append(ending)
        lines[at:at] = block
    else:
        start, end = span
        # The heading's own line ending, never a hardcoded newline: a CRLF
        # body that took LF-terminated text came back with both endings in one
        # file.
        ending = line_ending(lines[start])
        filled = section_lines(body, ending)
        # A blank line before the next heading, but never a trailing blank at
        # the end of the note.
        if end < len(lines) and body.strip():
            filled.append(ending)
        lines[start + 1:end] = filled
    return "".join(lines)
