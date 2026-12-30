"""Metrics' waste part (sd:12594): what the last `WASTE_DAYS` spent on work that delivered nothing.

`metrics_screen.document` holds it as `waste`, under Cost and attention. It reads rows already held: the build
runs and their cost rows, the items' completion receipts, the review receipts and the lane's entries. It has no
table and no job of its own. A run with no recorded cost is counted as unknown, never as $0.
"""

from __future__ import annotations

import json
from datetime import timedelta

from sd_db import reads, usage, waste_reads
from sd_db.build_base import LANE_STEPS, _delivered

__all__ = ["WASTE_DAYS", "waste"]

#: The days the waste view reads, ending now.
WASTE_DAYS = 30


def _in_window(rows, since: float) -> list[tuple[int, str]]:
    """`(owner, run id)` of each `(owner, run id, stamp)` row whose stamp is a time at or after `since`, in
    seconds. A stamp is parsed, never compared as text: text that is no time sorts after every date."""
    from .metrics_screen import _seconds  # that module imports this one

    return sorted({(owner, run) for owner, run, at in rows if (stamp := _seconds(at)) is not None and stamp >= since})


def _cancelled_item_runs(connection, since: float) -> list[tuple[int, str]]:
    """`(item, run id)` of each build run an item cancelled at or after `since` was in
    (`waste_reads.cancelled_item_runs`). Its charge stops at its exit: a run started after its cancel, or after
    its own build row ended, is the bundle's, not its own (a fix requeues only the members it takes, and clears
    their end); a time that does not read leaves no run out."""
    from .metrics_screen import _seconds  # that module imports this one

    rows = waste_reads.cancelled_item_runs(connection)
    return _in_window(((item, run, at) for item, run, at, started, ended in rows
                       if (begun := _seconds(started)) is None
                       or all(end is None or begun <= end for end in (_seconds(at), _seconds(ended)))), since)


#: What became of the items of a cancelled build that stays in the sum, the worst first (`_cancelled_builds`).
FATES = ("nothing", "unrecorded", "elsewhere")


def _cancelled_builds(connection, since: float) -> tuple[list[tuple[int, str]], dict[int, str]]:
    """`(build, run id)` of each run of a build cancelled at or after `since` whose own branch did not land, and
    each such build's fate (sd:16456). A lead who finishes a blocked build closes its item, and that cancels the
    build, so the lane's merged entries say what landed.

    A run landed when a merged entry on the run's branch delivered each item it was for: one that is not keeps the
    run, so a bundle does not hide a member that did not land. An entry that holds the item as a slice, claims
    `associate-only` or still owes its delivery (`build_base._delivered`) delivered nothing. A row that
    ended before the run started was not in it. A merge that finished before the run started did not land it, unless
    the run started at a lane step, which goes on with that merge. The fate is that of the item worst off: `nothing`, it is open or cancelled; `unrecorded`, it is
    done and no merged entry delivers it; `elsewhere`, another merged entry does."""
    from .metrics_screen import _seconds  # that module imports this one

    found = waste_reads.cancelled_build_runs(connection)
    facts = {run: rest for _build, run, _ended, *rest in found}
    runs = _in_window((row[:3] for row in found), since)
    held = waste_reads.bundle_items(connection, sorted({build for build, _run in runs}))
    lane = reads.lane_entries_by_item(connection) if runs else {}

    def fate(build: int, run: str) -> str | None:
        branch, started, step = facts[run]
        begun = _seconds(started)

        def ran_by(stamp) -> bool:
            return begun is None or (at := _seconds(stamp)) is None or begun <= at

        items = [(delivered, [entry for _key, _first, entry in lane.get(item, ())
                              if _delivered(entry) and item in reads.lane_delivered(entry)])
                 for item, ended, delivered in held.get(build, ()) if ran_by(ended)]
        missing = [row for row in items if not any(
            entry.get("branch") == branch and (step in LANE_STEPS or ran_by(entry.get("finished_at"))) for entry in row[1])]
        if items and not missing:
            return None
        if not all(delivered for delivered, _merged in missing):
            return "nothing"
        return "elsewhere" if missing and all(merged for _done, merged in missing) else "unrecorded"

    fates: dict[int, str] = {}
    kept = []
    for build, run in runs:
        if (became := fate(build, run)) is not None:
            kept.append((build, run))
            fates[build] = min(became, fates.get(build, became), key=FATES.index)
    return kept, fates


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

    `builds`: the build runs of each build that ended `cancelled` in the window, no member of it delivered and its
    own branch not landed (`_cancelled_builds`), `count` the builds that ran; `fates` splits it by what became of
    their items (`FATES`). `items`: the build runs of each item cancelled in the window (`_cancelled_item_runs`),
    `count` the items that ran; an item never built spent nothing. Each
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
        builds, fates = _cancelled_builds(connection, since)
        items = _cancelled_item_runs(connection, since)
        costs = reads.run_cost_rows(connection, sorted({run for _owner, run in [*builds, *items]}))
        rounds = reads.repeat_blockers(connection, start.isoformat(timespec="seconds"))
        retries = _lane_retries(connection, since)

    def part(rows: list) -> dict:
        return {"count": len({owner for owner, _run in rows}), **_run_spend(costs, (run for _owner, run in rows))}

    return {"error": "", "days": WASTE_DAYS, "builds": part(builds), "items": part(items),
            "fates": {fate: part([row for row in builds if fates[row[0]] == fate]) for fate in FATES},
            "total": _run_spend(costs, (run for _owner, run in [*builds, *items])),
            "rounds": {"count": rounds["repeated"], "of": rounds["rounds"], "usd": None}, "retries": retries}
