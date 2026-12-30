"""Activity: one timeline of the last 24 hours, behind the default UI's Activity page (sd:2111).

The page is the built-in plugin `plugins/activity/` (sd:16359); it holds no rows. It reads one JSON
document, `/api/activity`, built here from records the library already
keeps, so the port adds no collector:

- **merge**: the `comment` note `ship.note_merge` writes (`reads.delivery_notes`) when `sd-ship`
  lands a pull request ("Code delivery <url> at <sha>", then the evidence
  JSON). The time is the note's, which is when the merge was observed.
- **review**: the review each of those merges carried, from the same note's
  evidence (operator ruling on sd:2211, 2026-10-03): `review_selection`
  names who reviewed, and how many readers were asked when fewer answered
  (`asked_reviews`, sd:15852), and `review_clearance` says how the review let the
  merge through -- none for a clean or advisory review, `adjudicated` for
  blocking findings whose dispositions the operator accepted. Only reviews
  that reached a merge are recorded, so a review that never shipped is not
  here; the time is the merge's, since the review's own is not recorded.
  A delivery in the window with no review record is counted in
  `review_unrecorded`, so the page says so rather than drop it.
- **run**: runner builds that started or ended in the window (`reads.recent_builds`, with the item's repository), as
  `operations.build_state` reads them. `exec` builds are left to `command`. A build with a budget carries `due`,
  its start plus the budget, which the Day view marks (sd:15868).
- **job**: each launchd job whose log `cron-jobs.sh` wrote in the window,
  as `operations.job_state` reads it (Today's failed-job read, sd:2110).
  A failed run is a warning; an interrupted one (a signal nobody accounted
  for) is a caution, and both can retry, as Management shows them. Such a
  job whose log time cannot be read has no place on a timeline; its name
  goes in `undated`, so the page says so rather than drop it.
- **command**: the execution journal, `runner_exec.execution_journal`
  (v1 Operations > Commands; the design's journal, sd:2180): palette runs and
  runner runs alike (sd:2183), and the commands the pages run, which
  `command_journal` records in the palette's shape with scope `dashboard`
  (sd:5541), with the notes no known writer left counted in
  `journal_skipped`. Every record it returns comes, older ones too, so the
  page's "All read" range can show them; the other kinds stay in the window.
  The read is the latest `JOURNAL_CAP` notes: `journal_unread` counts the
  older ones it left out, so the page says so rather than cut them silently.
  A page's command shows how it ended as its detail, from its log
  (`command_journal.said`, sd:7274), not the holder item's title.
- **page:<address>**: the events of each plugin page that has an `events` read (sd:16126), one kind per page, which
  `pages` names. `contributed` reads them.

A source that raises is named in `sources` with its reason and adds no
rows, so a failed read never looks like a quiet day. Nothing here writes.
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time as clock
from collections import Counter
from collections.abc import Callable
from concurrent.futures import Future
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sd_db import connect, operations, reads, runner_exec
from sd_db import today as today_reads
from sd_db.errors import SdDbError

from . import command_journal

__all__ = ["JOURNAL_CAP", "KINDS", "RANGES", "WALL_WEEKS", "WINDOW", "document", "is_day", "is_zone", "reviews", "wins"]

WINDOW = timedelta(hours=24)

#: The windows a read may ask for (`/api/activity?range=`): the page's 24 hours, and the 7 days Today's
#: Timeline draws its Activity lanes over (pack sd:7681). The rail badge stays on the 24 hours either way.
RANGES = {"24h": WINDOW, "7d": timedelta(days=7)}

#: The latest exec notes the journal read takes (the library's own bound).
JOURNAL_CAP = 100

#: The kinds the page draws, in lane order. The design's deploy and mail kinds are left out: no repository records
#: GitHub deployments and no deploy log exists, and the operator ruled out a mail reader (sd:2212).
KINDS = ("merge", "run", "review", "command", "notify")

_DELIVERY = re.compile(r"Code delivery (https://github\.com/([^/\s]+)/([^/\s]+)/pull/([0-9]+)) at ([0-9a-f]{7,64})")

#: Build status -> the state grammar's glyph class.
_RUN_STATE = {"done": "ok", "cancelled": "ok", "blocked": "caution", "failed": "warning",
              "queued": "queued", "running": "queued", "ending": "queued"}


def _utc(stamp) -> datetime | None:
    if not isinstance(stamp, str) or not stamp:
        return None
    try:
        value = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
    except (ValueError, OverflowError):  # the second for a zone that takes year 1 or 9999 past the calendar
        return None


def _iso(value: datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


def _inside(stamp, start: datetime, end: datetime) -> str | None:
    """The stamp as `YYYY-MM-DDTHH:MM:SSZ` when it falls in [start, end], else None."""
    value = _utc(stamp)
    return _iso(value) if value is not None and start <= value <= end else None


def merges(connection, start: datetime, end: datetime) -> list[dict]:
    rows = reads.delivery_notes(connection, since=_iso(start))
    out = []
    for row in rows:
        at = _inside(row["timestamp"], start, end)
        match = _DELIVERY.match(row["body"] or "")
        if at is None or match is None:
            continue
        url, owner, repo, number, sha = match.groups()
        out.append({"id": f"merge:{row['id']}", "k": "merge", "at": at, "s": "ok", "repo": repo,
                    "what": row["title"] or f"{repo}#{number}", "detail": f"{owner}/{repo} · {sha[:12]}",
                    "ref": f"{repo}#{number}", "url": url, "owner": owner, "pr": int(number), "item": row["item"],
                    "commit": sha, "src": "sd-ship delivery note (ship.note_merge)"})
    return out


#: `review_clearance.kind` -> (state, verdict). No clearance is a clean or advisory review.
_CLEARANCE = {None: ("ok", "clean or advisory"),
              "adjudicated": ("caution", "blocking findings; the operator accepted their dispositions")}


def _evidence(body: str) -> dict:
    """The JSON `ship.note_merge` writes under the delivery line, or {} when the note carries none."""
    _, _, rest = body.partition("\n")
    try:
        value = json.loads(rest)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def reviews(connection, start: datetime, end: datetime, unrecorded: dict) -> list[dict]:
    """The review each delivery in the window carried, at the merge's time; `unrecorded` counts deliveries with none."""
    out, missing = [], 0
    for row in reads.delivery_notes(connection, since=_iso(start)):
        at = _inside(row["timestamp"], start, end)
        match = _DELIVERY.match(row["body"] or "")
        if at is None or match is None:
            continue
        url, owner, repo, number, _ = match.groups()
        evidence = _evidence(row["body"])
        selection = evidence.get("review_selection")
        selection = selection if isinstance(selection, dict) else {}
        by = selection.get("reviewed_by")
        if not isinstance(by, list) or not by:
            missing += 1
            continue
        reviewers = [str(name) for name in by]
        # sd:15852: a deep change asks two readers; with one down the row read as a standard review.
        asked = selection.get("asked_reviews")
        short = f"{len(reviewers)} of {asked} asked" if type(asked) is int and asked > len(reviewers) else None
        clearance = evidence.get("review_clearance")
        kind = clearance.get("kind") if isinstance(clearance, dict) else None
        state, verdict = _CLEARANCE.get(kind, ("unknown", f"cleared as {kind!r}, a kind this page does not know"))
        head = evidence.get("reviewed_head") if isinstance(evidence.get("reviewed_head"), str) else None
        names = ", ".join(reviewers)
        out.append({"id": f"review:{row['id']}", "k": "review", "at": at, "s": state, "repo": repo,
                    "what": f"{names} reviewed {repo}#{number}", "detail": verdict + (f" · {short}" if short else "") + (f" · head {head[:12]}" if head else ""),
                    "ref": f"{repo}#{number}", "url": url, "owner": owner, "pr": int(number), "item": row["item"],
                    "title": row["title"], "reviewers": reviewers, "asked": short, "requested": selection.get("requested_provider"),
                    "verdict": verdict, "clearance": kind, "head": head,
                    "src": "sd-ship delivery note: review_selection and review_clearance"})
    unrecorded["n"] = missing  # Only a read that finished counts; a failed one leaves 0 and names itself in `sources`.
    return out


