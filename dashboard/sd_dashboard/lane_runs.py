"""Lane queue effectiveness (sd:14215): what each repository's merge lane did over the last 1, 7 or 30 days.

Read from each lane entry's newest checkpoint row (`lane:v1:<owner>/<repo>:<entry>`). An entry counts in a window
`[since, until)` when its run started inside it, `started_at`, or, for one never started, when it ended inside it,
and it had ended by `now`, `finished_at`. Its outcome is its last status: `merged`, `failed`, or `other` for the
other ended statuses (`ENDED`), a tripped one at its `tripped_at`; an entry still pending, running or prepared has
not ended and is not counted.

A merged entry's lane time runs from `started_at` to `finished_at`, the figure the operator reads from the lane rows
(note 134772: started in the window, merged); its wait runs from `enqueued_at` to `started_at`. `runs` lists
each merged entry by its finish, so the page plots lane time over time and a before and after shows; `by_day` is
the median per local day of finish.

`repositories` names every repository with an entry counted in the last `max(DAYS)` days, whatever the window, so
the page's choice of repositories does not change with the window. A row whose body or stamps do not read is
counted in `unreadable` and nowhere else. Nothing here writes.
"""

from __future__ import annotations

import json
import re
import statistics
from datetime import datetime, timedelta, timezone

from sd_db import reads

__all__ = ["DAYS", "ENDED", "REPOSITORY", "read"]

#: The windows the page offers, in days.
DAYS = (1, 7, 30)
#: The statuses an entry ends in; `pending`, `running` and `prepared` have not ended.
ENDED = frozenset({"merged", "failed", "cancelled", "skipped", "handed_back", "tripped"})
#: A repository as a lane key names it, `owner/name`, lowercase.
REPOSITORY = re.compile(r"[a-z0-9][a-z0-9-]{0,38}/[a-z0-9._-]{1,100}")
PREFIX = reads.LANE_KEYS[0]


def _instant(stamp) -> datetime | None:
    """A lane stamp (`...Z` or `...+00:00`) in UTC; None for one that does not read or names no zone."""
    if not isinstance(stamp, str) or not stamp:
        return None
    try:
        found = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    return found.astimezone(timezone.utc) if found.tzinfo else None


def _span(start: datetime | None, end: datetime | None) -> float | None:
    """Seconds from `start` to `end`; None when an edge is missing or they run backwards: never a guess."""
    return None if start is None or end is None or end < start else (end - start).total_seconds()


def _entries(connection, since: datetime, until: datetime, now: datetime) -> tuple[list[dict], int]:
    """Each lane entry counted in `[since, until)` that ended by `now`, from its newest row, and the rows that did not
    read. An entry that started in the window has a row stamped in it, so rows older than `since` are not read."""
    rows = reads.newest_lane_rows(connection, since.strftime("%Y-%m-%dT%H:%M:%S"))
    found, unreadable = [], 0
    for key, body in rows:
        repository, colon, _ = key[len(PREFIX):].partition(":")
        try:
            entry = json.loads(body)
        except (TypeError, ValueError):
            entry = None
        if not isinstance(entry, dict) or not colon or not REPOSITORY.fullmatch(repository):
            unreadable += 1
            continue
        status = entry.get("status")
        if not isinstance(status, str):
            unreadable += 1
            continue
        if status not in ENDED:
            continue
        # The breaker stamps `tripped_at` and no `finished_at` (sd_lane_base.trip_breaker): its trip is its end.
        finished = _instant(entry.get("tripped_at" if status == "tripped" else "finished_at"))
        started = _instant(entry.get("started_at"))
        if finished is None or (entry.get("started_at") is not None and started is None):
            unreadable += 1
            continue
        anchor = started or finished
        if not since <= anchor < until or finished > now:
            continue
        item, title = entry.get("item"), entry.get("title")
        found.append({"repo": repository, "item": item if isinstance(item, int) and not isinstance(item, bool) else None,
                      "title": title if isinstance(title, str) else "",
                      "outcome": status if status in ("merged", "failed") else "other", "anchor": anchor,
                      "started": started, "finished": finished, "enqueued": _instant(entry.get("enqueued_at"))})
    return found, unreadable


def _summary(entries: list[dict]) -> dict:
    merged = [entry for entry in entries if entry["outcome"] == "merged"]
    lane = [span for span in (_span(e["started"], e["finished"]) for e in merged) if span is not None]
    waits = [span for span in (_span(e["enqueued"], e["started"]) for e in merged) if span is not None]
    return {"ended": len(entries), "merged": len(merged),
            "failed": sum(1 for entry in entries if entry["outcome"] == "failed"),
            "other": sum(1 for entry in entries if entry["outcome"] == "other"),
            "share": len(merged) / len(entries) if entries else None,
            "timed": len(lane), "median": statistics.median(lane) if lane else None, "max": max(lane, default=None),
            "wait": statistics.median(waits) if waits else None}


def read(connection, *, now: str, days: int = 7, repositories: list[str] | tuple[str, ...] = (),
         since: datetime | None = None, until: datetime | None = None, zone=None) -> dict:
    """The lane report over the last `days` before `now`, or over `[since, until)` when both are given.

    `repositories` narrows it to those lanes, matched exactly; none is every lane. `zone` is the zone the days
    are counted in, the machine's own by default. Raises ValueError for a window or a name outside the rules.
    """
    if days not in DAYS:
        raise ValueError(f"{days!r} is not a lane report window: {', '.join(map(str, DAYS))} days")
    chosen = sorted(set(repositories))
    bad = [name for name in chosen if not isinstance(name, str) or not REPOSITORY.fullmatch(name)]
    if bad:
        raise ValueError(f"{bad[0]!r} is not a repository: owner/name, lowercase")
    stamp = _instant(now)
    if stamp is None:
        raise ValueError(f"{now!r} is not a time with its zone")
    until = until or stamp
    since = since or until - timedelta(days=days)
    seen, unreadable = _entries(connection, min(since, until - timedelta(days=max(DAYS))), until, stamp)
    entries = [entry for entry in seen if entry["anchor"] >= since and (not chosen or entry["repo"] in chosen)]
    by_repo: dict[str, list[dict]] = {}
    for entry in entries:
        by_repo.setdefault(entry["repo"], []).append(entry)
    merged = sorted((entry for entry in entries if entry["outcome"] == "merged"
                     and _span(entry["started"], entry["finished"]) is not None), key=lambda entry: entry["finished"])
    by_day: dict[str, list[float]] = {}
    for entry in merged:
        span = _span(entry["started"], entry["finished"])
        if span is not None:
            by_day.setdefault(entry["finished"].astimezone(zone).date().isoformat(), []).append(span)
    iso = lambda at: at.isoformat(timespec="seconds")  # noqa: E731
    return {"error": "", "days": days, "since": iso(since), "until": iso(until), "unreadable": unreadable,
            "repositories": sorted({entry["repo"] for entry in seen}), "chosen": chosen,
            "summary": _summary(entries),
            "repos": [{"repo": repo, **_summary(rows)} for repo, rows in sorted(by_repo.items())],
            "runs": [{"repo": e["repo"], "item": e["item"], "title": e["title"], "finished": iso(e["finished"]),
                      "seconds": _span(e["started"], e["finished"]), "wait": _span(e["enqueued"], e["started"])}
                     for e in merged],
            "by_day": [{"day": day, "merged": len(spans), "median": statistics.median(spans)}
                       for day, spans in sorted(by_day.items())]}
