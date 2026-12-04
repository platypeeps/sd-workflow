"""Messages (sd:11382): the original messages the Slack watchers read, one `message` row each.

A watcher run files one document with `add`: its name, the summary it keeps
and the messages it read. The run is one transaction, so a crash files all
of it or none. A message filed before, the same `(source, source_id)`, adds
nothing, so a run repeated over the same window is harmless.

The watch list is the setting row `dashboard.message_watchers`, one name per
line, `#` comments; `add` takes only a name on it, matched exactly. The
summary is the latest `heartbeat` row keyed `messages:summary:<watcher>`.
Read state is the view store: a `view` row keyed `messages:<watcher>` whose
`read_id` is the newest message row the operator marked read; it only moves
forward. It is the row id, the order rows were filed, never the sent time
`at`: a late run files a message sent before the mark, and it must still be
new. The page shows every unread message up to `PAGE_LIMIT`, oldest filed
first, and Mark read posts the newest of those, so a mark never clears a
message the page did not show. Nothing deletes a message row, so an id is
never handed out twice.
"""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any

from .database import transaction
from .errors import SdDbError
from .writes import now, read_settings, record_state, stamp

WATCHERS_KEY = "dashboard.message_watchers"
#: The names that mark a message as one for the operator (sd:11997): a Slack handle, user id or display name per line.
#: A setting row, not code, as the repository is public.
MENTIONS_KEY = "dashboard.operator_mentions"
MAX_NAME = 80
SOURCES = ("slack",)
NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
MAX_TEXT = 40_000
MAX_SUMMARY = 4_000
MAX_SHORT = 200
MAX_MESSAGES = 2_000
#: The unread messages the page shows per watcher, oldest filed first; Mark read clears these and no more.
PAGE_LIMIT = 300
#: The read messages shown under them for context, newest first.
READ_LIMIT = 50
#: Rows per page the mention scan reads.
SCAN_PAGE = 500


class MessageRefused(SdDbError):
    """A document `add` will not file; nothing was written."""


def parse_watchers(text: str | None) -> tuple[list[str], list[str]]:
    """`(names, problems)` from the list's text: one name per line, `#` comments, lower case and hyphens."""
    names, problems = [], []
    for number, line in enumerate((text or "").splitlines(), 1):
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        if not NAME.fullmatch(line):
            problems.append(f"line {number}: {line[:40]!r} is no watcher name (lower case, digits and hyphens)")
        elif line in names:
            problems.append(f"line {number}: {line} is listed twice")
        else:
            names.append(line)
    return names, problems


def parse_mentions(text: str | None) -> tuple[list[str], list[str]]:
    """`(names, problems)` from the mention list: one name per line, `#` comments; a name holds a letter or digit."""
    names: list[str] = []
    problems: list[str] = []
    for number, line in enumerate((text or "").splitlines(), 1):
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        if len(line) > MAX_NAME or not re.search(r"\w", line):
            problems.append(f"line {number}: a name is 1 to {MAX_NAME} characters with a letter or digit")
        elif line.casefold() not in (name.casefold() for name in names):
            names.append(line)
    return names, problems


def _pattern(names: list[str]) -> re.Pattern[str] | None:
    """One test for every name as a whole word, any case: `@operator` does not match `@operators`."""
    if not names:
        return None
    return re.compile("|".join(rf"(?<!\w){re.escape(name)}(?!\w)" for name in names), re.IGNORECASE)


def mentions(names: list[str], text: str | None, author: str | None) -> bool:
    """Whether a message's text or author names the operator: one of `names`, matched whole."""
    return _names(_pattern(names), text, author)


def _names(pattern: re.Pattern[str] | None, text: str | None, author: str | None) -> bool:
    return pattern is not None and any(pattern.search(part or "") for part in (text, author))


def watchers(connection: sqlite3.Connection) -> list[str]:
    """The names on the watch list; none when the row is unset or cleared."""
    return parse_watchers(read_settings(connection, [WATCHERS_KEY]).get(WATCHERS_KEY))[0]


def _short(value: Any, what: str, *, required: bool = False, limit: int = MAX_SHORT) -> str | None:
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise MessageRefused(f"{what} is text of 1 to {limit} characters")
    return value.strip()


