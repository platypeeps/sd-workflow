"""Messages (sd:11382): the Slack watchers' original messages, one group per watcher on the watch list, each with the
summary the watcher keeps. Mark read posts /api/messages/read, the view store's `messages:<watcher>` row."""

from __future__ import annotations

from . import Api, Page

#: The routine brief Messages links at its top (sd:13441): system's slack-daily-digest job files it daily.
DIGEST = "Slack Daily Digest"


def _read(read):
    from sd_db import messages, routine_briefs

    newest = routine_briefs.rows(read.connection, series=DIGEST, limit=1)
    digest = ({"item": newest[0]["id"], "date": newest[0]["brief"].get("day"), "new": newest[0]["new"]}
              if newest else None)
    return {**messages.read(read.connection), "digest": digest}


def _mark(payload, principal):
    from sd_db import messages

    if not isinstance(payload, dict) or set(payload) != {"watcher", "to"}:
        raise ValueError("Expected {watcher, to}")

    def write(connection):
        try:
            return messages.mark_read(connection, payload["watcher"], payload["to"])
        except messages.MessageRefused as error:
            raise ValueError(str(error)) from None

    return write


PAGE = Page(
    section="Messages",
    routes=("/messages",),
    html="messages.html",
    item="sd:11382",
    api=(Api("/api/messages", _read), Api("/api/messages/read", write=_mark)),
)
