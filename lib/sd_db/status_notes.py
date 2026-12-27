"""Notes with a rule of their own: a status note that is no move (sd:13971), the new reason on an item that is already
blocked; and a claim, which holds its item for its session (sd:11059)."""

from __future__ import annotations

import re
import sqlite3
from datetime import UTC, datetime, timedelta
from typing import Any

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


#: How long a claim note (`is_claim`) holds its item (sd:11059).
CLAIM_HOURS = 24


def is_claim(body: Any) -> bool:
    """Whether a note is a claim, `sd task note N "claimed: triaging"` (sd:11059)."""
    return str(body or "").lstrip().casefold().startswith("claimed:")


def held_claim(connection: sqlite3.Connection, item: int, session: str) -> str | None:
    """Why `session` may not claim `item`: another session's claim, under `CLAIM_HOURS` old, holds it; else None.

    A resolved claim is released and holds nothing (review of build/sd-2377).
    A teammate's mark `<session>:<agent>` is its lead's session, so the lead and its teammates are
    one claimant. A stamp that does not parse is treated as current: it refuses rather than lets
    two sessions triage one alert (sd:9240)."""
    def base(name: str | None) -> str:
        return (name or "").split(":", 1)[0]

    cutoff = datetime.now(UTC) - timedelta(hours=CLAIM_HOURS)
    rows = connection.execute("SELECT id, timestamp, session, body FROM note WHERE item = ? AND resolved_at IS NULL "
                              "ORDER BY id DESC", (item,)).fetchall()
    for row in rows:
        if not is_claim(row["body"]) or base(row["session"]) == base(session):
            continue
        try:
            stamped = datetime.fromisoformat(str(row["timestamp"]))
            held = (stamped if stamped.tzinfo else stamped.replace(tzinfo=UTC)) > cutoff
        except ValueError:
            held = True
        if held:
            return (f"sd:{item}: {row['session']} claimed it in note #{row['id']} at {row['timestamp']}; "
                    f"a claim holds {CLAIM_HOURS} h until its holder runs `sd note resolve {row['id']}`, so skip this item")
    return None
