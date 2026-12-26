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


def recent_builds(connection: sqlite3.Connection, *, since: str,
                  exclude_roles=("exec",)) -> list[tuple[int, str | None, int | None]]:
    """(id, item repository, budget in minutes) of builds that started or ended on or after the day of `since`, but for
    `exclude_roles`. The budget is a teammate run's, from which Activity marks its due time (sd:15868).

    A coarse bound, as `delivery_notes`; behind the dashboard's Activity (sd:2111), whose repository filter needs the item's repository.
    """
    marks = ", ".join("?" for _ in exclude_roles) or "''"
    return [(row[0], row[1], row[2]) for row in connection.execute(
        f"SELECT build.id, item.repo, build.budget_minutes FROM build LEFT JOIN item ON item.id = build.item "
        f"WHERE build.role NOT IN ({marks}) "
        "AND (substr(build.started, 1, 10) >= ? OR substr(build.ended, 1, 10) >= ?) ORDER BY build.id",
        (*exclude_roles, since[:10], since[:10]))]


def first_note_at(connection: sqlite3.Connection) -> str | None:
    """The oldest note's timestamp, or None with no note: where the journal starts, before which Activity's wins wall
    draws no record (sd:15866)."""
    row = connection.execute("SELECT timestamp FROM note ORDER BY id LIMIT 1").fetchone()
    return row[0] if row else None


def exec_note_count(connection: sqlite3.Connection) -> int:
    """How many `exec` notes the journal holds, from every writer; Activity says how many its capped read left out (sd:2111)."""
    return connection.execute("SELECT count(*) FROM note WHERE kind = 'exec'").fetchone()[0]


def notify_marks(connection: sqlite3.Connection, *, since: str) -> list[tuple[str, str, str | None]]:
    """Each `pushed:` and `unsent:` watermark `sd_notify` wrote on or after the day of `since`, oldest first, as
    `(key, timestamp, body)` (sd:15772).

    A coarse bound, as `delivery_notes`: the caller compares each stamp exactly. Without it every Activity read took
    every mark there ever was, each with its message, to show a day of them (sd:15861); a mark is never deleted.
    """
    return [tuple(row) for row in connection.execute(
        "SELECT key, timestamp, body FROM state WHERE kind = 'watermark' AND timestamp >= ? AND (substr(key, 1, 7) = 'pushed:' "
        "OR substr(key, 1, 7) = 'unsent:') ORDER BY id", (since[:10],))]
