"""The read queries the two faces share.

Requirement 5 gives the dashboard five screens and requirement 6 gives the
terminal `sd today`, `sd usage` and `sd exec-log`. Criterion 4 is the reason
this module exists rather than a query inside each face: "`sd today` and the
Today screen render from the same library query; a test asserts they list the
same item ids in the same order". A query written twice is two orders, and the
second one is discovered by the operator and not by a test.

Nothing here writes. Every function takes an open connection -- the caller
decides whether it was opened `write=False` -- and returns `sqlite3.Row`s or
plain dataclasses of them, never HTML and never a formatted string: the
formatting is the face's, the rows and their *order* are the library's.

The clock is a parameter. `now` defaults to the wall clock, and every test
passes its own so that a Today built at 23:59:59 is the same Today the
assertion was written against.
"""

from __future__ import annotations

import json
import re
import sqlite3
import subprocess
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping

from . import paths
from .errors import SdDbError
from .recurrence import MAX_LEAD_DAYS

__all__ = [
    "AgeBucket",
    "Number",
    "ScorecardRow",
    "age_bounds",
    "age_bucket",
    "age_histogram",
    "age_series",
    "build_counts",
    "build_ledger",
    "backlog_items",
    "brief_items",
    "brief_notes",
    "capture_items",
    "cost_by_bill",
    "day_timeline",
    "item_builds",
    "item_by_id",
    "item_notes",
    "item_shadow",
    "OverBudget",
    "on_branch",
    "open_followups",
    "opens_on_clause",
    "ready_to_send",
    "revisions",
    "runner_board",
    "scheduled_clause",
    "scorecard",
    "status_changes",
    "today_items",
    "weekly_numbers",
]

#: The note kinds a brief carries. Requirement 7: "decisions, proposals,
#: comments and executions never inject; they are read on the item screen or
#: by `sd note list <item>`". The schema knows seven kinds; two of them inject.
BRIEF_KINDS = ("action", "question")

class _NoRepo:
    """The selector for "belongs to no repository", as a value and not a word.

    An empty `repo` already means "every repository", so the unscoped rows -- a
    personal to-do, a followup, an idea that is not an article -- had no way to
    be asked for on their own. A magic string would have been the obvious
    sentinel and is the wrong one: `upsert_repo` validates nothing and
    `repo.path` carries no CHECK, so any string this module reserved could also
    be registered as a repository, and the filter would then answer two
    different questions with one value. An object compares by identity, so
    nothing a caller can store is ever equal to it.
    """

    __slots__ = ()

    def __repr__(self) -> str:
        return "NO_REPO"


#: Asking `backlog_items` for the items that belong to no repository.
NO_REPO = _NoRepo()

#: The spelling a URL, a form or a CLI flag uses for `NO_REPO`, since a query
#: string carries text and not objects. A caller translates once, at the edge;
#: this is the only place the word is written down.
NO_REPO_TOKEN = "none"

#: The lanes of the runner board, in the order requirement 5 names them.
BOARD_LANES = ("queued", "running", "blocked", "done")

#: The status words a board column exists for, in the order requirement 5
#: names them. The Backlog board renders these and no other.
BOARD_COLUMNS = ("planning", "ready", "in_progress", "ready_to_send", "blocked", "done")

#: Days in a status, bucketed. The last bucket is open-ended.
AGE_EDGES = (1, 3, 7, 14, 30, 45)


# -- delivery receipts: the one rule every reader and writer on the close and lane path uses (sd:13776) --------

#: The session `sd-ship` writes its delivery receipts from.
RECEIPT_SESSION = "sd-ship"
#: A move to `done` whose reason leads with the delivery sentence: `transition` writes `<from> -> done by <who>:
#: <reason>`, and every delivering writer leads the reason with `delivered at <sha>`. Text that names a commit later
#: in the reason, such as `duplicate, never delivered at <sha>`, is no receipt (sd:14472).
_DONE_DELIVERED_AT = re.compile(r"[a-z_]+ -> done by [^:\n]*: delivered at ([0-9a-f]{40,64})\b")


def done_delivered_at(body: str) -> str:
    """The commit a status note's move to `done` delivers, `""` for none."""
    found = _DONE_DELIVERED_AT.match(body or "")
    return found.group(1) if found else ""


def again_receipt(commit: str, ref: str, item: int, waived: str = "") -> str:
    """`sd-ship`'s comment, from `RECEIPT_SESSION`, on a done item's next delivery; `waived`: its waivers (sd:14522)."""
    return f"Delivered again at {commit} on {ref}: sd:{item} was already done{waived}"


#: `again_receipt`'s line, its commit and item read back, with or without `waived_suffix`'s text.
_AGAIN = re.compile(r"Delivered again at ([0-9a-f]{40,64}) on \S+: sd:([1-9][0-9]*) was already done"
                    r"(?:; waived: [1-9][0-9]* criteria \(decision #[1-9][0-9]*(?:, decision #[1-9][0-9]*)*\))?")


def _field(note: Any, name: str) -> Any:
    """A note row's or mapping's `name`, None where it has none (a query that read no session)."""
    try:
        return note[name]
    except (KeyError, IndexError):
        return None


def deliveries(notes: Iterable[Any]) -> list[str]:
    """The commits an item's deliveries name, newest first; `notes` are one item's, oldest first (sd:13776).

    Its latest move to `done` delivers when its reason leads with the sentence (`done_delivered_at`); each
    `again_receipt` sd-ship wrote since then delivers too, a second merge of a done item. Older ones, before that
    move, are history a later close replaced. `[]` when the latest move to done names no commit, or none was made.
    Every reader on the close and lane path asks this one list, so none reads one delivery for the latest.
    """
    later: list[str] = []
    for note in reversed(list(notes)):
        kind, body = _field(note, "kind"), str(_field(note, "body") or "")
        if kind == "comment" and _field(note, "session") == RECEIPT_SESSION and (found := _AGAIN.fullmatch(body)):
            later.append(found.group(1))
        elif kind == "status_change" and body.partition(" by ")[0].endswith(" -> done"):
            commit = done_delivered_at(body)
            return [*later, commit] if commit else []
    return []


def is_again_receipt(kind: str, body: str, session: str | None, commit: str, item: int) -> bool:
    """Whether a note is `sd-ship`'s own `again_receipt` for `commit` and `item`, on any ref: the exact line from
    `RECEIPT_SESSION`. A copy from another session, or text that only starts like it, is not."""
    if kind != "comment" or session != RECEIPT_SESSION:
        return False
    found = _AGAIN.fullmatch(body or "")
    return found is not None and found.groups() == (commit, str(item))


def _now(now: str | None) -> str:
    return now if now is not None else datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _day(stamp: str) -> str:
    return stamp[:10]


def _parse(stamp: str | None) -> datetime | None:
    """A stored timestamp, or None. Stored stamps are ISO 8601 in UTC."""
    if not stamp:
        return None
    text = stamp.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        try:
            parsed = datetime.fromisoformat(text[:10])
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _days_between(earlier: str | None, later: str) -> int | None:
    start, end = _parse(earlier), _parse(later)
    if start is None or end is None:
        return None
    return max(0, (end - start).days)


# --------------------------------------------------------------------------
# Today
# --------------------------------------------------------------------------

#: Every Today query joins this: the timestamp the item entered its current
#: status, which is the newest `status_change` note or, for a row that has
#: never moved, the row's own creation. Requirement 5 wants "days-since-ready"
#: and requirement 5's age histogram wants "days in their current status";
#: both are this column against the clock.
#: SQL true for a status note that is a move: a new reason on a blocked item is none (sd:13971).
MOVED = "note.body NOT GLOB 'blocked -> blocked by *'"
_STATUS_SINCE = f"""COALESCE((SELECT MAX(note.timestamp) FROM note WHERE note.item = item.id
    AND note.kind = 'status_change' AND {MOVED}), item.created_at)"""


#: The idea kinds (pack sd:6743): they show in the Writing and Vault views, never in a work count.
IDEA_KINDS = ("idea",)
#: SQL true for a row of a work kind: every kind but `IDEA_KINDS`.
WORK_KIND = f"item.kind NOT IN ({', '.join(repr(kind) for kind in IDEA_KINDS)})"
#: The field that moves a learning row to a Documents view (pack sd:6262): `books` or `videos`.
#: `records.move_documents` sets it and `records.return_documents` takes it off; the row keeps its id and notes.
DOCUMENT_TYPE = "document-type"
#: SQL true for a row in no Documents view: `document_view` is None. `CASE` reads the field only from JSON that
#: parses: one bad row's fields must not fail every list.
NOT_A_DOCUMENT = (f"(CASE WHEN json_valid(item.fields) THEN json_type(item.fields, '$.\"{DOCUMENT_TYPE}\"') IS NOT 'text'"
                  f" OR json_extract(item.fields, '$.\"{DOCUMENT_TYPE}\"') = '' ELSE 1 END)")


def document_view(fields: Any) -> str | None:
    """The Documents view a row's fields name, or None: the rule `NOT_A_DOCUMENT` is in SQL."""
    held = fields.get(DOCUMENT_TYPE) if isinstance(fields, dict) else None
    return held if isinstance(held, str) and held else None


def _unparked_clause(connection: sqlite3.Connection, *, parked: bool = False, documents: bool = False) -> str:
    """The rows the active lists show: not parked, and in no Documents view.

    A parked row is one whose status is `parked` (sd:11275), or a done one the
    park flag hid and that keeps its park closed (`_CLOSED_PARK`). `parked` selects the
    other side: the parked items, never a writing piece, which revives through its
    own workflow (sd:3012).

    A row moved to a Documents view (`NOT_A_DOCUMENT`, pack sd:6262) shows only
    there: it leaves Tasks, its Parked view, Today and their counts.
    `documents=True` keeps it, for a read that is not a list of work, such as
    the open questions Decide shows.
    """
    shown = "1" if documents else NOT_A_DOCUMENT
    if parked:
        return f"(item.status = 'parked' AND item.piece IS NULL AND {shown})"
    return f"(item.status != 'parked' AND NOT {_CLOSED_PARK} AND {shown})"


#: SQL: a done row the old `parked_at` flag hid from the active lists and that stays done now: one closed from a
#: park (`writes.closed_park`), a piece set aside (`writing.PIECE_PARK`) or cancelled (`writing.piece_parked`)
#: (lead review round 5 of build/sd-3003).
#: `IS`, not `=`: a NULL would make the whole test NULL, and `NOT` NULL drops every done row.
_CLOSED_PARK = ("(item.status = 'done' AND CASE WHEN json_valid(item.fields) THEN "
                "json_type(item.fields, '$.park') IS 'object' OR json_type(item.fields, '$.piece_park') IS NOT NULL "
                "OR (item.piece IS NOT NULL AND json_extract(item.fields, '$.completion.outcome') IS 'cancelled') "
                "ELSE 0 END)")


def opens_on_clause(connection: sqlite3.Connection) -> str:
    """SQL for the day an open recurring row shows: `due - recurrence_lead` days (pack sd:5648).

    The one place a read decides that an occurrence is *scheduled*: open,
    carrying a rule, and opening after today. A completion spawns the next
    occurrence at once; until this day the Tasks list marks it, and Today's
    `work` and `planned` leave it out. NULL lead is 0, so a series with no
    lead opens on its due date.

    NULL is a row that is not a scheduled occurrence: no rule, done, or no
    `due`. A lead `workflow._fields` would refuse (negative, text, past
    `MAX_LEAD_DAYS`), written around it, is NULL too: an unknown lead shows
    the row rather than hiding work. A store before 041 has no lead, and one
    before 012 has no rule, as `_unparked_clause` reads an older store.
    """
    columns = {row[1] for row in connection.execute("PRAGMA table_info(item)")}
    if "recurrence" not in columns:
        return "NULL"
    lead = "item.recurrence_lead" if "recurrence_lead" in columns else "NULL"
    return (f"(CASE WHEN item.recurrence IS NULL OR item.status = 'done' THEN NULL"
            f" WHEN {lead} IS NULL THEN date(item.due)"
            f" WHEN typeof({lead}) = 'integer' AND {lead} BETWEEN 0 AND {MAX_LEAD_DAYS}"
            f" THEN date(item.due, '-' || {lead} || ' days') END)")


def scheduled_clause(connection: sqlite3.Connection, today: str = ":today") -> str:
    """SQL true for a scheduled occurrence: `opens_on_clause` after `today`, a bound name or literal."""
    return f"COALESCE({opens_on_clause(connection)} > {today}, 0)"


def capture_items(connection: sqlite3.Connection) -> list[sqlite3.Row]:
    """All possible note parents, with active unparked items first.

    Stable IDs keep duplicate titles and repositories distinct. Finished and
    parked items remain selectable because adding context must not reopen them.
    """
    rows = connection.execute("""
        SELECT id, title, kind, status, repo
          FROM item
         ORDER BY CASE WHEN status NOT IN ('done', 'parked') THEN 0 ELSE 1 END,
                  updated_at DESC, id DESC
    """)
    return list(rows.fetchall())


_TODAY_SQL = f"""
SELECT item.*,
       {_STATUS_SINCE} AS status_since,
       CASE WHEN item.status = 'ready_to_send' THEN 0 ELSE 1 END AS lane
  FROM item
 WHERE (item.status IN ('ready_to_send', 'in_progress')
    OR (item.due IS NOT NULL AND item.due <= :horizon
        AND item.status NOT IN ('done')))
   AND {{unparked}}
   AND NOT {{scheduled}}
 ORDER BY lane ASC, item.due IS NULL, item.due ASC, status_since ASC, item.id ASC
"""


def today_items(
    connection: sqlite3.Connection, *, now: str | None = None, horizon_days: int = 0
) -> list[sqlite3.Row]:
    """Unparked items due or in progress, finished-unsent first.

    This is criterion 4's query. The Today screen renders it and `sd today`
    prints it; neither may sort it again. The order is three keys deep so it
    is total: the `ready_to_send` lane first, then the soonest due date with
    undated rows last (sd:3501), oldest in its status first after that, and
    the row id as the tie-break, because two rows that entered a status in
    the same second must still come out in one order.

    A scheduled occurrence (`opens_on_clause`) is left out until it opens,
    whatever the horizon: its lead is the operator's own horizon for it.
    """
    stamp = _now(now)
    horizon = (_parse(stamp) + timedelta(days=horizon_days)).strftime("%Y-%m-%d")
    sql = _TODAY_SQL.format(unparked=_unparked_clause(connection), scheduled=scheduled_clause(connection))
    return list(connection.execute(sql, {"horizon": horizon, "today": _day(stamp)}).fetchall())


def days_since_status(row: sqlite3.Row, *, now: str | None = None) -> int | None:
    """Days the row has been in its current status. `status_since` must be on it."""
    keys = row.keys() if hasattr(row, "keys") else ()
    if "status_since" not in keys:
        return None
    return _days_between(row["status_since"], _now(now))


def open_followups(connection: sqlite3.Connection, *, limit: int = 200) -> list[sqlite3.Row]:
    """Unresolved followups on items that are neither done nor parked, oldest first (sd:3505)."""
    return open_notes(connection, "action", limit=limit)


