"""Explicit cancellation, its receipt, and tracker freshness.

    Local task progress never requires a tracker call, and cached issue state
    authorizes no write here. The `work` kind, whose artifact links and
    verified deliveries lived here, left in sd:11977.
"""

from __future__ import annotations

import json
import re
import sqlite3
import subprocess
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

from . import paths
from .database import transaction
from .reads import KEPT_FOLLOWUPS
from .shadow_sync import read_watermark
from .workflow import WorkflowError, _checked_state, _text, done_resolves, item_state
from .writes import _transition, resolve_note, set_item_fields
from .writes import now as current_time


def _active(connection: sqlite3.Connection, row: dict) -> str:
    active = connection.execute(
        "SELECT id FROM build WHERE item = ? AND status IN ('queued', 'running', 'ending') LIMIT 1",
        (row["id"],),
    ).fetchone()
    return f"item {row['id']} has queued, running or ending build {active['id']}" if active else ""


def _is_piece(row: dict) -> bool:
    return row["kind"] == "idea" and row["piece"] is not None


def _cancel_guard(connection: sqlite3.Connection, row: dict) -> str:
    """`sd work cancel`'s guard: a writing piece (sd:11392)."""
    if _is_piece(row):
        return _active(connection, row)
    return "cancel is for writing pieces; tasks and followups use sd task cancel"


#: The task kinds `task_guard` admits (sd:1005).
CANCELLABLE_TASK_KINDS = ("task", "followup")


def task_guard(connection: sqlite3.Connection, row: dict) -> str:
    """The guard a task or followup cancel passes to `cancel_work` (sd:1005).

    A recurring task is refused: `change_status` spawns its next occurrence
    on `done` and a cancel does not, so a cancel would end the series
    silently. Clear the recurrence first, or complete it.
    """
    if row["kind"] not in CANCELLABLE_TASK_KINDS:
        return "this operation is for task and followup items; writing pieces use sd work cancel"
    if row["recurrence"] is not None:
        return "a recurring task cannot be cancelled; clear its recurrence first, or complete it"
    return _active(connection, row)


def _work(connection: sqlite3.Connection, item: int, expected_revision: str | None, guard) -> dict:
    state = _checked_state(connection, item, expected_revision)
    reason = guard(connection, state["item"])
    if reason:
        raise WorkflowError(reason)
    return state


#: The `item.source` of a row a `prd.md` folder landed: `docs/work`, and
#: `register` (`sources/register.py`). Every row either wrote was `work` until
#: migration 056 (sd:11977).
FOLDER_SOURCES = ('docs/work', 'register')


def _relative(path: str) -> str:
    value = _text(path, "path")
    parsed = PurePosixPath(value)
    if parsed.is_absolute() or ".." in parsed.parts or str(parsed) in (".", "") or "\\" in value:
        raise WorkflowError("artifact path must be relative to its registered repository without '..'")
    return parsed.as_posix()