def _repo_label(path: str | None) -> str | None:
    """An item's repository as merges label theirs: the last path part, which names the GitHub repository it clones."""
    return (Path(path).name or None) if path else None


def runs(connection, start: datetime, end: datetime) -> list[dict]:
    rows = reads.recent_builds(connection, since=_iso(start))
    out = []
    for ident, repo, budget in rows:
        state = operations.build_state(connection, ident)
        began = _utc(state["started"])
        at = _inside(state["ended"], start, end) or _inside(state["started"], start, end)
        if at is None:
            continue
        status = state["status"]
        out.append({"id": f"run:{ident}", "k": "run", "at": at, "s": _RUN_STATE.get(status, "unknown"),
                    "repo": _repo_label(repo), "path": repo, "what": state["title"] or f"build #{ident}",
                    "detail": f"{state['role']} · {state['provider'] or 'no provider'} · {status}",
                    "ref": f"sd:{state['item']}" if state["item"] else f"build #{ident}",
                    "n": ident, "item": state["item"], "role": state["role"], "provider": state["provider"],
                    "status": status, "started": state["started"], "ended": state["ended"],
                    "due": _iso(began + timedelta(minutes=budget)) if began and budget else None,
                    "src": "runner builds (operations.build_state)"})
    return out


def _log_stamp(logs_dir, name: str) -> datetime | None:
    if not isinstance(logs_dir, (str, Path)):
        return None
    try:
        return datetime.fromtimestamp((Path(logs_dir) / f"{name}.log").stat().st_mtime, tz=timezone.utc)
    except OSError:
        return None


