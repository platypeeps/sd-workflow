"""What a move to or out of done does to notes and waits (sd:13586).

Split from `writes` and `reads` (sd:13625): a done move resolves the open action
notes no close kept and clears the item from open items' waits; a reopen puts
those waits back. Migration 064 and its dry run (`old_shapes`) share the SQL.
"""

from __future__ import annotations

import json
import sqlite3

from .reads import KEPT_FOLLOWUPS

#: The `item.fields` key on an open item that lists the done items a close cleared from its `blocked_by`;
#: a reopen puts each back, and an edit of the set, which replaces every wait, drops the key
#: (`workflow._blocked_by`), so those waits do not come back at a reopen.
CLEARED_WAITS = "cleared_waits"

#: SQL, over `item` and `note`: the item's kept followups read and do not name the note, so a done move may resolve
#: it (sd:13586). They read when `fields` is NULL, empty, or an object whose `kept_followups` is absent or a list
#: of integers. Any other value says nothing of what a close kept, so it resolves none. One text for the move
#: (`done_hygiene`), migration 064 and its dry run (`old_shapes`); a test holds the three equal.
UNKEPT = f"""CASE WHEN item.fields IS NULL OR item.fields = '' THEN 1
    WHEN typeof(item.fields) != 'text' THEN 0
    WHEN NOT json_valid(item.fields) THEN 0
    WHEN json_type(item.fields) != 'object' THEN 0
    WHEN json_type(item.fields, '$.{KEPT_FOLLOWUPS}') IS NULL THEN 1
    WHEN json_type(item.fields, '$.{KEPT_FOLLOWUPS}') != 'array' THEN 0
    ELSE NOT EXISTS (SELECT 1 FROM json_each(item.fields, '$.{KEPT_FOLLOWUPS}') AS kept
                     WHERE kept.type != 'integer' OR kept.value = note.id) END"""

#: The sessions of the jobs that write action notes: the lane (`workflow.LANE_SESSION`), the report ingest
#: (`reporting.INGEST_SESSION`) and the contribution observer (`contributions.OBSERVER`); a test holds them equal.
JOB_SESSIONS = ("sd-lane", "cron", "contribution-observer")

#: SQL, over `note`: a session or a job wrote the action, so a done move may resolve it (ruling on note #146811).
#: A build records no session and opens `Build blocked: ` (`workflow.machine_followup`); `sd note add` records
#: no session either, so any other sessionless action is the operator's. An agent records its harness id, alone, with `:agent`, or as `harness_session`;
#: a job records its name. A harness id is lowercase hex, 8-4-4-4-12 (`H`). Anything else, the dashboard or a
#: login name, is the operator's: it stays owed until someone answers it. Names match whole. One text for the
#: move, migration 064 and its dry run.
RUN_NOTE = f"""((note.session IS NULL AND substr(note.body, 1, 15) = 'Build blocked: ')
    OR note.harness_session IS NOT NULL
    OR note.session IN ({", ".join(f"'{name}'" for name in JOB_SESSIONS)})
    OR note.session GLOB replace('HHHHHHHH-HHHH-HHHH-HHHH-HHHHHHHHHHHH', 'H', '[0-9a-f]')
    OR note.session GLOB replace('HHHHHHHH-HHHH-HHHH-HHHH-HHHHHHHHHHHH:?*', 'H', '[0-9a-f]'))"""

#: SQL, over `note`: a runner run wrote the action; its session is the `runner_run` id, 32 lowercase hex with no
#: dashes (sd:15138). A done move reads it beside `RUN_NOTE`; migration 064 and its dry run, which keep
#: `RUN_NOTE` as it was, do not.
RUNNER_RUN_NOTE = "note.session GLOB replace('" + "H" * 32 + "', 'H', '[0-9a-f]')"

#: SQL: an `item` row whose waits read, `fields.blocked_by` and `fields.cleared_waits` each absent or a list of
#: item ids, so a done move or a reopen may rewrite them (review of sd:13586). Any other value is a wait a build
#: reads as unknown (`workflow.item_blocked_by`); a rewrite could turn it into one that reads and release the
#: build, so it is left for its repair. One text for the move, migration 064 and its dry run.
WAITS_READ = """CASE WHEN typeof(item.fields) != 'text' OR NOT json_valid(item.fields) THEN 0
    WHEN json_type(item.fields) != 'object' THEN 0
    ELSE coalesce(json_type(item.fields, '$.blocked_by'), 'array') = 'array'
    AND coalesce(json_type(item.fields, '$.cleared_waits'), 'array') = 'array'
    AND NOT EXISTS (SELECT 1 FROM json_each(item.fields, '$.blocked_by') AS wait
                    WHERE wait.type != 'integer' OR wait.value < 1
                        OR wait.value > 9223372036854775807)
    AND NOT EXISTS (SELECT 1 FROM json_each(item.fields, '$.cleared_waits') AS wait
                    WHERE wait.type != 'integer' OR wait.value < 1
                        OR wait.value > 9223372036854775807) END"""


