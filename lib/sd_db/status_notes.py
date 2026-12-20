"""Status notes that are no move (sd:13971): the new reason on an item that is already blocked."""

from __future__ import annotations

import re
import sqlite3

from .writes import STATUS_CHANGE, now

#: The reason `writes.transition` appends to a status note: `<old> -> <new> by <who>: <reason>`.
REASON = re.compile(r"\S+ -> \S+ by [^:\n]*: (.*)", re.DOTALL)


def reblocked(connection: sqlite3.Connection, state: dict, target: str, reason: str | None, who: str,
              session: str | None) -> bool:
    """Whether a move of the item of `state` to `target`, the status it has, wrote a new block reason.

    `sd task status N blocked --reason R` on a blocked item dropped R unsaid. R goes in a status note, which
    Today and `status_reason` read the latest of; the latest note's own reason again writes nothing, so a
    repeat stays one note.

    The note is no move, yet it carries when it was written: a lane entry reads a reason as its merge's wait only
    when written after its enqueue, and one stamped at the block's start read as older (lane review). The readers
    of when an item entered its status skip it (`reads.MOVED`), so the days waited stay.
    """
    if target != "blocked" or not reason:
        return False
    latest = [note["body"] for note in state["notes"] if note["kind"] == STATUS_CHANGE][-1:]
    said = REASON.fullmatch(latest[0]) if latest else None
    if said and said[1] == reason:
        return False
    connection.execute("INSERT INTO note (item, timestamp, kind, body, session) VALUES (?, ?, ?, ?, ?)",
                       (state["item"]["id"], now(), STATUS_CHANGE, f"blocked -> blocked by {who}: {reason}",
                        session or who))
    return True
