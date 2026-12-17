"""User task controls shared by the dashboard and CLI.

These functions write only the database. Repository files and external
trackers are optional context, never prerequisites for an ordinary task.
Validation and the writes it authorizes share a transaction, so stale forms
cannot overwrite a newer edit or leave history behind after a refusal.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import subprocess
from collections.abc import Callable, Collection, Mapping
from datetime import date
from typing import Any

from . import paths, repos
from .assets import item_asset
from .database import transaction
from .errors import SdDbError
from .reads import KEPT_FOLLOWUPS, item_by_id, item_notes
from .recurrence import (
    ANCHORS,
    MAX_LEAD_DAYS,
    RecurrenceError,
    first_barren_start,
    next_after,
)
from .recurrence import parse as parse_rule
from .writes import (
    PARKED,
    STATUS_CHANGE,
    STATUSES,
    TransitionRefused,
    add_note,
    create_item,
    now,
    park,
    park_record,
    read_settings,
    refuse_base_status,
    resolve_note,
    set_item_fields,
    status_under_park,
    transition,
    unpark,
)

#: The question the dashboard's realm sweep asks about an answered wait (sd:13023), and its two options. Here, with
#: the one function that records an answer, so every way of answering it (the dashboard's Answer, `sd task note
#: --answers`) closes the wait the same way; `realm_sweep` writes the question from this template.
SWEEP_CLOSE, SWEEP_KEEP = "Close it", "Keep waiting"
SWEEP_WAIT_QUESTION = ("The {realm} sweep read a reply in the thread this wait names. Close the wait if the person you "
                       "asked answered what you asked.\nOption: " + SWEEP_CLOSE + " (Recommended)\nOption: " + SWEEP_KEEP)
_SWEEP_FIRST_LINE = re.compile(re.escape(SWEEP_WAIT_QUESTION.split("\n", 1)[0]).replace(r"\{realm\}", "[a-z]+") + r"\Z")
_SWEEP_CLOSES = re.compile(re.escape(SWEEP_CLOSE) + r"(?: \(recommended\))?(?:: .*)?\Z", re.IGNORECASE | re.DOTALL)
_RULING = re.compile(r"\ARuling on note #([0-9]+): (.*)\Z", re.DOTALL)


def closes_sweep_wait(question: str | None, ruling: str) -> bool:
    """Whether `ruling` answers the sweep's wait `question` with `Close it`: the label, its `(Recommended)` mark
    and the CLI's `label: words` form, case aside. Any other question or answer closes nothing."""
    first = (question or "").split("\n", 1)[0]
    return bool(_SWEEP_FIRST_LINE.match(first) and _SWEEP_CLOSES.match(ruling.strip()))


USER_FIELDS = frozenset({"title", "body", "priority", "due", "repo", "kind"})

#: The recurrence columns migrations 012 (sd:1099) and 041 (pack sd:5648)
#: added. `edit_item` accepts them beside `USER_FIELDS` but they stay out of
#: that set: the dashboard's details form offers exactly `USER_FIELDS`, its
#: `ItemRepository` test holds the two equal, and the form has no recurrence
#: control yet.
RECURRENCE_FIELDS = frozenset({"recurrence", "recurrence_anchor", "recurrence_lead"})

#: `branch`, which `edit_item` clears (sd:2818) or sets (sd:7659): a stale
#: name needs a way out, and an in_progress row that lost its branch needs a
#: way back, because the build (`build.py`) is the only other writer. Outside
#: `USER_FIELDS` for the same reason as `RECURRENCE_FIELDS`.
BRANCH_FIELDS = frozenset({"branch"})

#: `parked`: True parks the item by hand and False is Unpark (sd:5905, sd:11275): the status moves to `parked`
#: and back through `writes.park` and `writes.unpark`. The nightly prune parks an untouched P4 item (sd:3007).
#: A writing piece parks and revives through `sd writing park`, which also moves its file.
PARK_FIELDS = frozenset({"parked"})

#: `area`, an item's own place (pack sd:8010): `home`, `hoa`, `personal` or a
#: realm id of the `dashboard.realms` setting row (pack sd:8062), kept as
#: `item.fields.area` rather than a column. The dashboard's `places.area_of`
#: reads it ahead of the repository rule, so a vault task can sit in Home
#: alone. `edit_item` sets and clears it against `areas`; `item_area` reads it.
AREA_FIELDS = frozenset({"area"})
#: `urgent` (sd:11327), kept as `item.fields.urgent`: true lets the item open a
#: second branch beside its repository's bundle; false drops the key. Priority
#: orders work and grants no branch.
URGENT = "urgent"
URGENT_FIELDS = frozenset({URGENT})
#: `hotfix`, kept as `item.fields.hotfix`: the operator's mark that a fix repairs the workflow itself. `hot` puts
#: the item's lane entry at the top of pending (`sd_lane.add_entry`), and a retry whose head only cleanly merges
#: the base reuses its review (`sd_ship_review.carry_forward`). `super` adds the hub pin: only `sd-ship hotfix
#: pin` sets it (`edit_item(pinned=)`), once the pin moved the hub; `off` drops the key. The gate and the tests
#: never skip.
HOTFIX = "hotfix"
HOTFIX_FIELDS = frozenset({HOTFIX})
HOTFIX_MARKS = ("hot", "super")
HOTFIX_VALUES = (*HOTFIX_MARKS, "off")
SUPER_BY_PIN = ("super-hotfix is set by `sd-ship hotfix pin --item N`, which checks the head's review and gate, "
                "then pins the hub to it; mark the item hot here")
#: How a super mark's note ends, before the commit `sd-ship hotfix pin` moved the hub to.
PINNED_AT = ": the hub is pinned at "
#: A full commit sha, as `sd-ship hotfix pin` names the commit it pinned.
PIN_SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
#: The repositories a mark may go on, by a repository key's last part, matched whole (`repos.short`): the
#: design keeps hotfix to the pack and system (sd:12792). Off clears a mark anywhere.
HOTFIX_REPOS = frozenset({"sd-workflow", "system"})
#: `blocked_by`, the items an item waits on (pack sd:9570), kept as
#: `item.fields.blocked_by`, a sorted list of ids. `edit_item` sets the whole
#: set and clears it; a build reads it (`build._item`) and nothing writes on a done.
DEPENDENCY_FIELDS = frozenset({"blocked_by"})
#: `work_kind` (sd:10758), kept as `item.fields.work_kind`: `mechanical` makes
#: the item half a bundle slot (`build._slots`); `normal` drops the key;
#: `design` makes it a design item (sd:12044), which nothing here replaces.
WORK_KIND_FIELDS = frozenset({"work_kind"})
WORK_KINDS = ("mechanical", "normal", "design")
AREAS = ("home", "hoa", "personal")
#: A realm id, as the dashboard's `places.parse_realms` takes one.
AREA_ID = re.compile(r"[a-z0-9][a-z0-9-]*")
REALMS_KEY = "dashboard.realms"


def areas(connection: sqlite3.Connection) -> tuple[str, ...]:
    """`AREAS` and then each realm id the `dashboard.realms` row names, in
    line order (pack sd:8062): its `realm|<id>|<label>|<glob>` lines, less
    ids that are `AREAS` or `all`. A row never held, cleared or unreadable
    names no realm."""
    try:
        text = read_settings(connection, [REALMS_KEY]).get(REALMS_KEY) or ""
    except SdDbError:
        text = ""
    found = dict.fromkeys(AREAS)
    for line in text.splitlines():
        fields = [field.strip() for field in line.split("|")]
        if (len(fields) == 4 and fields[0] == "realm" and all(fields[1:]) and AREA_ID.fullmatch(fields[1])
                and fields[1] != "all"):
            found.setdefault(fields[1])
    return tuple(found)


def is_item_id(value: Any) -> bool:
    """Whether `value` can name an item row: a positive int no larger than SQLite's largest integer."""
    return type(value) is int and 0 < value <= 2**63 - 1


def item_blocked_by(item: Any) -> list[int]:
    """The ids an item row waits on, `fields.blocked_by`, sorted; `[]` when it names none (pack sd:9570).

    ValueError when the fields or the key cannot be read: a build reads that as a wait, never as none.
    """
    try:
        fields = json.loads(item["fields"] or "{}")
    except (TypeError, ValueError, RecursionError):
        raise ValueError("fields cannot be read") from None
    if not isinstance(fields, dict):
        raise ValueError("fields cannot be read")
    found = fields.get("blocked_by", [])
    if not isinstance(found, list) or not all(is_item_id(value) for value in found):
        raise ValueError("blocked_by is not a list of item ids")
    return sorted(set(found))


def item_area(item: Any) -> str | None:
    """An item row's own area, `fields.area`, or None: no fields, unreadable
    fields, or a value that is not an area id (pack sd:8010, sd:8062). A
    realm the setting no longer names still reads; the page places it."""
    try:
        fields = json.loads(item["fields"] or "{}")
    except (TypeError, ValueError, RecursionError):
        return None
    area = fields.get("area") if isinstance(fields, dict) else None
    return area if isinstance(area, str) and AREA_ID.fullmatch(area) else None

def hotfix_scope(item: Any) -> str | None:
    """Why an item row's repository takes no hotfix mark (`HOTFIX_REPOS`), or None."""
    if (name := repos.short(item["repo"])) in HOTFIX_REPOS:
        return None
    return f"a hotfix mark is for the pack and system only, not {name or 'an item in no repository'}"


def item_hotfix(item: Any) -> str | None:
    """An item row's hotfix mark, `hot` or `super`, or None: no mark, unreadable fields, or another value."""
    try:
        fields = json.loads(item["fields"] or "{}")
    except (TypeError, ValueError, RecursionError):
        return None
    mark = fields.get(HOTFIX) if isinstance(fields, dict) else None
    return mark if mark in HOTFIX_MARKS else None


#: The ids of the pending entries ahead of a hot entry in the order the queue would hold with no mark, just
#: before its mark promoted it: Off puts it back behind the last of them still waiting and not hot. An anchor,
#: not an index, which a second mark would make stale (sd:12771). An int, written before that, is an index
#: that the next placement turns into an anchor (`_anchor_index_slots`).
HOTFIX_SLOT = "hotfix_slot"
#: The ids of the entries running when a hot entry was placed: a requeued one goes back behind it, as it would
#: have stood had it been pending (sd:13215). One the entry was placed ahead of by hand is absent, so that move
#: holds; a requeue drops its id, so a later move holds too.
HOTFIX_PASSED = "hotfix_passed"
#: The ids of the entries running when an operator moved this hot entry (`sd_lane.move`), whenever it was marked:
#: a requeued one goes behind it and moves no entry past it, so the latest move holds. A hot entry placed while
#: it ran that no move touched moves to just ahead of it instead, as its placement would have had it waited
#: (sd:13593). A new placement of the entry (`place_hot`) drops the ids running then.
HOTFIX_MOVED = "hotfix_moved"
#: The lane's entry keys, `sd_lane.KEY_PREFIX`: `lane:v1:<repository>:<entry id>`, one checkpoint row per change.
LANE_PREFIX = "lane:v1:"


def lane_stored(connection: sqlite3.Connection, repository: str) -> list[dict[str, Any]]:
    """The latest row of each of `repository`'s lane entry keys, in queue order (`sd_lane.stored`)."""
    prefix = f"{LANE_PREFIX}{repository}:"
    rows = connection.execute(
        "SELECT body FROM state WHERE id IN (SELECT MAX(id) FROM state WHERE kind = 'checkpoint' "
        "AND key >= ? AND key < ? GROUP BY key)", (prefix, prefix[:-1] + ";")).fetchall()
    return sorted((json.loads(row["body"]) for row in rows), key=lambda row: (row.get("position") or 0, row["id"]))


def lane_store(connection: sqlite3.Connection, repository: str, entry: dict[str, Any]) -> None:
    """A new row of a lane entry under its key (`sd_lane.store`)."""

    connection.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                       (f"{LANE_PREFIX}{repository}:{entry['id']}", now(), json.dumps(entry, sort_keys=True)))


