"""Messages (sd:11382): the original messages the Slack watchers read, one `message` row each.

A watcher run files one document with `add`: its name, the summary it keeps
and the messages it read. The run is one transaction, so a crash files all
of it or none. A message filed before, the same `(source, source_id)`, adds
nothing, so a run repeated over the same window is harmless.

The watch list is the setting row `dashboard.message_watchers`, one name per
line, `#` comments; `add` takes only a name on it, matched exactly. The
summary is the latest `heartbeat` row keyed `messages:summary:<watcher>`.
Read state is the view store: a `view` row keyed `messages:<watcher>` whose
`read_to` is the newest `at` the operator marked read; it only moves forward.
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
SOURCES = ("slack",)
NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
MAX_TEXT = 40_000
MAX_SUMMARY = 4_000
MAX_SHORT = 200
MAX_MESSAGES = 2_000
#: What the page reads per watcher, newest first.
PAGE_LIMIT = 300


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
        at = stamp(at)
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
                "ON CONFLICT (source, source_id) DO NOTHING", {**row, "watcher": watcher, "filed": filed})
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
    """Mark `watcher`'s messages read up to `to`, an `at` the page showed. An older `to` leaves it as it is."""
    if watcher not in watchers(connection):
        raise MessageRefused(f"{watcher!r} is not on the watch list")
    try:
        to = stamp(to)
    except SdDbError as error:
        raise MessageRefused(f"to: {error}") from None
    key = f"messages:{watcher}"
    with transaction(connection):
        held = _latest(connection, "view", key).get("read_to")
        if not isinstance(held, str) or held < to:
            record_state(connection, "view", key=key, body={"read_to": to})
            held = to
    return {"watcher": watcher, "read_to": held}


def read(connection: sqlite3.Connection) -> dict[str, Any]:
    """The page's document: one group per listed watcher, its summary, read state and newest messages."""
    names, problems = parse_watchers(read_settings(connection, [WATCHERS_KEY]).get(WATCHERS_KEY))
    groups = []
    for name in names:
        rows = connection.execute(
            "SELECT id, source, source_id, thread, author, own, text, url, at FROM message WHERE watcher = ? "
            "ORDER BY at DESC, id DESC LIMIT ?", (name, PAGE_LIMIT + 1)).fetchall()
        read_to = _latest(connection, "view", f"messages:{name}").get("read_to")
        read_to = read_to if isinstance(read_to, str) else None
        summary = _latest(connection, "heartbeat", f"messages:summary:{name}")
        unread = connection.execute("SELECT count(*) FROM message WHERE watcher = ? AND at > ?",
                                    (name, read_to or "")).fetchone()[0]
        groups.append({"watcher": name, "summary": summary.get("text") if isinstance(summary.get("text"), str) else None,
                       "summary_at": summary.get("at"), "read_to": read_to, "unread": unread,
                       "more": len(rows) > PAGE_LIMIT,
                       "messages": [{**dict(row), "own": bool(row["own"])} for row in rows[:PAGE_LIMIT]]})
    return {"watchers": groups, "problems": problems, "list": WATCHERS_KEY}
