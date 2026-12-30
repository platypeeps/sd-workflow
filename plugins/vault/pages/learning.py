"""Learning (sd:6260, sd:6261, sd:15772): the vault's books, articles, courses and videos as one list, and the vault's areas.

A page of the built-in plugin Vault (sd:15850), at `/vault/learning`. It reads one JSON document, `/api/vault/learning`,
built here from the vault's learning base rows (`records.list_rows(connection, "learning")`).
Nothing here writes: a row's stage and kind stay as the store holds them. `/api/vault/areas` is the vault tile that the
Notes page draws while this plugin is on.

**Which rows.** A row moved to books or videos (`fields.document-type`, pack sd:6262) is in that half and no other, whatever
its content type: `sd db records documents` moves it, and it then leaves Tasks and Today. Of the rest, Books are the
rows whose `content-type` is `book`, `article` or `course` (sd:10634: a course had no view). Videos are the rows whose
`content-type` is `youtube` or `video`, and any learning row titled `YYYY-MM-DD - YouTube - <channel> - <title>`, the
name the vault's video notes carry. Other learning rows are in neither.

**What one row says.** A book: its title, its author or source (the `author` list, else the `publisher`, else the
URL's host), its URL and its read state. A video: its title less the dated prefix, its channel (the `channel` field,
else the title's), its date (`published-date`, else the title's), its URL and its watched state. The state is the
row's stage in the page's words (`READ`, `WATCHED`); a stage the map does not name is shown as it is. A URL that is not
`http` or `https` is no link: `url` is empty and `url_text` keeps what the row holds, so the page shows it as text.

**Categories (pack sd:7669).** Books and videos each have a small fixed set, `CATEGORIES`, chosen from the vault's rows; each
document says its own in the kind's declared `category` field, which `sd store set <prefix>.learning TITLE category X`
writes. The document sends the set and each row's `category` as text, one off the set too, for Details and search.
Each row's `filed` (pack sd:7695) is the tile it counts under: the first of its values the set names, compared
case-insensitively and spelled as the set spells it, else "", which the page files under Other. A list such as
`["Computers", "Communication"]` files under Communication; as joined text it named no category.

A store that does not read raises, so the route answers 500 with the cause and the page says the rows were not read.
"""

from __future__ import annotations

import urllib.parse

from sd_dashboard.v2.pages import Api, Page
from sd_db.reads import document_view
from sd_db.records import VIDEO_TITLE

#: The learning stages in a book's words: to read, reading, done.
READ = {"queued": "to read", "in-progress": "reading", "done": "done", "dropped": "dropped"}
#: The learning stages in a video's words.
WATCHED = {"queued": "to watch", "in-progress": "watching", "done": "watched", "dropped": "dropped"}

#: The content types `books` lists; the page offers each in its Kind pick.
BOOK_KINDS = ("book", "article", "course")

#: The categories of books and of videos, in the order the Category pick shows them (pack sd:7669).
CATEGORIES = {
    "books": ("Coaching & Consulting", "Communication", "Teams & Facilitation", "Learning"),
    "videos": ("Coding", "AI Agents & Tools", "AI & Society", "Philosophy & Religion", "Personal Growth"),
}


def _rows(connection):
    from sd_db import records

    return records.list_rows(connection, "learning")


def _in_view(row, view: str, matched: bool) -> bool:
    """A moved row is in its own view only; any other row is where `matched`, its content type or title, puts it."""
    held = document_view(row["fields"])
    return held == view if held else matched


def _text(value) -> str:
    if isinstance(value, list):
        return ", ".join(str(v).strip() for v in value if str(v).strip())
    return str(value or "").strip()


def _filed(value, names) -> str:
    """The first of `value`'s values that `names` holds, as `names` spells it, else "": a field may hold any JSON."""
    named = {name.casefold(): name for name in names}
    for one in value if isinstance(value, list) else [value]:
        if isinstance(one, str) and one.strip().casefold() in named:
            return named[one.strip().casefold()]
    return ""


