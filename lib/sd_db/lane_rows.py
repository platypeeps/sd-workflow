"""The lane's entry rows in the hub's `state` table, one checkpoint row per change (`sd_lane`).

Split from `workflow` at its line ceiling (sd:14319); `workflow` imports these back, so a hotfix
mark's edit reads and writes the lane as `sd_lane` does.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

#: The lane's entry keys, `sd_lane.KEY_PREFIX`: `lane:v1:<repository>:<entry id>`, one checkpoint row per change.
LANE_PREFIX = "lane:v1:"
#: The state of a lane entry whose merge waits on its pull request, and the refusals that say so: an approval, or a
#: check still running (sd:15119). A failed check, or one that never reported, is a failure.
WAITS_ON_PR = "waits on PR"
PR_WAIT_CODES = ("approval_required", "ci_pending")


def waits_on_pr(entry: dict[str, Any]) -> bool:
    """Whether `entry` stopped at the merge on what its pull request waits for, not on a failure (sd:15119)."""
    return (entry.get("status"), entry.get("step")) == ("failed", "merge") and entry.get("code") in PR_WAIT_CODES


def merge_head(entry: dict[str, Any]) -> str | None:
    """The pull request's head, which a retry of `entry` merges when it stopped at the merge step (sd:15119); None for
    an entry that stopped elsewhere or kept no full head, whose retry starts from `expected_head`."""
    head = entry.get("head")
    if entry.get("step") != "merge" or entry.get("status") not in ("failed", "cancelled") \
            or not isinstance(head, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", head):
        return None
    return head


def lane_stored(connection: sqlite3.Connection, repository: str, item: int | None = None) -> list[dict[str, Any]]:
    """The latest row of each of `repository`'s lane entry keys, in queue order (`sd_lane.stored`).

    An ended entry's `body`, its pull-request text, stays in the database unless `item` names its item: every
    enqueue read the whole history's under the write lock, 11 MB of it, 0.1 MB live (sd:14319). A row that is
    not JSON comes back whole, so `json.loads` refuses it as before. `lane_store` keeps a left-out body."""
    prefix = f"{LANE_PREFIX}{repository}:"
    rows = connection.execute(
        "SELECT CASE WHEN NOT json_valid(body) OR json_extract(body, '$.status') IN ('pending', 'running', "
        "'tripped') OR json_extract(body, '$.item') = ? THEN body ELSE json_remove(body, '$.body') END AS body "
        "FROM state WHERE id IN (SELECT MAX(id) FROM state WHERE kind = 'checkpoint' AND key >= ? AND key < ? "
        "GROUP BY key)", (item, prefix, prefix[:-1] + ";")).fetchall()
    return sorted((json.loads(row["body"]) for row in rows), key=lambda row: (row.get("position") or 0, row["id"]))


def lane_store(connection: sqlite3.Connection, repository: str, entry: dict[str, Any]) -> None:
    """A new row of a lane entry under its key (`sd_lane.store`); one with no `body` keeps its key's latest text,
    which `lane_stored` left out of an ended entry (sd:14319)."""
    from .writes import now  # noqa: PLC0415

    key = f"{LANE_PREFIX}{repository}:{entry['id']}"
    if "body" not in entry:
        kept = connection.execute(
            "SELECT CASE WHEN json_valid(body) AND json_type(body, '$.body') = 'text' "
            "THEN json_extract(body, '$.body') END AS body FROM state WHERE kind = 'checkpoint' AND key = ? "
            "ORDER BY id DESC LIMIT 1", (key,)).fetchone()
        if kept is not None and kept["body"] is not None:
            entry = {**entry, "body": kept["body"]}
    connection.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                       (key, now(), json.dumps(entry, sort_keys=True)))


def lane_enqueue_order(connection: sqlite3.Connection, repository: str) -> dict[str, int]:
    """Each lane entry id's first row id: the order the hub took the entries in (`sd_lane.enqueue_order`)."""
    prefix = f"{LANE_PREFIX}{repository}:"
    return {row["key"][len(prefix):]: row["first"] for row in connection.execute(
        "SELECT key, MIN(id) AS first FROM state WHERE kind = 'checkpoint' AND key >= ? AND key < ? GROUP BY key",
        (prefix, prefix[:-1] + ";")).fetchall()}


#: The connection `lane_read_once` holds, and what each lane scan over it returned.
_LANE_ONCE: ContextVar[tuple[sqlite3.Connection, dict[str, Any]] | None] = ContextVar("lane_read_once", default=None)


@contextmanager
def lane_read_once(connection: sqlite3.Connection) -> Iterator[None]:
    """Inside, each scan of the lane's rows over `connection` runs once and every later one takes its answer
    (sd:15990): one Today document read all of them 14 times, half of its time. For one document that writes nothing;
    the answers go when the block ends, and a thread it starts reads for itself."""
    token = _LANE_ONCE.set((connection, {}))
    try:
        yield
    finally:
        _LANE_ONCE.reset(token)


def lane_scan(connection: sqlite3.Connection, name: str, read: Callable[[], Any]) -> Any:
    """What `read` returns, or inside `lane_read_once` what the first `name` scan did. Shared: a reader copies the
    entry it changes."""
    held = _LANE_ONCE.get()
    if held is None or held[0] is not connection:
        return read()
    if name not in held[1]:
        held[1][name] = read()
    return held[1][name]


@dataclass(frozen=True)
class LaneRow:
    """A lane entry's key, its first row's id and time (when the hub took it), its newest row's time, and that row's
    body: None for one that is not a JSON object."""

    key: str
    first: int
    queued_at: str
    timestamp: str
    entry: dict[str, Any] | None


def lane_rows(connection: sqlite3.Connection) -> list[LaneRow]:
    """Every lane entry, every repository's, by key."""
    def read() -> list[LaneRow]:
        found = []
        for row in connection.execute(
                "SELECT state.key, state.timestamp, state.body, keys.first, queued.timestamp AS queued_at FROM state "
                "JOIN (SELECT key, MIN(id) AS first, MAX(id) AS last FROM state WHERE kind = 'checkpoint' "
                "AND key >= ? AND key < ? GROUP BY key) AS keys ON state.id = keys.last "
                "JOIN state AS queued ON queued.id = keys.first", (LANE_PREFIX, LANE_PREFIX[:-1] + ";")):
            try:
                entry = json.loads(row["body"])
            except (TypeError, ValueError):
                entry = None
            found.append(LaneRow(row["key"], row["first"], row["queued_at"], row["timestamp"],
                                 entry if isinstance(entry, dict) else None))
        return found

    return lane_scan(connection, "rows", read)
