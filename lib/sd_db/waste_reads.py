"""The two reads Metrics' waste part makes of the build tables (sd:12594).

The dashboard issues no SQL of its own (criterion 12); `reads` is at its line ceiling (sd:13625), so the queries
live here. Each returns rows unfiltered by time: the dashboard parses each stamp and keeps the window, since text
that is no time would sort after every date.
"""

from __future__ import annotations

import sqlite3

from . import build
from .runner import ALONE

__all__ = ["cancelled_build_runs", "cancelled_item_runs"]


def cancelled_build_runs(connection: sqlite3.Connection) -> list[tuple[int, str, str | None]]:
    """`(build, run id, ended)` of each build run of a build that ended `cancelled`: a cancel, and the build a
    requeue or a bundle drop replaced. The table holds a draft's, a teammate's and a runner's rows too, so the
    scope is named: only a `build.SCOPE` row is a build. A build's runs hang on its own row, so a bundle member's
    row, which has none, is no row here. A lead's `cancelled` is its own item's end, not its bundle's: an enqueue
    cancels a skipped lead and marks the member it delivered done, so a build with a `done` member delivered and
    wasted none of its runs (lane review of build/sd-4306)."""
    return [tuple(row) for row in connection.execute(
        "SELECT build.id, runner_run.id, build.ended FROM build JOIN runner_run ON runner_run.build = build.id "
        "WHERE build.scope = ? AND build.status = 'cancelled' AND NOT EXISTS (SELECT 1 FROM build AS member "
        "WHERE member.parent = build.id AND member.scope = ? AND member.status = 'done')",
        (build.SCOPE, build.SCOPE))]


def cancelled_item_runs(connection: sqlite3.Connection) -> list[tuple[int, str, str | None, str | None, str | None]]:
    """`(item, run id, cancelled at, run started, row ended)` of each build run a cancelled item (its `completion`
    receipt says `cancelled`, and when) was in: the runs of each bundle it was a build of, as `reads.review_costs`
    counts a run for each of its items. A delivered row stays in its bundle, so a later run of its lead that left it
    out is here too; the caller drops it by the row's end (sd:14927). Its row and the row its runs hang on are both
    `build.SCOPE` rows: a draft's or a teammate's run is no build run. A member cancelled on its own
    (`runner.ALONE`) was in the released runs up to its `run_count` and no later one. A lead its run skipped
    (`build.SKIPPED_ALONE`, the run's id after it) was in the runs up to that one: the bundle's later runs hang on
    its row too, and move its `run_count`. Fields that are no JSON, and a receipt of another shape, are no cancel
    here."""
    return [tuple(row) for row in connection.execute(
        "SELECT item.id, runner_run.id, "
        "json_extract(CASE WHEN json_valid(item.fields) THEN item.fields END, '$.completion.at'), "
        "runner_run.created_at, build.ended "
        "FROM item JOIN build ON build.item = item.id AND build.scope = ? "
        "JOIN build AS holder ON holder.id = COALESCE(build.parent, build.id) AND holder.scope = ? "
        "JOIN runner_run ON runner_run.build = holder.id WHERE item.status = 'done' "
        "AND json_extract(CASE WHEN json_valid(item.fields) THEN item.fields END, '$.completion.outcome') = 'cancelled' "
        "AND (build.parent IS NULL OR substr(COALESCE(build.result, ''), 1, ?) != ? "
        "OR (runner_run.released_at IS NOT NULL AND runner_run.run <= COALESCE(build.run_count, 0))) "
        "AND NOT (build.parent IS NULL AND EXISTS (SELECT 1 FROM runner_run AS skip WHERE skip.build = build.id "
        "AND skip.run < runner_run.run AND substr(COALESCE(build.result, ''), 1, length(? || skip.id || ':')) "
        "= ? || skip.id || ':'))",
        (build.SCOPE, build.SCOPE, len(ALONE), ALONE, build.SKIPPED_ALONE, build.SKIPPED_ALONE))]