def lane_enqueue_order(connection: sqlite3.Connection, repository: str) -> dict[str, int]:
    """Each lane entry id's first row id: the order the hub took the entries in (`sd_lane.enqueue_order`)."""
    prefix = f"{LANE_PREFIX}{repository}:"
    return {row["key"][len(prefix):]: row["first"] for row in connection.execute(
        "SELECT key, MIN(id) AS first FROM state WHERE kind = 'checkpoint' AND key >= ? AND key < ? GROUP BY key",
        (prefix, prefix[:-1] + ";")).fetchall()}


def place_marked(connection: sqlite3.Connection, entries: list[dict[str, Any]], entry: dict[str, Any],
                 order: dict[str, int] | None = None) -> None:
    """Read every pending entry's hotfix mark into its `hotfix` key, then place pending `entry`.

    `sd_lane.add_entry` runs it on the entry it appends, and an edit of the mark, Undo's too, on the item whose
    entry is pending (`_replace_lane_entries`); both pass the hub's enqueue `order`. A hot entry goes behind
    the hot entries that lead (`place_hot`); one no longer hot goes back to the slot it left, or with none
    recorded among the ordinary entries by that order (`place_unmarked`). A read that fails raises."""
    # Against the marks the queue was placed by, before this edit, and without an entry being added, which the
    # hub has not taken yet (`order`) and no index counted.
    _anchor_index_slots([row for row in _pending_order(entries)
                         if row is not entry or order is None or str(row.get("id")) in order])
    pending = [row for row in entries if row.get("status") == "pending"]
    ids = sorted({item for row in pending if type(item := row.get("item")) is int})
    marks = {row["id"]: mark for row in connection.execute(
        f"SELECT id, fields FROM item WHERE id IN ({', '.join('?' for _ in ids)})", ids).fetchall()
        if (mark := item_hotfix(row))} if ids else {}
    for row in pending:
        row.pop(HOTFIX, None)
        if mark := marks.get(row.get("item")):
            row[HOTFIX] = mark
    rows = _pending_order(entries)
    if entry not in rows:  # a running entry keeps its claim and its place
        return
    if entry.get(HOTFIX):
        place_hot(entries, entry, order)
    elif entry.get(HOTFIX_SLOT) is not None or entry.get("id") in (order or {}):
        place_unmarked(entries, entry, order or {})


def place_requeued(connection: sqlite3.Connection, repository: str, entries: list[dict[str, Any]],
                   entry: dict[str, Any]) -> None:
    """Place `entry`, back to pending from running, by its item's mark now (sd:12767).

    An edit of the mark skips a running entry, so one set Off while it ran came back at its promoted slot with
    its stale mark, and one marked Hot came back unmarked. A mark that held moves nothing: an operator's move
    stays. A slot saved as an index is dropped: a neighbour cancelled while the entry ran left it stale, so one
    set Off goes back by enqueue order among the ordinary entries. An anchor is kept: it names ids, so a
    cancelled neighbour drops out of it, and an operator's move made before the mark holds (sd:13008).
    An ordinary entry whose mark held goes behind each leading hot entry placed while it ran (`HOTFIX_PASSED`):
    that one was placed among the pending ones, which it was not, so its old position put it ahead (sd:13215).
    Each such hot entry moves to just ahead of it, so one it was moved ahead of by hand stays behind it, a
    newer hotfix placed while it ran notwithstanding (sd:13593). A leading hot entry an operator moved while it
    ran (`HOTFIX_MOVED`), whenever marked, stays: the entry goes behind it and passes none of them, so a later
    move wins over the entry's own older one. A read that fails raises."""
    passed = [row for row in entries if type(row.get(HOTFIX_PASSED)) is list and entry.get("id") in row[HOTFIX_PASSED]]
    item = entry.get("item")
    row = connection.execute("SELECT fields FROM item WHERE id = ?", (item,)).fetchone() if type(item) is int else None
    if (item_hotfix(row) if row is not None else None) != entry.get(HOTFIX):
        if type(entry.get(HOTFIX_SLOT)) is not list:
            entry.pop(HOTFIX_SLOT, None)
        place_marked(connection, entries, entry, lane_enqueue_order(connection, repository))
    elif not entry.get(HOTFIX):
        rows = _pending_order(entries)
        slots = [row.get("position") for row in rows]
        at = rows.index(entry)
        rest = [row for row in rows if row is not entry]
        lead = next((index for index, row in enumerate(rest) if not row.get(HOTFIX)), len(rest))
        leading = [row for row in rest[:lead] if any(row is held for held in passed)]
        moved = [index for index, row in enumerate(rest[:lead])
                 if type(row.get(HOTFIX_MOVED)) is list and entry.get("id") in row[HOTFIX_MOVED]]
        at = max([at, *(index + 1 for index in moved)])
        ahead = [row for index, row in enumerate(rest) if index >= at and index not in moved
                 and any(row is hot for hot in leading)]
        rows = [*rest[:at], *ahead, entry, *(row for row in rest[at:] if not any(row is hot for hot in ahead))]
        for row, slot in zip(rows, slots, strict=True):
            row["position"] = slot
    for row in passed:
        row[HOTFIX_PASSED] = [held for held in row[HOTFIX_PASSED] if held != entry.get("id")]
    for row in entries:
        if type(row.get(HOTFIX_MOVED)) is list and entry.get("id") in row[HOTFIX_MOVED]:
            row[HOTFIX_MOVED] = [held for held in row[HOTFIX_MOVED] if held != entry.get("id")]


def place_unmarked(entries: list[dict[str, Any]], entry: dict[str, Any], order: dict[str, int]) -> None:
    """Move pending `entry`, no longer hot, back behind the last ordinary entry still waiting of those ahead of it
    before its mark (`_anchor`), or behind the leading hot entries when none waits.
    The pending positions stay the slots, as `place_hot` keeps them."""
    rows = _pending_order(entries)
    slots = [row.get("position") for row in rows]
    ahead = _anchor(rows, entry, order)
    entry.pop(HOTFIX_SLOT, None)
    rows.remove(entry)
    lead = next((index for index, row in enumerate(rows) if not row.get(HOTFIX)), len(rows))
    at = max([lead, *(index + 1 for index in range(lead, len(rows))
                      if not rows[index].get(HOTFIX) and rows[index].get("id") in ahead)])
    rows.insert(at, entry)
    for row, slot in zip(rows, slots, strict=True):
        row["position"] = slot


def _anchor(rows: list[dict[str, Any]], entry: dict[str, Any], order: dict[str, int]) -> list[Any]:
    """The ids of the entries ahead of `entry` before its mark: the anchor its mark saved (`HOTFIX_SLOT`, an
    index turned into one by `_anchor_index_slots`), or with none, as a mark saved before slots holds nothing,
    the pending entries the hub took before it (`order`)."""
    if type(ahead := entry.get(HOTFIX_SLOT)) is list:
        return ahead
    if (mine := order.get(str(entry.get("id")))) is None:
        return []
    return [row.get("id") for row in rows if order.get(str(row.get("id")), mine) < mine]


def _anchor_index_slots(rows: list[dict[str, Any]]) -> None:
    """Save each pending row's slot saved as an index as an anchor: the rows ahead of it in the queue with every
    mark undone. The hot rows lead in the order their marks were saved, so the marks are undone newest first:
    each row goes back to its index in the queue as it then stands, which is the queue its index counted; one
    that holds an anchor goes behind the last of it. Read once, at the first placement after the upgrade, so no
    later mark makes the index stale (sd:12771)."""
    # ponytail: an entry that left the queue, or a move, since a mark leaves its index one place off; nothing
    # records either, and only marks saved before the anchor hold an index.
    if not any(type(row.get(HOTFIX_SLOT)) is int for row in rows):
        return
    unmarked = list(rows)
    for row in reversed([row for row in rows if row.get(HOTFIX)]):
        if type(slot := row.get(HOTFIX_SLOT)) is int:
            unmarked.remove(row)
            unmarked.insert(max(0, slot), row)
        elif type(slot) is list:
            unmarked.remove(row)
            unmarked.insert(max([0, *(at + 1 for at, held in enumerate(unmarked) if held.get("id") in slot)]), row)
    for row in rows:
        if type(row.get(HOTFIX_SLOT)) is int:
            row[HOTFIX_SLOT] = [held.get("id") for held in unmarked[:unmarked.index(row)]]


