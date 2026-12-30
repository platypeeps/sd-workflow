"""Open and closed presses: which queued builds one claim bundles together (sd:14119).

`sd builds build A B C --closed` names its items a closed bundle: one claim takes exactly their rows, and no
other queued row joins them. Every other press is open, and bundles with any open row of its repository.

Part of `build`, split by verb (pack sd:11310); it imports `build_base` only, and `build_claim` late, for the
plan a closed press asks before it queues. What a planning press checks and sets first is here too
(`buildable_row`, `ready_first`): `build_queue` is at its line ceiling.
"""

from __future__ import annotations

import json
import re

from .build_base import (
    _REPO,
    DESIGN_KIND,
    SCOPE,
    BuildRefused,
    park,
    paused,
    unpark,
    work_kind,
)
from .runner import OWNING, no_build_kind
from .writes import TransitionRefused, add_note, set_item_fields
from .writes import now as clock

#: An item's `fields` key that names its closed press: the build ids `sd builds build --closed` queued
#: together, the same list on each of its items. A build row is closed while its own id is among them
#: (`closed_with`), so a later press of the item, a new row, reads open: no path that ends a build has a mark
#: to clear.
CLOSED = "closed_bundle"


#: How the note a closed press of several leaves on each of its items starts, the item's build next, then the
#: press's items: the mark names an item's newest press alone, and a brief asks about an older one (`press_items`).
PRESSED = "Closed bundle of build "


def _close(connection, items: list[int], builds: list[int]) -> None:
    """Write a closed press's mark (`CLOSED`), the builds it queued, on each of its items, or refuse: an item
    whose `fields` are no JSON object cannot carry it, and its row would read open and bundle with any other.
    A press of several notes its items on each (`PRESSED`): the next press of an item replaces its mark."""
    for item, ident in zip(items, builds, strict=True):
        try:
            fields = json.loads(connection.execute("SELECT fields FROM item WHERE id = ?", (item,)).fetchone()[0] or "{}")
        except (TypeError, ValueError, RecursionError):
            fields = None
        if not isinstance(fields, dict):
            raise BuildRefused(f"item {item}'s fields are no JSON object, so they cannot name its closed bundle")
        set_item_fields(connection, item, fields={**fields, CLOSED: builds})
        if len(items) > 1:
            add_note(connection, item, "comment", f"{PRESSED}{ident}: " + ", ".join(f"sd:{one}" for one in items))


def press_items(connection, item: int, ident: int) -> frozenset[int]:
    """The items of the closed press of several that `item`'s build `ident` was of, or none: read from the note the
    press left (`_close`), which no later press or edit of the item's `fields` changes (review of build/sd-5289).
    A press from before that note reads as none."""
    mark = f"{PRESSED}{ident}: "
    note = connection.execute("SELECT body FROM note WHERE item = ? AND kind = 'comment' AND substr(body, 1, ?) = ? "
                              "ORDER BY id LIMIT 1", (item, len(mark), mark)).fetchone()
    return frozenset(int(one) for one in re.findall(r"sd:([0-9]+)", note["body"][len(mark):])) if note else frozenset()


def closed_with(row) -> frozenset[int]:
    """The build ids of the closed press the build row `row` (`id`, and its item's `fields`) is of, or none:
    one claim bundles those rows with each other and with no other. `fields` is free JSON an edit can change,
    so any mark but a list of build ids that holds the row's own reads open."""
    try:
        fields = json.loads(row["fields"] or "{}")
    except (TypeError, ValueError, RecursionError, KeyError, IndexError):
        return frozenset()
    named = fields.get(CLOSED) if isinstance(fields, dict) else None
    if not isinstance(named, list) or not all(type(ident) is int for ident in named) or row["id"] not in named:
        return frozenset()
    return frozenset(named)


_READ = ("SELECT build.id, build.item, build.status, item.fields FROM build JOIN item ON item.id = build.item "
         "WHERE build.scope = ? AND ")


