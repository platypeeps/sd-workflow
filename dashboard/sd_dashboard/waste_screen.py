"""Metrics' waste part (sd:12594): what the last `WASTE_DAYS` spent on work that delivered nothing.

`metrics_screen.document` holds it as `waste`, under Cost and attention. It reads rows already held: the build
runs and their cost rows, the items' completion receipts, the review receipts and the lane's entries. It has no
table and no job of its own. A run with no recorded cost is counted as unknown, never as $0.
"""

from __future__ import annotations

import json
from datetime import timedelta

from sd_db import build, reads, usage
from sd_db.runner import ALONE

__all__ = ["WASTE_DAYS", "waste"]

#: The days the waste view reads, ending now.
WASTE_DAYS = 30


def _in_window(rows, since: float) -> list[tuple[int, str]]:
    """`(owner, run id)` of each `(owner, run id, stamp)` row whose stamp is a time at or after `since`, in
    seconds. A stamp is parsed, never compared as text: text that is no time sorts after every date."""
    from .metrics_screen import _seconds  # that module imports this one

    return sorted({(owner, run) for owner, run, at in rows if (stamp := _seconds(at)) is not None and stamp >= since})


def _cancelled_build_runs(connection, since: float) -> list[tuple[int, str]]:
    """`(build, run id)` of each build run of a build that ended `cancelled` at or after `since`: a cancel, and
    the build a requeue or a bundle drop replaced. The table holds a draft's, a teammate's and a runner's rows
    too, so the scope is named: only a `build.SCOPE` row is a build. A build's runs hang on its own row, so a
    bundle member's row, which has none, is no row here. A lead's `cancelled` is its own item's end, not its
    bundle's: an enqueue cancels a skipped lead and marks the member it delivered done, so a build with a
    `done` member delivered and wasted none of its runs (lane review of build/sd-4306)."""
    return _in_window(connection.execute(
        "SELECT build.id, runner_run.id, build.ended FROM build JOIN runner_run ON runner_run.build = build.id "
        "WHERE build.scope = ? AND build.status = 'cancelled' AND NOT EXISTS (SELECT 1 FROM build AS member "
        "WHERE member.parent = build.id AND member.scope = ? AND member.status = 'done')",
        (build.SCOPE, build.SCOPE)), since)


def _cancelled_item_runs(connection, since: float) -> list[tuple[int, str]]:
    """`(item, run id)` of each build run an item cancelled at or after `since` was in (its `completion` receipt
    says `cancelled`, and when): the runs of each bundle it was a build of, as `reads.review_costs` counts a run
    for each of its items. Its row and the row its runs hang on are both `build.SCOPE` rows: a draft's or a
    teammate's run is no build run. A member cancelled on its own (`runner.ALONE`) was in the released runs up
    to its `run_count` and no later one. A lead its run skipped (`build.SKIPPED_ALONE`, the run's id after it)
    was in the runs up to that one: the bundle's later runs hang on its row too, and move its `run_count`.
    Its charge stops at its exit: a run started after its cancel is the bundle's, not its own (a fix after
    an operator cancel requeues only the members left); a run whose start does not read stays counted.
    Fields that are no JSON, and a receipt of another shape, are no cancel here."""
    from .metrics_screen import _seconds  # that module imports this one

    rows = connection.execute(
        "SELECT item.id, runner_run.id, "
        "json_extract(CASE WHEN json_valid(item.fields) THEN item.fields END, '$.completion.at'), "
        "runner_run.created_at "
        "FROM item JOIN build ON build.item = item.id AND build.scope = ? "
        "JOIN build AS holder ON holder.id = COALESCE(build.parent, build.id) AND holder.scope = ? "
        "JOIN runner_run ON runner_run.build = holder.id WHERE item.status = 'done' "
        "AND json_extract(CASE WHEN json_valid(item.fields) THEN item.fields END, '$.completion.outcome') = 'cancelled' "
        "AND (build.parent IS NULL OR substr(COALESCE(build.result, ''), 1, ?) != ? "
        "OR (runner_run.released_at IS NOT NULL AND runner_run.run <= COALESCE(build.run_count, 0))) "
        "AND NOT (build.parent IS NULL AND EXISTS (SELECT 1 FROM runner_run AS skip WHERE skip.build = build.id "
        "AND skip.run < runner_run.run AND substr(COALESCE(build.result, ''), 1, length(? || skip.id || ':')) "
        "= ? || skip.id || ':'))",
        (build.SCOPE, build.SCOPE, len(ALONE), ALONE, build.SKIPPED_ALONE, build.SKIPPED_ALONE))
    return _in_window(((item, run, at) for item, run, at, started in rows
                       if (begun := _seconds(started)) is None or (end := _seconds(at)) is None or begun <= end), since)