def item_for_artifact(connection: sqlite3.Connection, repo: str, path: str) -> sqlite3.Row | None:
    """Resolve exact current links first, retaining original import identity.

    A folder's row is one its source landed (`FOLDER_SOURCES`), whatever its
    kind: the `work` rows these were became `task` rows in migration 056
    (sd:11977), and ruling #40102 keeps this reader keyed on the source.

    An archive move with the same slug may still be found through its original
    identity. A renamed artifact is linked explicitly by item ID. Titles are
    not identities and are never compared.
    """
    path = _relative(path)
    # Every stored form of the repository: the key, and the absolute form a
    # row written before migration 014 holds (sd:1439).
    probe = paths.keys(repo)
    marks = paths.placeholders(probe)
    rows = list(connection.execute(
        f"SELECT * FROM item WHERE source IN {FOLDER_SOURCES} AND repo IN ({marks}) AND path = ? ORDER BY id",
        (*probe, path),
    ))
    if len(rows) > 1:
        raise WorkflowError(f"artifact {path!r} is linked to multiple items; resolve the ambiguity by item ID")
    if rows:
        return rows[0]
    parts = PurePosixPath(path).parts
    if len(parts) < 4 or parts[:2] != ("docs", "work") or parts[-1] != "prd.md":
        return None
    identities = tuple(f"{key}::docs/work/{parts[-2]}/prd.md" for key in probe)
    rows = list(connection.execute(
        f"SELECT * FROM item WHERE repo IN ({marks}) AND source = 'docs/work' "
        f"AND external_id IN ({marks}) ORDER BY id", (*probe, *identities),
    ))
    if len(rows) > 1:
        raise WorkflowError(f"artifact {path!r} has ambiguous original identity")
    if not rows:
        return None
    # An explicit relink is authoritative. The legacy key must not make the
    # retired old location look like a second current copy of the item.
    fields = _fields(rows[0]["fields"])
    if fields.get("artifact_link") and rows[0]["path"] != path:
        return None
    return rows[0]


#: An integer literal of more digits reads as unset (None) in a display read: int() refuses one past 4,300 digits
#: with ValueError, and json.dumps refuses to write one back (pack sd:7329).
INT_DIGITS = 4000


def small_int(digits: str) -> int | None:
    """`parse_int` for a read that shows the value: the int, or None past `INT_DIGITS` digits."""
    return int(digits) if len(digits) <= INT_DIGITS else None


def _fields(raw: str | None, *, readable: bool = False) -> dict:
    """The stored JSON object. A write path keeps the default, so a number is never rewritten as null;
    a display read passes `readable` and gets None for an integer past `INT_DIGITS` digits."""
    if raw is None:
        return {}
    try:
        value = json.loads(raw, parse_int=small_int if readable else None)
    except (TypeError, ValueError):
        raise WorkflowError("item metadata is malformed; repair it before changing progress") from None
    if not isinstance(value, dict):
        raise WorkflowError("item metadata must be an object")
    return value


def _moment(value: str | None) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo is not None else None


def completion_record(row) -> dict | None:
    """A valid local receipt, bound to this completed item and repository.

    This checks the persisted evidence shape, not a second live delivery.
    Only cancel_work creates one now: a task or followup, or a writing piece
    (sd:11392), and a task may have no repository (sd:1005). A `delivered`
    receipt is the retired `work` kind's (sd:11977): migration 056 made those
    rows tasks, and a task with a repository still reads one, so a delivered
    folder raises no `unmarked` finding in `sd-status`. The receipt's
    repository is compared in the row's keyed form, so a receipt written
    before migration 014 still binds; the stored receipt is returned unchanged.
    """
    try:
        value = _fields(row["fields"]).get("completion")
        cancelled = isinstance(value, dict) and value.get("outcome") == "cancelled"
        if (not isinstance(value, dict) or row["status"] != "done"
                or not (row["kind"] in CANCELLABLE_TASK_KINDS or _is_piece(row))):
            return None
        if (type(value.get("item")) is not int or value["item"] != row["id"]
                or not paths.same_key(value.get("repo"), row["repo"])):
            return None
        if (not row["repo"] and not cancelled) or _moment(value.get("at")) is None or not isinstance(value.get("who"), str) or not value["who"].strip():
            return None
        if cancelled:
            return value if isinstance(value.get("reason"), str) and value["reason"].strip() and row["shipped_at"] is None else None
        if value.get("outcome") != "delivered" or row["kind"] != "task":
            return None
        if any(not isinstance(value.get(key), str) or re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", value[key]) is None
               for key in ("commit", "verified_tip")):
            return None
        if not isinstance(value.get("verified_ref"), str) or not value["verified_ref"]:
            return None
        return value if _moment(value.get("shipped_at")) is not None and row["shipped_at"] == value["shipped_at"] else None
    except (KeyError, IndexError, WorkflowError):
        return None


