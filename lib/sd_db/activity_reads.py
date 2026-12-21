"""The Activity page's reads (sd:2111), split from `reads` (sd:13625), which re-exports them."""

from __future__ import annotations

import sqlite3


def delivery_notes(connection: sqlite3.Connection, *, since: str) -> list[sqlite3.Row]:
    """The delivery notes `ship.note_merge` wrote on or after the day of `since`, oldest first, with the item's title.

    The day is a coarse bound, since note stamps carry either `Z` or `+00:00`;
    the caller compares each stamp exactly. Behind the dashboard's Activity (sd:2111).
    `body` is the marker line, then the evidence JSON: a note from before
    sd:3508 carries it, and a later note's comes from its `ship.delivery_key` row.
    """
    return connection.execute(
        "SELECT note.id, note.item, note.timestamp, "
        "CASE WHEN instr(note.body, char(10)) THEN note.body ELSE note.body || coalesce(char(10) || ("
        "  SELECT state.body FROM state WHERE state.kind = 'verified' AND state.key = "
        "  'code-delivery:' || note.item || ':' || substr(note.body, instr(note.body, ' at ') + 4) "
        "  ORDER BY state.id DESC LIMIT 1), '') END AS body, "
        "item.title FROM note LEFT JOIN item ON item.id = note.item "
        "WHERE note.kind = 'comment' AND note.body LIKE 'Code delivery %' AND substr(note.timestamp, 1, 10) >= ? "
        "ORDER BY note.id", (since[:10],)).fetchall()


def recent_builds(connection: sqlite3.Connection, *, since: str, exclude_roles=("exec",)) -> list[tuple[int, str | None]]:
    """(id, item repository) of builds that started or ended on or after the day of `since`, but for `exclude_roles`.

    A coarse bound, as `delivery_notes`; behind the dashboard's Activity (sd:2111), whose repository filter needs the item's repository.
    """
    marks = ", ".join("?" for _ in exclude_roles) or "''"
    return [(row[0], row[1]) for row in connection.execute(
        f"SELECT build.id, item.repo FROM build LEFT JOIN item ON item.id = build.item "
        f"WHERE build.role NOT IN ({marks}) "
        "AND (substr(build.started, 1, 10) >= ? OR substr(build.ended, 1, 10) >= ?) ORDER BY build.id",
        (*exclude_roles, since[:10], since[:10]))]


def exec_note_count(connection: sqlite3.Connection) -> int:
    """How many `exec` notes the journal holds, from every writer; Activity says how many its capped read left out (sd:2111)."""
    return connection.execute("SELECT count(*) FROM note WHERE kind = 'exec'").fetchone()[0]