def _pending_order(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted((row for row in entries if row.get("status") == "pending"),
                  key=lambda row: (int(row.get("position") or 0), str(row.get("id"))))


def _unmarked_order(rows: list[dict[str, Any]], entry: dict[str, Any], order: dict[str, int]) -> list[dict[str, Any]]:
    """The pending `rows` as they would stand with no mark but `entry`'s own read as none: each other hot row
    behind the last of its anchor (`_anchor`) in the order so far, in its lead order."""
    unmarked = [row for row in rows if row is entry or not row.get(HOTFIX)]
    for row in rows:
        if row is entry or not row.get(HOTFIX):
            continue
        ahead = _anchor(rows, row, order)
        unmarked.insert(max([0, *(index + 1 for index, held in enumerate(unmarked) if held.get("id") in ahead)]),
                        row)
    return unmarked


def place_hot(entries: list[dict[str, Any]], entry: dict[str, Any], order: dict[str, int] | None = None) -> None:
    """Move pending `entry` behind the hot entries that lead the pending ones, keeping their positions as slots.

    The pending entries are reordered among their own positions, as `sd_lane.move` does; finished and running
    ones keep theirs. A hot entry an operator moved down no longer leads, so a later one goes ahead of it. The
    first promotion records the ordinary entries ahead of it (`HOTFIX_SLOT`), with the other hot entries read
    by `order` where they hold no anchor; a later one keeps the slot."""
    rows = _pending_order(entries)
    slots = [row.get("position") for row in rows]
    if type(entry.get(HOTFIX_SLOT)) not in (list, int):
        unmarked = _unmarked_order(rows, entry, order or {})
        entry[HOTFIX_SLOT] = [row.get("id") for row in unmarked[:unmarked.index(entry)]]
    running = [row.get("id") for row in entries if row.get("status") == "running"]
    held = passed if isinstance(passed := entry.get(HOTFIX_PASSED), list) else []
    entry[HOTFIX_PASSED] = [*(row for row in held if row not in running), *running]
    if type(entry.get(HOTFIX_MOVED)) is list:  # placed anew while they run: no move set this order
        entry[HOTFIX_MOVED] = [row for row in entry[HOTFIX_MOVED] if row not in running]
    rows.remove(entry)
    lead = next((index for index, row in enumerate(rows) if not row.get(HOTFIX)), len(rows))
    rows.insert(lead, entry)
    for row, slot in zip(rows, slots, strict=True):
        row["position"] = slot


def _replace_lane_entries(connection: sqlite3.Connection, item: int) -> None:
    """Place each pending lane entry of `item` after its hotfix mark changed, in the edit's transaction."""
    from .reads import item_lane_entries  # noqa: PLC0415

    for key, _first, body in item_lane_entries(connection, item):
        if body.get("item") != item or body.get("status") != "pending" or not key.startswith(LANE_PREFIX):
            continue
        repository = key[len(LANE_PREFIX):].rpartition(":")[0]
        entries = lane_stored(connection, repository)
        before = {row["id"]: json.dumps(row, sort_keys=True) for row in entries}
        entry = next((row for row in entries if row["id"] == body.get("id")), None)
        if entry is None or entry.get("status") != "pending":
            continue
        place_marked(connection, entries, entry, lane_enqueue_order(connection, repository))
        for row in entries:
            if before.get(row["id"]) != json.dumps(row, sort_keys=True):
                lane_store(connection, repository, row)


def item_urgent(item: Any) -> bool:
    """Whether an item row carries `fields.urgent` true: it may open a second branch beside its repository's
    bundle (sd:11327). Priority orders work only; unreadable fields are not urgent."""
    try:
        fields = json.loads(item["fields"] or "{}")
    except (TypeError, ValueError, RecursionError, KeyError, IndexError):
        return False
    return isinstance(fields, dict) and fields.get(URGENT) is True

#: The item kinds a person may set by hand: the four the pack's `sd task add`
#: files (`ADD_KINDS`, `lib/sd_pack/sd_work.py`), for the reason that list gives. Each
#: other kind in `item.kind`'s CHECK has a producer -- `report` the job that
#: ran -- or is `idea`, which `writing.list_pieces` reads as a draft article
#: only when it carries a `piece` (pack sd:7064). A hand edit that made one would be a second way to
#: make that row,
#: and a hand edit that unmade one would take a row away from its producer.
#: `idea` joined when `work-idea` and `personal-idea` folded into it (sd:11217):
#: `fields.area` says whose idea it is, and `_kind_change` still refuses a
#: writing piece or a vault row.
HAND_KINDS = ("task", "followup", "idea")

#: The hand kinds filed with no repository, which the pack's `sd task add`
#: reads to settle the repository question and `reads.backlog_items(repo=NO_REPO)`
#: reads as a group: a hand idea (sd:11217). `personal` left with its kind (sd:7004),
#: so a to-do is a task in a repository. `followup` left the
#: set on 2026-09-14 (sd:809): a followup from a code review is about one
#: repository, and with no repo a checkout's brief (`reads.brief_items`) and
#: `reads.backlog_items(repo=path)` never list it. A repository does not make
#: a followup runnable: `runner._item` refuses every kind outside
#: `runner.RUNNABLE_KINDS`, whatever repository and branch the row carries.
REPO_LESS_KINDS = frozenset({"idea"})

#: The kinds whose user fields `edit_item` edits: title, priority, due,
#: repository and body, and `kind` beside them. Only a `task` or `followup`
#: body is edited here. `followup` joined on 2026-09-14 (sd:809), so a followup can be moved
#: to the repository it is about. Every other kind may have its `kind` edited
#: alone, and its other fields keep their own editing workflow.
DETAIL_KINDS = ("task", "followup")

#: The `item.fields` keys a producer writes onto a hand kind, each read back
#: by a reader that also keys on the row's kind. A row carrying one is a
#: produced row whatever its kind says, so its kind stays put:
#: `contribution` is written by `contributions.configure` and read by
#: `contributions._registered`, which takes only `contributions.KINDS` rows
#: -- a move away and back would skip its one-per-pull-request and
#: dependency-cycle checks; `skill_review` is written by `skills_catalog` onto the `task` rows
#: that promote, demote or apply proposals to a skill, which the runner and
#: `delivery_candidates` read by kind.
PRODUCED_FIELDS = ("contribution", "skill_review")

#: The build statuses that still hold an item. `ending` is one: the
#: runner has not released the checkout yet (`runner.begin_ending`). No runner
#: constant names the set; `runner.py` spells it inline.
ACTIVE_BUILDS = ("queued", "running", "ending")

NOTE_KINDS = ("comment", "action", "question", "decision", "proposal")
TASK_STATUSES = ("planning", "ready", "in_progress", "blocked", "done")

#: The kinds whose status a person moves with the task controls, through the
#: same five `TASK_STATUSES`. `followup` joined `task` on 2026-09-13 (sd:768):
#: it is a hand-filed item worked in its own right, and before that the task
#: controls offered it no status, so it could not be closed. `personal`
#: joined then too and left with its kind (sd:7004). `report` closes by
#: acknowledgement. The ideas
#: `hand_idea` names take `IDEA_STATUSES`; a writing piece and a vault
#: row keep their own workflows and get no status choices here.
TASK_STATUS_KINDS = ("task", "followup")

#: The status choices of a `hand_idea` row (pack sd:9302): kept or closed.
#: `ready`, `in_progress` and `blocked` are build states, and no runner
#: builds an idea (`runner.RUNNABLE_KINDS`).
IDEA_STATUSES = ("planning", "done")


def hand_idea(row: Any) -> bool:
    """Whether `row` is an idea a person closes and reopens by hand (pack sd:9302).

    An `idea` that is no writing piece and no vault row; its `fields.area`
    says whose it is (sd:11217). A writing piece -- a `piece`, or the
    `writing-piece` source -- closes through its stages, and a vault row
    moves by stage only (sd:3972). The library's status choices and the
    dashboard's item panel both read this rule.
    """
    # Read when the rule runs: `writing` and `sources` import this module.
    from .sources.vault import SOURCE as VAULT
    from .writing import SOURCE as WRITING

    if row["kind"] != "idea" or row["source"] in (VAULT, WRITING):
        return False
    # `is None`, as `writing.list_pieces` and `_kind_change` read it: an
    # empty piece is still a piece, and its writing workflow owns the row.
    return row["piece"] is None


class WorkflowError(SdDbError):
    """A user request could not be applied."""


class MissingItem(WorkflowError):
    """The stable item ID does not exist."""


class MissingNote(WorkflowError):
    """The note ID does not exist."""


class StaleItem(WorkflowError):
    """The request was based on a state that has since changed."""


def _identifier(value: int, name: str) -> None:
    if type(value) is not int or value < 1:
        raise WorkflowError(f"{name} must be a positive integer")


def _text(value: Any, name: str, *, blank: bool = False) -> str:
    if not isinstance(value, str) or "\x00" in value:
        raise WorkflowError(f"{name} must be text without NUL characters")
    if not blank and not value.strip():
        raise WorkflowError(f"{name} must not be blank")
    return value if blank else value.strip()


def json_safe(value: object) -> dict:
    """Encode for `json.dumps` what it otherwise refuses.

    sd:874. `item.fields` and `item.body` are declared `TEXT`. TEXT affinity
    converts every numeric storage class to text before storing, so an INTEGER,
    a REAL, a CAST and a bound Python number all come back from these columns
    as `str`. BLOB is the one storage class affinity leaves alone: it comes
    back as `bytes`, and `json.JSONEncoder` has no rule for `bytes`. So a BLOB
    holding perfectly valid JSON raised `TypeError: Object of type bytes is not
    JSON serializable` out of `item_state` -- before any caller reached its own
    parse, and past every `except` the dashboard's `do_GET` names, so its
    reader got no response at all rather than an error page.

    A `CHECK` on the column would settle the same premise, but it would reject
    rows the store already holds and it is a migration this does not need. All
    the hash owes the bytes is that they are covered and told apart: an object
    is never what a `str` column value dumps to, so a BLOB and the same bytes
    stored as text do not share a revision. `default` runs only for a value
    `json.dumps` would otherwise refuse, so every row that hashes today keeps
    the revision it has and no open edit goes stale.

    Public, because the revision is not the only dump of this readback. Every
    mutation returns `item_state`, and the dashboard serialises that state
    straight back to the browser -- so a hash that survives a BLOB while the
    response does not just moves the `TypeError` from the GET to the POST.
    One encoding for both, and the API answers rather than dropping the
    connection. Its readers take `id`, `title`, `kind`, `status`, `repo` and
    `status` off the item and never `fields` or `body`, so the shape here
    only has to be unambiguous, which an object among strings is.
    """
    if isinstance(value, bytes):
        return {"sd_db_bytes_hex": value.hex()}
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def item_state(connection: sqlite3.Connection, item: int) -> dict:
    """Readback plus a revision covering content and note resolutions.

    Timestamps have one-second precision. Hashing the actual rows avoids
    accepting two different edits made during the same second as one state.
    """
    _identifier(item, "item")
    # A deferred read snapshot does not reserve the writer lock. Without it a
    # concurrent writer can place new notes beside an item row from before its
    # edit, producing a revision which never described a real database state.
    connection.execute("SAVEPOINT sd_workflow_state")
    try:
        row = item_by_id(connection, item)
        if row is None:
            raise MissingItem(f"no item {item}")
        result = {"item": dict(row), "notes": [dict(note) for note in item_notes(connection, item)]}
    finally:
        connection.execute("RELEASE sd_workflow_state")
    result["revision"] = _revision(result)
    return result


def _revision(state: dict) -> str:
    """The hash of an `{"item", "notes"}` readback; `reads.revisions` hashes with it too."""
    content = json.dumps(state, sort_keys=True, separators=(",", ":"),
                         default=json_safe).encode("utf-8")
    return hashlib.sha256(content).hexdigest()


def _checked_state(connection: sqlite3.Connection, item: int, expected: str | None) -> dict:
    state = item_state(connection, item)
    if expected is not None:
        if not isinstance(expected, str):
            raise WorkflowError("expected_revision must be text")
        if expected != state["revision"]:
            raise StaleItem(f"item {item} changed; reload it before applying this change")
    return state


def schema_kinds(connection: sqlite3.Connection) -> tuple[str, ...]:
    """The kinds this store's `item.kind` CHECK allows, read from its schema.

    Read rather than listed, because the CHECK is the enforcement and the
    store may predate the migration that widened it: a kind the constant
    names and the schema lacks is refused here by name, not by an
    `IntegrityError` from inside the write.
    """
    row = connection.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'item'"
    ).fetchone()
    match = re.search(r"CHECK\s*\(\s*kind\s+IN\s*\(([^)]*)\)", row["sql"] if row else "")
    if match is None:
        raise WorkflowError("item.kind carries no CHECK this library can read")
    return tuple(re.findall(r"'([^']*)'", match.group(1)))


def _fields(connection: sqlite3.Connection, changes: dict, *, pinned: str | None = None) -> dict:
    if not isinstance(changes, dict) or any(not isinstance(key, str) for key in changes):
        raise WorkflowError("changes must be an object with named fields")
    unknown = (set(changes) - USER_FIELDS - RECURRENCE_FIELDS - BRANCH_FIELDS - PARK_FIELDS - AREA_FIELDS
               - DEPENDENCY_FIELDS - WORK_KIND_FIELDS - URGENT_FIELDS - HOTFIX_FIELDS)
    if unknown:
        raise WorkflowError(f"fields cannot be edited here: {', '.join(sorted(unknown))}")
    result = dict(changes)
    if result.get("branch") is not None:
        result["branch"] = _text(result["branch"], "branch")
        if re.search(r"\s", result["branch"]):
            raise WorkflowError("branch must be one name without spaces")
    if "parked" in result and type(result["parked"]) is not bool:
        raise WorkflowError("parked must be true (park) or false (unpark)")
    if "area" in result and result["area"] is not None:
        known = areas(connection)
        if not isinstance(result["area"], str) or result["area"] not in known:
            raise WorkflowError(f"area must be one of {', '.join(known)}, or null")
    if URGENT in result and type(result[URGENT]) is not bool:
        raise WorkflowError("urgent must be true or false")
    if HOTFIX in result and result[HOTFIX] not in HOTFIX_VALUES:
        raise WorkflowError(f"hotfix must be one of {', '.join(HOTFIX_VALUES)}")
    if pinned is not None and (set(result) != HOTFIX_FIELDS or result[HOTFIX] != "super"
                               or not isinstance(pinned, str) or not PIN_SHA.fullmatch(pinned)):
        raise WorkflowError("a pinned commit is one full sha, and rides on a super mark alone")
    if result.get(HOTFIX) == "super" and pinned is None:
        raise WorkflowError(SUPER_BY_PIN)
    if "work_kind" in result and result["work_kind"] not in WORK_KINDS:
        raise WorkflowError(f"work_kind must be one of {', '.join(WORK_KINDS)}")
    if "blocked_by" in result and result["blocked_by"] is not None:
        named = result["blocked_by"]
        if not isinstance(named, list) or not all(is_item_id(value) for value in named):
            raise WorkflowError("blocked_by must be a list of item ids, or null")
        result["blocked_by"] = sorted(set(named)) or None
    if "title" in result:
        result["title"] = _text(result["title"], "title")
    if "body" in result:
        result["body"] = {"text": _text(result["body"], "body", blank=True)}
    if "priority" in result:
        priority = result["priority"]
        if priority is not None and (type(priority) is not int or priority not in range(1, 5)):
            raise WorkflowError("priority must be 1, 2, 3, 4, or null")
    if "due" in result and result["due"] is not None:
        due = result["due"]
        try:
            parsed = date.fromisoformat(due)
        except (ValueError, TypeError):
            raise WorkflowError("due must be a valid YYYY-MM-DD date or null") from None
        if parsed.isoformat() != due:
            raise WorkflowError("due must be a valid YYYY-MM-DD date or null")
    if "repo" in result and result["repo"] is not None:
        repo = _text(result["repo"], "repo")
        found = repos.row_for(connection, repo)
        if found is None:
            raise WorkflowError(f"repository {repo!r} is not registered; register it or omit repo")
        result["repo"] = found["path"]
    if "kind" in result:
        kind = result["kind"]
        allowed = schema_kinds(connection)
        if not isinstance(kind, str) or kind not in allowed:
            raise WorkflowError(f"no item kind {kind!r}; the kinds are {', '.join(allowed)}")
    if result.get("recurrence") is not None:
        try:
            result["recurrence"] = parse_rule(result["recurrence"]).text()
        except RecurrenceError as error:
            raise WorkflowError(str(error)) from None
    anchor = result.get("recurrence_anchor")
    if anchor is not None and anchor not in ANCHORS:
        raise WorkflowError(f"recurrence_anchor must be {' or '.join(ANCHORS)}, or null")
    lead = result.get("recurrence_lead")
    # `type is int`: a bool is an int to `isinstance`, and True is not a day count.
    if lead is not None and (type(lead) is not int or not 0 <= lead <= MAX_LEAD_DAYS):
        raise WorkflowError(f"recurrence_lead must be a whole number of days from 0 to {MAX_LEAD_DAYS}, or null")
    return result


