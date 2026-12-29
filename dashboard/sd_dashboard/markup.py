"""Escaping, and the Markdown subset the dashboard is willing to render.

The rule requirement 5 states and criterion 12 asserts: *everything rendered
that the dashboard did not write is escaped text*. This module is the only
place in the dashboard that produces markup from a string, and it produces it
one way -- by escaping first and then adding tags of its own.

There is no template engine here and no `|safe`, no `mark_safe`, no
`innerHTML`. `Markup` is the type that means "this text is already markup the
dashboard built"; every other value that reaches `tag()` is a
string and is escaped. A grep of this folder for those three names returns
nothing, which is criterion 12's clause, and it stays true because there is
nothing here for them to name.

Markdown is a *subset*, allow-listed, not a sanitiser run over a general
renderer: headings, paragraphs, lists, block quotes, fenced and inline code,
emphasis, and links whose scheme is `http`, `https` or `obsidian`. A
`javascript:` or `data:` href is rendered as the text it is. Raw HTML in the source is never
markup -- it is escaped and shown, which is the fixture artifact criterion 12
puts through this function.
"""

from __future__ import annotations

import html
import re
from urllib.parse import parse_qsl, urlsplit

__all__ = ["Markup", "attribute", "escape", "href", "join", "markdown", "tag", "text"]

#: The schemes a link may carry. `obsidian://open?` opens a vault note, which
#: a routine brief links to (sd:5000); `_obsidian_reads` keeps its parameters
#: to the ones that pick the note. Other Obsidian actions write (`new` with `overwrite=true` replaces a note),
#: so they render as text, as do `javascript:`, `data:`, `vbscript:` and a
#: scheme-relative `//host`.
LINK_SCHEMES = ("http://", "https://", "obsidian://open?", "/")


def href(url: str, schemes: tuple[str, ...] = ("https", "http")) -> str | None:
    """`url` when it is an absolute address in one of `schemes`, else None: a page shows that one as text."""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    return url if parsed.scheme in schemes and parsed.netloc else None


class Markup(str):
    """A string the dashboard built. The only thing `tag()` will not escape.

    A subclass of `str` so it composes, and constructed *only* from the
    functions below, so "did the dashboard write this?" is answered by the
    type and never by a reviewer's memory.
    """

    __slots__ = ()

    def __html__(self) -> str:  # pragma: no cover - interface, not behaviour
        return str(self)


def escape(value: object) -> Markup:
    """Any value as escaped text. `None` is the empty string, not "None"."""
    if value is None:
        return Markup("")
    if isinstance(value, Markup):
        return value
    return Markup(html.escape(str(value), quote=True))


def text(value: object) -> Markup:
    """`escape`, named for the place it is used: a text node."""
    return escape(value)


def attribute(value: object) -> Markup:
    """An attribute value, escaped including quotes and both angle brackets."""
    return Markup(html.escape("" if value is None else str(value), quote=True))


def join(parts: object, separator: str = "") -> Markup:
    """Concatenate markup. Strings among the parts are escaped on the way in."""
    return Markup(separator.join(str(escape(part)) for part in parts))


#: HTML void elements. A start tag is the whole element; there is no end tag
#: and no slash.
VOID = {"br", "hr", "img", "input", "link", "meta"}

#: SVG shapes, which are *not* HTML void elements. Inside `<svg>` the parser is
#: in foreign content, where a start tag without a slash opens an element that
#: stays open -- so `<rect><rect>` nests the second bar inside the first, and a
#: `rect` is a shape, not a container, so its children never draw. These close
#: themselves.
SELF_CLOSING = {"path", "rect", "line", "circle", "use"}


def tag(name: str, /, *children: object, **attributes: object) -> Markup:
    """One element. Children are escaped unless they are already `Markup`.

    `name` is positional-only, because `name` is also an HTML attribute:
    `tag("input", name="q")` must reach the page as `<input name="q">` and not
    collide with this parameter. That was a `TypeError` on the first filter
    field the component rendered.

    Attribute names take `_` for `-` and a trailing `_` for a Python keyword,
    so `class_="card"` and `data_item=3` reach the page as `class` and
    `data-item`. An attribute whose value is `None` or `False` is omitted; one
    whose value is `True` is rendered bare.
    """
    rendered = []
    for key, value in attributes.items():
        if value is None or value is False:
            continue
        key = key.rstrip("_").replace("_", "-")
        if value is True:
            rendered.append(f" {key}")
        else:
            rendered.append(f' {key}="{attribute(value)}"')
    attributes_text = "".join(rendered)
    if name in SELF_CLOSING:
        return Markup(f"<{name}{attributes_text} />")
    opened = f"<{name}{attributes_text}>"
    if name in VOID:
        return Markup(opened)
    return Markup(opened + str(join(children)) + f"</{name}>")


# --------------------------------------------------------------------------
# The Markdown subset
# --------------------------------------------------------------------------

_INLINE_CODE = re.compile(r"`([^`\n]+)`")
_STRONG = re.compile(r"\*\*([^*\n]+)\*\*")
_EMPHASIS = re.compile(r"(?<![*\w])\*([^*\n]+)\*(?![*\w])")
_LINK = re.compile(r"\[([^\]\n]*)\]\(([^)\s]*)\)")
_BULLET = re.compile(r"^\s*[-*+]\s+(.*)$")
_ORDERED = re.compile(r"^\s*([0-9]{1,9})[.)]\s+(.*)$")
_HEADING = re.compile(r"^(#{1,6})\s+(.*)$")