def _run_spend(costs: dict, runs) -> dict:
    """What `runs` cost, from `costs` (`reads.run_cost_rows`): the dollars of the cost rows that hold a figure,
    and `unknown`, the runs with no such row. A run of unknown cost is never $0: when every run is unknown the
    sum is None, and only no run at all is $0.00."""
    runs = set(runs)
    known = {run: [row["usd"] for row in costs.get(run, ()) if row["usd"] is not None] for run in runs}
    unknown = sum(not figures for figures in known.values())
    return {"runs": len(runs), "unknown": unknown,
            "usd": None if runs and unknown == len(runs) else sum((sum(figures) for figures in known.values()), 0.0)}


def _lane_retries(connection, since: float) -> dict:
    """The lane entries enqueued at or after `since` that were not the first for their repository and branch:
    an earlier entry of that branch had not merged. After a merged entry the branch's next one is a new use of
    the name, not a retry. `unread` counts the lane bodies that name no repository, branch or enqueue time."""
    from .metrics_screen import _seconds  # that module imports this one

    entries, unread = [], 0
    for row in reads.lane_entries(connection):
        try:
            entry = json.loads(row["body"]) if isinstance(row["body"], str) else None
        except (ValueError, RecursionError):
            entry = None
        entry = entry if isinstance(entry, dict) else {}
        repository, branch, at = entry.get("repository"), entry.get("branch"), _seconds(entry.get("enqueued_at"))
        if not (isinstance(repository, str) and repository and isinstance(branch, str) and branch) or at is None:
            unread += 1
            continue
        entries.append((at, row["key"], (repository.lower(), branch), entry.get("status") == "merged"))
    retries = 0
    tried: set[tuple[str, str]] = set()
    for at, _key, branch, merged in sorted(entries):
        retries += branch in tried and at >= since
        (tried.discard if merged else tried.add)(branch)
    return {"count": retries, "unread": unread}


def waste(connection, *, now: str) -> dict:
    """What the last `WASTE_DAYS` spent on work that delivered nothing, read from rows already held.

    `builds`: the build runs of each build that ended `cancelled` in the window, no member of it delivered
    (`_cancelled_build_runs`), `count` the builds that ran. `items`: the build runs of each item cancelled in
    the window (`_cancelled_item_runs`), `count` the items that ran; an item never built spent nothing. Each
    holds `runs`, `unknown` and `usd` as `_run_spend` reads them, API-equivalent dollars. A cancelled item's
    build is often cancelled too, so `total` reads the distinct runs of both once.
    `rounds`: the blocking review rounds that repeated a blocker of an earlier round, by path and summary, `of`
    the blocking rounds (`reads.repeat_blockers`, the count the document's `repeats` shares); `usd` is None: a
    round records no cost, so its spend is unknown.
    `retries`: the lane retries (`_lane_retries`). Every read is one transaction, so the parts agree.
    """
    from .metrics_screen import _stamp  # that module imports this one

    start = _stamp(now) - timedelta(days=WASTE_DAYS)
    since = start.timestamp()
    with usage._snapshot(connection):
        builds, items = _cancelled_build_runs(connection, since), _cancelled_item_runs(connection, since)
        costs = reads.run_cost_rows(connection, sorted({run for _owner, run in [*builds, *items]}))
        rounds = reads.repeat_blockers(connection, start.isoformat(timespec="seconds"))
        retries = _lane_retries(connection, since)

    def part(rows: list) -> dict:
        return {"count": len({owner for owner, _run in rows}), **_run_spend(costs, (run for _owner, run in rows))}

    return {"error": "", "days": WASTE_DAYS, "builds": part(builds), "items": part(items),
            "total": _run_spend(costs, (run for _owner, run in [*builds, *items])),
            "rounds": {"count": rounds["repeated"], "of": rounds["rounds"], "usd": None}, "retries": retries}