def _recurring(kind: str, current: dict, values: dict) -> dict:
    """Settle the rule, its anchor and `due` together, before anything is written.

    `current` is the row as it stands (empty for a new one) and `values` the
    validated changes; the result is `values` with the anchor filled in or
    cleared. A rule that could never fire is refused here rather than left
    inert: one on a row with no `due`, one on a kind `change_status` cannot
    complete, and one with no occurrence after its `due`.
    """
    values = dict(values)
    rule = values.get("recurrence", current.get("recurrence"))
    anchor = values.get("recurrence_anchor", current.get("recurrence_anchor"))
    if rule is None:
        for field in ("recurrence_anchor", "recurrence_lead"):
            if values.get(field) is not None:
                raise WorkflowError(
                    f"{field} needs a recurrence rule; set recurrence in the same write")
            if "recurrence" in values and current.get(field) is not None:
                values[field] = None
        return values
    if anchor is None:
        values["recurrence_anchor"] = anchor = "schedule"
    if kind not in TASK_STATUS_KINDS:
        raise WorkflowError(
            f"{kind} items cannot recur; only {', '.join(TASK_STATUS_KINDS)} items are "
            f"completed by the task controls, so clear recurrence first")
    due = values.get("due", current.get("due"))
    if due is None:
        raise WorkflowError(
            "a recurring item needs a due date; set due, or clear recurrence in the same write")
    try:
        parsed = parse_rule(rule)
    except RecurrenceError as error:
        raise WorkflowError(str(error)) from None
    # Before the occurrence check: this refusal names its remedy, and the
    # occurrence check would otherwise answer first for some due dates.
    if anchor == "completion":
        # The completion anchor restarts the series at the completion date,
        # which supplies every part the rule omits: the day, the month, and
        # the phase INTERVAL counts from. Checking against `due` proves
        # nothing about that date, so every start in a leap cycle is tried.
        # FREQ=YEARLY;BYMONTH=2 completed on a 30th asks for February 30th.
        barren = first_barren_start(parsed)
        if barren is not None:
            raise WorkflowError(
                f"recurrence {parsed.text()} cannot be completion-anchored: completed on a "
                f"date like {barren.isoformat()} it has no next occurrence, because that date "
                f"supplies the parts the rule leaves out; use recurrence_anchor schedule, or "
                f"add the missing BYMONTH or BYMONTHDAY, with INTERVAL=1 when a BY part "
                f"is set")
    try:
        next_after(parsed, date.fromisoformat(due))
    except RecurrenceError as error:
        raise WorkflowError(str(error)) from None
    return values


def _refuse_active_build(connection: sqlite3.Connection, item: int) -> None:
    active = connection.execute(
        f"SELECT id, status FROM build WHERE item = ? AND status IN "
        f"({', '.join('?' for _ in ACTIVE_BUILDS)}) LIMIT 1",
        (item, *ACTIVE_BUILDS),
    ).fetchone()
    if active:
        raise WorkflowError(f"item {item} has {active['status']} build {active['id']}")


def _branch_change(connection: sqlite3.Connection, row: Any, new: str | None) -> None:
    """Refuse a branch change while the runner owns the row (sd:2818), and a clear on in_progress (sd:7659).

    The runner reads the branch to claim a queued build and to restore a
    run, so the guards are: no active build and no unreleased runner
    run. `sd-docs-lint` rule 2 wants an in_progress item to record its branch,
    so a clear would leave a row the gate fails and no verb could repair; a new
    name replaces the old one in a single step instead.
    """
    item = row["id"]
    # In progress under a park too: Unpark returns it there, with no branch (sd:11275).
    if new is None and status_under_park(row) == "in_progress":
        raise WorkflowError(
            f"an in_progress item records its branch; item {item} would fail docs-lint: "
            f"set the new name with --branch NAME, or move the item out of in_progress first")
    _refuse_active_build(connection, item)
    leased = connection.execute(
        "SELECT runner_run.id, runner_run.step FROM runner_run JOIN build ON build.id = runner_run.build "
        "WHERE build.item = ? AND runner_run.released_at IS NULL LIMIT 1", (item,),
    ).fetchone()
    if leased and leased["step"] == "enqueued":
        # Its lane entry holds it, and `sd-ship reconcile` refuses a run with no PR receipt (sd:11628).
        raise WorkflowError(
            f"item {item}'s build run {leased['id']} waits on its lane entry; `sd-ship lane cancel {item}` "
            f"ends the entry, and the build dispatcher's next tick releases the run; then edit again")
    if leased:
        raise WorkflowError(f"item {item} has a retained runner lease; reconcile it before clearing its branch")


def _kind_change(connection: sqlite3.Connection, row: dict, new: str, repo: str | None) -> None:
    """Refuse a kind change that would take a row from its producer or reader.

    `_fields` settled that `new` is a kind the schema allows. What is left is
    whether a hand edit may make it, which kinds a row may leave, and what the
    row carries that a reader keys on. `repo` is the row's repository after
    this edit. The rule mirrors the create side, the pack's `ADD_KINDS`.
    """
    # Imported here rather than at the top: `sources` imports this module,
    # so the name is read when the rule runs and not while it is defined.
    from .sources.vault import SOURCE as VAULT

    old = row["kind"]
    if new not in HAND_KINDS:
        raise WorkflowError(
            f"{new} items are made by their own producer, not by an edit; "
            f"the kinds an edit can set are {', '.join(HAND_KINDS)}")
    if old == "idea" and row["piece"] is not None:
        raise WorkflowError(
            f"item {row['id']} is writing piece {row['piece']!r}; `writing.list_pieces` "
            f"selects kind = 'idea' AND piece IS NOT NULL, so its kind stays idea")
    if old == "idea" and row["source"] == VAULT:
        # An idea with no `piece` is a free idea *unless* the vault put it
        # there. A base row is an `idea` whose `fields.kind` names the plugin
        # kind, and `sd_db.records` lists it by that item kind, so a changed
        # kind would drop it from its plugin's list. The row has a producer;
        # that it carries no `piece` says only which producer.
        raise WorkflowError(
            f"item {row['id']} is a base row from the vault; its kind belongs to its plugin, "
            f"so change its stage or fields rather than its kind")
    if old not in HAND_KINDS and old != "idea":
        raise WorkflowError(f"{old} items are owned by their producer; their kind cannot be changed here")
    try:
        fields = json.loads(row["fields"] or "{}")
    except (TypeError, ValueError, RecursionError):
        fields = None
    if not isinstance(fields, dict):
        raise WorkflowError(f"item {row['id']} has unreadable fields; its kind cannot be changed here")
    owned = [key for key in PRODUCED_FIELDS if fields.get(key) is not None]
    if owned:
        raise WorkflowError(
            f"item {row['id']} carries {', '.join(owned)} metadata its producer reads by kind; "
            f"its kind cannot be changed here")
    _refuse_active_build(connection, row["id"])
    if new in REPO_LESS_KINDS and repo is not None:
        raise WorkflowError(
            f"{new} items carry no repository; clear repo in the same edit to move this row to {new}")


def capture_task(
    connection: sqlite3.Connection, *, title: str, body: str = "",
    priority: int | None = None, due: str | None = None, repo: str | None = None,
    recurrence: str | None = None, recurrence_anchor: str | None = None,
    recurrence_lead: int | None = None, who: str, session: str | None = None,
) -> dict:
    """Capture one local task, including its initial status history.

    `recurrence` is an RRULE in `sd_db.recurrence`'s subset and needs `due`;
    `recurrence_anchor` defaults to `schedule` when a rule is given, and
    `recurrence_lead` is the days before `due` each later occurrence shows.
    `session` is the opening note's session, `who` when not given (sd:6023).
    """
    who = _text(who, "who")
    with transaction(connection):
        values = _fields(connection, {
            "title": title, "body": body, "priority": priority, "due": due, "repo": repo,
            "recurrence": recurrence, "recurrence_anchor": recurrence_anchor,
            "recurrence_lead": recurrence_lead,
        })
        values = _recurring("task", {}, values)
        item = create_item(connection, kind="task", status="planning", session=session or who, **values)
        return item_state(connection, item)


def folder_row(row) -> bool:
    """A converted work row: its `docs/work` path is relative to its repository,
    so the repository stays (sd:11977)."""
    return row["source"] == "docs/work" and bool(row["path"])