#: An item that is a review batch, filed under `review.REF_SOURCE` and the ref `review:<queue>:<batch>`, whose first
#: comment is `review.HEADER`'s header. Copied, as `review` imports `workflow`, which imports this; a test holds them
#: equal. `IS` and `coalesce` keep a NULL a no (sd:5130). A review-finding item's `review:<slug>` ref, one name with no
#: second colon, is no batch (sd:10755); nor is a lane review's findings item, filed under a `review:` ref with no
#: header (sd:10097): the header tells a batch, not the ref (sd:10981). A header that does not read keeps its
#: "not a review batch" tile on the Review page (sd:5298). `review_batches` asks the same in Python.
REVIEW_BATCH_SOURCE, REVIEW_BATCH_HEADER = "task-ref", "Review batch"
REVIEW_BATCH = (f"(item.source IS '{REVIEW_BATCH_SOURCE}' AND coalesce(item.external_id, '') GLOB 'review:?*:?*'"
                " AND coalesce(item.external_id, '') NOT GLOB 'review:*:*:*'"
                # The first comment's first line, as `review._parse_header` reads it; a newline is appended so a
                # header with no other line still ends in one.
                " AND coalesce((SELECT head.body FROM note AS head WHERE head.item = item.id"
                " AND head.kind = 'comment' ORDER BY head.id LIMIT 1) || char(10), '')"
                f" GLOB '{REVIEW_BATCH_HEADER}[' || char(10, 13) || ']*')")


def review_batches(connection: sqlite3.Connection, items: Iterable[int]) -> set[int]:
    """Which of `items` are review batches, by `REVIEW_BATCH`: the one test, so a page and a count cannot differ."""
    ids = sorted(set(items))
    if not ids:
        return set()
    return {row[0] for row in connection.execute(
        f"SELECT item.id FROM item WHERE item.id IN ({','.join('?' * len(ids))}) AND {REVIEW_BATCH}", ids)}


def approved_pull_urls(connection: sqlite3.Connection) -> set[str]:
    """Lowercased URLs of pull requests the shadow sync stored as approved (sd:12237)."""
    return {str(row[0]).lower() for row in connection.execute(
        "SELECT url FROM shadow WHERE tracker = 'github' AND kind = 'pull' AND review_decision = 'approved'")}


def item_repos_and_moves(connection: sqlite3.Connection, ids: list[int]) -> tuple[list[str], dict[int, Any]]:
    """For `ids`, the comment bodies that mention a repo, then `{id: repo}`: Suggest's consent read (sd:12212)."""
    if not ids:
        return [], {}
    marks = ", ".join("?" for _ in ids)
    moves = [str(row[0] or "") for row in connection.execute(
        f"SELECT body FROM note WHERE item IN ({marks}) AND kind = 'comment' AND body LIKE '%repo%'", ids)]
    return moves, {row[0]: row[1] for row in connection.execute(f"SELECT id, repo FROM item WHERE id IN ({marks})", ids)}


def repo_in(column: str, keep: set[str | None] | None) -> tuple[str, list[Any]]:
    """A SQL condition keeping `keep`'s repositories, None for a NULL `column`, and its parameters."""
    if keep is None:
        return "1", []
    named = sorted(key for key in keep if key is not None)
    found = f"{column} IN ({', '.join('?' for _ in named)})"
    return (f"({found} OR {column} IS NULL)" if None in keep else found), named


#: The `item.fields` key that lists the followups a close left owed (sd:9869); `workflow.change_status` writes it.
KEPT_FOLLOWUPS = "kept_followups"
_KEPT_OPEN = (f"note.id IN (SELECT value FROM json_each(CASE WHEN json_valid(item.fields) THEN item.fields END, "
              f"'$.{KEPT_FOLLOWUPS}'))")


#: SQL: a build's round-cap question on an item that build parked, not one parked by hand (`writes.park_record`'s
#: `hand`). The block that asks parks the item, and only its answer lets Retry go on (pack sd:13655).
# A question on an item a build parked, not a hand: its round-cap question, and every question when the park left
# `blocked`, as a blocked run's park does (sd:14276): the operator's answer is what the item waits on.
_CAP_PARKED = ("(note.kind = 'question' AND item.status = 'parked' "
               "AND CASE WHEN json_valid(item.fields) THEN json_type(item.fields, '$.park') IS 'object' "
               "AND json_type(item.fields, '$.park.hand') IS NULL "
               "AND (note.body LIKE 'Build run %: past the cap of %' "
               "OR json_extract(item.fields, '$.park.from') IS 'blocked') ELSE 0 END)")


def open_notes(connection: sqlite3.Connection, kind: str, *, limit: int | None = 200,
               batches: bool = True, repos: set[str | None] | None = None,
               without: Iterable[int] = ()) -> list[sqlite3.Row]:
    """Unresolved `kind` notes on items that are not parked, oldest first (sd:3501), and the round-cap question
    of an item its build parked, or each question of one a blocked build parked (`_CAP_PARKED`).

    A followup on a done item is not owed, so only an open item's lists,
    unless the delivery that closed it kept it open (sd:9869). A
    question on a done item lists: closing an item answers none of its
    questions (pack sd:6329). A row moved to a Documents view keeps its open
    notes here (pack sd:6262): a question on it still waits on the operator.

    `batches=False` leaves out the notes of review batches, in the query, so
    a batch of hundreds does not fill `limit`: the dashboard's Review page
    labels those questions, one click each (sd:5130). `limit=None` lists
    them all: Decisions finds done items' questions here, and a cap filled by
    older open-item questions hid them (pack sd:6338). `repos` keeps those
    items' notes, as `repo_in` reads it, before `limit`: a busy repository's
    older notes filled the cap and hid another's (pack sd:7400). `without`
    leaves out those items' notes in the query too, for the same reason: a
    report's own followups filled the cap before the caller dropped them
    (pack sd:7415).
    """
    where, values = repo_in("item.repo", repos)
    skipped = sorted(set(without))
    if skipped:
        where += f" AND item.id NOT IN ({','.join('?' * len(skipped))})"
        values = [*values, *skipped]
    return list(
        connection.execute(
            f"""
            SELECT note.*, item.title AS item_title, item.repo AS item_repo, item.status AS item_status
              FROM note JOIN item ON item.id = note.item
             WHERE note.kind = ? AND note.resolved_at IS NULL
               AND (item.status != 'done' OR note.kind = 'question' OR {_KEPT_OPEN})
               AND ({_unparked_clause(connection, documents=True)} OR {_CAP_PARKED})
               AND {"1" if batches else "NOT " + REVIEW_BATCH} AND {where}
             ORDER BY note.timestamp ASC, note.id ASC
             LIMIT ?
            """,
            (kind, *values, -1 if limit is None else limit),
        ).fetchall()
    )


def on_branch(stored: str | None, branch: str | None) -> bool:
    """Whether an item's stored `branch` is the checked-out `branch`.

    The one predicate, so `brief_items`'s SQL below and `brief.note_brief`'s
    scope cannot disagree about which items are on the branch. See
    `brief_items` for why a remote-tracking name is the same branch.
    """
    return bool(branch) and stored in (branch, f"origin/{branch}")


def brief_items(
    connection: sqlite3.Connection, repo: str, *, branch: str | None = None
) -> list[sqlite3.Row]:
    """The items a session's brief covers, in `repo`.

    Requirement 7 (`prd.md:1056-1060`): the item whose branch is checked
    out, or every not-`done` item in the repository when no branch matches.
    A `done` item never matches, even by branch -- criterion 16 seeds one
    with open notes and asserts they are absent -- and neither does a parked
    one, for the reason `open_followups` and Today leave parked work out:
    paused work is not the next session's action list.

    `branch=None` is "no branch is checked out" (a detached HEAD), which is
    the repository-wide case and not an error. Two live items on one branch
    both match; the brief is theirs together.

    **`branch` is a local name and `item.branch` may be a remote-tracking
    one.** `brief.checked_out_branch` reads `git symbolic-ref --short`, which
    answers `feat/x`, while `sources.docs_work` records the ref it read the
    prd from and that is `origin/feat/x`. Compared exactly, those never met:
    an item on the checked-out branch fell through to the repository-wide
    list, and a session working one branch was briefed on every open item in
    the repository. So `origin/<branch>` matches too. Only that direction --
    a caller passing `origin/feat/x` is asking for a branch of that name and
    gets it, because nothing here reads a remote-tracking name as local.
    """
    # Every stored form of the repository, so a disk path and its key brief
    # the same rows (sd:1439).
    probe = paths.keys(repo)
    live = (f"item.repo IN ({paths.placeholders(probe)}) AND item.status != 'done' "
            f"AND {_unparked_clause(connection)}")
    order = "ORDER BY item.updated_at DESC, item.id DESC"
    if branch:
        rows = connection.execute(
            f"SELECT item.* FROM item WHERE {live} AND item.branch IN (?, ?) {order}",
            (*probe, branch, f"origin/{branch}"),
        ).fetchall()
        if rows:
            return list(rows)
    return list(connection.execute(f"SELECT item.* FROM item WHERE {live} {order}", probe).fetchall())


def review_round_counts(connection: sqlite3.Connection, items: list[int]) -> list[tuple[int, bool, int]]:
    """`(item, builder, count)` of `items`' review rounds that left blockers (pack sd:10306): `builder` true for a
    `Review round blockers:` note (builder review, gate or enqueue check), false for a lane prepare a local review
    blocked. The dashboard's Queue sums them."""
    if not items:
        return []
    marks = ",".join("?" * len(items))
    return [(row[0], bool(row[1]), row[2]) for row in connection.execute(
        f"SELECT item, body LIKE 'Review round blockers:%', COUNT(*) FROM note WHERE item IN ({marks}) "
        "AND (body LIKE 'Review round blockers:%' OR body LIKE 'Lane failed in prepare at %: local review blocking%') "
        "GROUP BY 1, 2", items)]


def note_times(connection: sqlite3.Connection, items: list[int]) -> dict[int, list[str]]:
    """Each of `items`' note timestamps, by item; an item with no note maps to an empty list. Decide's stale-idea
    count reads it (sd:11220) without loading the notes' bodies."""
    found: dict[int, list[str]] = {item: [] for item in items}
    if not found:
        return found
    marks = ",".join("?" * len(found))
    for item, stamp in connection.execute(f"SELECT item, timestamp FROM note WHERE item IN ({marks})", list(found)):
        found[item].append(stamp)
    return found


def brief_notes(connection: sqlite3.Connection, items: list[int]) -> list[sqlite3.Row]:
    """The open `followup` and `question` notes on `items`, newest first.

    Newest first is requirement 7's order and the opposite of
    `open_followups`, which is Today's oldest-first list: a brief is read
    from the top by a session that has eight kilobytes, so what was named
    last -- nearest to where the last session stopped -- comes first. The
    id is the tie-break so two notes written in one second keep one order.
    Open is `resolved_at IS NULL`; a resolved note stays in the history and
    never returns here.
    """
    if not items:
        return []
    marks = ", ".join("?" for _ in items)
    kinds = ", ".join("?" for _ in BRIEF_KINDS)
    return list(
        connection.execute(
            f"""
            SELECT note.*, item.title AS item_title, item.branch AS item_branch
              FROM note JOIN item ON item.id = note.item
             WHERE note.item IN ({marks}) AND note.kind IN ({kinds})
               AND note.resolved_at IS NULL
             ORDER BY note.timestamp DESC, note.id DESC
            """,
            (*items, *BRIEF_KINDS),
        ).fetchall()
    )


def cost_by_bill(
    connection: sqlite3.Connection, *, now: str | None = None, caps: Mapping[str, float | None] | None = None
) -> list[sqlite3.Row]:
    """The cost tile: one line per bill, spend this month against its cap.

    `meter` rows are excluded -- requirement 6 says they feed the plan-usage
    line on Usage and nothing else. `reserved` and `sending` are money not yet
    known to be spent and are reported beside the spend, not inside it.

    `caps` is the cap per bill as the registry merges it, `usage.caps`, which
    a caller with a registry beside its database passes: a bill it names takes
    that cap in place of its row's, so a legacy row cap on a bill a `start`
    entry is billed to -- the one `registry.merge` leaves out of the merged
    view and reports in `warnings` -- is not printed as the cap the way
    `provider_controls.snapshot` does not print it (sd:234 slice 12h). A bill
    it does not name, and every bill when it is None, keeps the row's. The
    overlay is the statement's own, `json_each` of the mapping joined on the
    bill's name, so the rows stay `sqlite3.Row`s, the module's contract, and
    the cap is read in the same snapshot as the spend. This module reads the
    database and nothing else, so the registry is the caller's to consult.
    """
    month = _now(now)[:7]
    return list(
        connection.execute(
            """
            SELECT bill.name AS name,
                   bill.cost_basis AS cost_basis,
                   CASE WHEN merged.key IS NULL THEN bill.cap_usd_month
                        ELSE merged.value END AS cap_usd_month,
                   COALESCE(SUM(CASE WHEN cost.source IN ('run', 'bound')
                                     THEN cost.usd END), 0.0) AS spent,
                   COALESCE(SUM(CASE WHEN cost.source IN ('reserved', 'sending')
                                     THEN cost.usd END), 0.0) AS reserved
              FROM bill
              LEFT JOIN json_each(?) AS merged
                ON merged.key = bill.name
              LEFT JOIN cost
                ON cost.bill = bill.name
               AND substr(cost.timestamp, 1, 7) = ?
             GROUP BY bill.name
             ORDER BY bill.name ASC
            """,
            (json.dumps(dict(caps) if caps else {}), month),
        ).fetchall()
    )


@dataclass(frozen=True)
class Number:
    """One of the four weekly numbers, with the inputs it was computed from.

    Criterion 15 asks that the inputs are "visible on hover or in a detail
    view". The dashboard renders the detail view and never the hover, so the
    inputs travel with the number rather than being recomputed by the face.
    """

    key: str
    label: str
    value: float | None
    unit: str
    inputs: tuple[tuple[str, str], ...]


def _week(now: str) -> tuple[str, str]:
    """The seven days ending at `now`, as two dates."""
    end = _parse(now)
    return (end - timedelta(days=7)).strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d")