def _press(connection, shut: frozenset[int]) -> list:
    """The build rows of the closed press `shut`, in press order: each build it names whose own mark is
    `shut`, so a mark edited to name another item's build takes that build into no press. The ids bind as one
    JSON text: a hand-edited mark may hold an id no SQLite integer holds, or more ids than a statement binds."""
    return [peer for peer in connection.execute(
        _READ + "build.id IN (SELECT value FROM json_each(?)) ORDER BY build.id",
        (SCOPE, json.dumps(sorted(shut)))) if closed_with(peer) == shut]


def closed_items(connection, ident: int) -> list[int]:
    """The items of the closed press build `ident` is of, in press order, or [] for an open row: each whose
    build of that press still owns it, so one cancelled since is not named. What Queue shows."""
    row = connection.execute(_READ + "build.id = ?", (SCOPE, ident)).fetchone()
    return [peer["item"] for peer in _press(connection, closed_with(row) if row else frozenset())
            if peer["status"] in OWNING]


def queued_fresh(connection, repo: str) -> list[dict]:
    """`repo`'s queued fresh builds (no parent, never run), as `{id, title, priority, fields}` in queue order: the
    rows a claim bundles with a new press, for the Build dialog's plan (pack sd:9484). A closed press's rows
    bundle with no new press, so they are none of these."""
    return [{key: row[key] for key in ("id", "title", "priority", "fields")} for row in connection.execute(
        "SELECT item.id, item.title, item.priority, item.fields, build.id AS build "
        "FROM build JOIN item ON item.id = build.item "
        "WHERE build.status = 'queued' AND build.scope = ? AND build.parent IS NULL "
        "AND build.run_count = 0 AND item.repo = ? ORDER BY build.queued_at, build.id",
        (SCOPE, repo)) if not closed_with({"id": row["build"], "fields": row["fields"]})]


def press_of(row) -> frozenset[int]:
    """`closed_with` for a queued build row, and none for any other row a hold reads: auto-pickup asks
    `lane_holds` about ready items, rows whose `id` is an item's and could be a number in a stale mark."""
    return closed_with(row) if "run_count" in row.keys() else frozenset()


def leads_pass(row) -> bool:
    """Whether the queued row may lead a priority pass of a lane hold (`passed`): no row of a closed press
    of several may. The pass builds its row past the hold with its own area alone and holds the repository's
    other rows for it; a press builds whole, so its row would never go, and those rows waited for nothing."""
    return len(press_of(row)) < 2


def hold_closed(rows: list, held: dict[int, str]) -> dict[int, str]:
    """`held` with each row of a closed press one of whose rows it holds: the press claims as one bundle, so
    it waits as one. `lane_holds` ends on it, after the priority pass, so the claim and auto-pickup read one
    table; no row it adds leads a pass (`leads_pass`), so it changes no wait the pass gave."""
    items = {row["id"]: row["item"] for row in rows}
    out = dict(held)
    for row in rows:
        waits = sorted(press_of(row) & held.keys())
        if waits and row["id"] not in held:
            out[row["id"]] = f"Build waits with its closed bundle: sd:{items.get(waits[0], '?')} waits (sd:14119)"
    return out


#: The note on an item whose closed press the claim ended short: auto-pickup takes unparked items only, so it
#: builds none of them in an open bundle; a press lifts the park (`queue`).
SHORT_PARKED = "Parked: build {build}'s closed bundle did not build whole; Build its items again to unpark them"


