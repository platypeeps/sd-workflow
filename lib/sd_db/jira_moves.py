"""Move a linked Jira ticket when its sd item changes status (sd:8117).

The operator ruled on 2026-11-08 (sd:8117 #49086): a hub job, not a hook in
every status writer. This is that job's step: `shadow_sync._sync_jira` runs
it after the Jira collect, in the hourly `sd shadow sync`, with the same
`JIRA_*` environment and transport. Nothing else calls it.

It reads the `status_change` notes newer than its cursor, less each item's
opening note (`opened as ...`, which linking writes), keeps the items
whose ref is `jira:<KEY-N>` (`source = 'task-ref'`), and brings each ticket to
the status category of the item's current status: planning and ready to
"To Do", in_progress to "In Progress", done to "Done"; blocked and any other
status move nothing. A ticket already in that category is left alone, and
the line names its status. A done item leaves a ticket in a release status
(`RELEASE`: Awaiting Release, Released to STAGE, Ready for Prod Release)
where it is, so the team's release step still runs (sd:8215); the line
names the status, no note is written, and the cursor moves on. A status category is no outcome (ruling
#49630): the transition is the one offered into the category whose
destination has the target's name, folded (`_folded`); else the only one
offered into it, unless that is a done name that says the work was not
done (`NOT_DONE`). Any other offer list is that item's failure, a note
naming the offers, and the ticket stays.

Before it posts a transition, an unassigned ticket is assigned to the
sync's own account (`/myself`), since a workflow may require an assignee
on it (ruling #50708); a ticket with an assignee keeps it. A refused
assignee PUT is a failed move, and every 4xx line carries Jira's own
`errorMessages` and `errors` text. A failed `/myself` lookup there says
nothing about the ticket, so it is transient, whatever Jira answered.

`done` is also how sd records work nobody did: `progress.cancel_work` and
the priority sweep's closure. Neither is finished work, so each leaves the
ticket as it is, and the sync says so. A done item whose stored fields
cannot be read is unknown, so it fails rather than moves.

A 404 (`shadow_jira.NotFound`) asks the account check, `/myself`, with
the same config and transport (ruling #49587). When it passes, Jira and
the token work, so the 404 is that ticket's: a deleted one, or one the
token may not see; it is a permanent failure. When it fails, the 404 is
transient. `shadow_sync` skips the step when the collect failed.

A permanent failure, one an answer from Jira pins on that ticket (a
JSON answer of the wrong shape, no matching transition, a 404 with a
passing account check, a 4xx other than 401, 403, 404 or 429), is one
comment note on the item, and the cursor still moves past it, so it is
said once, not every hour. Every field read from a Jira answer is checked,
so a malformed answer is that item's failure too and the later moves
continue. Every other failure is transient (`shadow_jira.Transient`: any
failure of the transport, a refused redirect, a 401, 403, 429 or 5xx, a
spent dashboard budget, a 404 with a failing account check, a body that
is not JSON) and stops the batch with no note: the cursor stays
at the last entry fully handled, the run's lines say so, and the next run
resumes at the failed entry. Entries run in the order of the note that
decides them and the cursor is written after each, so neither a stop nor a
crash repeats an earlier move or note. A ticket stuck on a transient error
holds the later ones until it clears, and says so every hour. A Jira that
is not configured moves nothing and holds the cursor.

The first run has no cursor. It checks the token with the account check,
`/myself`, never a ticket (ruling #49745), and starts the cursor at the
newest note: history is not replayed. A failed check, a malformed answer
included, holds the cursor, so the next run checks again; no move waits on
it. So no single ticket can hold the cursor: a ticket's 404 passes when
the account check passes, and every failure that holds is one no ticket
owns (an account check that fails, a 401, 403, 429 or 5xx, a transport
failure, a spent budget, a body that is not JSON).
"""

from __future__ import annotations

import json
import re
import sqlite3
import urllib.parse

from . import shadow_jira
from .writes import park_record, record_state, resolve_state


class _Retry(Exception):
    """A transient failure of one request: not a `ValueError`, so no per-item handler takes it."""