def _message(raw: Any, index: int) -> dict[str, Any]:
    where = f"message {index}"
    if not isinstance(raw, dict):
        raise MessageRefused(f"{where} is no object")
    unknown = set(raw) - {"source", "id", "thread", "author", "own", "text", "url", "at"}
    if unknown:
        raise MessageRefused(f"{where}: no field {sorted(unknown)[0]!r}")
    if raw.get("source", "slack") not in SOURCES:
        raise MessageRefused(f"{where}: source is one of {', '.join(SOURCES)}")
    text = raw.get("text")
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT:
        raise MessageRefused(f"{where}: text is 1 to {MAX_TEXT} characters")
    url = _short(raw.get("url"), f"{where}: url", limit=2_000)
    if url is not None and not url.startswith("https://"):
        raise MessageRefused(f"{where}: url is an https:// address")
    own = raw.get("own", False)
    if not isinstance(own, bool):
        raise MessageRefused(f"{where}: own is true or false")
    at = raw.get("at")
    if not isinstance(at, str):
        raise MessageRefused(f"{where}: at is an ISO-8601 time with a zone")
    try:
        at = stamp(at, timespec="auto")  # Slack times are to the microsecond; replies in one second keep their order (sd:11509)
    except SdDbError as error:
        raise MessageRefused(f"{where}: at: {error}") from None
    return {"source": raw.get("source", "slack"), "source_id": _short(raw.get("id"), f"{where}: id", required=True),
            "thread": _short(raw.get("thread"), f"{where}: thread"), "author": _short(raw.get("author"), f"{where}: author"),
            "own": int(own), "text": text, "url": url, "at": at}


def add(connection: sqlite3.Connection, document: Any, *, when: str | None = None) -> dict[str, Any]:
    """File one watcher run: `{"watcher", "summary"?, "messages": [...]}`. Returns the counts added and kept.

    Refuses the whole document, naming the first problem, before it writes anything.
    """
    if not isinstance(document, dict):
        raise MessageRefused("the document is a JSON object")
    unknown = set(document) - {"watcher", "summary", "messages"}
    if unknown:
        raise MessageRefused(f"no field {sorted(unknown)[0]!r}")
    watcher = document.get("watcher")
    listed = watchers(connection)
    if watcher not in listed:
        raise MessageRefused(f"{watcher!r} is not on the watch list ({WATCHERS_KEY}: "
                             f"{', '.join(listed) or 'empty'}); Settings adds it")
    summary = document.get("summary")
    if summary is not None and (not isinstance(summary, str) or len(summary) > MAX_SUMMARY):
        raise MessageRefused(f"summary is text of up to {MAX_SUMMARY} characters")
    raw = document.get("messages", [])
    if not isinstance(raw, list) or len(raw) > MAX_MESSAGES:
        raise MessageRefused(f"messages is a list of up to {MAX_MESSAGES}")
    rows = [_message(item, index) for index, item in enumerate(raw)]
    filed = when or now()
    added = 0
    with transaction(connection):
        for row in rows:
            cursor = connection.execute(
                "INSERT INTO message (source, watcher, source_id, thread, author, own, text, url, at, filed_at) "
                "VALUES (:source, :watcher, :source_id, :thread, :author, :own, :text, :url, :at, :filed) "
                "ON CONFLICT (watcher, source, source_id) DO NOTHING", {**row, "watcher": watcher, "filed": filed})
            added += cursor.rowcount
        if summary is not None:
            record_state(connection, "heartbeat", key=f"messages:summary:{watcher}",
                         body={"text": summary.strip(), "at": filed})
    return {"watcher": watcher, "added": added, "kept": len(rows) - added}


def _latest(connection: sqlite3.Connection, kind: str, key: str) -> dict[str, Any]:
    row = connection.execute("SELECT body FROM state WHERE kind = ? AND key = ? ORDER BY id DESC LIMIT 1",
                             (kind, key)).fetchone()
    try:
        body = json.loads(row["body"]) if row else {}
    except (TypeError, ValueError):
        return {}
    return body if isinstance(body, dict) else {}


def mark_read(connection: sqlite3.Connection, watcher: Any, to: Any) -> dict[str, Any]:
    """Mark `watcher`'s messages read up to `to`, a message row id the page showed. An older `to` leaves it as it is.

    `to` must be one of the watcher's own rows: any other number could mark read what no page showed.
    """
    if watcher not in watchers(connection):
        raise MessageRefused(f"{watcher!r} is not on the watch list")
    if isinstance(to, bool) or not isinstance(to, int):
        raise MessageRefused("to is a message number the page showed")
    key = f"messages:{watcher}"
    with transaction(connection):
        if connection.execute("SELECT 1 FROM message WHERE id = ? AND watcher = ?", (to, watcher)).fetchone() is None:
            raise MessageRefused(f"message {to} is not one of {watcher}'s")
        held = _read_id(connection, watcher)
        if held is None or held < to:
            record_state(connection, "view", key=key, body={"read_id": to})
            held = to
    return {"watcher": watcher, "read_id": held}