def edit_item(
    connection: sqlite3.Connection, item: int, changes: dict, *,
    who: str, expected_revision: str | None = None, park_reason: str | None = None,
    bundle: list[int] | None = None, pinned: str | None = None,
) -> dict:
    """Edit user fields without exposing status or internal source metadata.

    `park_reason` rides on a park alone, one line, and the audit note
    reads `Parked by {who}: {reason}`, so a job can prove a park was its
    own (sd:9520); a park the item already had writes nothing.

    `kind` is the one field a row outside `DETAIL_KINDS` may have edited,
    alone or with `repo` cleared, since a repository-less kind needs that in
    the same edit: a kind change is how such a row is reclassified, and its
    other fields keep their own editing workflow. A kind change is recorded
    as a note naming both kinds and who made it, because it rewrites what the
    row means. An `idea` may have `repo` edited alone (sd:5142): the row keeps
    its kind, so a base row stays in its base and page, which `records` lists
    by kind and never by repository. A writing piece keeps its repository,
    which holds its file, and a `docs/work` row the one its folder is in.

    `bundle` rides on a hotfix mark alone: the items of the bundle whose lead `item` is, which its note names,
    as the dashboard's bundle row sets the mark on its lead.

    `pinned`, the commit `sd-ship hotfix pin` moved the hub to, rides on a `super` mark alone: no other path sets
    `super`, so a super item always had a pin behind it. Its note names the commit.
    """
    who = _text(who, "who")
    if bundle is not None and (not isinstance(changes, dict) or set(changes) != HOTFIX_FIELDS
                               or not isinstance(bundle, list) or not all(is_item_id(value) for value in bundle)
                               or item not in bundle):
        raise WorkflowError("a bundle names its items, the lead among them, and rides on a hotfix mark alone")
    if park_reason is not None:
        park_reason = _text(park_reason, "park reason")
        if "\n" in park_reason or "\r" in park_reason:
            raise WorkflowError("a park reason is one line")
        if not isinstance(changes, dict) or changes.get("parked") is not True:
            raise WorkflowError("a park reason needs a park")
    with transaction(connection):
        state = _checked_state(connection, item, expected_revision)
        row = state["item"]
        # A promote (sd:11219) makes an idea a task with its repository and its description, acceptance check
        # included, in one edit, so the task is build-ready and no half of it lands alone. Its Undo, a move back
        # with the repository cleared, may put the description back in the same edit.
        promote = (isinstance(changes, dict) and row["kind"] == "idea" and changes.get("kind") == "task"
                   and set(changes) <= {"kind", "repo", "body"})
        reclassify = promote or (isinstance(changes, dict) and "kind" in changes
                                 and set(changes) <= {"kind", "repo", "body"} and changes.get("repo") is None
                                 and ("body" not in changes or row["kind"] in ("task", "followup")))
        # A park or an unpark alone touches no detail, so any kind takes it.
        park_only = isinstance(changes, dict) and set(changes) == PARK_FIELDS
        # An idea moves repository (sd:5142) or, a hand idea only, area (sd:11217).
        move = (isinstance(changes, dict) and bool(changes) and set(changes) <= {"repo", "area"}
                and row["kind"] == "idea" and ("area" not in changes or hand_idea(row)))
        if row["kind"] not in DETAIL_KINDS and not reclassify and not park_only and not move:
            raise WorkflowError(f"{row['kind']} items use their own editing workflow")
        if move and "repo" in changes and row["piece"] is not None:
            raise WorkflowError(f"item {item} is writing piece {row['piece']!r}; its repository holds its file, "
                                f"so the repository stays")
        values = _fields(connection, changes, pinned=pinned)
        if "repo" in values and values["repo"] != row["repo"] and folder_row(row):
            raise WorkflowError(f"item {item} keeps the repository its docs/work folder is in: "
                                f"its path {row['path']!r} is relative to it")
        if "parked" in values and row["piece"] is not None:
            raise WorkflowError("a writing piece parks and revives through its own park control, "
                                "which moves its file")
        values, parking = _park(item, row, values)
        values = _area(item, row, values)
        area_moved = "fields" in values
        values, waits = _blocked_by(connection, item, row, values, who=who)
        values, kind_moved = _work_kind(connection, item, row, values)
        values, urgent_moved = _urgent(item, row, values)
        values, hotfix_line = _hotfix(item, row, values, who=who, bundle=bundle)
        if "body" in values and row["kind"] not in ("task", "followup") and not promote:
            raise WorkflowError("body text can only be edited here for task and followup items")
        # Equal submissions should not manufacture activity or history.
        changed = {
            key: value for key, value in values.items()
            if row[key] != (json.dumps(value, sort_keys=True) if key == "body" else value)
        }
        if row["kind"] not in DETAIL_KINDS and changed and "kind" not in changed and not park_only and not move:
            # A repository clear rides only on a real reclassification.
            raise WorkflowError(f"{row['kind']} items use their own editing workflow")
        if "kind" in changed:
            _kind_change(connection, row, changed["kind"], values.get("repo", row["repo"]))
        if "branch" in changed:
            _branch_change(connection, row, changed["branch"])
        changed = _recurring(changed.get("kind", row["kind"]), row, changed)
        if changed or parking is not None:
            set_item_fields(connection, item, **changed)
            lines = []
            if "kind" in changed:
                lines.append(f"Changed kind {row['kind']} -> {changed['kind']} by {who}")
            if parking is not None:
                line = f"{'Parked' if parking else 'Unparked'} by {who}" + (f": {park_reason}" if park_reason else "")
                try:
                    if parking:
                        park(connection, item, who=who, reason=park_reason, hand=line, session=who)
                    else:
                        unpark(connection, item, who=who, session=who)
                except TransitionRefused as error:
                    raise WorkflowError(str(error)) from None
                lines.append(line)
            # `fields` carries `area` (`_area`), `blocked_by` (`_blocked_by`) and `work_kind` (`_work_kind`),
            # so the note names each.
            fields = sorted(({key for key in changed if key != "fields"} | ({"area"} if area_moved else set())
                             | ({"work_kind"} if kind_moved else set())
                             | ({URGENT} if urgent_moved else set())) - {"kind"})
            if fields:
                lines.append(f"Updated {', '.join(fields)} by {who}")
            if hotfix_line is not None:
                lines.append(hotfix_line + (f"{PINNED_AT}{pinned}" if pinned else ""))
                _replace_lane_entries(connection, item)
            if waits is not None:
                lines.append(waits)
                from .runner import queue_contradiction  # runner imports this module

                if contradiction := queue_contradiction(connection):
                    raise WorkflowError(f"item {item} cannot wait on that: {contradiction}")
            add_note(connection, item, "comment", "\n".join(lines), session=who)
        elif pinned and hotfix_line is None and _last_pin(state["notes"]) != pinned:
            # A super item pinned again, at another commit or after its pin returned: the note names this commit.
            add_note(connection, item, "comment", f"Hotfix super by {who}{PINNED_AT}{pinned}", session=who)
        return item_state(connection, item)


def _area(item: int, row: Any, values: dict) -> dict:
    """`values` with `area` turned into the row's `fields`, that key set or
    dropped and every other key kept (pack sd:8010); refused on fields that do
    not read as an object, which a write would lose."""
    if "area" not in values:
        return values
    values = dict(values)
    area = values.pop("area")
    try:
        fields = json.loads(row["fields"] or "{}")
    except (TypeError, ValueError, RecursionError):
        fields = None
    if not isinstance(fields, dict):
        raise WorkflowError(f"item {item} has unreadable fields; its area cannot be set here")
    if fields.get("area") == area or (area is None and "area" not in fields):
        return values  # no change: no write, no note, the revision holds
    if area is None:
        del fields["area"]
    else:
        fields["area"] = area
    values["fields"] = json.dumps(fields, sort_keys=True) if fields else None
    return values


def _work_kind(connection, item: int, row: Any, values: dict) -> tuple[dict, bool]:
    """`values` with `work_kind` folded into the row's `fields`, and whether it moved (sd:10758).

    `normal` drops the key. Refused on unreadable fields, and on a design
    item for any kind but `design`: its design run and build read it (sd:10096).
    `design` is refused while a build owns the item, waits on a quiet dispatcher to queue again, or the lane or
    its pull request holds its work: that build took the code path (reviews of build/sd-2922).
    """
    if "work_kind" not in values:
        return values, False
    values = dict(values)
    kind = values.pop("work_kind")
    base = values["fields"] if "fields" in values else row["fields"]
    try:
        fields = json.loads(base or "{}")
    except (TypeError, ValueError, RecursionError):
        fields = None
    if not isinstance(fields, dict):
        raise WorkflowError(f"item {item} has unreadable fields; its work kind cannot be set here")
    # Until a design run starts or writes one, the operator's design mark is theirs to undo: a mark no draft can
    # run (a satellite lane, an unmanaged repository) would strand the item (lead review of build/sd-2933).
    if fields.get("work_kind") == "design" and kind != "design":
        from . import build  # noqa: PLC0415 -- build imports this module
        from .runner import OWNING  # noqa: PLC0415 -- as build reads it
        drafting = connection.execute(f"SELECT 1 FROM build WHERE item = ? AND scope = ? AND status IN "
                                      f"({', '.join('?' * len(OWNING))})", (item, build.DRAFT, *OWNING)).fetchone()
        if drafting or build.draft_design(connection, item) is not None:
            raise WorkflowError(f"item {item} is a design item; its design run owns its work kind")
    wanted = None if kind == "normal" else kind
    if wanted == "design" and fields.get("work_kind") != "design":
        from . import build  # noqa: PLC0415 -- build imports this module
        from .runner import OWNING  # noqa: PLC0415 -- as build reads it
        owner = connection.execute(f"SELECT id, status FROM build WHERE item = ? AND status IN "
                                   f"({', '.join('?' * len(OWNING))}) ORDER BY id LIMIT 1",
                                   (item, *OWNING)).fetchone()
        if owner is not None:
            raise WorkflowError(f"item {item} has {owner['status']} build {owner['id']}; cancel it, "
                                "then mark the item design")
        # A build blocked on its host's quiet dispatcher queues again, whole with its bundle, once the beat is
        # back (`build._requeue_beat_blocked`): it still owns the item (review round 3 of build/sd-2922).
        waits = connection.execute("SELECT id FROM build WHERE item = ? AND scope = ? AND status = 'blocked' "
                                   "AND result LIKE ? ORDER BY id DESC LIMIT 1",
                                   (item, build.SCOPE, build._BEAT_RESULT)).fetchone()
        if waits is not None:
            raise WorkflowError(f"item {item}'s build {waits['id']} waits on its host's dispatcher and queues "
                                "again when it is back; cancel that build, then mark the item design")
        if build.lane_waits(connection, item) or build._pull_waits(connection, item):
            raise WorkflowError(f"item {item}'s lane entry or open pull request holds its work; "
                                "let it land or cancel it, then mark the item design")
    if fields.get("work_kind") == wanted:
        return values, False  # no change: no write, no note, the revision holds
    if wanted is None:
        del fields["work_kind"]
    else:
        fields["work_kind"] = wanted
    values["fields"] = json.dumps(fields, sort_keys=True) if fields else None
    return values, True


def _urgent(item: int, row: Any, values: dict) -> tuple[dict, bool]:
    """`values` with `urgent` folded into the row's `fields`, and whether it moved (sd:11327).

    False drops the key. Refused on unreadable fields, which a write would lose.
    """
    if URGENT not in values:
        return values, False
    values = dict(values)
    wanted = values.pop(URGENT)
    base = values["fields"] if "fields" in values else row["fields"]
    try:
        fields = json.loads(base or "{}")
    except (TypeError, ValueError, RecursionError):
        fields = None
    if not isinstance(fields, dict):
        raise WorkflowError(f"item {item} has unreadable fields; its urgent flag cannot be set here")
    if (fields.get(URGENT) is True) == wanted:
        return values, False  # no change: no write, no note, the revision holds
    if wanted:
        fields[URGENT] = True
    else:
        del fields[URGENT]
    values["fields"] = json.dumps(fields, sort_keys=True) if fields else None
    return values, True


def _last_pin(notes: list) -> str | None:
    """The commit the newest pin note names (`PINNED_AT`), or None when no note names one."""
    for note in reversed(notes):
        for line in reversed(str(note["body"] or "").splitlines()):
            if PINNED_AT in line:
                return line.rpartition(PINNED_AT)[2]
    return None


def _hotfix(item: int, row: Any, values: dict, *, who: str,
            bundle: list[int] | None) -> tuple[dict, str | None]:
    """`values` with `hotfix` folded into the row's `fields`, and the note line, or None for no change.

    `off` drops the key. Refused on unreadable fields, which a write would lose. A bundle's mark names its items.
    """
    if HOTFIX not in values:
        return values, None
    values = dict(values)
    wanted = values.pop(HOTFIX)
    base = values["fields"] if "fields" in values else row["fields"]
    try:
        fields = json.loads(base or "{}")
    except (TypeError, ValueError, RecursionError):
        fields = None
    if not isinstance(fields, dict):
        raise WorkflowError(f"item {item} has unreadable fields; its hotfix mark cannot be set here")
    wanted = None if wanted == "off" else wanted
    if fields.get(HOTFIX) == wanted:
        return values, None  # no change: no write, no note, the revision holds
    if wanted is not None and (scope := hotfix_scope({"repo": values.get("repo", row["repo"])})):
        raise WorkflowError(f"item {item}: {scope}")
    if wanted is None:
        del fields[HOTFIX]
    else:
        fields[HOTFIX] = wanted
    values["fields"] = json.dumps(fields, sort_keys=True) if fields else None
    named = f" on bundle {', '.join(f'#{number}' for number in bundle)}" if bundle else ""
    return values, f"Hotfix {wanted or 'off'} by {who}{named}"


def _blocked_by(connection: sqlite3.Connection, item: int, row: Any, values: dict, *,
                who: str) -> tuple[dict, str | None]:
    """`values` with `blocked_by` folded into the row's `fields`, and the note line, or None for no change
    (pack sd:9570).

    Refused, so nothing is written: a done item, the item itself, an item
    that does not exist, and a set that closes a cycle among open items,
    which would leave each waiting on the other for ever.
    """
    if "blocked_by" not in values:
        return values, None
    values = dict(values)
    named = values.pop("blocked_by") or []
    base = values["fields"] if "fields" in values else row["fields"]
    try:
        fields = json.loads(base or "{}")
    except (TypeError, ValueError, RecursionError):
        fields = None
    if not isinstance(fields, dict):
        raise WorkflowError(f"item {item} has unreadable fields; what it waits on cannot be set here")
    if named == fields.get("blocked_by", []):
        return values, None  # no change: no write, no note, the revision holds
    if named and row["status"] == "done":
        raise WorkflowError(f"item {item} is done; a done item waits on nothing")
    if item in named:
        raise WorkflowError(f"item {item} cannot wait on itself")
    for other in named:
        if connection.execute("SELECT 1 FROM item WHERE id = ?", (other,)).fetchone() is None:
            raise WorkflowError(f"no item {other}; name an item that exists")
    _refuse_cycle(connection, item, named)
    if named:
        fields["blocked_by"] = named
        line = f"Waits on {', '.join(f'sd:{other}' for other in named)}; set by {who}"
    else:
        fields.pop("blocked_by", None)
        line = f"Waits on nothing; cleared by {who}"
    values["fields"] = json.dumps(fields, sort_keys=True) if fields else None
    return values, line