def _git_log(path: Path, since: str, until: str) -> list[str]:
    """Commit subjects in a repository's week, or nothing when it cannot be read."""
    try:
        done = subprocess.run(
            ["git", "-C", str(path), "log", "--no-merges",
             f"--since={since}", f"--until={until}T23:59:59", "--format=%s"],
            capture_output=True, text=True, timeout=20,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if done.returncode != 0:
        return []
    return [line for line in done.stdout.splitlines() if line.strip()]


def weekly_numbers(
    connection: sqlite3.Connection, *, now: str | None = None, repo_paths: list[str] | None = None
) -> list[Number]:
    """The four numbers of requirement 6, over items shipped in the week.

    Shipped is `shipped_at` in the week and nothing else: a declined idea, a
    closed report and a finished task reach `done` and are never shipped, so
    they are not in the denominator.
    """
    stamp = _now(now)
    since, until = _week(stamp)
    shipped = list(
        connection.execute(
            "SELECT id, title, shipped_at FROM item "
            " WHERE shipped_at IS NOT NULL AND shipped_at >= ? AND shipped_at <= ? "
            " ORDER BY shipped_at ASC, id ASC",
            (since, until + "T23:59:59Z"),
        ).fetchall()
    )
    ids = [row["id"] for row in shipped]
    count = len(ids)

    usd = None
    if ids:
        marks = ",".join("?" * len(ids))
        usd = connection.execute(
            f"""
            SELECT SUM(cost.usd)
              FROM cost JOIN build ON build.id = cost.build
             WHERE cost.source IN ('run', 'bound')
               AND build.item IN ({marks})
            """,
            ids,
        ).fetchone()[0]

    hours: list[float] = []
    for row in shipped:
        started = connection.execute(
            "SELECT MIN(started) FROM build WHERE item = ? AND started IS NOT NULL",
            (row["id"],),
        ).fetchone()[0]
        first, delivered = _parse(started), _parse(row["shipped_at"])
        if first and delivered and delivered >= first:
            hours.append((delivered - first).total_seconds() / 3600.0)
    hours.sort()
    median = None
    if hours:
        middle = len(hours) // 2
        median = hours[middle] if len(hours) % 2 else (hours[middle - 1] + hours[middle]) / 2

    if repo_paths is None:
        repo_paths = [
            row["path"]
            for row in connection.execute("SELECT path FROM repo ORDER BY path").fetchall()
        ]
    subjects: list[tuple[str, str]] = []
    for path in repo_paths:
        for subject in _git_log(paths.disk(path), since, until):
            subjects.append((path, subject))
    reverts = [pair for pair in subjects if pair[1].startswith("Revert")]

    return [
        Number(
            key="cost_per_shipped",
            label="cost per shipped item",
            value=(usd / count) if count and usd is not None else None,
            unit="usd",
            inputs=(
                ("shipped items", str(count)),
                ("run and bound cost", f"{usd:.2f}" if usd is not None else "not recorded"),
                ("meter rows", "excluded"),
                ("week", f"{since} to {until}"),
            ),
        ),
        Number(
            key="commits_per_shipped",
            label="framework commits per shipped item",
            value=(len(subjects) / count) if count else None,
            unit="commits",
            inputs=(
                ("commits", str(len(subjects))),
                ("repositories", str(len(repo_paths))),
                ("shipped items", str(count)),
            ),
        ),
        Number(
            key="build_to_merge",
            label="build to merge",
            value=median,
            unit="hours",
            inputs=(
                ("items with a build", str(len(hours))),
                ("statistic", "median"),
            ),
        ),
        Number(
            key="reverts",
            label="reverts",
            value=float(len(reverts)),
            unit="commits",
            inputs=tuple((path, subject) for path, subject in reverts[:20])
            or (("commits whose subject starts with Revert", "none"),),
        ),
    ]


class OverBudget(SdDbError):
    """A read that ran past the budget its caller set and was stopped, not waited on."""


def runner_board(
    connection: sqlite3.Connection, *, now: str | None = None
) -> dict[str, list[sqlite3.Row]]:
    """One lane per build status, and `done` for the day alone.

    Every card carries what it waits on: the `after` row, the repository
    another row holds, or the operator's merge. Those are columns on the row,
    joined here so the face never issues a second query per card.
    """
    stamp = _now(now)
    rows = connection.execute(
        """
        SELECT build.*,
               item.title AS item_title,
               item.repo AS item_repo,
               waited.status AS after_status,
               waited.role AS after_role
          FROM build
          LEFT JOIN item ON item.id = build.item
          LEFT JOIN build AS waited ON waited.id = build.after
         ORDER BY build.id ASC
        """
    ).fetchall()
    board: dict[str, list[sqlite3.Row]] = {lane: [] for lane in BOARD_LANES}
    holders = {
        row["item_repo"]: row["id"]
        for row in rows
        if row["status"] == "running" and row["item_repo"]
    }
    for row in rows:
        status = row["status"]
        if status == "done" and _day(row["ended"] or "") != _day(stamp):
            continue
        if status not in board:
            continue
        board[status].append(row)
    board["_holders"] = holders  # type: ignore[assignment]
    return board


def waiting_on(row: sqlite3.Row, holders: dict[str, int]) -> str | None:
    """What a queued row waits on, in the words requirement 5 uses."""
    if row["status"] != "queued":
        return None
    if row["after"] is not None:
        return f"build {row['after']} ({row['after_status'] or 'unknown'})"
    repo = row["item_repo"]
    if repo and repo in holders and holders[repo] != row["id"]:
        return f"the repository, held by build {holders[repo]}"
    if (row["role"] or "") == "merge":
        return "the operator's merge"
    return None


def day_timeline(
    connection: sqlite3.Connection, *, now: str | None = None
) -> list[sqlite3.Row]:
    """The day's builds, one row per bar, ordered by repository then start.

    A row still running has no `ended`; the face draws it to now. The lane is
    the repository, which is why the order is the repository first.
    """
    day = _day(_now(now))
    return list(
        connection.execute(
            """
            SELECT build.*,
                   item.title AS item_title,
                   COALESCE(item.repo, '(no repository)') AS lane
              FROM build
              LEFT JOIN item ON item.id = build.item
             WHERE substr(COALESCE(build.started, build.ended, ''), 1, 10) = ?
                OR (build.started IS NOT NULL AND build.ended IS NULL)
             ORDER BY lane ASC, build.started ASC, build.id ASC
            """,
            (day,),
        ).fetchall()
    )


@dataclass(frozen=True)
class ScorecardRow:
    """One provider's month, from `cost` rows and the review notes."""

    provider: str
    enabled: bool
    reason: str | None
    author_rank: int | None
    reviewer_rank: int | None
    passes: int
    blocking: int
    usd: float
    fallthrough: int

    @property
    def usd_per_pass(self) -> float | None:
        return (self.usd / self.passes) if self.passes else None


def scorecard(connection: sqlite3.Connection, *, now: str | None = None) -> list[ScorecardRow]:
    """The provider scorecard for the month, beside the rank it decides.

    `passes` is the count of distinct review passes the provider's cost rows
    name; `blocking` counts the `proposal` notes those passes' builds
    left; `fallthrough` counts the calls that skipped the entry, which are
    `cost` rows carrying the provider with no build and a zero amount.
    """
    month = _now(now)[:7]
    rows = connection.execute(
        """
        SELECT provider.name AS name,
               provider.enabled AS enabled,
               provider.reason AS reason,
               provider.author_rank AS author_rank,
               provider.reviewer_rank AS reviewer_rank,
               COUNT(DISTINCT CASE WHEN cost.pass IS NOT NULL
                                   THEN cost.build || ':' || cost.pass END) AS passes,
               COALESCE(SUM(CASE WHEN cost.source IN ('run', 'bound')
                                 THEN cost.usd END), 0.0) AS usd,
               COALESCE(SUM(CASE WHEN cost.source = 'run' AND cost.build IS NULL
                                 THEN 1 END), 0) AS fallthrough
          FROM provider
          LEFT JOIN cost
            ON cost.provider = provider.name
           AND substr(cost.timestamp, 1, 7) = ?
         GROUP BY provider.name
         ORDER BY provider.name ASC
        """,
        (month,),
    ).fetchall()
    out = []
    for row in rows:
        blocking = connection.execute(
            """
            SELECT COUNT(*) FROM note
             WHERE note.kind = 'proposal'
               AND substr(note.timestamp, 1, 7) = ?
               AND note.item IN (
                   SELECT build.item FROM build
                    WHERE build.provider = ?)
            """,
            (month, row["name"]),
        ).fetchone()[0]
        out.append(
            ScorecardRow(
                provider=row["name"],
                enabled=bool(row["enabled"]),
                reason=row["reason"],
                author_rank=row["author_rank"],
                reviewer_rank=row["reviewer_rank"],
                passes=int(row["passes"] or 0),
                blocking=int(blocking or 0),
                usd=float(row["usd"] or 0.0),
                fallthrough=int(row["fallthrough"] or 0),
            )
        )
    return out


# --------------------------------------------------------------------------
# Backlog
# --------------------------------------------------------------------------

#: A clean run report is not backlog. `sd:739` gave a quiet cron tick the
#: `state` heartbeat it should always have had, but the reports already written
#: stay, and every one of them is a row in the list, the board and the matrix
#: for fourteen days -- seven `planning` before `retention` settles it, seven
#: more inside `include_done_days`. Measured on the live store the day this was
#: written: 310 of 739 rows, 42% of the shared set, and 84% of the `0-0d` bar
#: in the age histogram.
#:
#: The exclusion is by `attention` and NOT by kind, which matters. An attention
#: report is a durable item -- it opens a followup, it waits for a person, and
#: `is_urgent` below promotes it into the matrix's urgent quadrant by name. A
#: blanket `kind = 'report'` clause would delete the rows that function was
#: written to find and leave it dead in the same file. 282 of the 310 are
#: clean; the 28 that ask for something stay.
#:
#: It belongs inside the shared query rather than in a view. The docstring
#: below is the reason: three views of one row set, and a view that filtered
#: again would make `Run sequential` mean different things in different places.
#: Narrowing the one set is compatible with that; a second filter is not.
#:
#: `json_valid` is load-bearing and not defensive dressing. `json_extract`
#: RAISES `sqlite3.OperationalError: malformed JSON` on a bad document -- it
#: does not return NULL, which is what this clause was first written to assume.
#: Measured by the test below: without the guard, one report row with unparsable
#: `fields` takes down the whole backlog query, and with it the list, the board
#: and the matrix. `is_urgent` further down has always caught `ValueError` for
#: the same reason; this is that care moved into the SQL. NULL `fields` and
#: the empty string fall out the same way -- `json_valid(NULL)` is NULL and
#: `json_valid('')` is 0, neither true -- so the row is not listed.
#:
#: Not listed is NOT the same as clean, and this clause is not the one that
#: decides. The one meaning for a `fields` that cannot say the report is
#: clean is `reporting.UNREADABLE_FIELDS` (sd:873): such a report is for a
#: person to look at. Retention never settles it and names it, with
#: attention, in the prune report; the bulk clean declines it; the page
#: withholds the one-click acknowledge. The backlog lists a report on its own
#: word, `attention` true, and this row has no word, so it is not listed on
#: its own -- the prune report that names it is the attention report that
#: carries it into this backlog and the urgent quadrant. `is_urgent` below
#: answers False for the same three inputs, so the three views agree.
#:
#: Precisely, so the tests below are not read as proving more than they do:
#: the guard is load-bearing for MALFORMED JSON only. A NULL `fields` would be
#: quiet without it, because `json_type(NULL, ...)` returns NULL rather than
#: raising. `test_a_null_fields_report_is_quiet` therefore fixes the answer for
#: a real row shape -- `item.fields` is nullable -- and is not evidence for
#: `json_valid`. The malformed test is the one that proves the guard.
#:
#: `json_type` and not `json_extract`, because the two disagree about numbers.
#: `json_extract` returns 1 for the JSON boolean `true` AND for the JSON number
#: `1`, while `is_urgent` below asks `fields.get("attention") is True` and
#: accepts only the boolean. A row carrying `{"attention": 1}` was therefore in
#: the backlog and not in the matrix's urgent quadrant -- measured, before this
#: was tightened -- which is the shared-row contract broken by the clause
#: written to protect it. `json_type` answers `'true'` for the boolean and
#: `'integer'` for the number, so it is the one that matches.
#:
#: `ingest` cannot produce a numeric one: `source:local-sd-db/sd_db/reporting.py::ingest`
#: refuses anything where `type(attention) is not bool`. So this only ever sees a hand-edited or
#: legacy row, and for those quiet is the safe direction -- a report that does
#: not say it needs attention in the type the system uses is not evidence that
#: it does. That is the same reasoning as the malformed case above, and now the
#: same answer.
_NOT_A_QUIET_REPORT = (
    "(item.kind != 'report'"
    " OR (json_valid(item.fields)"
    "     AND json_type(item.fields, '$.attention') = 'true'))"
)

_BACKLOG_SQL = f"""
SELECT item.*, {_STATUS_SINCE} AS status_since,
       {{opens_on}} AS opens_on, {{scheduled}} AS scheduled
  FROM item
 WHERE ({{clauses}})
   AND {_NOT_A_QUIET_REPORT}
   AND {{unparked}}
 ORDER BY item.priority IS NULL, item.priority ASC,
          item.due IS NULL, item.due ASC, item.id ASC
"""


def backlog_items(
    connection: sqlite3.Connection,
    *,
    kind: str | None = None,
    repo: str | _NoRepo | None = None,
    status: str | None = None,
    include_done_days: int = 7,
    now: str | None = None,
    parked: bool = False,
) -> list[sqlite3.Row]:
    """Unparked open items, and `done` for the week, in one shared order.

    `parked=True` reads the open items the nightly prune parked instead, in the
    same order, for the Tasks page's Parked view and its Unpark (sd:3012).

    The list, the board and the matrix are three views of *one row set*
    (requirement 5), so there is one query. A view that filtered again would
    make `Run sequential` mean something different in a column than in the
    list, which is what the one list component exists to prevent.

    `repo` selects one repository, `NO_REPO` selects the items that belong to
    none, and `None` selects every item either way.

    A run report carrying no `attention` is never in the set -- see
    `_NOT_A_QUIET_REPORT`. Passing `kind="report"` therefore returns the
    attention reports and only those, which is the honest answer to "what
    reports need me" and not a filter the caller has to remember to apply.

    Each row carries `opens_on` and `scheduled` (pack sd:5648): the day an
    open recurring row shows, or None, and 1 while that day is after today,
    else 0. A scheduled row stays in the set, so a caller hides it on the
    flag and still counts it; `opens_on_clause` is the rule.
    """
    stamp = _now(now)
    cutoff = (_parse(stamp) - timedelta(days=include_done_days)).strftime("%Y-%m-%d")
    clauses = ["item.status != 'done'",
               "(item.status = 'done' AND "
               f"{_STATUS_SINCE} >= :cutoff)"]
    params: dict[str, object] = {"cutoff": cutoff, "today": _day(stamp)}
    if parked:
        clauses = ["item.status != 'done'"]
    sql = _BACKLOG_SQL.format(clauses=" OR ".join(clauses), unparked=_unparked_clause(connection, parked=parked),
                              opens_on=opens_on_clause(connection), scheduled=scheduled_clause(connection))
    rows = list(connection.execute(sql, params).fetchall())
    if kind:
        rows = [row for row in rows if row["kind"] == kind]
    if repo is NO_REPO:
        rows = [row for row in rows if not row["repo"]]
    elif repo:
        # A `?repo=` bookmark holding the absolute path still matches the
        # `~/` row, and the key matches itself (sd:1439).
        wanted = set(paths.keys(repo))
        rows = [row for row in rows if (row["repo"] or "") in wanted]
    if status:
        rows = [row for row in rows if row["status"] == status]
    return rows


def is_urgent(row: sqlite3.Row, *, now: str | None = None) -> bool:
    """The matrix's derived urgency, exactly as requirement 5 defines it.

    `due` within seven days, `ready_to_send` older than three days, or a
    `report` row carrying `attention`. Importance is the row's `priority` and
    is not derived, which is the point of the quadrant: important work with no
    due date has a place instead of sinking under what is due.
    """
    stamp = _now(now)
    due = _parse(row["due"])
    if due is not None and (due - _parse(stamp)).days <= 7:
        return True
    if row["status"] == "ready_to_send":
        days = _days_between(row["status_since"], stamp) if "status_since" in row.keys() else None
        if days is not None and days > 3:
            return True
    if row["kind"] == "report":
        import json

        try:
            fields = json.loads(row["fields"] or "{}")
        except (ValueError, TypeError):
            fields = {}
        return isinstance(fields, dict) and fields.get("attention") is True
    return False


@dataclass(frozen=True)
class AgeBucket:
    label: str
    lower: int
    upper: int | None
    counts: dict[str, int]

    @property
    def total(self) -> int:
        return sum(self.counts.values())

    @property
    def key(self) -> str:
        """What a URL carries to mean this bucket.

        The lower bound, which is unique across the bounds and stays readable
        in a link. **Not the label**: `3-6d` is prose, and the first version of
        the histogram put exactly that into the list's *text filter*, where it
        matched the string nothing renders -- `In status` renders `5d` -- so
        every bar filtered to an empty page. A bucket is a facet, not a search
        term, and this is the facet's value.
        """
        return str(self.lower)


def age_bounds() -> list[tuple[int, int | None]]:
    """The bucket bounds, low to high. The last one is open-ended."""
    bounds: list[tuple[int, int | None]] = []
    previous = 0
    for edge in AGE_EDGES:
        bounds.append((previous, edge))
        previous = edge
    bounds.append((previous, None))
    return bounds


def age_bucket(row: sqlite3.Row, *, now: str | None = None) -> str:
    """Which bucket one row falls in, as the key a URL carries.

    The one function the bar and the filter both compute from. Two of them --
    one drawing the histogram, one narrowing the list -- is how a bar comes to
    disagree with the rows under it, which is the failure this replaced.
    """
    stamp = _now(now)
    keys = row.keys() if hasattr(row, "keys") else ()
    days = _days_between(row["status_since"] if "status_since" in keys else None, stamp)
    if days is None:
        days = 0
    for lower, upper in age_bounds():
        if days >= lower and (upper is None or days < upper):
            return str(lower)
    return str(age_bounds()[-1][0])


def age_series(row: sqlite3.Row) -> str:
    """Which series a row belongs to. `ready_to_send` is its own (requirement 5)."""
    return "ready_to_send" if row["status"] == "ready_to_send" else "other"


def age_histogram(
    rows: list[sqlite3.Row], *, now: str | None = None
) -> list[AgeBucket]:
    """Open items by days in their current status, `ready_to_send` its own series.

    Takes the rows rather than the connection: the histogram sits above the
    three views and must count the *same* row set they render, filter and all.
    A second query here is how a bar stops agreeing with the list under it.
    """
    stamp = _now(now)
    bounds = age_bounds()
    index_of = {str(lower): index for index, (lower, _) in enumerate(bounds)}
    tally = [{"ready_to_send": 0, "other": 0} for _ in bounds]
    for row in rows:
        tally[index_of[age_bucket(row, now=stamp)]][age_series(row)] += 1
    buckets: list[AgeBucket] = []
    for (lower, upper), counts in zip(bounds, tally, strict=True):
        label = f"{lower}-{upper - 1}d" if upper is not None else f"{lower}d+"
        buckets.append(AgeBucket(label=label, lower=lower, upper=upper, counts=counts))
    return buckets


# --------------------------------------------------------------------------
# Item
# --------------------------------------------------------------------------


def item_opens_on(connection: sqlite3.Connection, item: int) -> str | None:
    """The day `opens_on_clause` gives one item (pack sd:5648), or None.

    Its own read, not a column of `item_by_id`: `workflow.item_state` hashes that row into the revision `revisions` checks.
    """
    found = connection.execute(f"SELECT {opens_on_clause(connection)} FROM item WHERE item.id = ?", (item,)).fetchone()
    return found[0] if found else None


def item_by_id(connection: sqlite3.Connection, item: int) -> sqlite3.Row | None:
    return connection.execute(
        f"SELECT item.*, {_STATUS_SINCE} AS status_since FROM item WHERE item.id = ?",
        (item,),
    ).fetchone()


def item_notes(connection: sqlite3.Connection, item: int) -> list[sqlite3.Row]:
    """Every note on the item, in order. Order is the history; there is no other."""
    return list(
        connection.execute(
            "SELECT * FROM note WHERE item = ? ORDER BY timestamp ASC, id ASC",
            (item,),
        ).fetchall()
    )


#: Ids bound per statement: under 999, SQLite's variable limit before 3.32.
_REVISION_CHUNK = 500


def revisions(connection: sqlite3.Connection, items) -> dict[int, str]:
    """Each item's `workflow.item_state` revision, read in one snapshot (sd:3963).

    A screen of rows read each row's `item_state` for its revision alone: one
    savepoint and two queries per row. This reads the same rows and notes for
    many items, a chunk of ids per statement, and hashes each with the hash
    `item_state` uses, so a value here is the one an edit's
    `expected_revision` is checked against. An id `item_state` refuses is
    refused here the same way, the missing item included.
    """
    from .workflow import (  # workflow imports this module
        MissingItem,
        _identifier,
        _revision,
    )

    ids = list(dict.fromkeys(items))
    for item in ids:
        _identifier(item, "item")
    states: dict[int, dict] = {}
    # One savepoint over every chunk, for the reason `item_state` takes one.
    connection.execute("SAVEPOINT sd_reads_revisions")
    try:
        for start in range(0, len(ids), _REVISION_CHUNK):
            chunk = ids[start:start + _REVISION_CHUNK]
            marks = ", ".join("?" * len(chunk))
            for row in connection.execute(
                f"SELECT item.*, {_STATUS_SINCE} AS status_since FROM item WHERE item.id IN ({marks})",
                chunk,
            ):
                states[row["id"]] = {"item": dict(row), "notes": []}
            for note in connection.execute(
                f"SELECT * FROM note WHERE item IN ({marks}) ORDER BY item, timestamp ASC, id ASC",
                chunk,
            ):
                states[note["item"]]["notes"].append(dict(note))
    finally:
        connection.execute("RELEASE sd_reads_revisions")
    for item in ids:
        if item not in states:
            raise MissingItem(f"no item {item}")
    return {item: _revision(states[item]) for item in ids}


def status_changes(connection: sqlite3.Connection, item: int) -> list[sqlite3.Row]:
    """The `status_change` notes on the item, oldest first.

    Criterion 7's clause at `prd.md:1303-1307`: three status changes write
    three notes in order, each with old, new and time, and the item screen
    lists them. `writes.transition` is the only writer; the body it composes
    is `"<old> -> <new> by <who>"` and the row's `timestamp` is the time.
    """
    return list(
        connection.execute(
            "SELECT * FROM note WHERE item = ? AND kind = 'status_change' "
            " ORDER BY timestamp ASC, id ASC",
            (item,),
        ).fetchall()
    )


def build_exists(connection: sqlite3.Connection, build: int) -> bool:
    """Whether the store holds build `build` (Show build's check, sd:6682)."""
    return connection.execute("SELECT 1 FROM build WHERE id = ?", (build,)).fetchone() is not None


def item_builds(connection: sqlite3.Connection, item: int) -> list[sqlite3.Row]:
    """The item's builds with their cost, which is a sum and never a row."""
    return list(
        connection.execute(
            """
            SELECT build.*,
                   COALESCE((SELECT SUM(cost.usd) FROM cost
                              WHERE cost.build = build.id
                                AND cost.source IN ('run', 'bound')), 0.0) AS usd,
                   EXISTS(SELECT 1 FROM cost
                           WHERE cost.build = build.id
                             AND cost.source = 'bound') AS estimated
              FROM build
             WHERE build.item = ?
             ORDER BY build.id ASC
            """,
            (item,),
        ).fetchall()
    )


def build_ledger(
    connection: sqlite3.Connection, *, role: str | None = None, exclude_role: str | None = None,
    live: bool = False, limit: int | None = None,
) -> list[sqlite3.Row]:
    """Builds with their item's title and repository, newest first.

    `live` keeps queued, running and ending rows and lists them oldest first,
    the order the lane takes them. The Management page reads it (sd:2118).
    """
    clauses, params = [], []
    if role is not None:
        clauses.append("build.role = ?")
        params.append(role)
    if exclude_role is not None:
        clauses.append("build.role != ?")
        params.append(exclude_role)
    if live:
        clauses.append("build.status IN ('queued', 'running', 'ending')")
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    order = " ORDER BY build.id ASC" if live else " ORDER BY build.id DESC"
    bound = ""
    if limit is not None:
        bound = " LIMIT ?"
        params.append(limit)
    return list(connection.execute(
        "SELECT build.*, item.title AS title, item.repo AS repo FROM build"
        " LEFT JOIN item ON item.id = build.item" + where + order + bound, params).fetchall())


def build_counts(connection: sqlite3.Connection) -> dict[str, int]:
    """Every build counted by status, the largest count first."""
    return {row[0]: row[1] for row in connection.execute(
        "SELECT status, count(*) FROM build GROUP BY status ORDER BY count(*) DESC, status")}


def open_count(connection: sqlite3.Connection, kind: str) -> int:
    """How many items of `kind` are not done: Help's `{count:<kind>}` (sd:11226)."""
    return connection.execute("SELECT count(*) FROM item WHERE kind = ? AND status != 'done'", (kind,)).fetchone()[0]


def ready_to_send(connection: sqlite3.Connection) -> list[sqlite3.Row]:
    """The items waiting at `ready_to_send`, newest first."""
    return list(connection.execute(
        "SELECT id, title, repo, updated_at FROM item WHERE status = 'ready_to_send' ORDER BY id DESC").fetchall())


def issue_shadows(connection: sqlite3.Connection) -> list[sqlite3.Row]:
    """Every GitHub and Jira shadow row's tracker, repo, url, number, kind, author and assignee, oldest first
    (sd:13784): a GitHub row's kind tells an issue from a pull request, whose numbers share one series."""
    return list(connection.execute(
        "SELECT tracker, repo, url, number, kind, author, assignee FROM shadow"
        " WHERE tracker IN ('github', 'jira') ORDER BY id"))


def item_shadow(
    connection: sqlite3.Connection, item: int, *, tracker: str | None = None
) -> sqlite3.Row | None:
    """The item's shadow, if it has one. The join is the item's `external_id`.

    `shadow` is keyed by `(tracker, url)` (sd:603), so a url identifies a row
    only once you say whose. Pass `tracker` when the caller knows it. When it
    does not, a url held by two trackers is ambiguous and this refuses rather
    than returning whichever row the index reached first -- an arbitrary
    answer here is the same silent reassignment the composite key exists to
    prevent, moved from the write side to the read side. `item.source` names
    where the item was read from, not a tracker, so it cannot stand in.
    """
    row = connection.execute(
        "SELECT source, external_id FROM item WHERE id = ?", (item,)
    ).fetchone()
    if row is None or not row["external_id"]:
        return None
    if tracker is not None:
        return connection.execute(
            "SELECT * FROM shadow WHERE tracker = ? AND url = ?",
            (tracker, row["external_id"]),
        ).fetchone()
    found = list(connection.execute(
        "SELECT * FROM shadow WHERE url = ? ORDER BY tracker, id", (row["external_id"],)
    ))
    if len(found) > 1:
        raise SdDbError(
            f"item {item} has a shadow url held by {len(found)} trackers "
            f"({', '.join(sorted({str(shadow['tracker']) for shadow in found}))}); "
            f"name one with tracker="
        )
    return found[0] if found else None


# ------------------------------------------------------------------ usage


# Exported here and not in the list at the top: an insertion above line 740
# moves the citation that line makes, and `tests/test_citations.py` keys it.
__all__ += ["BillUsage", "Usage", "month_of", "usage_month"]


@dataclass(frozen=True)
class BillUsage:
    """One bill's four numbers for the month, and the points its burn is drawn from.

    `spent` is the month's `run` and `bound` rows; `estimated` is the share of
    it that is `bound`, money the provider may have billed for a response
    that was lost; `held` is every `reserved` and `sending` row still open,
    whichever month it was made in, as `exposure` counts it; `cap` is
    `cap_usd_month`, None on a bill without one. `room` is what the cap has
    left after spend and holds, None without a cap. `burn` is the cumulative
    spend by day of the month, one point per day that has a row.
    """

    name: str
    cost_basis: str
    cap: float | None
    spent: float
    estimated: float
    held: float
    room: float | None
    burn: tuple[tuple[int, float], ...]


@dataclass(frozen=True)
class Usage:
    """The month as `sd usage` prints it and the Usage screen shows it.

    `bills` and `roles` are the groupings clause 15 names; `bound` is every
    `bound` row of the month, listed so what was billed is never counted as
    nothing; `meter` is the latest `meter` row per provider and window in
    the month, the two gauges of a `plan` bill. `days` is the month's length
    and `today` the day of the month `now` falls on, None when `now` is in
    another month, which is what the projection needs. `unbilled` is the
    month's `run` and `bound` dollars on rows naming no listed bill (a start
    session's row may name none), None when the month has no such row;
    `spent` is the bills' spend and it, so no reader counts those dollars as
    nothing (pack sd:7219).
    """

    month: str
    days: int
    today: int | None
    bills: tuple[BillUsage, ...]
    roles: tuple[dict, ...]
    bound: tuple[dict, ...]
    meter: tuple[dict, ...]
    spent: float
    held: float
    unbilled: float | None = None
    areas: tuple[dict, ...] = ()

    def document(self) -> dict:
        """The plain shape both faces serialise; the JSON is the same bytes."""
        return {
            "month": self.month, "days": self.days, "today": self.today,
            "bills": [asdict(bill) for bill in self.bills],
            "roles": list(self.roles), "bound": list(self.bound),
            "meter": list(self.meter), "spent": self.spent, "held": self.held,
            "unbilled": self.unbilled, "areas": list(self.areas),
        }


# The area a cost row is spent in (sd:10307), from its role and its
# build's scope: a specification draft is an author run on a `draft`
# build and is design, not coding. A row on no build keeps its
# role's area.
_AREA = ("CASE WHEN cost.role = 'reviewer' THEN 'review' "
         "WHEN cost.role = 'author' AND build.scope = 'draft' THEN 'design' "
         "WHEN cost.role = 'author' THEN 'coding' ELSE 'other' END")


def month_of(month: str | None = None, *, now: str | None = None) -> str:
    """`YYYY-MM`, or the month `now` is in. The one check for a month a
    caller passes: `usage.report` runs it before its sweep, so a refused
    month sweeps nothing, and `usage_month` runs it before its reads.

    `9999-12` parses and is refused anyway. `_usage_reads` measures a month's
    length by stepping into the next one, and December 9999 has no next one
    in `datetime`: `sd db usage --month 9999-12` raised an uncaught
    `OverflowError` out of the verb and out of the API the Usage screen
    reads. Refusing it here is the one place a caller's month is checked, so
    every reader gets the refusal rather than the traceback.
    """
    if month is None:
        return _now(now)[:7]
    try:
        if len(month) != 7:
            raise ValueError(month)
        first = datetime.strptime(month, "%Y-%m")
        # The step `_usage_reads` takes, taken here where it can be refused.
        (first.replace(day=28) + timedelta(days=4)).replace(day=1)
    except (TypeError, ValueError, OverflowError):
        raise SdDbError(f"a month is YYYY-MM, not {month!r}") from None
    return month


def usage_month(
    connection: sqlite3.Connection,
    *,
    month: str | None = None,
    now: str | None = None,
    caps: Mapping[str, float | None] | None = None,
) -> Usage:
    """Requirement 6's month, from the one per-bill read Today's tile uses.

    The per-bill `spent` and `cap` are `cost_by_bill`'s own rows, asked for
    the month rather than for now and under the same `caps` (`usage.caps`,
    the registry's merged view; `cost_by_bill` says what it overlays), so
    the tile, the screen and `sd usage` cannot disagree; the item screen's
    `item_builds` sums the same two sources per build. `held` is every open `reserved` and `sending`
    row whichever month it was made in, as `ledger.exposure` counts it, so
    `room` is the room a reservation would see; the tile's `reserved` is
    the month's own open rows, which differs only while a hold straddles a
    month's end. A month is a stored timestamp's first seven characters,
    so a row at 23:59 on the last day and one at 00:00 the next are in
    different months.
    """
    moment = _now(now)
    month = month_of(month, now=now)
    # The connection is `isolation_level=None`, so without this the SELECTs
    # below are each their own snapshot and a row committed between two of
    # them is in `spent` and not on the burn line. One deferred read
    # transaction holds the snapshot; a caller's own transaction already does.
    if connection.in_transaction:
        return _usage_reads(connection, month=month, moment=moment, caps=caps)
    connection.execute("BEGIN")
    try:
        return _usage_reads(connection, month=month, moment=moment, caps=caps)
    finally:
        connection.execute("COMMIT")


def _usage_reads(
    connection: sqlite3.Connection, *, month: str, moment: str, caps: Mapping[str, float | None] | None
) -> Usage:
    first = datetime.strptime(month, "%Y-%m").replace(tzinfo=timezone.utc)
    days = ((first.replace(day=28) + timedelta(days=4)).replace(day=1) - first).days
    today = int(moment[8:10]) if moment[:7] == month else None
    estimated = dict(connection.execute(
        "SELECT bill, COALESCE(SUM(usd), 0.0) FROM cost WHERE source = 'bound' "
        "AND substr(timestamp, 1, 7) = ? GROUP BY bill", (month,)).fetchall())
    held = dict(connection.execute(
        "SELECT bill, COALESCE(SUM(usd), 0.0) FROM cost "
        "WHERE source IN ('reserved', 'sending') GROUP BY bill").fetchall())
    burn: dict[str, list[tuple[int, float]]] = {}
    for row in connection.execute(
        # A start-session `run` row may carry `usd` NULL: the session reported
        # no total. It is nothing on the line, as `cost_by_bill` counts it.
        "SELECT bill, substr(timestamp, 9, 2) AS day, COALESCE(SUM(usd), 0.0) AS usd FROM cost "
        "WHERE source IN ('run', 'bound') AND substr(timestamp, 1, 7) = ? "
        "GROUP BY bill, day ORDER BY bill, day", (month,)):
        points = burn.setdefault(row["bill"], [])
        points.append((int(row["day"]), round((points[-1][1] if points else 0.0) + float(row["usd"]), 6)))
    # `cost_by_bill` joins rows to a listed bill, so a row naming none is
    # read here; its dollars are in `spent`, as the bills' are (pack sd:7219).
    loose, loose_usd = connection.execute(
        "SELECT COUNT(*), COALESCE(SUM(usd), 0.0) FROM cost WHERE source IN ('run', 'bound') "
        "AND substr(timestamp, 1, 7) = ? AND (bill IS NULL OR bill NOT IN (SELECT name FROM bill))",
        (month,)).fetchone()
    unbilled = round(float(loose_usd), 6) if loose else None
    bills = []
    for row in cost_by_bill(connection, now=f"{month}-01T00:00:00Z", caps=caps):
        cap = row["cap_usd_month"]
        bills.append(BillUsage(
            name=row["name"], cost_basis=row["cost_basis"], cap=cap,
            spent=float(row["spent"]), estimated=float(estimated.get(row["name"], 0.0)),
            held=float(held.get(row["name"], 0.0)),
            room=None if cap is None else round(float(cap) - float(row["spent"]) - float(held.get(row["name"], 0.0)), 6),
            burn=tuple(burn.get(row["name"], ())),
        ))
    roles = connection.execute(
        "SELECT bill, provider, role, COUNT(*) AS calls, "
        "COALESCE(SUM(CASE WHEN source IN ('run', 'bound') THEN usd END), 0.0) AS spent, "
        "COALESCE(SUM(CASE WHEN source IN ('reserved', 'sending') THEN usd END), 0.0) AS held, "
        "COALESCE(SUM(tokens_in), 0) AS tokens_in, COALESCE(SUM(tokens_out), 0) AS tokens_out "
        "FROM cost WHERE source != 'meter' AND (source IN ('reserved', 'sending') "
        "OR substr(timestamp, 1, 7) = ?) GROUP BY bill, provider, role "
        "ORDER BY bill, provider, role", (month,)).fetchall()
    bound = connection.execute(
        "SELECT id, call_id, timestamp, provider, bill, role, repo, build, pass, usd "
        "FROM cost WHERE source = 'bound' AND substr(timestamp, 1, 7) = ? ORDER BY timestamp, id",
        (month,)).fetchall()
    # The latest sample per provider and window, by timestamp then id, so
    # two samples at one moment resolve to the later row and not to
    # whichever bare column SQLite carries out of a MAX() group.
    meter = connection.execute(
        "SELECT provider, bill, window_minutes, used_percent, timestamp FROM cost AS latest "
        "WHERE source = 'meter' AND substr(timestamp, 1, 7) = ? AND id = ("
        "SELECT id FROM cost WHERE source = 'meter' AND provider IS latest.provider "
        "AND window_minutes IS latest.window_minutes AND substr(timestamp, 1, 7) = ? "
        "ORDER BY timestamp DESC, id DESC LIMIT 1) ORDER BY provider, window_minutes",
        (month, month)).fetchall()
    # Summed in SQL per bill, provider and role, as `roles` is, then folded
    # here: one SQLite SUM across providers can pass 64-bit range and raise
    # `integer overflow`, which took the whole report down (sd:10307 review).
    areas: dict[str, dict] = {}
    for row in connection.execute(
        f"SELECT {_AREA} AS area, COUNT(*) AS calls, "
        "COALESCE(SUM(CASE WHEN source IN ('run', 'bound') THEN usd END), 0.0) AS spent, "
        "COALESCE(SUM(CASE WHEN source IN ('reserved', 'sending') THEN usd END), 0.0) AS held, "
        "COALESCE(SUM(tokens_in), 0) AS tokens_in, COALESCE(SUM(tokens_out), 0) AS tokens_out "
        "FROM cost LEFT JOIN build ON build.id = cost.build "
        "WHERE source != 'meter' AND (source IN ('reserved', 'sending') "
        "OR substr(cost.timestamp, 1, 7) = ?) GROUP BY area, cost.bill, cost.provider, cost.role",
            (month,)):
        total = areas.setdefault(row["area"], dict.fromkeys(("calls", "spent", "held", "tokens_in", "tokens_out"), 0))
        for key in total:
            total[key] += row[key]
    return Usage(
        month=month, days=days, today=today, bills=tuple(bills),
        roles=tuple(dict(row) for row in roles), areas=tuple({"area": name, **areas[name]} for name in sorted(areas)), bound=tuple(dict(row) for row in bound),
        meter=tuple(dict(row) for row in meter),
        spent=round(sum(bill.spent for bill in bills) + (unbilled or 0.0), 6),
        held=round(sum(bill.held for bill in bills), 6), unbilled=unbilled,
    )


def delivery_notes(connection: sqlite3.Connection, *, since: str) -> list[sqlite3.Row]:
    """The delivery notes `ship.note_merge` wrote on or after the day of `since`, oldest first, with the item's title.

    The day is a coarse bound, since note stamps carry either `Z` or `+00:00`;
    the caller compares each stamp exactly. Behind the dashboard's Activity (sd:2111).
    `body` is the marker line, then the evidence JSON: a note from before
    sd:3508 carries it, and a later note's comes from its `ship.delivery_key` row.
    """
    return connection.execute(
        "SELECT note.id, note.item, note.timestamp, "
        "CASE WHEN instr(note.body, char(10)) THEN note.body ELSE note.body || coalesce(char(10) || ("
        "  SELECT state.body FROM state WHERE state.kind = 'verified' AND state.key = "
        "  'code-delivery:' || note.item || ':' || substr(note.body, instr(note.body, ' at ') + 4) "
        "  ORDER BY state.id DESC LIMIT 1), '') END AS body, "
        "item.title FROM note LEFT JOIN item ON item.id = note.item "
        "WHERE note.kind = 'comment' AND note.body LIKE 'Code delivery %' AND substr(note.timestamp, 1, 10) >= ? "
        "ORDER BY note.id", (since[:10],)).fetchall()


def recent_builds(connection: sqlite3.Connection, *, since: str, exclude_roles=("exec",)) -> list[tuple[int, str | None]]:
    """(id, item repository) of builds that started or ended on or after the day of `since`, but for `exclude_roles`.

    A coarse bound, as `delivery_notes`; behind the dashboard's Activity (sd:2111), whose repository filter needs the item's repository.
    """
    marks = ", ".join("?" for _ in exclude_roles) or "''"
    return [(row[0], row[1]) for row in connection.execute(
        f"SELECT build.id, item.repo FROM build LEFT JOIN item ON item.id = build.item "
        f"WHERE build.role NOT IN ({marks}) "
        "AND (substr(build.started, 1, 10) >= ? OR substr(build.ended, 1, 10) >= ?) ORDER BY build.id",
        (*exclude_roles, since[:10], since[:10]))]


def exec_note_count(connection: sqlite3.Connection) -> int:
    """How many `exec` notes the journal holds, from every writer; Activity says how many its capped read left out (sd:2111)."""
    return connection.execute("SELECT count(*) FROM note WHERE kind = 'exec'").fetchone()[0]


__all__ += ["delivery_notes", "exec_note_count", "recent_builds"]


def spend_days(connection: sqlite3.Connection, *, since: str) -> list[sqlite3.Row]:
    """Spent dollars per provider and day, from the day of `since` on: `provider`, `day`, `usd`.

    Spent is `run` and `bound` with a `usd`, as `usage` counts it; the day is the stamp's first ten characters, as
    `spent_since` bounds it. `total()` sums in floating point, so no group can raise `integer overflow` (sd:10307).
    Behind the dashboard's Metrics trend (sd:14281): a usage heartbeat keeps one row per key, so no reading has days.
    """
    return connection.execute(
        "SELECT provider, substr(timestamp, 1, 10) AS day, total(usd) AS usd FROM cost"
        " WHERE source IN ('run', 'bound') AND usd IS NOT NULL AND substr(timestamp, 1, 10) >= ?"
        " GROUP BY provider, day ORDER BY provider, day", (since[:10],)).fetchall()


def skill_use_days(connection: sqlite3.Connection, *, since: str) -> list[sqlite3.Row]:
    """Skill uses per day and skill from the day of `since` on, oldest day first. Behind the dashboard's Metrics (sd:2119)."""
    return connection.execute(
        "SELECT substr(timestamp, 1, 10) AS day, skill, count(*) AS uses FROM skill_use"
        " WHERE substr(timestamp, 1, 10) >= ? GROUP BY day, skill ORDER BY day, skill", (since[:10],)).fetchall()


def spent_since(connection: sqlite3.Connection, *, since: str) -> list[sqlite3.Row]:
    """The spent cost rows, `run` and `bound` with a `usd`, stamped on or after the day of `since`: `timestamp`, `usd`.

    A coarse bound, as `delivery_notes`; the caller compares each stamp exactly. `run` and `bound` are what Metrics
    counts as spent (`usage`). Behind Today's spend line (sd:6031).
    """
    return connection.execute(
        "SELECT timestamp, usd FROM cost WHERE source IN ('run', 'bound') AND usd IS NOT NULL"
        " AND substr(timestamp, 1, 10) >= ? ORDER BY timestamp, id", (since[:10],)).fetchall()


__all__ += ["skill_use_days", "spend_days", "spent_since"]


def status_change_notes(connection: sqlite3.Connection, *, since: str, until: str) -> list[sqlite3.Row]:
    """Every `status_change` note stamped in [since, until), oldest first, with its item's title, kind and repository.

    The body is the writer's: `opened as <status>` for a new item, `<from> -> <to> by <who>[: reason]` for a move.
    Behind the dashboard's Notes days (sd:2120).
    """
    return connection.execute(
        "SELECT note.id, note.item, note.timestamp, note.body, item.title, item.kind, item.repo"
        " FROM note JOIN item ON item.id = note.item"
        " WHERE note.kind = 'status_change' AND note.timestamp >= ? AND note.timestamp < ?"
        " ORDER BY note.timestamp, note.id", (since, until)).fetchall()


__all__ += ["status_change_notes"]


def session_trail(connection: sqlite3.Connection, session: str, *, limit: int) -> list[sqlite3.Row]:
    """The items `session` filed and the decisions and questions it wrote, newest first, at most `limit` (sd:6023).

    A filed item is its `opened as` status note. A CLI ruling keeps the user as its `session` and the
    session as its `harness_session` (pack sd:6046). Behind `bin/sd-session-trail`, the compact hook.
    """
    return connection.execute(
        "SELECT note.id, note.item, note.timestamp, note.kind, note.body, note.resolved_at, item.title, item.repo"
        " FROM note JOIN item ON item.id = note.item WHERE (note.session = ? OR note.harness_session = ?)"
        " AND (note.kind IN ('decision', 'question')"
        " OR (note.kind = 'status_change' AND substr(note.body, 1, 10) = 'opened as '))"
        " ORDER BY note.id DESC LIMIT ?", (session, session, limit)).fetchall()


__all__ += ["session_trail"]


def ruling_notes(connection: sqlite3.Connection, *, since: str) -> list[sqlite3.Row]:
    """Every `decision` note from `since` on, oldest first, with its item and the question it answered (pack sd:6015).

    `question` is the body of the open item's `question` note a `Ruling on note #<n>:` body names, else None.
    Behind the dashboard's Decide rulings.
    """
    return connection.execute(
        "SELECT note.id, note.item, note.timestamp, note.body, note.session, item.title, item.repo, item.status, "
        "asked.body AS question FROM note JOIN item ON item.id = note.item "
        "LEFT JOIN note AS asked ON asked.id = CAST(substr(note.body, 17, instr(note.body, ':') - 17) AS INTEGER) "
        "AND asked.item = note.item AND asked.kind = 'question' AND note.body LIKE 'Ruling on note #%' "
        "WHERE note.kind = 'decision' AND note.timestamp >= ? ORDER BY note.timestamp, note.id", (since,)).fetchall()


def items_by_ids(connection: sqlite3.Connection, items) -> dict[int, sqlite3.Row]:
    """The id, title, status, repo, kind and fields of each of `items` that exists, by id (pack sd:6019)."""
    items = list(items)
    if not items:
        return {}
    return {row["id"]: row for row in connection.execute(
        f"SELECT id, title, status, repo, kind, fields FROM item WHERE id IN ({', '.join('?' for _ in items)})", items)}


__all__ += ["items_by_ids", "ruling_notes"]


def area_week_rows(connection: sqlite3.Connection, since: str,
                   delivered: Iterable[int] = ()) -> tuple[list[sqlite3.Row], list[sqlite3.Row]]:
    """sd:11194: the items shipped since about `since` or named in `delivered` (`id`, `repo`, `kind`, `fields`,
    `shipped_at`), and the `run` and `bound` cost rows written since about then (`timestamp`, `usd`, `cost_repo`),
    each with the `item`, `repo`, `kind` and `fields` of its build's item, NULL without one. `delivered` is
    the items `today.delivered` found: a task sd-ship closes has a delivery note and no `shipped_at`. The text
    bound is a day early, so a stamp in another offset form is not cut; the caller compares parsed times."""
    early = (datetime.fromisoformat(since.replace("Z", "+00:00")) - timedelta(days=1)).strftime("%Y-%m-%d")
    named = sorted({int(item) for item in delivered})
    shipped = connection.execute(
        "SELECT id, repo, kind, fields, shipped_at FROM item WHERE (shipped_at IS NOT NULL AND shipped_at >= ?)"
        " OR id IN (SELECT value FROM json_each(?)) ORDER BY id", (early, json.dumps(named))).fetchall()
    costs = connection.execute(
        "SELECT cost.timestamp, cost.usd, cost.repo AS cost_repo, item.id AS item, item.repo AS repo,"
        " item.kind AS kind, item.fields AS fields FROM cost"
        " LEFT JOIN build ON build.id = cost.build LEFT JOIN item ON item.id = build.item"
        " WHERE cost.source IN ('run', 'bound') AND cost.timestamp >= ? ORDER BY cost.id", (early,)).fetchall()
    return shipped, costs


__all__ += ["area_week_rows"]


def bill_area_rows(connection: sqlite3.Connection, month: str) -> list[sqlite3.Row]:
    """sd:12604: the month's `run` and `bound` cost rows billed to a listed bill, as `cost_by_bill` sums them
    (`bill`, `usd`, `cost_repo`), each with the `item`, `repo`, `kind` and `fields` of its build's item, NULL without
    one. A row naming no listed bill is `usage_month`'s `unbilled`, no bill's, so it is not read here."""
    return connection.execute(
        "SELECT cost.bill AS bill, cost.usd AS usd, cost.repo AS cost_repo, item.id AS item, item.repo AS repo,"
        " item.kind AS kind, item.fields AS fields FROM cost JOIN bill ON bill.name = cost.bill"
        " LEFT JOIN build ON build.id = cost.build LEFT JOIN item ON item.id = build.item"
        " WHERE cost.source IN ('run', 'bound') AND substr(cost.timestamp, 1, 7) = ? ORDER BY cost.id",
        (month,)).fetchall()


__all__ += ["bill_area_rows"]


#: The lane's key prefix, `sd_lane.KEY_PREFIX`; `;` is the character after `:`, so the two bound one index range.
LANE_KEYS = ("lane:v1:", "lane:v1;")


#: The lane entry states whose items a delivery still holds (`sd_lane`): queued, in its runner, or
#: prepared and waiting for a hand merge (lead ruling on pack sd:7288).
LANE_LIVE = ("pending", "running", "prepared")


#: The status of an entry the lane circuit breaker tripped (pack sd:13602): no runner claims it, and a reader
#: that does not know the word counts it live nowhere. `sd-ship lane release` makes it pending once.
LANE_TRIPPED = "tripped"
#: The statuses that reserve an item, a member or a branch against another build: a live entry, or a tripped one
#: until its release or cancel, as the lane's own `refuse_live` reserves it (lead review round 7 of pack sd:13602).
#: A reader of what will land next reads `LANE_LIVE`; a reader that lets a build start reads this.
LANE_RESERVED = (*LANE_LIVE, LANE_TRIPPED)


def breaker_hold(entry: object) -> str | None:
    """The lane circuit breaker's reason while it holds `entry` (`LANE_TRIPPED`), else None (pack sd:13602):
    such an entry runs nowhere until the lead releases it, or cancels it. A watch ends on it, and its branch
    holds no other build; it still claims its own item and branch against a second enqueue."""
    if not isinstance(entry, dict) or entry.get("status") != LANE_TRIPPED:
        return None
    breaker = entry.get("breaker")
    return (str(breaker["held"]) if isinstance(breaker, dict) and breaker.get("held")
            else "held by the lane circuit breaker: split the item, or release this entry once")


def lane_entries(connection: sqlite3.Connection) -> list[sqlite3.Row]:
    """The latest `checkpoint` row of each lane entry key, every repository's, resolved or not, in no set order.

    `sd_lane.stored` reads one repository's entries for the lane; this reads all of them, for the dashboard's Working
    now (sd:3466). The body is returned as stored, null included: the reader judges its shape. No `ORDER BY`: sorting
    the bodies took the live read from 1.5 ms to 8 ms, and the caller orders what it needs.
    """
    return connection.execute(
        "SELECT key, timestamp, body FROM state WHERE id IN (SELECT MAX(id) FROM state WHERE kind = 'checkpoint'"
        " AND key >= ? AND key < ? GROUP BY key)", LANE_KEYS).fetchall()


def item_lane_entries(connection: sqlite3.Connection, item: int) -> list[tuple[str, int, dict]]:
    """Each lane entry, in every repository's lane, that delivers `item` (`lane_delivered`): its key, its first row id
    (the order the hub took it, as `sd_lane.enqueue_order` reads it) and its latest body, oldest first.

    A row whose body is not a JSON object, or whose `id`, `item` or `closes` is not the shape the lane writes (a
    text id, an integer item or none, a list of integers or none), is skipped: it is no entry of this item's to
    judge, and one malformed row must not stop every move to done (pack sd:8850).
    """
    return lane_entries_by_item(connection).get(item, [])


def lane_entries_by_item(connection: sqlite3.Connection) -> dict[int, list[tuple[str, int, dict]]]:
    """`item_lane_entries` for every item, from one scan: a caller that judges many items reads the lane once.

    Each scan reads every lane body; one per ready item ran the satellite's dispatch tick past its limit
    (sd:12336).
    """
    found: dict[int, list[tuple[str, int, dict]]] = {}
    for row in connection.execute(
            "SELECT state.key, state.body, keys.first FROM state JOIN (SELECT key, MIN(id) AS first, MAX(id) AS last "
            "FROM state WHERE kind = 'checkpoint' AND key >= ? AND key < ? GROUP BY key) AS keys "
            "ON state.id = keys.last", LANE_KEYS):
        try:
            entry = json.loads(row["body"])
        except (TypeError, ValueError):
            continue
        if _lane_shaped(entry):
            for item in lane_delivered(entry):
                if item is not None:
                    found.setdefault(item, []).append((row["key"], row["first"], entry))
    for entries in found.values():
        entries.sort(key=lambda each: each[1])
    return found


def newest_lane_rows(connection: sqlite3.Connection, since: str) -> list[sqlite3.Row]:
    """Each lane entry's newest checkpoint row (`key`, `body`) among the rows stamped at or after `since`, UTC
    (sd:14215)."""
    return connection.execute(
        "SELECT state.key, state.body FROM state JOIN (SELECT MAX(id) AS id FROM state WHERE kind = 'checkpoint' "
        "AND key >= ? AND key < ? AND timestamp >= ? GROUP BY key) AS newest ON state.id = newest.id",
        (*LANE_KEYS, since)).fetchall()


def _lane_shaped(entry: Any) -> bool:
    """Whether a lane body has the `id`, `item` and `closes` shapes `item_lane_entries` reads."""
    def whole(value: Any) -> bool:
        return isinstance(value, int) and not isinstance(value, bool)

    return (isinstance(entry, dict) and isinstance(entry.get("id"), str) and bool(entry["id"])
            and (entry.get("item") is None or whole(entry["item"]))
            and (entry.get("closes") is None or (isinstance(entry["closes"], list)
                                                 and all(whole(each) for each in entry["closes"]))))


def lane_delivered(entry: dict) -> list:
    """The items a lane entry delivers: its own item, then each of its `closes`, once each (pack sd:7288).

    `sd_lane.enqueue_entry` checks this set against teammate runs before its
    push, and `teammate.start` checks a new run's items against it.
    """
    return list(dict.fromkeys([entry.get("item"), *(entry.get("closes") or ())]))


def undelivered_lane(connection: sqlite3.Connection, entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """`entries` as `sd-ship lane list` prints them: without the failed and skipped rows of delivered items (sd:13889).

    An item that failed and then landed kept each failure as a row to fix. A row goes once every item it delivers
    (`lane_delivered`) is `done`; the stored entry stays, as the metrics count it. A row whose branch an unreleased
    build run holds stays too: the dispatch tick ends that run on the failure it reads there. So does a row whose
    items are not the shape the lane writes, which no one can call delivered.
    """
    from .workflow import is_item_id  # `workflow` imports this module

    ended = {index: set(lane_delivered(row)) for index, row in enumerate(entries)
             if row.get("status") in ("failed", "skipped") and _lane_shaped(row)}
    wanted = sorted({item for items in ended.values() for item in items if is_item_id(item)})
    if not wanted:
        return entries
    done = {row[0] for row in connection.execute(
        "SELECT item.id FROM item JOIN json_each(?) AS wanted ON item.id = wanted.value WHERE item.status = 'done'",
        (json.dumps(wanted),))}
    held = {row[0] for row in connection.execute(
        "SELECT branch FROM runner_run WHERE released_at IS NULL AND branch IS NOT NULL")}
    return [row for index, row in enumerate(entries)
            if not (index in ended and ended[index] <= done and row.get("branch") not in held)]


def lane_reviewers(entry: dict[str, Any]) -> str | None:
    """Who a lane entry held for approval waits on (sd:12463): `reviewers @a, @b` from the names `sd-ship` asked,
    `reviewers: none requested` when it asked none, plain `reviewers` for an entry that kept no list. None for an
    entry not held for approval (`code` `approval_required`). Queue's row and `sd today` Queues read this."""
    if entry.get("code") != "approval_required":
        return None
    named = entry.get("reviewers")
    if not isinstance(named, list):
        return "reviewers"
    named = [" ".join(name.split()) for name in named if isinstance(name, str) and name.strip()]
    return f"reviewers {', '.join(named)}" if named else "reviewers: none requested"


def stale_lane_ended(entries: list[dict[str, Any]], item: int, order: dict[str, int]) -> list[dict[str, Any]]:
    """`item`'s failed and skipped entries newer than its newest merged or prepared one, newest first (pack sd:5838).

    `sd_lane.cancel` and an item's move to done (`writes.cancel_done_lane`, pack sd:8850) clear these.

    Only when its newest entry by `order` (`enqueue_order`) that is not
    cancelled is failed or skipped, and none is pending or running.
    Landing reads the same newest entry: it skips cancelled ones, such as
    a retry cancelled while pending, so an older failed one would take the
    place of the one cancelled. One before a merge or a prepared entry is
    history and stays.
    """
    mine = sorted((row for row in entries if row.get("item") == item and row.get("status") != "cancelled"),
                  key=lambda row: order.get(row["id"], 0), reverse=True)
    if (not mine or mine[0].get("status") not in ("failed", "skipped")
            or any(row.get("status") in ("pending", "running") for row in mine)):
        return []
    ended = []
    for row in mine:
        if row.get("status") in ("merged", "prepared"):
            break
        ended.append(row)
    return ended


def build_runs(connection: sqlite3.Connection) -> list[sqlite3.Row]:
    """Every build run's `outcome`, `detail`, `created_at` and `updated_at`, ended or not, in no set order (pack sd:6744).

    A build run is a `runner_run` whose build has the `build` scope; behind `sd reports health`.
    """
    return connection.execute(
        "SELECT runner_run.outcome, runner_run.detail, runner_run.created_at, runner_run.updated_at FROM runner_run"
        " JOIN build ON build.id = runner_run.build WHERE build.scope = 'build'").fetchall()


def launch_notes(connection: sqlite3.Connection, prefix: str) -> list[sqlite3.Row]:
    """Every `comment` note whose body starts with `prefix`, on an item of any kind that is not done, oldest first.

    Resolved notes are kept. Behind the dashboard's Working now (sd:3466), which passes the prefix of the note the
    dashboard's Fix writes when it launches a session.
    """
    return connection.execute(
        "SELECT note.id, note.item, note.timestamp, note.body FROM note JOIN item ON item.id = note.item"
        " WHERE note.kind = 'comment' AND substr(note.body, 1, ?) = ? AND item.status != 'done' ORDER BY note.id",
        (len(prefix), prefix)).fetchall()


__all__ += ["LANE_LIVE", "LANE_RESERVED", "LANE_TRIPPED", "breaker_hold", "build_runs", "item_lane_entries", "lane_delivered",
            "lane_entries", "lane_reviewers", "launch_notes", "stale_lane_ended", "undelivered_lane"]


def ref_items(connection: sqlite3.Connection, prefix: str) -> list[sqlite3.Row]:
    """The `id`, `external_id`, `status`, `title` and `repo` of each `task-ref` item whose ref starts with `prefix`
    (sd:9505, the sweep; sd:10915, the Queue view's advisory filter)."""
    return connection.execute(
        "SELECT id, external_id, status, title, repo FROM item WHERE source IS 'task-ref' AND substr(external_id, 1, ?) IS ?"
        " ORDER BY id", (len(prefix), prefix)).fetchall()


__all__ += ["ref_items"]


#: The build steps a run reaches only past a clean review (sd:10401).
PAST_REVIEW = ("enqueuing", "enqueued", "checking", "cleaning")


def _number(value: Any) -> float:
    """A cost figure a receipt holds, or 0: bool, text, NaN and inf are none."""
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and value == value \
        and abs(value) != float("inf") else 0.0


def lane_entry_steps(connection: sqlite3.Connection, key: str) -> list[sqlite3.Row]:
    """One lane entry's history rows, oldest first: each row's `timestamp` and its body's `status`, `step` and
    `started` (`started_at`), the shape `sd_lane.prepare_spans` reads (sd:11155); `fault`, the `at` of the
    row's `checkout_fault`, which says a put-back ended a claim before it prepared; and the row's `reason` and
    `code`, which say how it ended before a hand-back (`build._hand_back`) rewrote it; and `preparing` and
    `placed`, a train's member-prepare marks, which `sd_lane.train_spans` reads, `train`, the status of the
    entry's train record, and `reconciled`, set when a claim's prepare read a landed merge back (sd:11164)."""
    return connection.execute(
        "SELECT timestamp, json_extract(body, '$.status') AS status, json_extract(body, '$.step') AS step, "
        "json_extract(body, '$.started_at') AS started, json_extract(body, '$.checkout_fault.at') AS fault, "
        "json_extract(body, '$.reason') AS reason, json_extract(body, '$.code') AS code, "
        "json_extract(body, '$.train_preparing') AS preparing, json_extract(body, '$.train_placed') AS placed, "
        "json_extract(body, '$.train.status') AS train, json_extract(body, '$.reconciled') AS reconciled "
        "FROM state WHERE kind = 'checkpoint' AND key = ? ORDER BY id",
        (key,)).fetchall()


def notes_opening(connection: sqlite3.Connection, opening: str, *, since: str | None = None,
                  items: Iterable[int] | None = None) -> list[sqlite3.Row]:
    """Notes whose body opens with `opening`, oldest first: `id`, `item`, `timestamp`, `body`; from `since` on, on
    `items` only when given. The opening is a LIKE prefix, so it ignores case and reads `_` and `%` loosely: the
    caller matches the body exactly (sd:11155)."""
    asked = list(items) if items is not None else None
    if asked == []:
        return []
    where: list[str] = ["body LIKE ?"]
    values: list[Any] = [opening + "%"]
    if since is not None:
        where.append("timestamp >= ?")
        values.append(since)
    if asked:
        where.append(f"item IN ({', '.join('?' for _ in asked)})")
        values += asked
    return connection.execute(f"SELECT id, item, timestamp, body FROM note WHERE {' AND '.join(where)} "
                              "ORDER BY timestamp, id", values).fetchall()


def body_text(body: str | None) -> str:
    """An item body's text: the store keeps it as JSON (`writes.create_item`), `{"text": ...}` for a task, so this
    is that `text`; any other body, JSON or not, is the stored string as it is."""
    try:
        decoded = json.loads(body or "")
    except (ValueError, RecursionError):
        decoded = None
    return decoded["text"] if isinstance(decoded, dict) and isinstance(decoded.get("text"), str) else body or ""


def items_created_since(connection: sqlite3.Connection, since: str) -> list[dict[str, Any]]:
    """Items created from `since` on: `id`, `title`, `body`, `external_id`, `created_at` (the fix rate, sd:11191);
    `body` is its text (`body_text`), not the stored JSON, so a pattern reads it as it was written."""
    return [{**dict(row), "body": body_text(row["body"])} for row in connection.execute(
        "SELECT id, title, body, external_id, created_at FROM item WHERE created_at >= ?", (since,))]


def asks_and_rulings(connection: sqlite3.Connection, since: str) -> list[sqlite3.Row]:
    """Every question, decision and `On note #` comment of each item with a question or decision from `since` on,
    by item then id: `id`, `item`, `timestamp`, `kind`, `body`, `session`, `harness_session` (sd:11193, sd:14378)."""
    return connection.execute(
        "SELECT note.id, note.item, note.timestamp, note.kind, note.body, note.session, note.harness_session FROM note "
        "JOIN (SELECT DISTINCT item FROM note WHERE kind IN ('question', 'decision') AND timestamp >= ?) AS touched "
        "ON touched.item = note.item WHERE note.kind IN ('question', 'decision') "
        "OR (note.kind = 'comment' AND note.body LIKE 'On note #%') ORDER BY note.item, note.id", (since,)).fetchall()


__all__ += ["asks_and_rulings", "body_text", "items_created_since"]


def build_on(connection: sqlite3.Connection, item: int, branch: str) -> sqlite3.Row | None:
    """`item`'s build in the bundle whose build run worked on `branch`, the branch a lane entry names:
    `id`, `parent`, `result`; or None, as for a branch no build run made (sd:11155). The run's stored branch names
    the bundle that delivered, not the newest build queued before the landing: a later one may be cancelled."""
    return connection.execute(
        "SELECT build.parent, build.id, build.result FROM runner_run JOIN build "
        "ON build.id = runner_run.build OR build.parent = runner_run.build "
        "WHERE runner_run.branch = ? AND build.item = ? AND build.scope = 'build' "
        "ORDER BY runner_run.created_at DESC, runner_run.run DESC LIMIT 1", (branch, item)).fetchone()


def build_bundle(connection: sqlite3.Connection, lead: int) -> dict[str, Any] | None:
    """A build bundle by its lead build (sd:11155): `lead` (`id`, `item`, `queued_at`, its item's `repo`),
    `members` (each build's `item` and `result`, the lead first, then by id; a member a retry cancelled keeps
    its row) and `runs` (the lead's build runs' `id`, `start_step`, `created_at` and `released_at`, in run order); None when no
    such build."""
    row = connection.execute("SELECT build.id, build.item, build.queued_at, item.repo FROM build "
                             "JOIN item ON item.id = build.item WHERE build.id = ?", (lead,)).fetchone()
    if row is None:
        return None
    return {"lead": row,
            "members": connection.execute("SELECT item, result FROM build WHERE id = ? OR parent = ? "
                                          "ORDER BY id != ?, id", (lead, lead, lead)).fetchall(),
            "runs": connection.execute("SELECT id, start_step, created_at, released_at FROM runner_run WHERE build = ? "
                                         "ORDER BY run",
                                       (lead,)).fetchall()}


__all__ += ["build_on", "build_bundle", "lane_entry_steps", "notes_opening"]


def _run_rounds(run: sqlite3.Row, prev: sqlite3.Row | None) -> tuple[int, bool]:
    """Build run `run`'s blocking rounds and whether it got past review clean, `prev` the run before it in run order:
    a loss or usage-limit retry resumes the same builder session, so the rounds it carried over count once."""
    last = prev if prev is not None and prev["build"] == run["build"] \
        and run["session_id"] is not None and run["session_id"] == prev["session_id"] else None
    blocking = max(0, (run["review_round"] or 0) - ((last["review_round"] or 0) if last is not None else 0))
    return blocking, run["step"] in PAST_REVIEW and not (last is not None and last["step"] in PAST_REVIEW)


def _receipt_passes(receipt: dict[str, Any]) -> list[Any]:
    """A ship receipt's review passes, those a restart set aside too."""
    restarts = receipt.get("superseded_reviews")
    return [*(receipt.get("passes") or [] if isinstance(receipt.get("passes"), list) else []),
            *(each for restart in (restarts if isinstance(restarts, list) else []) if isinstance(restart, dict)
              and isinstance(restart.get("passes"), list) for each in restart["passes"])]


def _pass_cost(each: dict[str, Any]) -> tuple[int, int, float]:
    """One ship review pass's reviewer cost: input and output tokens and API-equivalent USD, 0 for a figure not held."""
    tokens_in, tokens_out, usd = 0, 0, 0.0
    report = each.get("report")
    outcomes = report.get("outcomes") if isinstance(report, dict) else None
    for outcome in outcomes if isinstance(outcomes, list) else []:
        cost = outcome.get("cost") if isinstance(outcome, dict) else None
        if isinstance(cost, dict):
            tokens_in += int(_number(cost.get("input_tokens")))
            tokens_out += int(_number(cost.get("output_tokens")))
            usd += _number(cost.get("usd"))
    return tokens_in, tokens_out, usd


def _ship_receipts(connection: sqlite3.Connection) -> Iterator[dict[str, Any]]:
    """Each ship receipt, its newest checkpoint, that parses as an object."""
    for (body,) in connection.execute(
            "SELECT state.body FROM state JOIN (SELECT MAX(id) AS last FROM state WHERE kind = 'checkpoint' "
            "AND key LIKE 'ship:%' GROUP BY key) AS keys ON state.id = keys.last"):
        try:
            receipt = json.loads(body)
        except (TypeError, ValueError, RecursionError):
            continue
        if isinstance(receipt, dict):
            yield receipt


def lane_costs_by_merge(connection: sqlite3.Connection) -> dict[tuple[str, str, str], dict[str, Any]]:
    """Per merged pull request, its ship receipt's reviewer cost over every pass, those a restart set aside too
    (sd:11192): `tokens_in`, `tokens_out` and `usd`, a delivery's lane cost. The key is the receipt's
    `(repository, branch, merge_commit)`, which a lane entry holds too: a branch name alone is not one pull request's,
    as two repositories, or two pull requests in turn, may share it. A receipt that never merged delivered nothing."""
    out: dict[tuple[str, str, str], dict[str, Any]] = {}
    for receipt in _ship_receipts(connection):
        repository, branch, commit = receipt.get("repository"), receipt.get("branch"), receipt.get("merge_commit")
        if not (isinstance(repository, str) and isinstance(branch, str) and isinstance(commit, str)
                and repository and branch and commit):
            continue
        row = out.setdefault((repository, branch, commit), {"tokens_in": 0, "tokens_out": 0, "usd": 0.0})
        for each in _receipt_passes(receipt):
            if isinstance(each, dict):
                tokens_in, tokens_out, usd = _pass_cost(each)
                row["tokens_in"] += tokens_in
                row["tokens_out"] += tokens_out
                row["usd"] += usd
    return out


def run_cost_rows(connection: sqlite3.Connection, runs: Iterable[str]) -> dict[str, list[sqlite3.Row]]:
    """Per build run id, its `run` and `bound` cost rows, as `build.run_spent` sums them (sd:11192): `timestamp`,
    `tokens_in`, `tokens_out` and `usd`, oldest first."""
    wanted = list(runs)
    out: dict[str, list[sqlite3.Row]] = {}
    if not wanted:
        return out
    for row in connection.execute(
            f"SELECT pass, timestamp, tokens_in, tokens_out, usd FROM cost WHERE source IN ('run', 'bound') "
            f"AND pass IN ({', '.join('?' for _ in wanted)}) ORDER BY timestamp, id", wanted):
        out.setdefault(row["pass"], []).append(row)
    return out


def bundle_rounds(connection: sqlite3.Connection, lead: int, runs: Iterable[str]) -> dict[str, int]:
    """One delivery's build rounds (sd:11155), as `review_costs` counts an item's: `runs`, the lead build
    `lead`'s build runs with those ids, and their `blocking` and `clean` rounds. An item's other builds are
    not this delivery's; its lane reviews are `lane_reviews_by_merge`."""
    wanted, out, prev = set(runs), {"runs": 0, "blocking": 0, "clean": 0}, None
    for run in connection.execute("SELECT id, build, review_round, session_id, step FROM runner_run "
                                  "WHERE build = ? ORDER BY run", (lead,)):
        blocking, clean = _run_rounds(run, prev)
        prev = run
        if run["id"] in wanted:
            out["runs"] += 1
            out["blocking"] += blocking
            out["clean"] += int(clean)
    return out


def lane_reviews_by_merge(connection: sqlite3.Connection) -> dict[tuple[str, str, str], int]:
    """Per (repository, branch, merge commit), the review passes of its ship receipts, those a restart set aside
    too (sd:11155): a build bundle's lane rounds, read once for every bundle. A branch name alone is shared by
    another repository's pull request or an earlier one (sd:11225); a receipt with no merge commit is none."""
    out: dict[tuple[str, str, str], int] = {}
    for (body,) in connection.execute(
            "SELECT state.body FROM state JOIN (SELECT MAX(id) AS last FROM state WHERE kind = 'checkpoint' "
            "AND key LIKE 'ship:%' GROUP BY key) AS keys ON state.id = keys.last"):
        try:
            receipt = json.loads(body)
        except (TypeError, ValueError, RecursionError):
            continue
        if not isinstance(receipt, dict):
            continue
        repository, branch, commit = (receipt.get(field) for field in ("repository", "branch", "merge_commit"))
        if isinstance(repository, str) and isinstance(branch, str) and isinstance(commit, str) \
                and repository and branch and commit:
            key = (repository, branch, commit)
            out[key] = out.get(key, 0) + sum(isinstance(each, dict) for each in _receipt_passes(receipt))
    return out


__all__ += ["bundle_rounds", "lane_costs_by_merge", "lane_reviews_by_merge", "run_cost_rows"]


def review_costs(connection: sqlite3.Connection, items: Iterable[int] | None = None) -> dict[int, dict[str, Any]]:
    """Per item, every review round its runs went through and what they cost (sd:10401), from data already held.

    Build rounds, per build run of a bundle the item was in: `runner_run.review_round`, the rounds that left
    blockers, less what a loss or usage-limit retry carried over (it resumes the same builder session), plus one
    clean round for a run that got past review to the lane, unless it resumed one that already had. Lane rounds:
    each pass of the item's ship receipts, those a restart set aside too, and each pass whose recorded closing
    set names it (sd:13131); `lane_blocking`, those whose report blocked (sd:12832). Cost: the build runs' `run`
    and `bound` cost rows, as `build.run_spent` sums them, and each lane pass's reviewer cost; a bundle's run counts for each of
    its items. The builder's own review records no cost (sd:10400)."""
    from .runner import ALONE

    wanted = None if items is None else set(items)
    # Per lead, its members with the last run each is in: a member cancelled on its own (`ALONE`) is in the
    # released runs up to its `run_count` and no later one, as `build.run` reads a run's bundle (lane review).
    leads: dict[int, list[tuple[int, int | None]]] = {}
    for row in connection.execute("SELECT id, item, parent, result, run_count FROM build WHERE scope = 'build'"):
        if wanted is None or row["item"] in wanted:
            alone = row["parent"] is not None and (row["result"] or "").startswith(ALONE)
            leads.setdefault(row["parent"] or row["id"], []).append(
                (row["item"], (row["run_count"] or 0) if alone else None))
    spent = {row["pass"]: row for row in connection.execute(
        "SELECT pass, SUM(tokens_in) AS tokens_in, SUM(tokens_out) AS tokens_out, SUM(usd) AS usd FROM cost "
        "WHERE source IN ('run', 'bound') AND pass IS NOT NULL GROUP BY pass")}
    out: dict[int, dict[str, Any]] = {}

    def entry(item: int) -> dict[str, Any]:
        return out.setdefault(item, {"item": item, "runs": 0, "blocking": 0, "clean": 0, "lane": 0,
                                     "lane_blocking": 0, "rounds": 0, "tokens_in": 0, "tokens_out": 0, "usd": 0.0})

    prev: sqlite3.Row | None = None
    for run in connection.execute(
            "SELECT id, build, run, review_round, session_id, step, released_at FROM runner_run "
            "WHERE build IN (SELECT id FROM build WHERE scope = 'build') ORDER BY build, run"):
        blocking, clean = _run_rounds(run, prev)
        prev = run
        cost = spent.get(run["id"])
        for item, last_run in leads.get(run["build"], ()):
            if last_run is not None and (run["released_at"] is None or run["run"] > last_run):
                continue
            row = entry(item)
            row["runs"] += 1
            row["blocking"] += blocking
            row["clean"] += int(clean)
            if cost is not None:
                row["tokens_in"] += cost["tokens_in"] or 0
                row["tokens_out"] += cost["tokens_out"] or 0
                row["usd"] += cost["usd"] or 0.0
    for (body,) in connection.execute(
            "SELECT state.body FROM state JOIN (SELECT MAX(id) AS last FROM state WHERE kind = 'checkpoint' "
            "AND key LIKE 'ship:%' GROUP BY key) AS keys ON state.id = keys.last"):
        try:
            receipt = json.loads(body)
        except (TypeError, ValueError, RecursionError):
            continue
        # Each pass charges the receipt's own item and the co-delivered items its own record names (sd:13131):
        # the receipt keeps only its newest closing sets, so no set says which passes an item received. A pass
        # recorded before sd:13131 names none and charges the receipt's item alone.
        owner = receipt.get("item") if isinstance(receipt, dict) else None
        if type(owner) is not int:
            continue
        for each in _receipt_passes(receipt):
            if not isinstance(each, dict):
                continue
            closing = each.get("closing")
            charged = {owner, *(number for number in (closing if isinstance(closing, list) else [])
                                if type(number) is int)}
            report = each.get("report")
            blocked = int(isinstance(report, dict) and report.get("status") == "blocking")
            tokens_in, tokens_out, usd = _pass_cost(each)
            for item in charged:
                if wanted is not None and item not in wanted:
                    continue
                row = entry(item)
                row["lane"] += 1
                row["lane_blocking"] += blocked
                row["tokens_in"] += tokens_in
                row["tokens_out"] += tokens_out
                row["usd"] += usd
    for row in out.values():
        row["rounds"] = row["blocking"] + row["clean"] + row["lane"]
        row["usd"] = round(row["usd"], 2)
    return out


def review_generation(connection: sqlite3.Connection) -> int:
    """The newest `ship:` or `ship-adjudication:` checkpoint's id, 0 for none: a review saved, run again or
    adjudicated moves it, so a reader that kept a review's answer knows to read it again (sd:10814).
    Not in `ship`: `adjudicator_binding` hashes that file, so a read there voids adjudications."""
    row = connection.execute("SELECT max(id) FROM state WHERE kind = 'checkpoint' AND (key >= 'ship:' "
                             "AND key < 'ship;' OR key >= 'ship-adjudication:' "
                             "AND key < 'ship-adjudication;')").fetchone()
    return int(row[0] or 0) if row else 0


__all__ += ["review_generation"]


#: What became of a blocking finding (sd:11190), in the order the Metrics page shows them.
OUTCOMES = ("fixed", "rejected", "filed", "open")


def _folded(text: Any) -> str:
    return " ".join(text.split()).casefold() if isinstance(text, str) else ""


def _blocking(findings: Any) -> list[dict[str, Any]]:
    return [row for row in findings if isinstance(row, dict) and row.get("disposition") == "blocking"] \
        if isinstance(findings, list) else []


#: The notes `sd-review` appends to a downgraded finding's summary (`dispose`): `[advisory: ...]`, `[downgraded: ...]`.
_NOTES = re.compile(r"(?:\s*\[(?:advisory|downgraded): [^\]]*\])+\s*$")


def _place(row: dict[str, Any]) -> tuple[Any, str, str]:
    """Its backend, path and summary folded, without a downgrade note: a noted repeat is the same finding."""
    summary = row.get("summary")
    return row.get("backend"), str(row.get("path")), _folded(_NOTES.sub("", summary) if isinstance(summary, str) else summary)


#: One completed pass: its start, who read it (`reviewed_by`), every finding it raised, whether that list
#: is whole, and its blocking findings.
_Pass = tuple[str, frozenset[str], list[dict[str, Any]], bool, list[dict[str, Any]]]


def _repeats(known: list[Any], found: list[Any]) -> dict[int, int]:
    """Which of the `known` copies' lines each `found` line repeats, by index: an equal line first, then the
    rest in order, as a line moves when code above it changes. A copy is the one its line names (sd:11369)."""
    left, paired, rest = list(range(len(known))), {}, []
    for index, line in enumerate(found):
        match = next((one for one in left if known[one] == line), None)
        if match is None:
            rest.append(index)
        else:
            left.remove(match)
            paired[index] = match
    paired.update(zip(rest, left, strict=False))  # a copy left over is not repeated; a row left over is new
    return paired


def _repeated(lines: dict[tuple[Any, str, str], list[tuple[int, Any, int]]], place: tuple[Any, str, str],
              nth: int, at: int, rows: list[dict[str, Any]]) -> bool:
    """Whether pass `at`'s `rows` repeat the nth copy at `place` of those `lines` knows by then."""
    known = [(one, line) for one, line, first in lines.get(place, []) if first <= at]
    found = [row.get("line") for row in rows if place in _places(row)]
    return nth in {known[one][0] for one in _repeats([line for _, line in known], found).values()}


def _status(report: dict[str, Any]) -> Any:
    """A report's review status: a `gate_failed` one whose review completed and cleared keeps its
    `cleared_status` (sd:2721), as its review judged the findings though the gate failed (sd:11369)."""
    status = report.get("status")
    return report.get("cleared_status") if status == "gate_failed" and report.get("cleared_status") in (
        "clean", "advisory") else status


def _places(row: dict[str, Any]) -> list[tuple[Any, str, str]]:
    """Its `_place` for each backend that raised it, its own first: `sd-review` merges one finding two
    providers raise into one row and names them all in `backends` (sd:11410)."""
    named = row.get("backends")
    _backend, path, summary = _place(row)
    return [(backend, path, summary) for backend in dict.fromkeys([row.get("backend"), *(
        name for name in (named if isinstance(named, list) else []) if isinstance(name, str))])]


def _completed(stamp: str, report: dict[str, Any], *, whole: bool) -> _Pass | None:
    """A completed review as a `_Pass`, else None: a pass that failed, was refused or unavailable judged nothing,
    so it neither raises a finding nor shows one fixed. `whole`: its findings list every one it raised, any
    disposition; a lead record keeps a blocking review's blockers alone, so only a clean one is whole."""
    found, readers = report.get("findings", []), report.get("reviewed_by")
    if _status(report) not in ("clean", "advisory", "blocking") or not isinstance(found, list):
        return None
    rows = [row for row in found if isinstance(row, dict)]
    return (stamp, frozenset(name for name in readers if isinstance(name, str)) if isinstance(readers, list)
            else frozenset(), rows, whole, _blocking(rows))


def _review_streams(connection: sqlite3.Connection,
                    since: str) -> dict[str, tuple[str, tuple[Any, ...], list[_Pass]]]:
    """Every review stream that ran at or after `since`, read whole: the lead's `review:v1:` checkpoints and each
    `ship:` receipt's passes, each `(source, its ruling stream, its completed passes oldest first)`."""
    # Each stream: (source, its ruling stream, its passes oldest first). A stream that ran in the window is
    # read whole, so a repeat of a finding first raised before `since` is no new one (lane review, build/sd-2446).
    streams: dict[str, tuple[str, tuple[Any, ...], list[_Pass]]] = {}
    for key, stamp, body in connection.execute(
            "SELECT key, timestamp, body FROM state WHERE kind = 'checkpoint' AND key IN (SELECT key FROM state "
            "WHERE kind = 'checkpoint' AND key LIKE 'review:v1:%' AND timestamp >= ?) ORDER BY id", (since,)):
        try:
            value = json.loads(body)
        except (TypeError, ValueError, RecursionError):
            continue
        if isinstance(value, dict) and (one := _completed(stamp, value, whole=_status(value) == "clean")):
            streams.setdefault(key, ("lead", ("lead", value.get("repository"), value.get("branch")), []))[2].append(one)
    for key, body in connection.execute(
            "SELECT state.key, state.body FROM state JOIN (SELECT MAX(id) AS last FROM state WHERE kind = 'checkpoint' "
            "AND key LIKE 'ship:%' GROUP BY key) AS keys ON state.id = keys.last WHERE state.timestamp >= ?", (since,)):
        try:
            receipt = json.loads(body)
        except (TypeError, ValueError, RecursionError):
            continue
        if not isinstance(receipt, dict):
            continue
        passes = []
        for each in _receipt_passes(receipt):
            report = each.get("report") if isinstance(each, dict) else None
            if isinstance(report, dict) and (one := _completed(str(each.get("started_at") or ""), report, whole=True)):
                passes.append(one)
        streams[key] = ("lane", ("lane", key), sorted(passes, key=lambda p: p[0]))
    return streams


def reviewer_accuracy(connection: sqlite3.Connection, since: str) -> dict[str, Any]:
    """Per reviewer, what became of the blocking findings it first raised at or after `since` (sd:11190).

    A reviewer is the review's source and the finding's `backend`: `lead codex` for the lead's `sd-review
    --scope branch` (`review:v1:` checkpoints), `lane codex` for a lane prepare's pass (`ship:` receipts).
    A finding is one backend, path and summary, folded, its downgrade note dropped, per review stream (a lead's,
    an item's receipt), counted once at its first pass; two a pass raises at one place are two copies, and a
    later row at the place repeats the copy at its line, else the next one left in order (`_repeats`, sd:11369).
    A merged finding is raised by each provider its `backends` names (sd:11410) and counts for its first.
    It is `rejected` when the branch's newest accepted
    `sd-ship adjudicate` record of its copy in its stream (a lead ruling for the lead's, the receipt's for a
    lane's), from its backend, says `rebutted`, `filed` when it says `parked`, unless a pass of the stream after
    the ruling blocks on that copy again: the gate reopened it (sd:11369). It is `fixed` when the last later
    completed pass of its stream that its reviewer read (`reviewed_by`) lists every finding it raised and
    repeats no copy of it, and no provider that raised it repeats it in the last later pass it read or any pass
    after it, a failed answer's kept blocker too (sd:12581);
    else `open`: another reviewer's silence, or a record that keeps blockers alone, proves no fix.
    A `gate_failed` pass whose review cleared is a completed one (sd:2721).
    A ruling a newer accepted record of that copy gives another disposition no longer counts (sd:11352).
    A stream is deduplicated whole before the `since` cutoff. A body that does not read counts nothing.
    """
    # per stream and place, each ruled copy's line: its newest ruling
    ruled: dict[tuple[tuple[Any, ...], Any, str, str], dict[Any, tuple[str, datetime | None]]] = {}
    for where, stamp, body in connection.execute(
            "SELECT key, timestamp, body FROM state WHERE kind = 'checkpoint' AND key LIKE "
            "'ship-adjudication%' ORDER BY id"):
        try:
            value = json.loads(body)
        except (TypeError, ValueError, RecursionError):
            continue
        proposal = value.get("proposal") if isinstance(value, dict) and value.get("decision") == "accepted" else None
        bindings = proposal.get("bindings") if isinstance(proposal, dict) else None
        rows = proposal.get("findings") if isinstance(proposal, dict) else None
        if not isinstance(bindings, dict) or not isinstance(rows, list):
            continue
        # its stream: a lead ruling (`recorded_key`) the branch's lead reviews, else its receipt's `ship:` key
        lead = bindings.get("source") == "lead-review" or str(where).startswith("ship-adjudication:lead:")
        stream = ("lead", bindings.get("repository"), bindings.get("branch")) if lead else (
            "lane", "ship:" + str(where).removeprefix("ship-adjudication:"))
        for row in rows:
            raw = row.get("raw_finding") if isinstance(row, dict) else None
            if not isinstance(raw, dict):
                continue
            # the newest record of a copy decides: a later other disposition voids an older ruling (sd:11352)
            given = row.get("response_disposition")
            outcome = {"rebutted": "rejected", "parked": "filed"}.get(given) if isinstance(given, str) else None
            if outcome:
                ruled.setdefault((stream, *_place(raw)), {})[raw.get("line")] = (
                    outcome, _parse(stamp if isinstance(stamp, str) else None))
            else:
                ruled.get((stream, *_place(raw)), {}).pop(raw.get("line"), None)
    streams = _review_streams(connection, since)

    counts: dict[str, dict[str, int]] = {}
    for source, stream, passes in streams.values():
        # each copy's line at its first pass, by place: (its nth, line, that pass's index)
        lines: dict[tuple[Any, str, str], list[tuple[int, Any, int]]] = {}
        new: list[tuple[int, dict[str, Any], dict[tuple[Any, str, str], int]]] = []
        seen: set[tuple[tuple[Any, str, str], int]] = set()
        for index, (stamp, _readers, _raised, _whole, findings) in enumerate(passes):
            copies: Counter[tuple[Any, str, str]] = Counter()
            for row in findings:
                places = _places(row)
                nth = copies[places[0]]  # the nth blocker at this place in this pass: each is its own (sd:11369)
                if (places[0], nth) in seen:
                    copies.update(places)
                    continue
                # before the cutoff: its first pass decides whether it is new; every provider that raised
                # it raised this one, so a pass that names another first repeats it (sd:11410)
                for each in places:
                    if (each, copies[each]) not in seen:
                        seen.add((each, copies[each]))
                        lines.setdefault(each, []).append((copies[each], row.get("line"), index))
                if stamp >= since:
                    new.append((index, row, {each: copies[each] for each in places}))
                copies.update(places)

        for index, row, nths in new:
            place = next(iter(nths))  # its own provider's
            known = [(one, line) for one, line, _first in lines[place]]
            rulings = list(ruled.get((stream, *place), {}).items())
            pairs = _repeats([line for _, line in known], [line for line, _ruling in rulings])
            ruling = next((rulings[which][1] for which, one in pairs.items() if known[one][0] == nths[place]), None)
            # a ruling holds unless a pass after it blocks on its copy again; an unread stamp reopens nothing
            if ruling and (ruling[1] is None or not any(
                    (at := _parse(each[0])) is not None and at > ruling[1]
                    and _repeated(lines, place, nths[place], later, each[4]) for later, each in enumerate(passes))):
                outcome = ruling[0]
            else:
                read = {one: [later for later in range(index + 1, len(passes)) if one[0] in passes[later][1]]
                        for one in nths}  # what each provider that raised it read after
                # a fix is read in `reviewed_by` alone; a repeat counts in its last read pass and in any pass after,
                # where a failed answer's kept blocker is no read but still raises it (sd:12581)
                outcome = "fixed" if read[place] and passes[read[place][-1]][3] and not any(
                    _repeated(lines, one, nths[one], later, passes[later][2])
                    for one in nths for later in range(read[one][-1] if read[one] else index + 1, len(passes))) \
                    else "open"
            reviewer = f"{source} {row.get('backend') or 'unnamed'}"
            counts.setdefault(reviewer, dict.fromkeys(OUTCOMES, 0))[outcome] += 1
    reviewers: list[dict[str, Any]] = [{"reviewer": name, **row, "total": sum(row.values())}
                                       for name, row in sorted(counts.items())]
    total = {name: sum(int(row[name]) for row in reviewers) for name in (*OUTCOMES, "total")}
    return {"since": since, "reviewers": reviewers, "total": total}


__all__ += ["OUTCOMES", "reviewer_accuracy"]


def repeat_blockers(connection: sqlite3.Connection, since: str) -> dict[str, Any]:
    """sd:12591: the blocking rounds, completed passes with a blocker started at or after `since`, and how many of
    them raised a blocker an earlier pass of the same stream raised: the same path and folded summary, whichever
    provider raised it (`_places`). A stream is read whole, so a repeat of a blocker from before `since` counts."""
    rounds = repeated = 0
    for _source, _stream, passes in _review_streams(connection, since).values():
        earlier: set[tuple[str, str]] = set()
        for stamp, _readers, _raised, _whole, findings in passes:
            places = {(path, summary) for row in findings for _backend, path, summary in _places(row)}
            if findings and stamp >= since:
                rounds += 1
                repeated += bool(places & earlier)
            earlier |= places
    return {"since": since, "rounds": rounds, "repeated": repeated}


def merged_pulls(connection: sqlite3.Connection, since: str) -> list[sqlite3.Row]:
    """sd:12591: the GitHub pull requests the shadow sync saw merged at or after `since` (`repo`, `number`, `branch`,
    `merged_at`), oldest first."""
    return connection.execute(
        "SELECT repo, number, branch, merged_at FROM shadow WHERE kind = 'pull' AND merged_at IS NOT NULL"
        " AND merged_at >= ? ORDER BY merged_at, id", (since,)).fetchall()


__all__ += ["merged_pulls", "repeat_blockers"]


def last_status_changes(connection: sqlite3.Connection, items: Iterable[int]) -> dict[int, str]:
    """Each of `items`' newest `status_change` note stamp, by item; an item with none is absent (sd:11187)."""
    items = list(items)
    if not items:
        return {}
    return {row["item"]: row["at"] for row in connection.execute(
        "SELECT item, MAX(timestamp) AS at FROM note WHERE kind = 'status_change'"
        f" AND item IN ({', '.join('?' for _ in items)}) GROUP BY item", items)}


__all__ += ["last_status_changes"]


#: sd:13613. A reader whose last `PROVIDER_STREAK` counted answers were unusable sits out `PROVIDER_COOLDOWN` after
#: the last of them, then is tried again; `PROVIDER_DAYS` is the window Health's failure rate and the streak read.
PROVIDER_STREAK, PROVIDER_COOLDOWN, PROVIDER_DAYS = 3, timedelta(hours=1), 14
#: An answer that counts: usable (`clean`, `findings`) or not (`unavailable`). A rate limit, refusal or skip is no
#: answer, so it neither breaks a streak nor adds to one.
PROVIDER_COUNTED = {"clean": False, "findings": False, "unavailable": True}
#: Every review pass's outcomes in each ship receipt's newest checkpoint, the lead's and the lane's (sd:13613).
PROVIDER_QUERY = (
    "SELECT json_extract(o.value, '$.backend'), json_extract(o.value, '$.status'), json_extract(o.value, '$.finished')"
    " FROM state AS s JOIN (SELECT max(id) AS id FROM state WHERE kind = 'checkpoint' AND (key LIKE 'ship:%' OR key"
    " LIKE 'ship-review-no-item:%') GROUP BY key) AS latest ON latest.id = s.id, json_each(CASE WHEN json_valid(s.body)"
    " THEN s.body END, '$.passes') AS p, json_each(CASE WHEN p.type = 'object' THEN p.value END, '$.report.outcomes')"
    " AS o WHERE s.timestamp >= ? AND o.type = 'object' ORDER BY s.id DESC LIMIT 20000")


def _aware(value: Any) -> datetime | None:
    """An ISO stamp with its zone as an aware time, else None."""
    try:
        found = datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None
    return found if found is not None and found.tzinfo is not None else None


#: The newest `slots:<host>` heartbeat per host, the slot mirror `sd_slot_pool.mirror` overwrites (sd:13645).
SLOTS_QUERY = ("SELECT key, timestamp, body FROM state WHERE id IN (SELECT MAX(id) FROM state WHERE kind = 'heartbeat' "
               "AND key LIKE 'slots:%' GROUP BY key) ORDER BY key")


def slot_heartbeats(connection: sqlite3.Connection) -> list[tuple[str, Any, Any]]:
    """sd:13645: each host's newest slot mirror, `(key, timestamp, body)`, in key order."""
    return [tuple(row) for row in connection.execute(SLOTS_QUERY)]


def provider_answers(connection: sqlite3.Connection, *, since: str) -> list[tuple[str, bool, datetime]]:
    """sd:13613: each counted answer since `since`, `(provider, unusable, finished)`, newest first; a row of another
    shape, status or stamp is skipped."""
    start = _aware(since)
    rows = []
    for name, status, finished in connection.execute(PROVIDER_QUERY, (since,)):
        at = _aware(finished)
        if isinstance(name, str) and name and status in PROVIDER_COUNTED and at is not None and (start is None or at >= start):
            rows.append((name, PROVIDER_COUNTED[status], at))
    return sorted(rows, key=lambda row: row[2], reverse=True)


def provider_health(answers: Iterable[tuple[str, bool, datetime]], *, now: str) -> dict[str, dict[str, Any]]:
    """Per provider: `answers`, `unusable`, `streak` (unusable answers since its last usable one) and `cooling_until`,
    an ISO stamp while it sits out, else None. A stamp after `now` (another clock) counts as `now`, so no skew cools a
    reader longer than one cooldown from now."""
    moment = _aware(now) or datetime.now(timezone.utc)
    out: dict[str, dict[str, Any]] = {}
    for name, unusable, at in sorted(answers, key=lambda row: row[2], reverse=True):
        row = out.setdefault(name, {"answers": 0, "unusable": 0, "streak": 0, "broken": False, "last": at})
        row["answers"] += 1
        row["unusable"] += unusable
        row["broken"] = row["broken"] or not unusable
        row["streak"] += unusable and not row["broken"]
    for row in out.values():
        del row["broken"]
        until = min(row.pop("last"), moment) + PROVIDER_COOLDOWN
        row["cooling_until"] = until.isoformat() if row["streak"] >= PROVIDER_STREAK and until > moment else None
    return out


__all__ += ["PROVIDER_COOLDOWN", "PROVIDER_DAYS", "PROVIDER_STREAK", "provider_answers", "provider_health"]