def moved_waits(connection: sqlite3.Connection, item: int, current: str, target: str, stamp: str) -> tuple[str, str]:
    """A move of `item` from `current` to `target`: (the status note's tail, a comment line for after it).

    The wait lines go in a comment after the status note: readers match status
    notes whole (the Reports Undo's `resolved action N`), so a tail on one
    breaks them (review of sd:13586).
    """
    said = done_hygiene(connection, item, stamp) if target == "done" else ""
    tail = ""
    if current == "done":
        # Read when the rule runs: `workflow` imports `writes`, which imports this module.
        from .workflow import reopen_waits

        # Before `reopen_waits`: a wait an open item held on this one wins over this item's stale set.
        said = restore_waits(connection, item, stamp)
        if waits := reopen_waits(connection, item, stamp):
            tail = f"; {waits}"
    return tail, said


def done_hygiene(connection: sqlite3.Connection, item: int, stamp: str) -> str:
    """What a move of `item` to done leaves behind, settled; a comment line, "" for nothing (sd:13586).

    Each open action note a session, job or runner run wrote (`RUN_NOTE`,
    `RUNNER_RUN_NOTE`) and no close
    kept (`fields.kept_followups`, sd:9869) is resolved: a done item's
    unkept followup is listed nowhere, so it was owed to nobody. The
    operator's own stays: it is owed until someone answers it (ruling on
    note #146811). The lane's `Post-merge: ` followup stays (`lane_post_merge`,
    sd:10407), as does every question (pack sd:6329); an item whose kept
    followups do not read resolves none (`UNKEPT`, the rule migration
    064 and its dry run share). The item's id leaves every open item's
    `blocked_by`: a done item holds no build (pack sd:9570), so the entry
    only read as a wait. The waiting item keeps the id in its own
    `fields.cleared_waits`, so a reopen of either puts the wait back
    (`restore_waits`) and an edit of its set, which replaces the whole set,
    drops it (`workflow._blocked_by`). Waits that do not read
    (`WAITS_READ`) are left for their repair: a build holds on them,
    and a rewrite could make them read. Migration 064 did the same once.
    """
    # Read when the rule runs: `workflow` imports this module.
    from .workflow import lane_post_merge

    for note in connection.execute(
            "SELECT note.id, note.kind, note.body, note.session FROM note JOIN item ON item.id = note.item "
            f"WHERE note.item = ? AND note.kind = 'action' AND note.resolved_at IS NULL AND {UNKEPT} "
            f"AND ({RUN_NOTE} OR {RUNNER_RUN_NOTE})",
            (item,)).fetchall():
        if not lane_post_merge(note):
            connection.execute("UPDATE note SET resolved_at = ? WHERE id = ?", (stamp, note["id"]))
    cleared: list[int] = []
    for other in connection.execute(
            "SELECT id, fields FROM item WHERE status != 'done' AND id != ? AND json_valid(fields) "
            f"AND json_type(fields, '$.blocked_by') = 'array' AND {WAITS_READ} "
            "AND EXISTS (SELECT 1 FROM json_each(fields, '$.blocked_by') WHERE value = ? AND type = 'integer') ORDER BY id",
            (item, item)).fetchall():
        try:
            fields = json.loads(other["fields"])
        except (TypeError, ValueError, RecursionError):
            continue  # SQLite reads what Python does not (a 5,000-digit number): left for its repair (sd:15138)
        waits, kept = _id_list(fields, "blocked_by"), _id_list(fields, CLEARED_WAITS)
        if waits is None or kept is None:
            continue
        fields["blocked_by"] = [named for named in waits if named != item]
        if not fields["blocked_by"]:
            del fields["blocked_by"]
        fields[CLEARED_WAITS] = sorted({*kept, item})
        connection.execute("UPDATE item SET fields = ?, updated_at = ? WHERE id = ?",
                           (json.dumps(fields, sort_keys=True), stamp, other["id"]))
        cleared.append(other["id"])
    return f"Cleared from the waits of {', '.join(f'sd:{other}' for other in cleared)}" if cleared else ""


