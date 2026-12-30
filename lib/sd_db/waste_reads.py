"""The reads Metrics' waste part makes of the build tables (sd:12594).

The dashboard issues no SQL of its own (criterion 12); `reads` is at its line ceiling (sd:13625), so the queries
live here. Each returns rows unfiltered by time: the dashboard parses each stamp and keeps the window, since text
that is no time would sort after every date.
"""

from __future__ import annotations

import json
import sqlite3

from . import build
from .build_base import LANE_STEPS
from .build_lane import DELIVERED
from .runner import ALONE

__all__ = ["bundle_items", "cancelled_build_runs", "cancelled_item_runs"]


def bundle_items(connection: sqlite3.Connection, builds: list[int]) -> dict[int, list[tuple[int, str | None, bool]]]:
    """`(item, row ended, delivered)` of each row of each of `builds`, its own and its members', that no run of it
    delivered. `delivered`: the item is done and its receipt does not say `cancelled`. A `done` row is left out: the
    run that delivered it is no waste (`cancelled_build_runs`), and a later run was not for it."""
    found: dict[int, list[tuple[int, str | None, bool]]] = {}
    for holder, item, ended, delivered in connection.execute(
            "SELECT COALESCE(build.parent, build.id), item.id, build.ended, item.status = 'done' AND COALESCE("
            "json_extract(CASE WHEN json_valid(item.fields) THEN item.fields END, '$.completion.outcome'), '') "
            "!= 'cancelled' FROM build JOIN item ON item.id = build.item WHERE build.scope = ? "
            "AND build.status != 'done' AND COALESCE(build.parent, build.id) IN (SELECT value FROM json_each(?))",
            (build.SCOPE, json.dumps(builds))):
        found.setdefault(holder, []).append((item, ended, bool(delivered)))
    return found


def cancelled_build_runs(connection: sqlite3.Connection) -> list[tuple[int, str, str | None, str, str, str]]:
    """`(build, run id, ended, branch, run started, start step)` of each build run of a build that ended
    `cancelled`: a cancel, and the build a requeue or a bundle drop replaced. The table holds a draft's, a
    teammate's and a runner's rows too, so the scope is named: only a `build.SCOPE` row is a build. A build's runs hang on its own row, so a bundle member's
    row, which has none, is no row here. A lead's `cancelled` is its own item's end, not its bundle's: an enqueue
    cancels a skipped lead and marks the member it delivered done, so the run that delivered a `done` member, and
    each before it, is no waste (lane review of build/sd-4306). Nor is one that started at a lane step, which goes
    on with that delivery. A later run is: a Retry of the lead alone (sd:15102). A `done` member whose result names
    no run of the build (`DELIVERED`) keeps every run out, as when it landed is not known."""
    return [tuple(row) for row in connection.execute(
        "SELECT build.id, runner_run.id, build.ended, runner_run.branch, runner_run.created_at, runner_run.start_step "
        "FROM build JOIN runner_run ON runner_run.build = build.id "
        "WHERE build.scope = ? AND build.status = 'cancelled' AND NOT EXISTS (SELECT 1 FROM build AS member "
        "LEFT JOIN runner_run AS landed ON landed.build = build.id "
        "AND substr(member.result, 1, length(? || landed.id || ?)) = ? || landed.id || ? "
        "WHERE member.parent = build.id AND member.scope = ? AND member.status = 'done' "
        "AND (landed.run IS NULL OR runner_run.run <= landed.run "
        f"OR runner_run.start_step IN ({', '.join('?' for _ in LANE_STEPS)})))",
        (build.SCOPE, *DELIVERED, *DELIVERED, build.SCOPE, *LANE_STEPS))]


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