#: The `checkpoint` key the cursor lives under: `{"note": <last note id read>}`.
CURSOR = "jira-moves"
WHO = "jira-moves"
KEY = re.compile(r"jira:([A-Z][A-Z0-9_]*-[1-9][0-9]*)")
#: sd status -> Jira status category key, and the name preferred inside it.
TARGET = {"planning": ("new", "To Do"), "ready": ("new", "To Do"),
          "in_progress": ("indeterminate", "In Progress"), "done": ("done", "Done")}
#: Done-category names that say the work was not done: never a stand-in for Done (ruling #49630).
NOT_DONE = {"won't do", "cancelled", "canceled", "rejected", "declined", "duplicate"}
#: Statuses where the team's release step still runs: a done item leaves the ticket there (sd:8215).
RELEASE = {"awaiting release", "released to stage", "ready for prod release"}
#: Apostrophe look-alikes a Jira admin may type into a status name.
_APOSTROPHES = str.maketrans({"\u2019": "'", "\u2018": "'", "\u02bc": "'", "`": "'", "\u00b4": "'"})


def _folded(name: str) -> str:
    """A status name as compared: apostrophe look-alikes made `'`, whitespace runs one space, trimmed, case folded."""
    return " ".join(name.translate(_APOSTROPHES).split()).casefold()


def read_cursor(connection: sqlite3.Connection) -> int | None:
    row = connection.execute(
        "SELECT body FROM state WHERE kind = 'checkpoint' AND key = ? AND resolved_at IS NOT NULL "
        "ORDER BY id DESC LIMIT 1", (CURSOR,)).fetchone()
    try:
        return int(json.loads(row["body"])["note"]) if row else None
    except (TypeError, ValueError, KeyError):
        return None


def _write_cursor(connection: sqlite3.Connection, note: int) -> None:
    resolve_state(connection, record_state(connection, "checkpoint", key=CURSOR, body={"note": note}))


def _linked(connection: sqlite3.Connection, after: int) -> tuple[list[dict], int]:
    """The linked items with a status change after note `after`, oldest deciding note first, and the newest note id read."""
    rows = connection.execute(
        "SELECT note.id AS note, note.body AS body, item.id AS item, item.status AS status,"
        " item.external_id AS ref, item.fields AS fields"
        " FROM note JOIN item ON item.id = note.item"
        # An item's opening note is not a change: linking a ticket must not move it (`reads.py`'s test).
        " WHERE note.kind = 'status_change' AND substr(note.body, 1, 10) IS NOT 'opened as '"
        " AND note.id > ? ORDER BY note.id", (after,)).fetchall()
    newest = max([after] + [row["note"] for row in rows])
    items: dict[int, dict] = {}
    # Only a window that parks or unparks an item can leave its work where it was; any other change counts as base.
    parks = {row["item"] for row in rows if "-> parked by " in row["body"] or row["body"].startswith("parked -> ")}
    for row in rows:
        found = KEY.fullmatch(row["ref"] or "")
        if found and not (row["item"] in parks and _park_only(connection, row, after)):
            # The newest note in the window wins: it is the one that set the item's status.
            items[row["item"]] = {"item": row["item"], "status": _worked(row), "key": found[1],
                                  "body": row["body"], "fields": row["fields"], "note": row["note"]}
    return sorted(items.values(), key=lambda entry: entry["note"]), newest


_AFTER = re.compile(r"(?:opened as ([a-z_]+)|[a-z_]+ -> ([a-z_]+) by )")


def _worked_after(body: str) -> str | None:
    """The status the work was in after status note `body`, or None when the note does not say.

    A park note `A -> parked` left the work in A; any other move names its new status (sd:11275)."""
    moved = _AFTER.match(body)
    if not moved:
        return None
    if moved[1]:
        return moved[1]
    return body.split(" -> ", 1)[0] if moved[2] == "parked" else moved[2]


