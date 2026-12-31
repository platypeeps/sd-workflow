"""The Activity page's reads (sd:2111), split from `reads` (sd:13625), which re-exports them; and `item_runs`, behind an item's Preview panel."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable

#: What the detail of a run says when its review found no diff (`build_run_review`); Preview reads it.
NO_DIFF = "the branch changes no file against its base"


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


def recent_runs(connection: sqlite3.Connection, *, since: str) -> list[sqlite3.Row]:
    """Each build and teammate run still open, or released on or after the day of `since`, a row a build that was in it,
    the lead first, in run order (sd:16445): the run's own stamps, step, outcome and detail, and the build's `item`, `status`,
    `result`, `started` and `ended`. A requeue clears those two on the build, so an earlier run's times are the run's alone.

    A coarse bound, as `delivery_notes`; a build that left the bundle keeps the `run_count` of its last run."""
    return connection.execute(
        "SELECT runner_run.id, runner_run.build, runner_run.repo, runner_run.start_step, runner_run.step, runner_run.outcome, "
        "runner_run.detail, runner_run.created_at, runner_run.heartbeat_at, runner_run.released_at, member.scope, member.item, member.status, "
        "member.result, member.started, member.ended FROM runner_run JOIN build AS member ON (member.id = runner_run.build "
        "OR member.parent = runner_run.build) AND member.run_count >= runner_run.run "
        "WHERE member.scope IN ('build', 'teammate') "
        "AND (runner_run.released_at IS NULL OR substr(runner_run.released_at, 1, 10) >= ?) "
        "ORDER BY runner_run.build, runner_run.run, member.parent IS NOT NULL, member.id", (since[:10],)).fetchall()


def item_runs(connection: sqlite3.Connection, items: Iterable[int]) -> list[sqlite3.Row]:
    """Each build and teammate run that worked on one of `items`, oldest first (sd:16350): its `build`, `repo`,
    `branch`, `work_path`, `created_at`, `released_at`, `outcome`, `step`, `detail` and `authored_head`. A bundle's run is its lead's, so a member's build answers with that one, up to its
    own `run_count`, as `recent_runs`: a member that landed is in no later run of its lead;
    a cancelled build answers with none, nor does a run that ended with no commit (`build_reap._empty`)."""
    return connection.execute(
        "SELECT DISTINCT runner_run.id, runner_run.build, runner_run.repo, runner_run.branch, runner_run.work_path, runner_run.created_at, "
        "runner_run.released_at, runner_run.outcome, runner_run.step, runner_run.detail, runner_run.authored_head "
        "FROM build JOIN runner_run ON runner_run.build = COALESCE(build.parent, build.id) "
        "AND build.run_count >= runner_run.run "
        "WHERE build.item IN (SELECT value FROM json_each(?)) AND build.scope IN ('build', 'teammate') "
        "AND build.status != 'cancelled' AND NOT (build.scope = 'build' AND runner_run.step = 'building' "
        "AND COALESCE(runner_run.outcome, '') = 'done') ORDER BY runner_run.created_at, runner_run.id", (json.dumps(sorted(items)),)).fetchall()