def cancel_work(
    connection: sqlite3.Connection, item: int, *, reason: str, who: str,
    expected_revision: str | None = None, guard=_cancel_guard,
) -> dict:
    """Explicitly cancel an item without pretending it shipped.

    The caller names the guard (sd:1005): the cancel guard, the default, for
    `sd work cancel` on a writing piece; `task_guard` for a task or followup. The receipt and the `done` transition are the same for both.
    A writing piece (sd:11392) is also parked, so piece lists drop it; its
    stage, files and review Docs stay as they were. Only a row-owned piece
    cancels: a file-owned or retiring source refuses before any write.
    """
    who = _text(who, "who")
    reason = _text(reason, "reason")
    with transaction(connection):
        state = _work(connection, item, expected_revision, guard)
        row = state["item"]
        if _is_piece(row):
            from .publication import assert_mutable
            from .writing import pieces_owner
            assert_mutable(connection, item)
            # A file-owned source keeps stage and parked identity in its files, and a cutover's import moves
            # the row back to the file's stage: only a row-owned piece can close by its row (sd:11392).
            if pieces_owner(connection, row["repo"]) != "row":
                raise WorkflowError("this piece's files own its state; complete the writing cutover first, "
                                    "or close it in its files")
        fields = _fields(row["fields"])
        previous = completion_record(row) or {}
        if row["status"] == "done":
            if isinstance(previous, dict) and previous.get("outcome") == "cancelled":
                return state
            raise WorkflowError(f"completed {row['kind']} cannot be reclassified as cancelled")
        fields["completion"] = {
            "outcome": "cancelled", "item": item, "repo": row["repo"],
            "at": current_time(), "who": who, "reason": reason,
        }
        # A cancel is the operator's answer to the item's open questions: no
        # one will do it, so none waits in Decisions (sd:7992). A delivery
        # answers none (`change_status`, pack sd:6329).
        asked = [note["id"] for note in state["notes"] if note["kind"] == "question" and not note["resolved_at"]]
        # sd:11086: a cancel settles the machine's followups as a done move does (`done_resolves`);
        # a person's and the lane's `Post-merge: ` stay open, kept for Today (sd:9869).
        followups = [note for note in state["notes"] if note["kind"] == "followup" and not note["resolved_at"]]
        owed = [note["id"] for note in followups if done_resolves(note)]
        kept = [note["id"] for note in followups if not done_resolves(note)]
        if kept:
            fields[KEPT_FOLLOWUPS] = kept
        parked = {"parked_at": row["parked_at"] or current_time()} if _is_piece(row) else {}
        set_item_fields(connection, item, fields=fields, **parked)
        for note in asked + owed:
            resolve_note(connection, note)
        closed = (f"; resolved open question{'s' if len(asked) > 1 else ''} " + ", ".join(map(str, asked))
                  if asked else "")
        if owed:
            closed += f"; resolved open note{'s' if len(owed) > 1 else ''} " + ", ".join(map(str, owed))
        if kept:
            closed += "; kept open notes " + ", ".join(map(str, kept))
        _transition(connection, item, "done", who=who, reason=f"cancelled: {reason}{closed}")
        return item_state(connection, item)


def _git(root: Path, *args: str, input: str | None = None) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(root), *args], input=input, capture_output=True,
            text=True, timeout=30, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise WorkflowError(f"could not verify delivery with git: {error}") from None
    if result.returncode:
        detail = (result.stderr or result.stdout).strip().splitlines()
        raise WorkflowError(f"delivery verification failed: {detail[0] if detail else 'git returned no answer'}")
    return result.stdout.strip()


def waived_suffix(waived: list[dict]) -> str:
    """What a delivery's `status_change` reason adds for its waived criteria, or ""."""
    if not waived:
        return ""
    decisions = ", ".join(f"decision #{number}" for number in dict.fromkeys(row["decision"] for row in waived))
    return f"; waived: {len(waived)} criteria ({decisions})"


