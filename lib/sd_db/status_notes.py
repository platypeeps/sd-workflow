"""Status notes that are no move (sd:13971): the new reason on an item that is already blocked."""

from __future__ import annotations

import re
import sqlite3

from .writes import STATUS_CHANGE

#: The reason `writes.transition` appends to a status note: `<old> -> <new> by <who>: <reason>`.
REASON = re.compile(r"\S+ -> \S+ by [^:\n]*: (.*)", re.DOTALL)


def reblocked(connection: sqlite3.Connection, state: dict, target: str, reason: str | None, who: str,
              session: str | None) -> bool:
    """Whether a move of the item of `state` to `target`, the status it has, wrote a new block reason.

    `sd task status N blocked --reason R` on a blocked item dropped R unsaid. R goes in a status note, which
    Today and `status_reason` read the latest of; the latest note's own reason again writes nothing, so a
    repeat stays one note.

    The note is no move, so it carries the stamp the block began at, `status_since`, and not the clock's:
    every reader of the newest status note takes its stamp for when the item entered its status, and a note
    stamped now hid the days waited (lane review). It still sorts last among the status notes, by id.
    """
    if target != "blocked" or not reason:
        return False
    latest = [note["body"] for note in state["notes"] if note["kind"] == STATUS_CHANGE][-1:]
    said = REASON.fullmatch(latest[0]) if latest else None
    if said and said[1] == reason:
        return False
    row = state["item"]
    connection.execute("INSERT INTO note (item, timestamp, kind, body, session) VALUES (?, ?, ?, ?, ?)",
                       (row["id"], row["status_since"], STATUS_CHANGE, f"blocked -> blocked by {who}: {reason}",
                        session or who))
    return True