def jobs(connection, backend, start: datetime, end: datetime) -> tuple[list[dict], list[str]]:
    from .operations_screen import _signal_name

    logs_dir = getattr(backend, "logs_dir", None)
    out, undated = [], []
    for name in backend.names():
        try:
            job = operations.job_state(connection, name, backend=backend)
        except SdDbError:
            continue  # A job can disappear between enumeration and read, as operations.inventory allows.
        logged = _log_stamp(logs_dir, name)
        failed, interrupted = job["state"] == "failed", job["state"] == "interrupted"
        if logged is None or not start <= logged <= end:
            if (failed or interrupted) and logged is None:
                undated.append(name)
            continue
        code, killed = job.get("last_exit"), job.get("last_signal")
        outcome = _signal_name(killed) if killed is not None else f"exit {code}" if code is not None else "no exit code"
        state = "warning" if failed else "caution" if interrupted else "queued" if job["state"] == "running" else "ok"
        what = (f"{name} failed with {outcome}" if failed else f"{name} was interrupted ({outcome})" if interrupted
                else f"{name} ran ({job['state']})")
        out.append({"id": f"job:{name}", "k": "run", "at": _iso(logged), "s": state, "repo": None,
                    "what": what, "interrupted": interrupted,
                    "detail": f"launchd job · {job.get('schedule') or 'manual'}", "ref": name, "job": name,
                    "service": job.get("service"), "failed": failed or interrupted, "rc": outcome, "exit": code, "revision": job["revision"],
                    "retry": job["capabilities"]["retry"], "src": "launchd jobs and their cron-jobs.sh log time"})
    return out, undated


def notifications(connection, start: datetime, end: datetime) -> list[dict]:
    """Each message `sd_notify.notify_operator` recorded in the window (sd:15772): one that went out (`pushed:<key>`) is ok, one no
    channel took (`unsent:<key>`) a warning, left out once its key went out. A row from before the hook holds its title alone."""
    rows = reads.notify_marks(connection, since=_iso(start))
    out_keys = {row[0][7:] for row in rows if row[0].startswith("pushed:")}
    out = []
    for key, stamp, raw in rows:
        at = _inside(stamp, start, end)
        landed, name = key.startswith("pushed:"), key[7:]
        if at is None or (not landed and name in out_keys):
            continue
        try:
            held = json.loads(raw) if isinstance(raw, str) else raw
        except ValueError:
            held = raw
        said: dict = held if isinstance(held, dict) else {"title": str(held or name)}
        listed = said.get("channels")
        channels: dict = listed if isinstance(listed, dict) else {}
        out.append({"id": f"push:{key}", "k": "notify", "at": at, "s": "ok" if landed else "warning", "repo": None,
                    "what": str(said.get("title") or name), "body": str(said.get("body") or ""), "ref": name,
                    "channels": {str(k): str(v) for k, v in channels.items()},
                    "detail": " · ".join(f"{k}: {v}" for k, v in channels.items()) or "sent, channel not recorded",
                    "src": "the pushed: and unsent: watermarks sd_notify.notify_operator writes"})
    return out