def _refuse_cycle(connection: sqlite3.Connection, item: int, named: list[int]) -> None:
    """Refuse a set under which `item` would wait, through the open items it names, on itself.

    A done item holds nothing, so its stale set takes no part (pack sd:9591); nor does a set that cannot be read.
    """
    seen: set[int] = set()
    path = {other: other for other in named}
    queue = list(named)
    while queue:
        current = queue.pop()
        if current in seen:
            continue
        seen.add(current)
        found = connection.execute("SELECT status, fields FROM item WHERE id = ?", (current,)).fetchone()
        if found is None or found["status"] == "done":
            continue
        try:
            following = item_blocked_by(found)
        except ValueError:
            continue
        for other in following:
            if other == item:
                raise WorkflowError(f"sd:{path[current]} already waits on sd:{item}, so sd:{item} cannot wait on it")
            path.setdefault(other, path[current])
            queue.append(other)


def reopen_waits(connection: sqlite3.Connection, item: int, stamp: str) -> str | None:
    """Drop each entry of a reopened item's set that an open item waits back through, and say so; None when none
    does (pack sd:9570 class pass).

    A done item's stale set takes no part in the edit's cycle check (pack
    sd:9591), so B may wait on a done A that still names B. Reopening A
    would close that cycle and hold both builds for ever; the reopen drops
    A's stale entry instead, so B, which waits now, builds after A.
    """
    row = connection.execute("SELECT fields FROM item WHERE id = ?", (item,)).fetchone()
    try:
        named = item_blocked_by(row)
    except ValueError:
        return None
    dropped = []
    for other in named:
        try:
            _refuse_cycle(connection, item, [other])
        except WorkflowError:
            dropped.append(other)
    if not dropped:
        return None
    kept = [other for other in named if other not in dropped]
    fields = json.loads(row["fields"])
    if kept:
        fields["blocked_by"] = kept
    else:
        fields.pop("blocked_by")
    connection.execute("UPDATE item SET fields = ?, updated_at = ? WHERE id = ?",
                       (json.dumps(fields, sort_keys=True) if fields else None, stamp, item))
    waits = ", ".join(f"sd:{other}" for other in kept) or "nothing"
    return f"Waits on {waits}: {', '.join(f'sd:{other}' for other in dropped)} waits on it"


def _park(item: int, row: Any, values: dict) -> tuple[dict, bool | None]:
    """`values` without `parked`, and the move it asks: True to park, False to unpark, None for none (sd:11275).

    A park is refused on a done item. A park of a parked item, or an unpark of
    one that is not parked, is no move: it writes no note and the revision holds,
    so a parked item keeps its first park (sd:5905).
    """
    if "parked" not in values:
        return values, None
    rest = {key: value for key, value in values.items() if key != "parked"}
    if values["parked"] and row["status"] == "done":
        raise WorkflowError(f"item {item} is done; only an open item parks")
    if values["parked"] == (row["status"] == PARKED):
        return rest, None
    return rest, values["parked"]


#: One line of the audit comment `edit_item` writes. The name is one token: a
#: person's comment that starts "Updated priority by hand, ..." is not one.
AUDIT_LINE = re.compile(
    r"(?:Updated [a-z_]+(?:, [a-z_]+)*|Changed kind \S+ -> \S+|Unparked) by \S+|Parked by \S+(?:: .+)?")


def is_audit_note(note: Any) -> bool:
    """Whether `note` is a field-edit comment `edit_item` wrote, which readers fold (sd:3511)."""
    lines = str(note["body"] or "").splitlines()
    return note["kind"] == "comment" and bool(lines) and all(AUDIT_LINE.fullmatch(line) for line in lines)


def allowed_statuses(connection: sqlite3.Connection, item: int, *, state: dict | None = None) -> list[str]:
    """The status choices a write through `change_status` accepts.

    `state` is the item's `item_state` when the caller holds it already, read
    in the same snapshot, so a caller listing many items reads each history
    once (sd:2380); it must be this item's.

    A `TASK_STATUS_KINDS` item gets `TASK_STATUSES`; a `hand_idea` row gets
    `IDEA_STATUSES`;
    every other kind, and any item with a queued or running build,
    gets none. A vault base row is an `idea` that is no `hand_idea`, so it
    gets none: it moves by stage only (sd:3972).

    The dashboard item screen offers exactly these choices, but only on the
    panels it renders: `task`, `TASK_STATUS_KINDS` and `hand_idea` items
    always, and no other kind. `edit_item` accepts a followup's details since sd:809, and since sd:816 the screen renders the matching
    form instead of a hint naming the CLI's `sd task edit`.
    """
    if state is not None and state["item"]["id"] != item:
        raise WorkflowError(f"the state given is item {state['item']['id']}'s, not item {item}'s")
    row = (state if state is not None else item_state(connection, item))["item"]
    active = connection.execute(
        "SELECT 1 FROM build WHERE item = ? AND status IN ('queued', 'running') LIMIT 1",
        (item,),
    ).fetchone()
    if active:
        return []
    if row["kind"] in TASK_STATUS_KINDS:
        return list(TASK_STATUSES)
    if hand_idea(row):
        return list(IDEA_STATUSES)
    return []


#: The names a default branch goes by; a row on one has no branch of its own
#: to land, so a close needs no merge of it (the pack's `DEFAULT_BRANCHES`).
DEFAULT_BRANCHES = ("main", "master")
#: The comment `ship.note_merge` writes for each merge of an item.
CODE_DELIVERY = re.compile(r"Code delivery (\S+) at ([0-9a-f]{40,64})\b")
#: The sentence every delivering transition writes.
DELIVERED_AT = re.compile(r"delivered at ([0-9a-f]{40,64})\b")


def branch_gone(connection: sqlite3.Connection, repo: str | None, branch: str) -> bool:
    """True when `branch` is a build branch only this machine's dispatcher built, and the item's checkout
    holds it neither locally nor on origin.

    A cancelled build's branch and worktree are removed, yet the item still named it, so Done refused a
    close over work no branch holds (sd:11623). A builder never pushes, so a branch another machine built,
    or one no build made, lives where this checkout cannot see (review of build/sd-2887). That, a checkout
    this machine lacks, a relative path, or a git that fails is no proof the branch is gone: False, and the
    close stays refused."""
    from . import build  # it imports this module

    name = branch.removeprefix("origin/")
    try:
        runs = [row for row in connection.execute("SELECT owner, repo FROM runner_run WHERE branch = ?", (name,))
                if repo is not None and paths.same(row["repo"], repo)]
    except paths.PathRefused:
        return False
    hosts = build.lane_hosts(connection)
    if not runs or not all(build.mine(row, hosts) for row in runs):
        return False
    try:
        checkout = paths.disk(repo) if repo else None
    except paths.PathRefused:
        return False
    # Its own `.git`, so git never answers for a parent repository it walks up to.
    if checkout is None or not checkout.is_absolute() or not (checkout / ".git").exists() or not name:
        return False
    for ref in (f"refs/heads/{name}", f"refs/remotes/origin/{name}"):
        try:
            found = subprocess.run(["git", "-C", str(checkout), "show-ref", "--verify", "--quiet", ref],
                                   capture_output=True, timeout=10, env=paths.git_env()).returncode
        except (OSError, subprocess.SubprocessError):
            return False
        if found != 1:  # 0 holds it; any other code is git failing, not an answer
            return False
    return True


def _refuse_unlanded_branch(connection: sqlite3.Connection, state: dict, item: int) -> None:
    """Refuse a reasonless close of a row worked on its own branch (sd:1990, sd:2570).

    The build records the branch an item is worked on (`build.py`).
    Three such items were closed while their branches had no pull request,
    and the pack's `sd task status` now refuses that; the rule lives here so
    the dashboard's status write keeps it too. A recorded merge (the `Code
    delivery` comment or a delivering transition) closes the row as before,
    and so does any reason, which the transition records: the pack's
    `--delivered-by` arrives as its delivery sentence.
    """
    row = state["item"]
    branch = row.get("branch") or ""
    if (not branch or branch.removeprefix("origin/") in DEFAULT_BRANCHES
            or branch_gone(connection, row.get("repo"), branch)):
        return
    for note in state["notes"]:
        body = note.get("body") or ""
        if CODE_DELIVERY.match(body) or (note.get("kind") == "status_change" and DELIVERED_AT.search(body)):
            return
    raise TransitionRefused(
        f"item {item} was worked on branch {branch}, and no merge of it is recorded; "
        f"close it with a reason saying why no pull request is needed, or name the merge "
        f"commit that landed it as its delivery")


#: How each followup the machine writes starts, by who wrote it (sd:10407). The lane's session writes
#: an entry's end (`sd_lane.note_ended`) and a post-merge target's answer (`sd_lane.note_post_merge`);
#: a build's block (`build._block`) records no session, which no person's note does: the CLI and the
#: dashboard always record one. The text alone names no author: an operator can type or paste it.
#: A done item owes none of the machine's: none blocks its close, which resolves each but a
#: `Post-merge: ` one unasked (`done_resolves`).
LANE_SESSION = "sd-lane"  # `sd_lane.LANE_SESSION` is the same name
POST_MERGE_FOLLOWUP = "Post-merge: "
LANE_FOLLOWUPS = ("Lane failed in ", "Lane skipped in ", POST_MERGE_FOLLOWUP)
BUILD_FOLLOWUP = "Build blocked: "


def machine_followup(note: Mapping[str, Any]) -> bool:
    """Whether `note` is a followup the machine wrote: its writer's session and its exact opening (sd:10407)."""
    body, session = str(note["body"] or ""), note["session"]
    return note["kind"] == "action" and (
        (session == LANE_SESSION and body.startswith(LANE_FOLLOWUPS))
        or (session is None and body.startswith(BUILD_FOLLOWUP)))


#: The last line of the lane's post-merge followup (`sd_lane.post_merge_stamp`): the merge it reports.
MERGED_AT = re.compile(r"\nMerged at ([0-9a-f]{40,64})\Z")


def stamped_merge(body: object) -> str | None:
    """The merge commit a lane post-merge followup names on its last line, or None (sd:10407)."""
    found = MERGED_AT.search(body) if isinstance(body, str) else None
    return found.group(1) if found else None


def lane_post_merge(note: Mapping[str, Any]) -> bool:
    """Whether `note` is the lane's `Post-merge: ` followup: a failed target only a covering pass answers.

    No close resolves it, asked (`resolve_actions`, a named followup) or not: a close comes
    before the target that checks it (sd:10407). It blocks no close and stays owed."""
    return machine_followup(note) and str(note["body"]).startswith(POST_MERGE_FOLLOWUP)


def done_resolves(note: Mapping[str, Any]) -> bool:
    """Whether a move to done resolves `note` unasked: the machine's, but `Post-merge: ` (sd:10407)."""
    return machine_followup(note) and not lane_post_merge(note)


def post_merge_owed(connection: sqlite3.Connection, items: Collection[int]) -> list[tuple[int, str]]:
    """`(note, merge)` for each open `Post-merge: ` followup the lane wrote in the repositories of
    `items` that names its merge (`stamped_merge`), oldest first; a read, so no git runs under a
    write lock (sd:10529). One that names none is unknown: it is never guessed from the item's
    recorded deliveries, whose note can lag the failure, so no pass resolves it and a person does."""
    numbers = sorted({int(item) for item in items})
    if not numbers:
        return []
    marks = ", ".join("?" for _ in numbers)
    found = connection.execute(
        "SELECT note.id, note.body FROM note JOIN item ON item.id = note.item "
        "WHERE note.kind = 'action' AND note.resolved_at IS NULL "
        "AND note.session = ? AND substr(note.body, 1, ?) = ? AND item.repo IN "
        f"(SELECT repo FROM item WHERE id IN ({marks}) AND repo IS NOT NULL) ORDER BY note.id",
        [LANE_SESSION, len(POST_MERGE_FOLLOWUP), POST_MERGE_FOLLOWUP, *numbers]).fetchall()
    return [(note, commit) for note, body in found if (commit := stamped_merge(body)) is not None]


