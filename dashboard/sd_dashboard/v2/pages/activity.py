"""Activity (sd:2111): the 24-hour timeline, from the records the library already keeps. `?range=7d` reads 7 days,
for Today's Timeline (pack sd:7681) and the Day view's earlier days (sd:15868). `/api/activity/wins` is the wins wall
(sd:15866): what landed on each day of the last 53 weeks, and with `?day=` that day's items; `?zone=` is the browser's
zone, whose days it counts when no display zone is set."""

from __future__ import annotations

from . import Api, Page


def _read(read):
    from ... import activity_screen

    asked = read.parameters
    span = asked.get("range", ["24h"])
    if set(asked) - {"range"} or len(span) != 1 or span[0] not in activity_screen.RANGES:
        return 400, {"error": f"Activity takes a range, {' or '.join(activity_screen.RANGES)}."}
    doc = activity_screen.document(read.connection, now=read.now, jobs_backend=read.jobs,
                                   window=activity_screen.RANGES[span[0]], read=read)
    from ...places import placer

    area = placer(read.connection)
    for event in doc["events"]:
        if "area" in event:  # a plugin page's event has its plugin's
            continue
        slug = f"{event['owner']}/{event['repo']}" if event.get("owner") else None
        event["area"] = area(repo=event.pop("path", None), slug=slug, job=event["id"].removeprefix("job:"))
    return doc


def _wins(read):
    from ... import activity_screen

    asked = read.parameters
    day, zone = asked.get("day", [None]), asked.get("zone", [None])
    if (set(asked) - {"day", "zone"} or len(day) != 1 or len(zone) != 1
            or (day[0] is not None and not activity_screen.is_day(day[0]))
            or (zone[0] is not None and not activity_screen.is_zone(zone[0]))):
        return 400, {"error": "The wall takes a day, as YYYY-MM-DD, and the browser's zone by its name."}
    from ...places import placer

    return activity_screen.wins(read.connection, now=read.now, area=placer(read.connection), day=day[0], zone=zone[0])


PAGE = Page(
    section="Activity",
    routes=("/activity",),
    html="activity.html",
    item="sd:2111",
    api=(Api("/api/activity", _read, query=True), Api("/api/activity/wins", _wins, query=True)),
    count="/api/activity",
)