def commands(connection, end: datetime, skipped: dict, read: dict) -> list[dict]:
    """Every journal record up to `end`, at its end time. No exit code on an ended run means it was stopped: caution."""
    out = []
    journal = runner_exec.execution_journal(connection, limit=JOURNAL_CAP)
    skipped.update(journal["skipped"])
    taken = len(journal["executions"]) + sum(journal["skipped"].values())
    read["unread"] = max(0, reads.exec_note_count(connection) - taken)
    for row in journal["executions"]:
        stamp = _utc(row["ended"]) or _utc(row["timestamp"])
        if stamp is None or stamp > end:
            continue
        code, command = row["exit_code"], row.get("command")
        state = "queued" if row["ended"] is None else "ok" if code == 0 else "caution" if code is None else "warning"
        text = " ".join(map(str, command)) if isinstance(command, list) else str(command or "a registered command")
        outcome = "running" if row["ended"] is None else "no exit code" if code is None else f"exit {code}"
        out.append({"id": f"cmd:{row['id']}", "k": "command", "at": _iso(stamp), "s": state, "repo": None,
                    "what": f"{text} · {outcome}", "ref": f"note {row['id']}",
                    "detail": _detail(connection, row),
                    "source": row.get("source") or ("dashboard" if row.get("scope") == command_journal.SCOPE else "palette"),
                    "title": row["title"], "command": text, "build": row.get("build"),
                    "note": row["id"], "item": row["item"], "exit": code, "who": row["session"],
                    "scope": row.get("scope"), "started": row["started"], "ended": row["ended"],
                    "expired": row.get("output_expired"), "src": "the execution journal (runner_exec.executions)"})
    return out


#: How long a page waits for a plugin page's events, from the start of that read (sd:16126).
EVENT_SECONDS = 5.0
#: Each plugin kind's newest read, `(when it began, its answer)`: a read that hangs keeps one thread, not one per visit.
_asked: dict[str, tuple[float, Future]] = {}
_asking = threading.Lock()


def _ask(kind: str, events: Callable, read) -> tuple[float, Future]:
    """The read of a plugin page's events that runs now, or a new one, in a thread, as a slow read cannot be stopped.
    It has its own connection: SQLite binds one to its thread, and the request's closes when the request ends."""
    def answer(future: Future) -> None:
        try:
            with closing(connect(read.database, write=False)) as connection:
                rows = list(events(replace(read, connection=connection, release=None)) or ())
        except BaseException as error:  # noqa: BLE001 - a plugin's exit too: the page names it, and the thread ends
            future.set_exception(error)
        else:
            future.set_result(rows)

    with _asking:
        held = _asked.get(kind)
        if held is None or held[1].done():
            held = clock.monotonic(), Future()
            threading.Thread(target=answer, args=(held[1],), daemon=True, name=f"sd-events {kind}").start()
            _asked[kind] = held
        return held


def _event(row, held: set[str], start: datetime, end: datetime) -> tuple[str, dict | None]:
    """A plugin's row as `(why it is left out, the event)`; a row outside the window is `("", None)`, which is no fault."""
    if not (isinstance(row, dict) and all(isinstance(row.get(name), str) and row[name] for name in ("key", "title"))):
        return "no key or title", None
    stamp, url = _utc(row.get("time")), row.get("url")
    if stamp is None:
        return "no usable time", None
    if row.get("state") not in ("ok", "caution", "warning"):
        return "an unknown state", None
    if row["key"] in held:
        return "a key another row has", None
    held.add(row["key"])
    if not start <= stamp <= end:
        return "", None
    return "", {"id": row["key"], "at": _iso(stamp), "s": row["state"], "repo": None, "ref": "", "what": row["title"],
                "detail": str(row.get("detail") or ""),
                "url": url if isinstance(url, str) and re.match(r"https?://", url, re.I) else None}