#: The `obsidian://open` parameters that only pick a note. `open` also takes
#: `append` and `prepend`, which write to it, so any other key keeps the link
#: text (lane review of sd:5000).
_OBSIDIAN_OPEN_KEYS = frozenset({"vault", "file", "path"})


def _obsidian_reads(url: str) -> bool:
    """True when `url` is `obsidian://open?` with only note-picking parameters, decoded."""
    parts = urlsplit(url)
    keys = [key for key, _ in parse_qsl(parts.query, keep_blank_values=True)]
    return (parts.netloc.lower() == "open" and not parts.path and not parts.fragment
            and bool(keys) and set(keys) <= _OBSIDIAN_OPEN_KEYS)


def _link(match: re.Match[str]) -> str:
    label, href = match.group(1), match.group(2)
    # `//host`, and `/\host` as a browser reads it, start with the path
    # prefix but name another host (sd:5006).
    if (not href.lower().startswith(LINK_SCHEMES) or href.startswith(("//", "/\\"))
            or (href.lower().startswith("obsidian:") and not _obsidian_reads(html.unescape(href)))):
        # Not a scheme this dashboard opens. Render the source as text, so the
        # operator sees exactly what the artifact said and the browser is
        # never asked to resolve it.
        return str(escape(match.group(0)))
    # Both halves were matched in escaped text: the label stays as it is,
    # and the href is unescaped once, since `tag` escapes it again; else an
    # `&` in a query reached the browser as `&amp;` (sd:5000).
    return str(
        tag("a", Markup(label), href=html.unescape(href), rel="noopener noreferrer nofollow")
    )


def _inline(source: str) -> Markup:
    """Inline constructs, over already-escaped text.

    The order matters: code first, so a backtick span protects what is inside
    it from emphasis; links last, because a label may carry code or emphasis.
    """
    escaped = str(escape(source))
    holes: list[str] = []

    def stash(rendered: str) -> str:
        holes.append(rendered)
        return f"\x00{len(holes) - 1}\x00"

    escaped = _INLINE_CODE.sub(lambda m: stash(f"<code>{m.group(1)}</code>"), escaped)
    escaped = _STRONG.sub(lambda m: stash(f"<strong>{m.group(1)}</strong>"), escaped)
    escaped = _EMPHASIS.sub(lambda m: stash(f"<em>{m.group(1)}</em>"), escaped)
    escaped = _LINK.sub(lambda m: stash(_link(m)), escaped)
    for index, rendered in enumerate(holes):
        escaped = escaped.replace(f"\x00{index}\x00", rendered)
    return Markup(escaped)


def markdown(source: str | None) -> Markup:
    """The allow-listed subset, as markup.

    Anything the subset does not name is a paragraph of escaped text. That is
    the whole safety argument: the default is text, and each construct is
    added by a rule that emits tags this function wrote.
    """
    if not source:
        return Markup("")
    out: list[str] = []
    lines = str(source).replace("\r\n", "\n").split("\n")
    index = 0
    paragraph: list[str] = []
    list_kind: str | None = None
    items: list[str] = []
    start = 1  # the number of a list's first step

    def flush_paragraph() -> None:
        nonlocal paragraph
        if paragraph:
            out.append(str(tag("p", _inline(" ".join(paragraph)))))
            paragraph = []

    def flush_list() -> None:
        nonlocal items, list_kind
        if items:
            out.append(
                str(tag(list_kind or "ul", Markup("".join(items)),
                        start=start if list_kind == "ol" and start != 1 else None))
            )
            items = []
            list_kind = None

    while index < len(lines):
        line = lines[index]
        stripped = line.strip()

        if stripped.startswith("```"):
            flush_paragraph()
            flush_list()
            index += 1
            block: list[str] = []
            while index < len(lines) and not lines[index].strip().startswith("```"):
                block.append(lines[index])
                index += 1
            index += 1
            out.append(str(tag("pre", tag("code", "\n".join(block)))))
            continue

        if not stripped:
            flush_paragraph()
            flush_list()
            index += 1
            continue

        heading = _HEADING.match(line)
        if heading:
            flush_paragraph()
            flush_list()
            level = min(6, len(heading.group(1)) + 2)  # never an h1: the page has one
            out.append(str(tag(f"h{level}", _inline(heading.group(2)))))
            index += 1
            continue

        if stripped.startswith(">"):
            flush_paragraph()
            flush_list()
            quoted = [stripped.lstrip(">").strip()]
            index += 1
            while index < len(lines) and lines[index].strip().startswith(">"):
                quoted.append(lines[index].strip().lstrip(">").strip())
                index += 1
            out.append(str(tag("blockquote", tag("p", _inline(" ".join(quoted))))))
            continue

        bullet = _BULLET.match(line)
        ordered = _ORDERED.match(line)
        if bullet or ordered:
            flush_paragraph()
            kind = "ul" if bullet else "ol"
            if list_kind and list_kind != kind:
                flush_list()
            list_kind = kind
            if ordered and not items:
                start = int(ordered.group(1))
            body = bullet.group(1) if bullet else ordered.group(2)
            items.append(str(tag("li", _inline(body))))
            index += 1
            continue

        flush_list()
        paragraph.append(stripped)
        index += 1

    flush_paragraph()
    flush_list()
    return Markup("".join(out))