def _park_only(connection: sqlite3.Connection, row, after: int) -> bool:
    """Whether the work's status is the one it had at the last sync, so the window changed no work.

    A park, an Unpark back to the held status, and the Unpark of a park migration 057 wrote with no note change
    no work: base parks wrote comments only (sd:11275). The status at the last sync is read from the newest note
    at or before the cursor that says one; with none, every change counts."""
    for (body,) in connection.execute(
            "SELECT body FROM note WHERE item = ? AND kind = 'status_change' AND id <= ? ORDER BY id DESC",
            (row["item"], after)):
        if (before := _worked_after(body)) is not None:
            return before == _worked(row)
    return False


def _worked(row) -> str:
    """The status the work is in: a parked item's held status, as a park moves no ticket (sd:11275)."""
    return (park_record(row) or {}).get("from", row["status"])


def _stop(error: str, config: dict, transport=None) -> None:
    """Raise for a failed request: `_Retry` for a transient one, `ValueError` for the rest; nothing for no error.

    A 404 asks `/myself` first: when the account check passes, Jira and the token work, so the 404 is that ticket's.
    """
    if not error:
        return
    if isinstance(error, shadow_jira.NotFound):
        _, probe = shadow_jira.account_id(config, transport)
        if probe:
            raise _Retry(f"{error}; the account check failed: {probe}")
        raise ValueError(error)
    raise _Retry(error) if isinstance(error, shadow_jira.Transient) else ValueError(error)


def _issue(config: dict, key: str) -> str:
    return f"{config['base']}/rest/api/3/issue/{urllib.parse.quote(key)}"


def _object(value: object, what: str) -> dict:
    """`value` when it is a JSON object; otherwise that item's failure, never an error that stops the batch."""
    if not isinstance(value, dict):
        raise ValueError(f"Jira's answer has no {what} object")
    return value