def _url(value) -> tuple[str, str]:
    """The link and its host for an http(s) URL; else no link, so the page draws the text and never a javascript: href.
    A URL urlsplit refuses (`https://[broken`, a full-width colon) is no link either (sd:6280): one row never fails the read."""
    text = _text(value)
    try:
        parts = urllib.parse.urlsplit(text)
        host = parts.hostname or ""
    except ValueError:
        return "", ""
    return (text, host) if parts.scheme in ("http", "https") and host else ("", "")


def own(fields):
    """A store row's own area (sd:15772): its `area` field, else the first of its `contexts`, the vault's Personal or Work."""
    held = fields.get("contexts")
    return fields.get("area") or (held[0] if isinstance(held, list) and held else held if isinstance(held, str) else None)


def _base(row, words, names) -> dict:
    fields = row["fields"]
    url, host = _url(fields.get("url"))
    stage = row.get("stage") or ""
    return {"id": row["id"], "title": row["title"], "repo": row.get("repo"), "own": own(fields), "stage": stage, "state": words.get(stage, stage),
            "url": url, "host": host, "url_text": "" if url else _text(fields.get("url")),
            "description": _text(fields.get("description")), "added": _text(fields.get("dateCreated"))[:10],
            "category": _text(fields.get("category")), "filed": _filed(fields.get("category"), names)}


def books(connection, *, now: str) -> dict:
    """The book, article and course rows, in the store's order; the page sorts them."""
    out = []
    for row in _rows(connection):
        fields = row["fields"]
        kind = _text(fields.get("content-type")).lower()
        if not _in_view(row, "books", kind in BOOK_KINDS):
            continue
        item = _base(row, READ, CATEGORIES["books"])
        item.update(kind=kind, by=_text(fields.get("author")) or _text(fields.get("publisher")) or item["host"],
                    subtitle=_text(fields.get("subtitle")), published=_text(fields.get("published-date")),
                    pages=_text(fields.get("total-pages")), isbn=_text(fields.get("isbn")))
        out.append(item)
    return {"read": now, "categories": list(CATEGORIES["books"]), "kinds": list(BOOK_KINDS), "rows": out}


def learning(connection, *, now: str) -> dict:
    """`/api/vault/learning` (operator 2026-12-24, sd:15772): the books, articles, courses and videos as one list. A
    video's `kind` is video and its `by` its channel; a book's `date` is the day it was published."""
    read, seen = books(connection, now=now), videos(connection, now=now)
    rows = [*({**row, "date": row.get("published", "")[:10]} for row in read["rows"]),
            *({**row, "kind": "video", "by": row.get("channel") or row.get("host") or ""} for row in seen["rows"])]
    return {"read": now, "categories": [*read["categories"], *(name for name in seen["categories"] if name not in read["categories"])],
            "kinds": [*read["kinds"], "video"], "rows": rows}


def videos(connection, *, now: str) -> dict:
    """The video rows, in the store's order; the page sorts them."""
    out = []
    for row in _rows(connection):
        fields = row["fields"]
        named = VIDEO_TITLE.match(row["title"] or "")
        if not _in_view(row, "videos", _text(fields.get("content-type")).lower() in ("youtube", "video") or bool(named)):
            continue
        item = _base(row, WATCHED, CATEGORIES["videos"])
        item.update(title=named.group(3) if named else row["title"],
                    channel=_text(fields.get("channel")) or (named.group(2) if named else ""),
                    date=_text(fields.get("published-date"))[:10] or (named.group(1) if named else ""),
                    duration=_text(fields.get("duration")))
        out.append(item)
    return {"read": now, "categories": list(CATEGORIES["videos"]), "rows": out}


def _read(read):
    """The list, each row with its area: the item's own (`fields.area`), else its repo's (sd:15772)."""
    from sd_dashboard import v2
    from sd_dashboard.places import placer

    doc, area = learning(read.connection, now=read.now), placer(read.connection)
    for row in doc["rows"]:
        row["area"] = area(repo=row.pop("repo"), own=row.pop("own"))
    doc["add"] = v2.run_action("learning.add")  # the writing plugin's, which Add book and Add video post (sd:16366)
    return doc


def _areas(read):
    from sd_dashboard import reports_screen

    return reports_screen.view("vault")


PAGE = Page(section="Learning", routes=("/vault/learning",), html="learning.html", item="sd:15772",
            api=(Api("/api/vault/learning", _read), Api("/api/vault/areas", _areas)))