def resolve_post_merge(connection: sqlite3.Connection, items: Collection[int],
                       covered: Callable[[str], bool]) -> list[int]:
    """Resolve each followup `post_merge_owed` lists whose merge a passing target covered; the ids
    resolved (sd:10406, sd:10407).

    `covered(commit)` says whether the commit the pass ran at holds it, and raises when it cannot
    tell, which resolves nothing: a pass at an older pin answers no failure of a newer merge. A
    note another writer resolved meanwhile is not counted."""
    held: dict[str, bool] = {}
    answered = []
    for note, commit in post_merge_owed(connection, items):
        if commit not in held:
            held[commit] = bool(covered(commit))
        if held[commit]:
            answered.append(note)
    with transaction(connection):
        return [note for note in answered if resolve_note(connection, note)]


def _block_reason(state: dict) -> str | None:
    """The reason the latest status note gives, as `sd store items` reads it, or None."""
    latest = [note["body"] for note in state["notes"] if note["kind"] == STATUS_CHANGE][-1:]
    found = re.fullmatch(r"\S+ -> \S+ by [^:\n]*: (.*)", latest[0], re.DOTALL) if latest else None
    return found[1] if found else None


def change_status(
    connection: sqlite3.Connection, item: int, target: str, *, who: str,
    reason: str | None = None, expected_revision: str | None = None, session: str | None = None,
    followups: Collection[int] | None = None, resolve_actions: bool = False, restore: dict | None = None,
) -> dict:
    """Move a task, followup or hand idea without bypassing delivery authority.

    A move out of a park answers with it as `left_park`; the Undo of that move sends it back as `restore`, with the
    target `parked`, so Unpark returns the status the first park left (sd:11275).
    A reopen that marks a delivered receipt answers with the mark as `left_receipt`; its
    Undo sends it back as `restore`, with the target `done`, and the mark goes (sd:13589).

    A move to ready lands while an item `fields.blocked_by` names is not done, and its result's `waits`
    names that wait (`build.waiting_on`, sd:12261): the press and auto-pickup hold the build until it is
    done. A queued written design that rides the item's bundle is no wait (`build._riding`).

    `session` is the status note's session, `who` when not given (pack sd:6046).
    A move to done always resolves the machine's followups, and never the
    lane's post-merge one (`lane_post_merge`, sd:10407). `followups` names the others a delivery settles; the rest stay
    open and owed (sd:9869). A hand close (`followups` None) refuses while any
    other followup is open, naming each as `resolve action N`, unless
    `resolve_actions` is True, as `reporting.acknowledge` does.
    """
    who = _text(who, "who")
    if type(resolve_actions) is not bool:
        raise WorkflowError("resolve_actions must be exactly True or False")
    if reason is not None:
        reason = _text(reason, "reason")
    if restore is not None and target == "done":
        # The Undo of a reopen: the mark the reopen wrote on a delivered
        # receipt, its answer's `left_receipt` (sd:13589 review).
        if (not isinstance(restore, dict) or set(restore) != {"reopened"}
                or not isinstance(restore["reopened"], str) or not restore["reopened"].strip()):
            raise TransitionRefused("a restored receipt is {\"reopened\": <the reopen's stamp>}")
    elif restore is not None and target != PARKED:
        raise TransitionRefused("a restored park goes with a move to parked")
    if not isinstance(target, str) or target not in STATUSES:
        # sd:2741: 'dropped' or 'cancelled' is a close; name the verbs that record one.
        raise TransitionRefused(
            f"no status {target!r}; the statuses are {', '.join(STATUSES)}; "
            f"to close item {item} that nobody will do, cancel it with a reason")
    with transaction(connection):
        state = _checked_state(connection, item, expected_revision)
        row = state["item"]
        # The park a move out of one ends, for the Undo that returns it (sd:11275).
        left_park = park_record(row) if target != PARKED else None
        # The mark a reopen writes on a delivered receipt, for the Undo that clears it (sd:13589 review).
        left_receipt = None
        # Before the same-status no-op below, on purpose: criterion 7's clause
        # 7.19 refuses *every* status write while the runner owns the row,
        # and a write of the current status is a write. The only callers are
        # the dashboard's status route and the pack's `sd task status`; the
        # runner moves its item through `writes.transition` and never here.
        active = connection.execute(
            "SELECT id, status, scope FROM build WHERE item = ? AND status IN ('queued', 'running') LIMIT 1",
            (item,),
        ).fetchone()
        if active:
            # The refusal names the row and the way out, as an action each
            # surface renders as its own control (sd:3503). A queued row has no
            # process, so its cancel is the library's own. A running build's
            # cancel asks its run to stop (pack sd:6093). Any other running row
            # has no cancel: the runner's stop went with the runner (sd:3041),
            # and `operations.build_state` refuses it.
            if active["status"] == "queued":
                way_out = f"cancel queued build {active['id']} first"
            elif active["scope"] == "build":
                way_out = f"cancel running build {active['id']} first"
            elif active["scope"] == "draft":
                way_out = "its draft is running; it ends within its 15-minute bound"
            else:
                way_out = "it is running, and no verb cancels a running build now that the runner is gone"
            raise TransitionRefused(f"item {item} has queued or running build {active['id']}; {way_out}")
        # Before the same-status no-op too: a base row's status is its plugin
        # map's answer to its stage, so no status write is its own (sd:3972).
        refuse_base_status(row)
        if row["status"] == target:
            if target == "blocked" and reason and _block_reason(state) != reason:
                # sd:13971: a new reason on a blocked item was dropped unsaid. It goes in a status note, which
                # Today and `status_reason` read the latest of; the same reason again writes nothing.
                # The note is no move, so it carries the stamp the block began at, `status_since`: the newest
                # status note's stamp is when the item entered its status, to every reader of it (lane review).
                connection.execute(
                    "INSERT INTO note (item, timestamp, kind, body, session) VALUES (?, ?, ?, ?, ?)",
                    (item, row["status_since"], STATUS_CHANGE, f"blocked -> blocked by {who}: {reason}",
                     session or who))
                return item_state(connection, item)
            return state
        if target == "ready":
            # A ready item is always buildable: an open question a draft run
            # asked is answered first (pack sd:6361, ruling #31097). Questions
            # from other sources keep the old rule.
            asked = [note for note in state["notes"] if note["kind"] == "question" and not note["resolved_at"]
                     and (note["session"] or "").startswith("draft:")]
            if asked:
                named = "; ".join(f"#{note['id']}: {(note['body'].strip().splitlines() or [''])[0]}" for note in asked)
                raise TransitionRefused(f"item {item} has {len(asked)} open draft "
                                        f"question{'s' if len(asked) > 1 else ''}; answer each first: {named}")
        # `parked` is no menu choice (Park and Unpark are the control), but any row with a menu takes it (sd:11275).
        allowed = allowed_statuses(connection, item)
        if target not in allowed and not (target == PARKED and allowed):
            # sd:5065: a report closes by acknowledgement; name that way out.
            way_out = (f"; acknowledge report {item} instead, which can resolve its open actions too"
                       if row["kind"] == "report" and target == "done" else "")
            raise TransitionRefused(f"{row['kind']} item {item} cannot move to {target} through task controls{way_out}")
        if target == "done" and reason is None:
            _refuse_unlanded_branch(connection, state, item)
        if row["status"] == "done":
            # A cancel receipt (sd:1005) belongs to the `done` it was written
            # with; a reopened task drops it, so a later plain `done` is not
            # read as cancelled. A delivered receipt, which migration 060 kept
            # on a former work row, records a landed change: it stays
            # (sd:11977), marked `reopened`, so a later plain `done` is not
            # read as delivered (sd:13589). Unreadable fields are left for
            # their repair.
            try:
                held = json.loads(row["fields"]) if row["fields"] else {}
            except ValueError:
                held = None
            if isinstance(held, dict):
                receipt = held.get("completion")
                cancel = isinstance(receipt, dict) and receipt.get("outcome") == "cancelled"
                landed = (receipt if isinstance(receipt, dict) and receipt.get("outcome") == "delivered"
                          and "reopened" not in receipt else None)
                if cancel or landed is not None or KEPT_FOLLOWUPS in held:
                    if cancel:
                        held.pop("completion")
                    if landed is not None:
                        left_receipt = {"reopened": now()}
                        held["completion"] = {**landed, **left_receipt}
                    held.pop(KEPT_FOLLOWUPS, None)
                    set_item_fields(connection, item, fields=held)
        if target == "done":
            # sd:3505: what a done item still owed is no longer owed; the brief
            # and Today read only open notes, so close them with the move, the
            # machine's always and a person's only when asked (sd:10407). A
            # question is not owed work: it waits on the operator's answer,
            # which a close does not give (pack sd:6329).
            open_followups = [note for note in state["notes"]
                              if note["kind"] == "action" and not note["resolved_at"]]
            if followups is None and not resolve_actions:
                blocking = [note["id"] for note in open_followups if not machine_followup(note)]
                if blocking:
                    raise TransitionRefused(
                        f"item {item} has open actions; resolve each first: " + "; ".join(f"resolve action {note}" for note in blocking))
            owed = [note["id"] for note in open_followups if not lane_post_merge(note) and (
                done_resolves(note) or (followups is None and resolve_actions)
                or note["id"] in (followups or ()))]
            for note in owed:
                resolve_note(connection, note)
            if owed:
                closed = (f"resolved open note{'s' if len(owed) > 1 else ''} "
                          + ", ".join(str(note) for note in owed))
                reason = f"{reason}; {closed}" if reason else closed
            # sd:9869: Today lists a done item's followup only when its close keeps it, in
            # `fields`, not in the close note's text, which a hand-written reason can forge.
            kept = [note["id"] for note in state["notes"]
                    if note["kind"] == "action" and not note["resolved_at"] and note["id"] not in owed]
            _record_kept(connection, item, row["fields"], kept)
            if kept:
                held = "kept open notes " + ", ".join(str(note) for note in kept)
                reason = f"{reason}; {held}" if reason else held
        if target == PARKED:
            # Every caller of this route is a person's (`sd task status`, the dashboard's status route), so its park
            # is a park by hand, which only Unpark ends, as `edit_item`'s (review of build/sd-3003).
            line = f"Parked by {who}" + (f": {reason}" if reason else "")
            if row["status"] == "done" and restore:
                # The Undo of a close from a park: a done item does not park, so it reopens to the status its park
                # left first, then parks with that record (lead review of build/sd-3003).
                transition(connection, item, restore["from"], who=who, session=session, unpark=True)
            if park(connection, item, who=who, reason=reason, hand=line, session=session, restore=restore) and reason:
                # The reason is no part of the status note, which readers scan for phrases; the history keeps it here.
                add_note(connection, item, "comment", line, session=session or who)
        else:
            transition(connection, item, target, who=who, reason=reason, session=session, unpark=True)
        if target == "done" and restore is not None:
            _unmark_receipt(connection, item, restore["reopened"])
        left = {"left_park": left_park} if left_park is not None else {}
        if left_receipt is not None:
            left["left_receipt"] = left_receipt
        if target == "ready":
            # After the move, so a reopen's dropped cycle entry (`reopen_waits`) names nothing. A warning, not
            # a refusal: triage sets such items ready, and the press and auto-pickup hold their build (sd:12261
            # ruling). A queued written design rides its dependent's bundle, so it is no wait (`build._riding`,
            # lane review of sd:12256).
            from .build import _riding, waiting_on
            riding = _riding(connection, row["repo"])
            if waiting := waiting_on(connection, item_by_id(connection, item), riding=riding):
                return {**item_state(connection, item), **left, "waits": waiting}
        if target != "done" or row.get("recurrence") is None:
            return {**item_state(connection, item), **left}
        spawned, ended = _next_occurrence(connection, row, who=who)
        return {**item_state(connection, item), **left, "next_occurrence": spawned,
                "next_occurrence_reason": ended}