def _text(value: object, what: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Jira's answer has no {what}")
    return value


def _state(value: object) -> tuple[str, str]:
    """The name and the category key of a Jira status object."""
    state = _object(value, "status")
    category = _object(state.get("statusCategory"), "status category")
    return _text(state.get("name"), "status name"), _text(category.get("key"), "status category key")


def _transitions(payload: object) -> list[tuple[str, str, str]]:
    """Each transition offered, as (id, target name, target category key); a malformed one raises `ValueError`."""
    listed = _object(payload, "transition list").get("transitions")
    if not isinstance(listed, list):
        raise ValueError("Jira's answer has no list of transitions")
    offers = []
    for entry in listed:
        offer = _object(entry, "transition")
        name, category = _state(offer.get("to"))
        offers.append((_text(offer.get("id"), "transition id"), name, category))
    return offers


def _nobody_did(entry: dict) -> str:
    """Why this item's `done` is not finished work, or "": said on the sync's line, and the ticket stays."""
    from .priority_sweep import CLOSE_REASON

    if entry["status"] != "done":
        return ""
    if f": {CLOSE_REASON}" in entry["body"]:
        return "closed by the priority sweep"
    try:
        fields = json.loads(entry["fields"] or "{}")
    except (TypeError, ValueError, RecursionError):
        fields = None
    if not isinstance(fields, dict):
        raise ValueError("its stored fields cannot be read")
    completion = fields.get("completion")
    return "cancelled" if isinstance(completion, dict) and completion.get("outcome") == "cancelled" else ""


def move(config: dict, key: str, status: str, transport=None) -> str:
    """Bring ticket `key` to the category of sd `status`: what was done, as a sentence.

    Raises `ValueError` for a permanent failure and `_Retry` for a transient one. A retry after a transition that
    timed out but landed reads the ticket as already there and posts nothing.
    """
    if status not in TARGET:
        return f"{key}: {status} moves nothing"
    category, name = TARGET[status]
    payload, error = shadow_jira._request(_issue(config, key) + "?fields=status,assignee", config, None, transport)
    _stop(error, config, transport)
    fields = _object(_object(payload, "issue").get("fields"), "fields")
    current, current_category = _state(fields.get("status"))
    if current_category == category:
        return f"{key}: already {current}, left as it is"
    if category == "done" and _folded(current) in RELEASE:
        return f"{key}: in {current}, a release status, left as it is"
    payload, error = shadow_jira._request(_issue(config, key) + "/transitions", config, None, transport)
    _stop(error, config, transport)
    offered = [offer for offer in _transitions(payload) if offer[2] == category]
    if not offered:
        raise ValueError(f"no transition into {name} is offered from {current}")
    chosen = next((offer for offer in offered if _folded(offer[1]) == _folded(name)), None)
    if chosen is None and len(offered) == 1 and not (category == "done" and _folded(offered[0][1]) in NOT_DONE):
        chosen = offered[0]
    if chosen is None:
        raise ValueError(f"no transition named {name} is offered from {current}, and the "
                         f"{name.lower()} offers are {', '.join(offer[1] for offer in offered)}")
    assigned = "" if _assigned(fields) else _assign(config, key, transport)
    _, error = shadow_jira._request(_issue(config, key) + "/transitions", config,
                                    {"transition": {"id": chosen[0]}}, transport)
    _stop(error, config, transport)
    return f"{key}: {assigned}moved to {chosen[1]}"


def _assigned(fields: dict) -> bool:
    """Whether the ticket has an assignee; a malformed one is that item's failure."""
    who = fields.get("assignee")
    if who is None:
        return False
    _text(_object(who, "assignee").get("accountId"), "assignee account id")
    return True


def _assign(config: dict, key: str, transport=None) -> str:
    """Assign an unassigned ticket to the sync's own account before it moves (ruling #50708).

    Some workflows require an assignee on a transition, such as Done. An
    existing assignee is never changed. A refusal is a failed move.
    """
    me, error = shadow_jira.account_id(config, transport)
    if error:
        # The lookup says nothing about this ticket: any failure, a malformed answer or a 4xx included, holds the
        # cursor, as the first run's account check does (sd:8293 lane round 2).
        raise _Retry(f"assigning it to the sync's account: the account check failed: {error}")
    _, error = shadow_jira._request(_issue(config, key) + "/assignee", config, {"accountId": me},
                                    transport, method="PUT")
    try:
        _stop(error, config, transport)
    except _Retry as failed:
        raise _Retry(f"assigning it to the sync's account: {failed}") from None
    except ValueError as refused:
        raise ValueError(f"assigning it to the sync's account failed: {refused}") from None
    return "assigned to the sync's account, "


def run(connection: sqlite3.Connection, transport=None, environ=None) -> list[str]:
    """One pass: the lines `sd shadow sync` prints. Never raises for Jira's answers."""
    from . import workflow

    config = shadow_jira.settings(environ)
    if shadow_jira.missing(config):
        return []
    cursor = read_cursor(connection)
    if cursor is None:
        newest = connection.execute("SELECT COALESCE(MAX(id), 0) FROM note").fetchone()[0]
        # The account check, not a ticket: no one ticket may hold the first run (ruling #49745).
        _, error = shadow_jira.account_id(config, transport)
        if error:
            return [f"jira moves: account check failed, cursor held: {error}"]
        _write_cursor(connection, newest)
        return [f"jira moves: account check passed; cursor starts at note {newest}"]
    items, newest = _linked(connection, cursor)
    lines: list[str] = []
    at = cursor
    for entry in items:
        try:
            why = _nobody_did(entry)
            said = f"{entry['key']}: {why}; ticket left as it is" if why else move(
                config, entry["key"], entry["status"], transport)
            lines.append("jira moves: " + said)
        except _Retry as error:
            lines.append(f"jira moves: {entry['key']}: not moved, cursor held for the next run: {error}")
            return lines
        except ValueError as error:
            text = f"Jira ticket {entry['key']} was not moved to match {entry['status']}: {error}"
            workflow.add_item_note(connection, entry["item"], kind="comment", body=text, who=WHO)
            lines.append(f"jira moves: item {entry['item']}: {text}")
        # This entry is done for good: a stop or a crash at a later one repeats neither its move nor its note.
        at = entry["note"]
        _write_cursor(connection, at)
    if newest != at:
        _write_cursor(connection, newest)
    return lines