def refuse_short(connection, best, bundle: list, held: str) -> bool:
    """End the fresh closed press of `best` when the claim cannot take it whole; whether it did.

    `bundle` is what the claim takes with `best`, and `held` why members of it wait, or "". A closed bundle
    builds whole or not at all: when a build of the press is not in `bundle` (it ended, was cancelled, moved
    to another repository or slot, or the plan left it out) or a member waits, every build of the press
    still queued ends `blocked`, naming the member, and no run starts. Each item a refusal left ready is
    parked, a member the claim refused for its own wait too, so auto-pickup builds none of them in an open
    bundle; pressed again they build fresh. A build the mark names that is no build of the press (a mark
    edited by hand) is short too, and ends this press's own rows alone.
    """
    from .build_claim import _refuse  # noqa: PLC0415 -- build_claim imports this module

    shut = closed_with(best) if best["parent"] is None and not best["run_count"] else frozenset()
    gone = sorted(shut - {row["id"] for row in bundle})
    if not shut or not (gone or held):
        return False
    peers = _press(connection, shut)
    if not held:
        left = next((peer for peer in peers if peer["id"] == gone[0]), None)
        held = (f"build {gone[0]} is no build of its press" if left is None else f"sd:{left['item']}'s build "
                f"{left['id']} " + ("would build apart from it" if left["status"] == "queued"
                                    else f"is {left['status']}"))
    for peer in peers:
        _refuse(connection, peer, f"its closed bundle builds whole or not at all: {held}; press its items "
                                  f"again with --closed")
    # After every refusal: `park` leaves an item a queued build still owns.
    for peer in _press(connection, shut):
        if peer["status"] == "blocked":
            park(connection, peer["item"], ("ready",), clock(), SHORT_PARKED.format(build=peer["id"]))
    return True


def closed_refusal(connection, items: list[int]) -> str | None:
    """Why one claim would not take the closed press `items` whole as one bundle, or None.

    The press asks before it queues, so no closed bundle is split by a rule its presser did not see: one
    repository; code items only, as a design rides whichever bundle leads its repository, and a closed one
    takes no ride, nor a member that waits on one; one slot (`bundle_of`: an urgent item leads its own bundle,
    with items of its area only, sd:9700); and what `bundle_plan` gives one bundle: its caps, the state-code
    and mechanism rules and the shared-file groups. Both read the items in the claim's order, priority and
    then the press's own. The claim reads them again, and ends the press whole when a rule that moved since
    would split it (`refuse_short`).
    """
    from .build_claim import bundle_of, bundle_plan  # noqa: PLC0415 -- build_claim imports this module

    rows = [connection.execute("SELECT id, repo, priority, fields FROM item WHERE id = ?", (item,)).fetchone()
            for item in items]
    repos = sorted({row["repo"] or "no repository" for row in rows})
    if len(repos) > 1:
        return f"a closed bundle builds in one repository; these items are in {', '.join(repos)}"
    for row in rows:
        if work_kind(connection, row["id"]) == DESIGN_KIND:
            return f"item {row['id']} is a design item; a closed bundle takes code items only, and no design ride"
        if waiting := paused(connection, row["id"]):
            return f"item {row['id']} {waiting}; a closed bundle takes no design ride"
    rows.sort(key=lambda row: (row["priority"] is None, row["priority"] or 0))
    slot = bundle_of(connection, rows, (), item=lambda row: row["id"])
    apart = next((row for row in rows if slot[row["id"]] != slot[rows[0]["id"]]), None)
    if apart is not None:
        return (f"sd:{apart['id']} would build in another bundle than sd:{rows[0]['id']}: an urgent item leads "
                f"its own bundle, with items of its area only (sd:9700)")
    left = next(((item, why) for item, joined, why in bundle_plan(connection, [row["id"] for row in rows])
                 if not joined), None)
    return f"sd:{left[0]} would be left out of the bundle: {left[1]}" if left else None


def buildable_row(connection, item: int):
    """The row of an item some build may take, or the refusal: an id that names nothing, or a kind no build takes."""
    row = connection.execute(_REPO, (item,)).fetchone()
    if row is None:
        raise BuildRefused(f"no item {item}")
    if refused := no_build_kind(row):  # named before the status, as a press of a chore reads it
        raise BuildRefused(refused)
    return row


def ready_first(connection, items: list[int], who: str) -> None:
    """Tasks' press sets each planning item ready first (sd:9063, sd:15858), or refuses the press. The workflow
    raises its own refusal for an item the task controls do not move to ready, a planning report or a vault
    item, and a press catches the Build's alone (review of sd:15858). Tasks' Build is for tasks."""
    from .workflow import ready_planning  # noqa: PLC0415 -- workflow imports the build family
    for item in items:
        unpark(connection, item)
        try:
            ready_planning(connection, item, who=who)
        except TransitionRefused as refused:
            raise BuildRefused(f"{refused}: Build sets only a planning task ready") from refused