def contributed(read, start: datetime, end: datetime) -> tuple[list[dict], dict[str, str], list[dict]]:
    """The plugin pages' events (`Page.events`, sd:16126) as `(kinds, sources, events)`.

    A kind's id is its page's address, which no other page has, and an event's id starts with it, so two plugins may use
    one key. A read that raised or took `EVENT_SECONDS` is the kind's reason in `sources`; a kind's `left_out` counts
    the rows that could not be drawn. All reads start before the first wait, so slow ones cost one wait together."""
    from .places import owner_areas
    from .v2 import CORE
    from .v2 import pages as registry

    pages = [(f"page:{page.routes[0]}", page, page.events) for page in registry.PAGES[len(CORE):] if page.events is not None]
    asked = [_ask(kind, rows, read) for kind, _, rows in pages]
    areas = owner_areas()
    kinds: list[dict] = []
    sources: dict[str, str] = {}
    events: list[dict] = []
    for (kind, page, _), (began, answer) in zip(pages, asked, strict=True):
        left: Counter[str] = Counter()
        held: set[str] = set()
        try:
            failure = answer.exception(max(0.0, began + EVENT_SECONDS - clock.monotonic()))
            sources[kind] = f"{type(failure).__name__}: {failure}" if failure else ""
        except TimeoutError:
            sources[kind] = f"no answer in {EVENT_SECONDS:g} seconds"
        for row in [] if sources[kind] else answer.result():
            fault, event = _event(row, held, start, end)
            if fault:
                left[fault] += 1
            elif event:
                events.append({**event, "id": f"{kind}:{event['id']}", "k": kind, "src": f"the {page.section} page",
                               "area": areas.get(page.routes[0].split("/")[1], "personal")})
        n = left.total()
        kinds.append({"id": kind, "name": page.section, "icon": page.area.icon if page.area else "box",
                      "left_out": f"{n} row{'' if n == 1 else 's'} left out: " + ", ".join(f"{m} with {why}" for why, m in left.items()) if n else ""})
    return kinds, sources, events


def _detail(connection, row: dict) -> str:
    """A record's detail: the runner's outcome, or for a page's command how it ended (sd:7274), else its item's
    title. The holder's title says only where the journal keeps a page's runs, so it is no detail."""
    if row.get("detail"):
        return row["detail"]
    if row.get("scope") == command_journal.SCOPE and row["ended"] is not None:
        ended = command_journal.said(connection, row["id"], row["exit_code"])
        if ended:
            return ended
    return "" if row["title"] == command_journal.HOLDER_TITLE else row["title"] or ""


def document(connection: sqlite3.Connection, *, now: str, jobs_backend=None, window: timedelta = WINDOW, read=None) -> dict:
    """Every event in the `window` (24 hours) before `now`, and every journal record, newest first, and what each
    source said. `read`, the page's own, adds the plugin pages' events."""
    end = _utc(now)
    if end is None:  # the TypeError `None - window` raised, said in words: `now` is the caller's own clock stamp
        raise TypeError(f"now is not an ISO timestamp: {now!r}")
    start = end - window
    events: list[dict] = []
    sources: dict[str, str] = {}
    undated: list[str] = []
    skipped: dict[str, int] = {}
    journal: dict[str, int] = {"unread": 0}
    unrecorded: dict[str, int] = {"n": 0}

    def read_jobs():
        found, missing = jobs(connection, jobs_backend or operations.LaunchdBackend(), start, end)
        undated.extend(missing)
        return found

    for source, collect in (("merge", lambda: merges(connection, start, end)),
                            ("review", lambda: reviews(connection, start, end, unrecorded)),
                            ("run", lambda: runs(connection, start, end)),
                            ("job", read_jobs),
                            ("command", lambda: commands(connection, end, skipped, journal)),
                            ("notify", lambda: notifications(connection, start, end))):
        try:
            found = collect()
        except (OSError, ValueError, TypeError, KeyError, SdDbError, sqlite3.Error) as failure:
            sources[source] = str(failure) or f"{source} read failed without a reason"
            continue
        sources[source] = ""
        events.extend(found)
    pages: list[dict] = []
    if read is not None:
        pages, answered, found = contributed(read, start, end)
        sources.update(answered)
        events.extend(found)
    events.sort(key=lambda event: (event["at"], event["id"]), reverse=True)
    return {"read": _iso(end), "from": _iso(start), "to": _iso(end), "zone": _zone(connection),
            "kinds": [*KINDS, *(page["id"] for page in pages)], "pages": pages,
            "sources": sources, "undated": undated, "review_unrecorded": unrecorded["n"], "journal_skipped": skipped,
            "journal_cap": JOURNAL_CAP, "journal_unread": journal["unread"], "events": events,
            "attention": _attention(events, end - WINDOW)}