def _read_id(connection: sqlite3.Connection, watcher: str) -> int | None:
    held = _latest(connection, "view", f"messages:{watcher}").get("read_id")
    return held if isinstance(held, int) and not isinstance(held, bool) else None


COLUMNS = "id, source, source_id, thread, author, own, text, url, at"


def _mentioned(connection: sqlite3.Connection, watcher: str, pattern: re.Pattern[str]) -> list[Any]:
    """`watcher`'s newest messages that `pattern` matches, up to `PAGE_LIMIT`, newest first.

    Plain SQL pages of `SCAN_PAGE` rows, matched here: a hub `remote.Connection` takes no `create_function`
    (lane review of build/sd-2988), and the match before the limit keeps 300 plain messages from hiding one.
    """
    found: list[Any] = []
    below = None
    while len(found) < PAGE_LIMIT:
        rows = connection.execute(
            f"SELECT {COLUMNS} FROM message WHERE watcher = ? AND (? IS NULL OR id < ?) ORDER BY id DESC LIMIT ?",
            (watcher, below, below, SCAN_PAGE)).fetchall()
        found += [row for row in rows if _names(pattern, row["text"], row["author"])]
        if len(rows) < SCAN_PAGE:
            break
        below = rows[-1]["id"]
    return found[:PAGE_LIMIT]


def read(connection: sqlite3.Connection) -> dict[str, Any]:
    """The page's document: one group per listed watcher, its summary, read mark and messages.

    `mentioned` holds the group's newest messages, read or not, whose text or author names the operator by a name on
    `MENTIONS_KEY` (sd:11997), up to `PAGE_LIMIT`: matched before the limit, so 300 plain unread messages hide no
    mention behind them, as a filter over `messages` did.

    `messages` holds the unread ones (`new`), oldest filed first up to `PAGE_LIMIT`, then up to `READ_LIMIT` read ones;
    `mark` is the newest unread row shown, what Mark read posts, and `more` how many unread rows are past it.
    """
    held = read_settings(connection, [WATCHERS_KEY, MENTIONS_KEY])
    names, problems = parse_watchers(held.get(WATCHERS_KEY))
    mine, unnamed = parse_mentions(held.get(MENTIONS_KEY))
    pattern = _pattern(mine)

    def shown(row, new: bool) -> dict[str, Any]:
        return {**dict(row), "own": bool(row["own"]), "new": new}

    groups = []
    for name in names:
        read_id = _read_id(connection, name)
        unread_rows = connection.execute(
            f"SELECT {COLUMNS} FROM message WHERE watcher = ? AND id > ? ORDER BY id LIMIT ?",
            (name, read_id or 0, PAGE_LIMIT)).fetchall()
        read_rows = connection.execute(
            f"SELECT {COLUMNS} FROM message WHERE watcher = ? AND id <= ? ORDER BY id DESC LIMIT ?",
            (name, read_id or 0, READ_LIMIT)).fetchall()
        mentioned = _mentioned(connection, name, pattern) if pattern else []
        unread = connection.execute("SELECT count(*) FROM message WHERE watcher = ? AND id > ?",
                                    (name, read_id or 0)).fetchone()[0]
        summary = _latest(connection, "heartbeat", f"messages:summary:{name}")
        groups.append({"watcher": name, "summary": summary.get("text") if isinstance(summary.get("text"), str) else None,
                       "summary_at": summary.get("at"), "read_id": read_id, "unread": unread,
                       "mark": unread_rows[-1]["id"] if unread_rows else None, "more": unread - len(unread_rows),
                       "messages": [shown(row, True) for row in unread_rows] + [shown(row, False) for row in read_rows],
                       "mentioned": [shown(row, row["id"] > (read_id or 0)) for row in mentioned]})
    return {"watchers": groups, "problems": problems, "list": WATCHERS_KEY,
            "mentions": {"names": len(mine), "list": MENTIONS_KEY, "problems": unnamed}}
