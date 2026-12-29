"""A preview server (sd:15925): this checkout's dashboard, started with `SD_PREVIEW` naming the items whose unfinished
pages it shows (`Page.preview`).

It serves a copy of the database, or the live one, and tells which from its own `--database`. On the live data it refuses
every POST. On a copy it answers only the POSTs in `ROWS`, whose handlers write rows of the database they are handed and
nothing else: any other may start a process, call out, write a file or open the live database by its default path. So a
new route is refused until someone has read its handler and listed it; `test_preview_mode` enumerates them all.

`panel` is what a preview item's own page says of it, on any server (sd:16350): its switch, its addresses and its slices.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone

from sd_db import activity_reads, reads, repos, teammate
from sd_db.errors import SdDbError
from sd_db.protection import github_slug

from . import pack_module
from .lane_runs import _instant

__all__ = ["ROWS", "live", "mode", "panel", "refusal"]

#: The item whose switch shows preview mode's own unfinished parts, the panel first; its last slice removes this.
TRAIN = 15925
#: A slice's states, in the panel's order.
STATES = ("building", "lane", "waiting", "landed")

#: Left out on purpose: `/stage`, `/park` and `/revive` queue Drive copies, `/experiment` goes to Notion, Settings
#: and the repository settings write through `sd`'s own connection, and Notes writes the vault.
ROWS = (
    r"/api/items(/[1-9][0-9]*(/status|/notes|/cancel|/cancel-task)?)?",
    r"/api/notes/[1-9][0-9]*/(resolve|answer)",
    r"/api/reports/[1-9][0-9]*/(acknowledge|reopen)",
    r"/api/decisions/(answer|reverse)",
    r"/api/review/(rule|withdraw)",
    r"/api/contributions/(acknowledge|dismiss|task|view)",
    r"/api/github/issues/(categories|view)",
    r"/api/(designs|documents)/view",
    r"/api/(briefs|messages)/read",
    r"/api/(snooze|triage/decline)",
)


def live(database) -> bool:
    """Whether `database` is the live one: none named, or any path or link to the file `sd` opens by default."""
    from sd_db import database as store

    return database is None or store.is_live(database)


def mode(database, environ=None) -> dict | None:
    """`{items, data}` for a server `SD_PREVIEW` makes a preview, `data` `copy` or `live`; None for any other. A variable
    that is no id list raises `ValueError`, so the server does not start as something it cannot name."""
    lib = pack_module("sd_lib")
    try:
        items = lib.preview_items(environ)
    except lib.ConfigError as problem:
        raise ValueError(str(problem)) from None
    return {"items": [int(item) for item in items], "data": "live" if live(database) else "copy"} if items else None


def refusal(shown: dict | None, path: str, payload: dict | None = None) -> str:
    """Why a server in the mode `shown` refuses a POST at `path`, or "". A capture that carries `fix` or `build` wakes the
    live build dispatcher, so it is refused once its payload is read."""
    if shown is None:
        return ""
    if shown["data"] == "live":
        return "This preview shows the live data and saves nothing."
    if any(re.fullmatch(pattern, path) for pattern in ROWS) and not (
            path == "/api/items" and payload and {"fix", "build"} & set(payload)):
        return ""
    return "This preview runs nothing outside its copy of the data. Press it on the live dashboard."


def panel(connection, item: int) -> dict | None:
    """The Preview panel of `item`'s page (sd:16350); None for an item no switch and no `preview` declaration names, and
    for every item while `TRAIN` is off. A switch that does not read is `error`: unknown, never off.

    `state` is `item`'s own switch: `everyone` (the `sd.preview` row), `here` (this server's `SD_PREVIEW`) or `off`.
    The row is the live store's, as the pages registry reads it, never `connection`'s: a copy's is up to a day old.
    `places` is each repository whose declaration names `item`, with its address, None where it runs no preview.
    """
    lib = pack_module("sd_lib")
    places, items = [], {item}
    for row in repos.registered(connection):
        if '"preview"' not in (row["declarations"] or ""):
            continue
        value = (repos.declarations(connection, row["path"]) or {}).get("preview") or {}
        trains = value.get("trains") if isinstance(value, dict) else None
        if not isinstance(trains, dict) or str(item) not in trains:
            continue
        problems = lib.declaration_problems("preview", value)
        if not problems:
            items.add(trains[str(item)])
        places.append({"repo": repos.short(row["path"]), "address": None if problems else value.get("address"), "error": "; ".join(problems)})
    try:
        everyone = str(item) in (lib.core_setting("preview") or "").split(",")
        here = str(item) in lib.preview_items()
        if not (everyone or here or places) or not lib.preview_on(TRAIN):
            return None
    except (lib.ConfigError, SdDbError) as problem:
        return {"error": str(problem)}
    return {"error": "", "state": "everyone" if everyone else "here" if here else "off", "places": places,
            "slices": _slices(connection, items)}


def _slices(connection, items: set[int]) -> list[dict]:
    """The slices of a preview item, `items` being it and its item in each further repository: `{state, title, why, repo, at}`.

    A merged lane entry is one that landed. Any other slice is a branch, at its newest step: its lane entry, or a run
    that started after that entry. A run that ended with nothing to land is none, and so is a cancelled entry.
    A side branch (`teammate.start`'s `into`) is part of the branch it merges into once an entry of the item has that
    one, queued or landed since the run ended (`teammate.unlanded`'s rule).
    """
    held = reads.lane_entries_by_item(connection)
    mine = {key for item in items for key, _, _ in held.get(item, ())}
    landed: list[dict] = []
    merged: dict[tuple[str, str], dict] = {}
    ahead: dict[tuple[str, str], dict] = {}
    queued: dict[tuple[str, str], datetime] = {}

    def slice_(state: str, title: str, repo: str | None, at, why: str = "") -> dict:
        return {"state": state, "title": title, "why": why, "repo": repo, "at": at if _instant(at) else None}

    # Every item's entries: a slice may land on a branch whose entry names another item.
    for key, _, entry in sorted({row[0]: row for rows in held.values() for row in rows}.values(), key=lambda row: row[1]):
        repository, branch, status = key.split(":")[2], entry.get("branch"), str(entry.get("status"))
        slot = (repository, str(branch or key))
        ahead.pop(slot, None)
        if at := _instant(entry.get("enqueued_at")):
            queued[slot] = at
        if key not in mine or status == "cancelled":
            continue
        named = str(entry.get("title") or branch or f"sd:{entry.get('item')}"), repository.partition("/")[2]
        if status == "merged":
            landed.append(slice_("landed", *named, entry.get("finished_at")))
            merged[slot] = landed[-1]
        elif status in reads.LANE_RESERVED:
            ahead[slot] = slice_("lane", *named, entry.get("enqueued_at"), status)
        else:
            ahead[slot] = slice_("waiting", *named, entry.get("finished_at"), f"{status.replace('_', ' ')} in the lane")
    carried = {**merged, **ahead}
    for run in activity_reads.item_runs(connection, items):
        registered = repos.row_for(connection, run["repo"]) if run["repo"] else None
        slug = github_slug(registered["remote"]) if registered else None
        slot, started = ("/".join(slug or ()).lower(), run["branch"]), _instant(run["created_at"])
        if started and slot in queued and queued[slot] >= started:
            continue
        if run["released_at"] is None:
            ahead[slot] = slice_("building", run["branch"], repos.short(run["repo"]), run["created_at"])
        elif run["outcome"] == "done":
            bundle = carried.get((slot[0], teammate._into(connection, dict(run)) or ""))
            since, ended = _instant(bundle["at"]) if bundle else None, _instant(run["released_at"])
            if since and ended and since >= ended:
                continue
            ahead[slot] = slice_("waiting", run["branch"], repos.short(run["repo"]), run["released_at"], "built, not in the lane")
    landed.sort(key=lambda one: _instant(one["at"]) or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    return sorted([*ahead.values(), *landed], key=lambda one: STATES.index(one["state"]))