def _id_list(fields: dict, key: str) -> list[int] | None:
    """The item ids `fields[key]` lists, `[]` when absent; None when it is no list of item ids, which a build
    reads as a wait (`workflow.item_blocked_by`), so nothing rewrites it (review of sd:13586)."""
    value = fields.get(key, [])
    if isinstance(value, list) and all(type(named) is int and 0 < named <= 2**63 - 1 for named in value):
        return value
    return None


def cleared_waits(row) -> list[int]:
    """The done ids an item row's `fields.cleared_waits` lists; `[]` when its fields or the key do not read."""
    try:
        fields = json.loads(row["fields"] or "{}")
    except (TypeError, ValueError, RecursionError):
        return []
    return (_id_list(fields, CLEARED_WAITS) or []) if isinstance(fields, dict) else []


def restore_waits(connection: sqlite3.Connection, item: int, stamp: str) -> str:
    """Put back each wait a done move cleared that holds again now `item` is reopened; a comment line, "" for
    none (review of sd:13586).

    Each open item whose `fields.cleared_waits` names `item` waits on it again;
    a done one keeps the entry, and its own reopen restores it. `item`'s own
    cleared waits on items no longer done go back to its `blocked_by`; those
    on items still done stay until they reopen. Fields or waits that do not
    read are skipped, and said nowhere.
    """
    restored: list[int] = []
    for other in connection.execute(
            "SELECT id FROM item WHERE status != 'done' AND id != ? AND json_valid(fields) "
            "AND json_type(fields, '$.cleared_waits') = 'array' "
            "AND EXISTS (SELECT 1 FROM json_each(fields, '$.cleared_waits') WHERE value = ? AND type = 'integer') "
            "ORDER BY id", (item, item)).fetchall():
        if _wait_again(connection, other["id"], {item}, stamp):
            restored.append(other["id"])
    own = connection.execute(
        "SELECT cleared.value FROM item AS me, json_each(CASE WHEN json_valid(me.fields) "
        "AND json_type(me.fields, '$.cleared_waits') = 'array' THEN me.fields END, '$.cleared_waits') AS cleared "
        "JOIN item AS named ON named.id = cleared.value AND cleared.type = 'integer' "
        "WHERE me.id = ? AND named.status != 'done'", (item,)).fetchall()
    back = sorted({row[0] for row in own})
    # One an open item now waits back through stays out: `reopen_waits` would drop it at once (sd:15138).
    closing = [other for other in back if _closes_cycle(connection, item, other)]
    back = [other for other in back if other not in closing]
    if (back or closing) and not _wait_again(connection, item, set(back), stamp, dropped=set(closing)):
        back = closing = []
    said = []
    if restored:
        said.append(f"{', '.join(f'sd:{other}' for other in restored)} waits on it again")
    if back:
        said.append(f"Waits on {', '.join(f'sd:{other}' for other in back)} again")
    if closing:
        said.append(f"No wait on {', '.join(f'sd:{other}' for other in closing)} again: each waits on it")
    return "; ".join(said)


def _closes_cycle(connection: sqlite3.Connection, item: int, other: int) -> bool:
    """Whether `item` waiting on `other` would close a cycle among open items (`workflow._refuse_cycle`)."""
    from .workflow import WorkflowError, _refuse_cycle

    try:
        _refuse_cycle(connection, item, [other])
    except WorkflowError:
        return True
    return False


def _wait_again(connection: sqlite3.Connection, waiting: int, named: set[int], stamp: str,
                dropped: frozenset[int] | set[int] = frozenset()) -> bool:
    """Move `named` from `waiting`'s `fields.cleared_waits` back to its `blocked_by`, and drop `dropped` from
    it; False when its fields or waits do not read, which leaves them as they are."""
    row = connection.execute("SELECT fields FROM item WHERE id = ?", (waiting,)).fetchone()
    try:
        fields = json.loads(row["fields"] or "{}")
    except (TypeError, ValueError, RecursionError):
        return False
    if not isinstance(fields, dict):
        return False
    waits, cleared = _id_list(fields, "blocked_by"), _id_list(fields, CLEARED_WAITS)
    if waits is None or cleared is None:
        return False
    if waits or named:
        fields["blocked_by"] = sorted({*waits, *named})
    left = sorted(set(cleared) - named - dropped)
    if left:
        fields[CLEARED_WAITS] = left
    else:
        fields.pop(CLEARED_WAITS, None)
    connection.execute("UPDATE item SET fields = ?, updated_at = ? WHERE id = ?",
                       (json.dumps(fields, sort_keys=True), stamp, waiting))
    return True