def _attention(events, start: datetime) -> dict:
    """The rail badge (sd:3446): the loudest state in the 24 hours, and how many events carry it. The badge says "in 24 h",
    so an older journal record never lights it."""
    from .v2.pages import attention

    day = [event["s"] for event in events if (at := _utc(event["at"])) is not None and at >= start]
    return attention(day, {"warning": "failed events in 24 h", "caution": "caution events in 24 h"})


def _zone(connection: sqlite3.Connection) -> str | None:
    """The zone `display.timezone` names for the page's days, or None for the browser's own, as Today reads it."""
    from .now_screen import display_zone

    return display_zone(connection)["name"]


#: The wins wall's span (sd:15866): the current week and the 52 before it, each from its Monday.
WALL_WEEKS = 53

_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def is_day(text: str) -> bool:
    """Whether `text` is a calendar day, written `YYYY-MM-DD`."""
    if not _DAY.fullmatch(text):
        return False
    try:
        date.fromisoformat(text)
    except ValueError:
        return False
    return True


def is_zone(name: str) -> bool:
    """Whether `name` is a time zone this machine knows, as a browser names its own (`Europe/Vienna`)."""
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return False
    return True


def wins(connection: sqlite3.Connection, *, now: str, area: Callable[..., str | None], day: str | None = None,
         zone: str | None = None) -> dict:
    """The wins wall (sd:15866): how many items landed on each day of the last `WALL_WEEKS` weeks, by area, and with
    `day` that day's items, newest first. A day is the display zone's; with none set it is `zone`'s, the browser's
    own, else UTC's; the document names the one it used. `first` is the day of the oldest note: the database holds
    no record before it, which is not a day with nothing. The read is `today.delivered`, what `sd today` lists as
    delivered, once, one read of those items' rows, which place them as Tasks does, and one seek for the oldest note."""
    end = _utc(now)
    if end is None:
        raise TypeError(f"now is not an ISO timestamp: {now!r}")
    zone = _zone(connection) or zone or "UTC"
    local = ZoneInfo(zone)
    today = end.astimezone(local).date()
    start = today - timedelta(days=today.weekday(), weeks=WALL_WEEKS - 1)
    hours = int((end - datetime.combine(start, time.min, tzinfo=local)).total_seconds() // 3600) + 1
    days: dict[str, dict] = {}
    items: list[dict] | None = None if day is None else []
    landed = today_reads.delivered(connection, now=now, hours=hours)
    # A landing is where Tasks puts its item (outside review, sd:15862): the item's own area first, then its repo's.
    # One read gives `placer` the fields `own_area` and `placed_repo` read: 9 ms for the 7,458 landings of a year.
    held = reads.items_by_ids(connection, [row["id"] for row in landed])
    for row in landed:
        at = _utc(row["landed"] or row["at"])  # the delivery's own time: a later close by hand is not the day it landed
        on = at.astimezone(local).date() if at is not None else None
        if at is None or on is None or not start <= on <= today:
            continue
        placed = area(item=held[row["id"]]) if row["id"] in held else area(repo=row["repo"])
        entry = days.setdefault(on.isoformat(), {"n": 0, "areas": {}})
        entry["n"] += 1
        if placed:
            entry["areas"][placed] = entry["areas"].get(placed, 0) + 1
        if items is not None and on.isoformat() == day:
            items.append({"id": row["id"], "title": row["title"], "repo": _repo_label(row["repo"]), "area": placed,
                          "at": _iso(at), "pr": row["pr"]})
    if items is not None:
        items.sort(key=lambda item: item["at"], reverse=True)
    began = _utc(reads.first_note_at(connection))
    return {"read": _iso(end), "zone": zone, "from": start.isoformat(), "to": today.isoformat(),
            "first": began.astimezone(local).date().isoformat() if began is not None else None,
            "days": dict(sorted(days.items())), "day": day, "items": items}