def _unmark_receipt(connection: sqlite3.Connection, item: int, stamp: str) -> None:
    """Drop the `reopened` mark from `item`'s delivered receipt when it is the one
    `stamp` names: the Undo of that reopen. Any other mark stays, so a stale or
    foreign restore proves no delivery (sd:13589 review)."""
    row = item_by_id(connection, item)
    try:
        held = json.loads(row["fields"]) if row is not None and row["fields"] else {}
    except ValueError:
        return
    receipt = held.get("completion") if isinstance(held, dict) else None
    if (isinstance(receipt, dict) and receipt.get("outcome") == "delivered"
            and receipt.get("reopened") == stamp):
        held["completion"] = {key: value for key, value in receipt.items() if key != "reopened"}
        set_item_fields(connection, item, fields=held)


def _record_kept(connection: sqlite3.Connection, item: int, fields: str | None, kept: list[int]) -> None:
    """Write the followups a close leaves owed to `fields[KEPT_FOLLOWUPS]`, or drop the key. Unreadable
    fields are left for their repair, and keep nothing owed."""
    try:
        held = json.loads(fields) if fields else {}
    except ValueError:
        return
    if not isinstance(held, dict) or (not kept and KEPT_FOLLOWUPS not in held):
        return
    if kept:
        held[KEPT_FOLLOWUPS] = kept
    else:
        del held[KEPT_FOLLOWUPS]
    set_item_fields(connection, item, fields=held)


def _today() -> date:
    """The completion date: the machine's calendar day, as `due` is written."""
    return date.today()


def _series_start(row: dict, rule, anchor: str, today: date) -> date:
    """The date the next occurrence is searched from.

    A schedule anchor starts at the item's `due`. A completion anchor starts at the completion day,
    or at `due` when that is later: `next_after` is strictly after its start, so an early completion
    never finds the due date it closes again (pack sd:6230).
    """
    if anchor == "completion":
        return max(today, date.fromisoformat(row["due"])) if row["due"] is not None else today
    if row["due"] is None:
        raise RecurrenceError(f"recurrence {rule.text()} is schedule-anchored and the item has no due date")
    return date.fromisoformat(row["due"])


def next_occurrence_due(row: dict, *, today: date | None = None) -> str | None:
    """The due date that completing `row` today gives its next occurrence, or None.

    It makes the computation `_next_occurrence` makes when the completion
    lands, and writes nothing, so a page can name the date before it asks.
    None means no rule, or no next occurrence: the completion would end the
    series.
    """
    anchor = row["recurrence_anchor"] or "schedule"
    if row["recurrence"] is None or anchor not in ANCHORS:
        return None
    try:
        rule = parse_rule(row["recurrence"])
        return next_after(rule, _series_start(row, rule, anchor, today or _today())).isoformat()
    except (RecurrenceError, ValueError):
        return None


#: What a completion writes on the row it closes: every recurrence field, cleared.
CLEARED = dict.fromkeys(sorted(RECURRENCE_FIELDS))


def _next_occurrence(connection: sqlite3.Connection, row: dict, *, who: str) -> tuple[int | None, str | None]:
    """Create the row a completed recurring item owes, and move the rule to it.

    Called inside `change_status`'s transaction, after the completion. The
    new row copies what the obligation is -- kind, title, body, priority,
    repository -- and not what one instance of it carried: `branch`, `path`
    and the producer-owned `fields`, all but the area (pack sd:8010). The
    rule, its anchor and its lead move together (pack sd:5648): the lead is copied as stored, since a read treats
    a value `_fields` would refuse as open rather than hiding the row.
    Clearing the rule on the completed row is what makes a reopen and a
    second completion spawn nothing.

    `schedule` walks the series that starts at the completed row's `due` and
    takes the first occurrence after it. `completion` restarts the series at
    the completion date and takes the first occurrence after that, so it
    drifts by design: "every three years after the last time we did it". An
    early completion restarts at the closed row's `due` instead, so the next
    row never lands on the date of the one it closed (pack sd:6230).

    **The recurrence never blocks the completion.** When there is no next
    occurrence -- none within `HORIZON_YEARS`, a schedule-anchored row with
    no `due`, or a rule or anchor written around `_recurring` -- the
    completion still lands, no row is created, the rule is cleared as usual,
    and a note on the item says the recurrence ended and why. The write-time
    sweep in `_recurring` catches the common cases early; this is the
    guarantee, because a sweep over one leap cycle cannot see 2100, which is
    not a leap year. Returns the new row's id, or None and the reason.
    """
    anchor = row["recurrence_anchor"] or "schedule"
    start = None
    try:
        if anchor not in ANCHORS:
            raise RecurrenceError(f"recurrence_anchor {anchor!r} is not one of {', '.join(ANCHORS)}")
        rule = parse_rule(row["recurrence"])
        start = _series_start(row, rule, anchor, _today())
        due = next_after(rule, start).isoformat()
    except (RecurrenceError, ValueError) as error:
        searched = f", searched from {start.isoformat()}" if start is not None else ""
        reason = f"{error} ({anchor} anchor{searched})"
        set_item_fields(connection, row["id"], **CLEARED)
        add_note(connection, row["id"], "comment",
                 f"Recurrence ended: {reason}. No next occurrence was created; completed by {who}",
                 session=who)
        return None, reason
    spawned = create_item(
        connection, kind=row["kind"], title=row["title"], status="planning",
        repo=row["repo"], priority=row["priority"], due=due,
        recurrence=rule.text(), recurrence_anchor=anchor,
        recurrence_lead=row.get("recurrence_lead"), session=who,
    )
    if row["body"] is not None:
        set_item_fields(connection, spawned, body=row["body"])
    # The area (pack sd:8010) and the home asset a care task tends (pack sd:8053) are the operator's, not the
    # producer's: they recur.
    kept = {key: value for key, value in (("area", item_area(row)), ("asset", item_asset(row["fields"])))
            if value is not None}
    if kept:
        set_item_fields(connection, spawned, fields=kept)
    set_item_fields(connection, row["id"], **CLEARED)
    add_note(connection, row["id"], "comment",
             f"Next occurrence: item {spawned}, due {due} ({rule.text()}, {anchor}-anchored) by {who}",
             session=who)
    add_note(connection, spawned, "comment",
             f"Recurs from item {row['id']}, completed by {who}", session=who)
    return spawned, None


def add_item_note(
    connection: sqlite3.Connection, item: int, *, body: str, kind: str = "comment",
    who: str, expected_revision: str | None = None, session: str | None = None,
    harness_session: str | None = None,
) -> dict:
    """Add a human note; status and execution history have their own writers.

    `session` is the note's session, `who` when not given (sd:6023).
    `harness_session` is the harness session beside a `session` that names
    the user, as a CLI ruling keeps (pack sd:6046).
    """
    who = _text(who, "who")
    body = _text(body, "body")
    if kind not in NOTE_KINDS:
        raise WorkflowError(f"note kind must be one of {', '.join(NOTE_KINDS)}")
    with transaction(connection):
        _checked_state(connection, item, expected_revision)
        if kind == "decision":
            _whole_cap_ruling(connection, body)
        note = add_note(connection, item, kind, body, session=session or who, harness_session=harness_session)
        state = item_state(connection, item)
        state["note"] = next(row for row in state["notes"] if row["id"] == note)
        return state


def _whole_cap_ruling(connection: sqlite3.Connection, body: str) -> None:
    """Refuse an answer to a build's round-cap question that is not one `N: fix|file|reject - reason` line per
    blocker (operator ruling, pack sd:13655), before the CLI or Decisions resolves the question: it stays
    open, and the refusal says why, with an example. Its ruling round carries out a whole ruling, so no
    blocker goes back to the lead as an `ask`."""
    from . import needs_sweep  # noqa: PLC0415 - needs_sweep imports this module
    ruled = needs_sweep.RULING.match(body)
    if ruled is None:
        return
    asked = connection.execute("SELECT body FROM note WHERE id = ? AND kind = 'question'",
                               (int(ruled[1]),)).fetchone()
    why = needs_sweep.cap_refusal(asked["body"] or "", body) if asked else ""
    if why:
        raise WorkflowError(f"note #{ruled[1]} is a build's round-cap question: {why}")


def rule_question(
    connection: sqlite3.Connection, item: int, note: int, ruling: str, *, who: str,
    expected_revision: str | None = None, session: str | None = None,
) -> dict:
    """Record `ruling` as the decision on question `note` of `item` and resolve the question: the one answer path of
    the dashboard's Answer and `sd task note --answers` (sd:5014). The caller checks the question; this writes.

    The sweep's wait question (`SWEEP_WAIT_QUESTION`, sd:13023) also acts on its followup: `Close it` moves the
    followup to done in the same transaction, so a refusal (an open action on it) writes nothing; the next sweep
    skips a wait it asked about, so the answer is the only close. The state carries the ruling as `ruling`.
    """
    with transaction(connection):
        asked = connection.execute("SELECT body FROM note WHERE id = ?", (note,)).fetchone()
        ruled = add_item_note(connection, item, kind="decision", who=who, session=session,
                              body=f"Ruling on note #{note}: {ruling}", expected_revision=expected_revision)
        state = resolve_item_note(connection, note, who=who, expected_revision=ruled["revision"])
        held = state["item"]
        if held["kind"] == "followup" and held["status"] != "done" and asked and closes_sweep_wait(asked["body"], ruling):
            change_status(connection, item, "done", who=who, expected_revision=state["revision"],
                          reason=f"the sweep read a reply to this wait; closed on ruling #{ruled['note']['id']} "
                                 f"to question #{note}")
            state = item_state(connection, item)
        state["ruling"] = ruled["note"]
        return state


def reverse_ruling(connection: sqlite3.Connection, item: int, note: int, *, expected_revision: str, who: str) -> dict:
    """Reverse ruling `note` of `item`: note the reversal and reopen the question it answered (pack sd:6015).

    The item's status stays as it is: a followup the sweep's `Close it` closed stays done, and the operator
    reopens it by hand; forcing a status here undid later cancels and parks (sd:13023). The state carries the
    reversal note as `reversal`.
    """
    from .writes import reopen_note

    with transaction(connection):
        state = item_state(connection, item)
        if state["revision"] != expected_revision:
            raise StaleItem(f"item {item} changed; reload it before applying this change")
        row = next((found for found in state["notes"] if found["id"] == note), None)
        if row is None:
            raise MissingNote(f"item {item} has no note {note}")
        ruled = _RULING.match(row["body"]) if row["kind"] == "decision" else None
        asked = ruled and next((found for found in state["notes"] if found["id"] == int(ruled[1])), None)
        if not asked or asked["kind"] != "question":
            raise WorkflowError(f"note {note} answered no question on sd:{item}; note the item to reverse it")
        if asked["resolved_at"] is None:
            raise WorkflowError(f"question #{asked['id']} is open already: answer it there")
        # A done item's reopened question lists in Decisions too (pack sd:6329), so a done item reverses (was sd:6281).
        done = add_item_note(connection, item, kind="decision", who=who, expected_revision=expected_revision,
                             body=f"Reversed ruling #{note}: question #{asked['id']} asks again.")
        reopen_note(connection, asked["id"])
        state = item_state(connection, item)
        state["reversal"] = done["note"]
        return state


def resolve_item_note(
    connection: sqlite3.Connection, note: int, *, who: str,
    expected_revision: str | None = None,
) -> dict:
    """Resolve a user note, retaining its text and ID for later readback."""
    _identifier(note, "note")
    _text(who, "who")
    with transaction(connection):
        row = connection.execute("SELECT * FROM note WHERE id = ?", (note,)).fetchone()
        if row is None:
            raise MissingNote(f"no note {note}")
        _checked_state(connection, row["item"], expected_revision)
        if row["kind"] not in NOTE_KINDS:
            raise WorkflowError("status and execution history cannot be resolved as user notes")
        resolve_note(connection, note)
        if row["kind"] == "action":
            # The operator answering a contribution followup takes its event off them (sd:13740).
            from . import contributions  # noqa: PLC0415 -- contributions imports this module
            contributions.answer_note(connection, note, who=who)
        state = item_state(connection, row["item"])
        state["note"] = next(found for found in state["notes"] if found["id"] == note)
        return state