def tracker_freshness(
    connection: sqlite3.Connection, tracker: str = "github", *,
    now: datetime | None = None, max_age_seconds: int = 86400,
) -> dict:
    """Describe collector health; old unchanged shadow rows can still be current."""
    moment = now or datetime.now(UTC)
    if moment.tzinfo is None or type(max_age_seconds) is not int or max_age_seconds < 0:
        raise WorkflowError("freshness needs an aware time and nonnegative maximum age")
    success = read_watermark(connection, tracker)
    # A custom `JIRA_JQL` run succeeds without moving the cursor (pack sd:5376),
    # so its heartbeat counts too. CASE, because `json_type` raises on malformed JSON.
    unwindowed = connection.execute(
        "SELECT timestamp FROM state WHERE kind = 'heartbeat' AND key = ? AND CASE WHEN json_valid(body) "
        "THEN json_type(body, '$.ok') = 'true' AND json_type(body, '$.windowed') = 'false' ELSE 0 END "
        "ORDER BY timestamp DESC, id DESC LIMIT 1", (f"tracker-sync:{tracker}",),
    ).fetchone()
    ran = _moment(unwindowed["timestamp"]) if unwindowed else None
    parsed = _moment(success)
    if ran is not None and (parsed is None or ran > parsed):
        success, parsed = unwindowed["timestamp"], ran
    age = max(0, int((moment - parsed).total_seconds())) if parsed else None
    state = "never" if parsed is None else "fresh" if age <= max_age_seconds else "stale"
    latest = connection.execute(
        "SELECT timestamp, body FROM state WHERE kind = 'heartbeat' AND key = ? "
        "ORDER BY timestamp DESC, id DESC LIMIT 1", (f"tracker-sync:{tracker}",),
    ).fetchone()
    reason = ""
    attempted = None
    if latest:
        attempted = latest["timestamp"]
        attempt_time = _moment(attempted)
        try:
            body = json.loads(latest["body"] or "{}")
        except (TypeError, ValueError):
            body = {}
        if isinstance(body, dict) and body.get("ok") is False and (
            parsed is None or attempt_time is not None and attempt_time >= parsed
        ):
            state = "degraded"
            reason = body.get("reason") or "Latest tracker refresh failed"
    return {"tracker": tracker, "state": state, "last_success_at": success,
            "last_attempt_at": attempted, "age_seconds": age,
            "max_age_seconds": max_age_seconds, "reason": reason}


def tracker_items(
    connection: sqlite3.Connection, *, tracker: str = "github",
    repo: str | None = None, state: str | None = "open",
) -> list[dict]:
    """Cached external context, never a source of local task status.

    Complete contribution observations retain match reasons and attention.
    Older shadow-only entries still have no inferred match reason.
    """
    predicates = ["tracker = ?"]
    values = [tracker]
    if repo is not None:
        predicates.append("repo = ?")
        values.append(repo)
    if state is not None:
        predicates.append("LOWER(state) = LOWER(?)")
        values.append(state)
    rows = connection.execute(
        f"SELECT * FROM shadow WHERE {' AND '.join(predicates)} ORDER BY last_seen DESC, id ASC", values,
    )
    from .contributions import ISSUE, projection, snapshot

    attention = {value["url"]: value for value in projection(connection, repo=repo) if value["url"]}
    result = []
    for row in rows:
        value = {**dict(row), "why": []}
        if tracker == "github" and row["url"] in attention:
            contribution = attention[row["url"]]
            # An issue's observation lives under `issue:`; `_key` refuses it as `github:`.
            prefix = "issue:" if ISSUE.fullmatch(row["url"]) else "github:"
            observed = snapshot(connection, prefix + row["url"])["observation"] or {}
            value.update(why=observed.get("why", []), needs_you=contribution["needs_you"],
                         attention=contribution["reasons"], contribution_lane=contribution["lane"])
        result.append(value)
    return result
