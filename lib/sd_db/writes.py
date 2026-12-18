"""Every write, as a named function. No caller issues SQL.

Requirement 2 and criterion 2 both turn on this file: a grep of the pack,
this repository and the dashboard for `sqlite3.connect` returns only this
library, and every write in the codebase goes through a function named here.
A caller that needs a write nobody wrote adds a function here, in review,
rather than a string somewhere else.

The one rule that is not a matter of taste: **a status change writes its
note in the same transaction**. An item's row holds its current status; its
notes hold the history. The item screen reads the order from them, the age
histogram reads a row's status timestamp from the latest one, and lead time
and days-blocked are sums over them. A status written without its note is a
history with a hole in it, and the hole is unrecoverable -- nothing later can
say when the change happened. So there is no function that writes `status`
except `transition`.
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import UTC, datetime, timedelta
from typing import Any

from . import paths
from .database import transaction
from .errors import SdDbError
from .reads import UNKEPT, WAITS_READ, item_lane_entries, stale_lane_ended

#: The item statuses, and the note kind a change writes. `parked` is a pause (sd:11275): a park records the
#: status it left in `fields.park` (`PARK`), and Unpark restores it.
STATUSES = ("planning", "ready", "in_progress", "ready_to_send", "blocked", "parked", "done")
PARKED = "parked"
#: The `item.fields` key a park writes: `{"from": <status>, "at": <stamp>}`, with `"hand": "Parked by <who>[: why]"`
#: on a park by hand, which only Unpark ends (sd:11390). A move out of `parked` drops it.
PARK = "park"
#: SQL for `status_under_park` on an `item` row: a parked row's `fields.park.from`, else its status; a park whose
#: record does not read stays `parked`. The status an open-status rule reads (lead review round 3 of build/sd-3003).
#: A nested `CASE`, so no JSON function reads fields that are not JSON, whatever order the plan picks.
UNDER_PARK = ("CASE WHEN item.status != 'parked' THEN item.status ELSE COALESCE(CASE WHEN json_valid(item.fields) "
              "THEN CASE WHEN json_type(item.fields, '$.park.from') = 'text' "
              "THEN json_extract(item.fields, '$.park.from') END END, 'parked') END")
STATUS_CHANGE = "status_change"
#: The `item.fields` key on an open item that lists the done items a close cleared from its `blocked_by`;
#: a reopen puts each back, an edit of the set drops the key (sd:13586).
CLEARED_WAITS = "cleared_waits"

#: The `state` kinds, and the one list: the schema has no CHECK on
#: `state.kind` since migration 031 (sd:3506), so a new kind is added here,
#: with no table rebuild. `record_state` refuses a kind outside it, and
#: `TheStateKindList` holds every raw insert in the pack to it.
STATE_KINDS = ("checkpoint", "verified", "restore", "watermark", "heartbeat", "check", "snooze", "view", "setting",
               "freeze")
#: The kinds whose NULL `resolved_at` is open work; the rest are logs and
#: cursors read latest-per-key, where NULL means nothing (sd:2849).
OPEN_STATE_KINDS = ("restore", "verified", "check")
#: The state rows every reader reads latest-per-key: a write updates the one row in place, so a tick adds no
#: row and no WAL page churn (sd:13655). A kind with an empty prefix holds every key. `build-dispatch` and
#: `cron-report:` stay appended: `build_base.dispatcher_stuck` counts past beats, `_beat_moves` orders beats
#: across keys by id, and `reporting._real_tick` reads a real tick behind a newer row (retention compacts them).
SINGLE_ROW_STATE = (("watermark", ""), ("heartbeat", "service-status:"), ("heartbeat", "usage:"),
                    ("heartbeat", "contribution-observe:"))


class TransitionRefused(SdDbError):
    """A status change the kind's table does not allow."""


class QuestionRefused(SdDbError):
    """A question note with no choices, or none it recommends (pack sd:6708)."""


#: A question's choice line, and the two ways it recommends one (sd:5306); Decisions reads them here.
OPTION = re.compile(r"^[ \t]*Option:[ \t]*(.*?)[ \t]*$")
MARKED = re.compile(r"\(recommended\)$|^(?:\(recommended\)|recommended:)", re.IGNORECASE)
ADVICE = re.compile(r"^[ \t]*Recommendation:[ \t]*(.*?)[ \t.]*$", re.IGNORECASE)
#: The shape a question note must have, as the refusal names it.
QUESTION_SHAPE = ("a question needs two or more `Option:` lines and one recommended, "
                  "e.g. 'Which store?' then 'Option: Rows (Recommended)' and 'Option: Files', one per line")


def parse(body: str) -> tuple[str, list[str]]:
    """The question text and the choices, in the order written."""
    question, options = [], []
    for line in body.splitlines():
        found = OPTION.match(line)
        if found is None:
            question.append(line)
        elif found[1] and found[1] not in options:
            options.append(found[1])
    return "\n".join(question).strip(), options


def recommended(body: str, options: list[str]) -> int | None:
    """The index of the recommended option, or None; the posted text stays the option as written."""
    if len(options) < 2:
        return None
    marked = [i for i, option in enumerate(options) if MARKED.search(option)]
    if marked:
        return marked[0] if len(marked) == 1 else None
    for line in body.splitlines():
        found = ADVICE.match(line)
        if found:
            said = found[1].casefold() + " "
            # The longest option the line starts with, whole words, so "Rows" does not take "Rows and a cache".
            named = [i for i, option in enumerate(map(str.casefold, options))
                     if said.startswith(option) and not said[len(option)].isalnum()]
            return max(named, key=lambda i: len(options[i])) if named else None
    return None


def check_question(body: str) -> None:
    """Refuse a question the operator could only answer in words: every question carries a pick (pack sd:6708)."""
    if recommended(body, parse(body)[1]) is None:
        raise QuestionRefused(QUESTION_SHAPE)


def now() -> str:
    """One clock, in UTC, in one format. Rows are compared as text."""
    return datetime.now(UTC).isoformat(timespec="seconds")


def stamp(value: str, *, timespec: str = "seconds") -> str:
    """One caller-supplied instant, in the one shape `now()` writes.

    Rows are compared as text, so two spellings of the same instant are two
    different instants to every reader in this file. `now()` writes
    `+00:00`; `2026-09-06T19:11:39Z` is the same moment and sorts *after* it,
    because `Z` is 0x5A and `+` is 0x2B. Mixed shapes therefore order
    correctly everywhere except at a tie on the same second -- which is
    exactly where `skill_use_since` and `active_trials` are asked their
    question, and exactly the boundary the `timestamp` parameter was added to
    make answerable.

    So the shape is enforced at the write rather than expected of the caller.
    A naive stamp is refused rather than assumed to be UTC: a local stamp
    read as UTC is wrong by the offset, silently, and no caller has one.

    `timespec="auto"` keeps a fraction as six digits and drops a zero one;
    both shapes still sort as text, `+` before `.` (sd:11509).
    """
    try:
        moment = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        raise SdDbError(
            f"{value!r} is not an ISO-8601 timestamp; rows are compared as "
            f"text and must be written in one shape"
        ) from None
    if moment.tzinfo is None:
        raise SdDbError(
            f"{value!r} carries no timezone. Pass an aware UTC stamp -- a "
            f"naive one read as UTC is wrong by the offset and says nothing "
            f"about it"
        )
    return moment.astimezone(UTC).isoformat(timespec=timespec)


def _json(value: Any) -> str | None:
    return None if value is None else json.dumps(value, sort_keys=True)


# ---------------------------------------------------------------- repo

#: The two row settings the `policy` declaration holds (pack sd:7366): `runner_merge` is `policy.merge`, `ci` is
#: `policy.ci.provider`. Each reader fails closed: `auto` only for exactly `auto` on a managed policy, and a
#: provider only for one of `CI_PROVIDERS`; anything else, no key and junk included, reads `manual` or `github`.
CI_PROVIDERS = ("github", "local", "jenkins")
#: The same two reads in SQL, over the table alias `{t}`, in the column's words (`jenkins` reads `github`, as
#: its column did). `json_extract` answers NULL for a missing key and for a path through a non-object.
MERGE_SQL = ("(CASE WHEN json_extract({t}.declarations, '$.policy.merge') = 'auto' "
             "AND COALESCE(json_extract({t}.declarations, '$.policy.mode'), 'managed') = 'managed' "
             "THEN 'auto' ELSE 'manual' END)")
CI_SQL = ("(CASE WHEN json_extract({t}.declarations, '$.policy.ci.provider') = 'local' "
          "THEN 'local' ELSE 'github' END)")


def policy_of(declarations: Any) -> dict[str, Any]:
    """The `policy` object of a `repo.declarations` text or object; `{}` for none and for anything unread."""
    if isinstance(declarations, (str, bytes, bytearray)):
        try:
            declarations = json.loads(declarations)
        except (ValueError, RecursionError):
            return {}
    held = declarations.get("policy") if isinstance(declarations, dict) else None
    return held if isinstance(held, dict) else {}


def policy_merge(declarations: Any) -> str:
    """`runner_merge`'s word for a row's declarations: `auto` or `manual` (pack sd:7366)."""
    policy = policy_of(declarations)
    managed = policy.get("mode") is None or policy.get("mode") == "managed"
    return "auto" if policy.get("merge") == "auto" and managed else "manual"


def policy_ci(declarations: Any) -> str:
    """Where a row's checks run: `github`, `local` or `jenkins` (pack sd:7366)."""
    return declared_ci(declarations) or "github"


def declared_ci(declarations: Any) -> str | None:
    """The ci a row declares, or None for none: `policy_ci` without its `github` default (sd:13474)."""
    block = policy_of(declarations).get("ci")
    provider = block.get("provider") if isinstance(block, dict) else None
    return provider if isinstance(provider, str) and provider in CI_PROVIDERS else None


#: `policy.base`: a branch name git and GitHub both take, never an option or a range (sd:12894).
BASE_BRANCH = re.compile(r"(?!HEAD\Z)(?![-./])(?!.*\.\.)(?!.*//)(?!.*/[.-])(?!.*\.lock\Z)"
                         r"[A-Za-z0-9._/-]{1,200}(?<![./])")


def policy_base(declarations: Any) -> str | None:
    """The branch a row's pull requests target, `policy.base`, or None for GitHub's default (sd:12894).

    A value the declaration check would refuse reads as None too: `sd db repo
    declare` never stores one, so only a hand-edited row holds it.
    """
    value = policy_of(declarations).get("base")
    return value if isinstance(value, str) and BASE_BRANCH.fullmatch(value) else None


def policy_human(declarations: Any) -> int:
    """The approvals a row's `policy.review.human` asks for; 0, the policy default, when unset or unread."""
    review = policy_of(declarations).get("review")
    human = review.get("human") if isinstance(review, dict) else None
    return human if isinstance(human, int) and not isinstance(human, bool) and human > 0 else 0


def declarations_text(value: dict[str, Any]) -> str:
    """`value` as `repo.declarations` stores it: compact JSON with sorted keys."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def with_row_settings(text: Any, *, runner_merge: str | None = None, ci: str | None = None) -> str | None:
    """`repo.declarations` with `policy.merge` and `policy.ci.provider` set from the column words given.

    `manual` is the default and removes its key, and a `ci` or `policy` left
    empty goes with it, as `set_github_issues` does. `github` is written as
    itself: a declared remote ci is the opt-in that skips the local gate at
    prepare, and a row with no ci, which still reads `github`, runs it
    (sd:13474). Refuses
    (`SdDbError`) `auto` on an org or external policy (note #34749), a `ci`
    over a declared `jenkins`, and a declaration that does not read.
    """
    held: Any = {} if text is None else None
    if text is not None:
        try:
            held = json.loads(text)
        except (TypeError, ValueError, RecursionError):
            held = None
    raw = held.get("policy", {}) if isinstance(held, dict) else None
    if not isinstance(raw, dict):
        raise SdDbError("repo.declarations or its policy does not read as a JSON object; set it again")
    policy = dict(raw)
    if runner_merge is not None:
        policy.pop("merge", None)
        if runner_merge == "auto":
            if policy.get("mode") not in (None, "managed"):
                raise SdDbError(f"merge is ask in a {policy['mode']} repository; auto is for managed ones only "
                                f"(note #34749)")
            policy["merge"] = "auto"
    if ci is not None:
        block = policy.get("ci", {})
        if not isinstance(block, dict):
            raise SdDbError("the policy's ci does not read as a JSON object; set it again")
        if block.get("provider") == "jenkins":
            raise SdDbError("the policy declares jenkins checks; change them with `sd db repo declare PATH policy`")
        block = {key: value for key, value in block.items() if key != "provider"}
        block["provider"] = ci
        policy = {**{k: v for k, v in policy.items() if k != "ci"}, **({"ci": block} if block else {})}
    held = {**{k: v for k, v in held.items() if k != "policy"}, **({"policy": policy} if policy else {})}
    return declarations_text(held) if held else None


def upsert_repo(
    connection: sqlite3.Connection,
    path: str,
    *,
    remote: str | None = None,
    mode: str | None = None,
    runner_merge: str | None = None,
    managed: int | None = None,
    ci: str | None = None,
) -> str:
    """Record a repository, or update the fields given.

    `None` means "leave it": a caller that knows the remote and not the mode
    must not blank the mode by passing the row it did not read.

    `path` is a key (sd:1439). An absolute path under `$HOME` is refused
    rather than converted: every caller in the library converts with
    `paths.key` first, so one arriving here bypassed the conversion, and a
    silent fix would hide the writer that did it.
    """
    if path.startswith("/") and paths.key(path) != path:
        raise paths.PathRefused(
            f"{path} is an absolute path under $HOME; a repository is stored as "
            f"its key {paths.key(path)!r}. Convert with `sd_db.paths.key` before "
            f"calling upsert_repo"
        )
    stamp = now()
    with transaction(connection):
        connection.execute(
            "INSERT INTO repo (path, remote, mode, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT(path) DO NOTHING",
            (path, remote, mode, stamp, stamp),
        )
        updates = {
            "remote": remote,
            "mode": mode,
            "runner_merge": runner_merge,
            "managed": managed,
            "ci": ci,
        }
        given: dict[str, Any] = {key: value for key, value in updates.items() if value is not None}
        if runner_merge is not None or ci is not None:
            # pack sd:7366: column and policy key in one statement, so they agree until slice 2 drops the column.
            stored = connection.execute("SELECT declarations FROM repo WHERE path = ?", (path,)).fetchone()
            given["declarations"] = with_row_settings(stored[0], runner_merge=runner_merge, ci=ci)
        if given:
            pairs = ", ".join(f"{key} = ?" for key in given)
            connection.execute(
                f"UPDATE repo SET {pairs}, updated_at = ? WHERE path = ?",
                (*given.values(), stamp, path),
            )
    return path


# ---------------------------------------------------------------- item


def create_item(
    connection: sqlite3.Connection,
    *,
    kind: str,
    title: str,
    status: str = "planning",
    repo: str | None = None,
    branch: str | None = None,
    path: str | None = None,
    stage: str | None = None,
    priority: int | None = None,
    due: str | None = None,
    source: str | None = None,
    external_id: str | None = None,
    source_commit: str | None = None,
    fields: dict | None = None,
    body: dict | None = None,
    session: str | None = None,
    created_at: str | None = None,
    recurrence: str | None = None,
    recurrence_anchor: str | None = None,
    recurrence_lead: int | None = None,
) -> int:
    """Open an item, and write the note that says it was opened.

    The opening note is a `status_change` from nothing, so the history starts
    at the first status rather than at the second.

    `created_at` is an argument because a migration knows something the clock
    does not: an item whose `prd.md` was written in July is not new today.
    Thirty-eight of the sixty-four `docs/work` items predate the forty-five
    day idle threshold, and seeding the clock from the import would offer all
    thirty-eight to the first sweep as freshly touched work. The note keeps
    the real time, so the history still says when the row was written.
    """
    if status not in STATUSES:
        raise TransitionRefused(f"no status {status!r}; the statuses are {', '.join(STATUSES)}")
    if status == PARKED:
        raise TransitionRefused("an item opens in an open status and parks after (`park`), which records it")
    repo = paths.key(repo)
    stamp = now()
    opened = created_at or stamp
    with transaction(connection):
        values = {
            "kind": kind, "repo": repo, "branch": branch, "path": path,
            "title": title, "status": status, "stage": stage,
            "priority": priority, "due": due, "source": source,
            "external_id": external_id, "source_commit": source_commit,
            "fields": _json(fields), "body": _json(body),
            "created_at": opened, "updated_at": stamp,
        }
        # Named only when set, so a row without a rule is the same INSERT it
        # was before migration 012 added the columns.
        if recurrence is not None or recurrence_anchor is not None:
            values.update(recurrence=recurrence, recurrence_anchor=recurrence_anchor)
        if recurrence_lead is not None:
            values["recurrence_lead"] = recurrence_lead
        cursor = connection.execute(
            f"INSERT INTO item ({', '.join(values)}) "
            f"VALUES ({', '.join('?' for _ in values)})",
            tuple(values.values()),
        )
        item = int(cursor.lastrowid)
        connection.execute(
            "INSERT INTO note (item, timestamp, kind, body, session) VALUES (?, ?, ?, ?, ?)",
            (item, stamp, STATUS_CHANGE, f"opened as {status}", session),
        )
    return item


def transition(
    connection: sqlite3.Connection,
    item: int,
    target: str,
    *,
    who: str,
    reason: str | None = None,
    session: str | None = None,
    unpark: bool = False,
) -> str:
    """The one function that writes `item.status`.

    The note goes in the same transaction. `who` is recorded because the
    kind's table -- which arrives with the kinds that have one -- decides by
    asker as much as by target, and a change with no asker cannot be judged
    later. `session` is the note's session, `who` when not given (pack sd:6046).
    `unpark`: a move of a parked item ends its park, as a status a person sets
    does; without it the park stays (`_transition`, sd:11275).
    """
    with transaction(connection):
        row = connection.execute(
            "SELECT id, kind, status, source, fields FROM item WHERE id = ?", (item,)
        ).fetchone()
        if row is not None:
            refuse_base_status(row)
        return _transition(connection, item, target, who=who, reason=reason, session=session, unpark=unpark)


def refuse_base_status(row: Any) -> None:
    """Refuse a status write on a vault base row, naming the move that applies (sd:3972).

    Its status is its plugin map's answer to its stage, so only a stage move
    changes it: `records.edit_row`, through `_transition`. Every status write a
    person or a job asks for refuses, one of the current status too.
    """
    # Read when the rule runs: `sources` imports this module.
    from .sources.vault import SOURCE

    if row["source"] != SOURCE:
        return
    try:
        kind = json.loads(row["fields"] or "{}").get("kind")
    except (AttributeError, TypeError, ValueError, RecursionError):
        kind = None
    raise TransitionRefused(
        f"item {row['id']} is a {kind if isinstance(kind, str) and kind else 'base'} row from the vault, "
        f"and it moves by stage only: its plugin's map sets the status from the stage. Move its stage instead")


def _transition(
    connection: sqlite3.Connection, item: int, target: str, *,
    who: str, reason: str | None = None, session: str | None = None, hand: str | None = None,
    unpark: bool = False, restore: dict | None = None,
) -> str:
    """Trusted status primitive used by source imports and completion policy.

    User-facing callers use transition or the workflow APIs. Imports retain
    historical source truth; completion policy verifies current evidence.
    A move into `parked` writes `fields.park` and one out of it drops the key,
    in the same UPDATE as the status (`_parked_fields`, sd:11275); `hand` is a
    park by hand's line. A parked item leaves its park only by `unpark` (Unpark,
    a status a person sets) or by a move to done: any other move, such as a run
    ending blocked, changes the status the park returns to and keeps the park,
    as the status beside the old flag moved under it (`_move_under_park`).
    """
    if target not in STATUSES:
        raise TransitionRefused(f"no status {target!r}; the statuses are {', '.join(STATUSES)}")
    if (hand is not None or restore is not None) and target != PARKED:
        raise TransitionRefused("a hand park line and a restored park ride on a park alone")
    stamp = now()
    with transaction(connection):
        row = connection.execute(
            "SELECT status, kind, fields FROM item WHERE id = ?", (item,)
        ).fetchone()
        if row is None:
            raise TransitionRefused(f"no item {item}")
        current = row["status"]
        if current == target:
            return current
        if current == PARKED and target != "done" and not unpark:
            _move_under_park(connection, item, row, target, stamp, who=who, reason=reason, session=session)
            return current
        fields = _parked_fields(item, row, target, stamp, hand, restore)
        connection.execute(
            "UPDATE item SET status = ?, fields = ?, updated_at = ? WHERE id = ?",
            (target, fields, stamp, item),
        )
        # An Unpark returns the item to the status it had when its blocked builds were recorded, so it cancels
        # none (sd:11275); a move to another status, from a park or not, cancels as before.
        returning = current == PARKED and (park_record(row) or {}).get("from") == target
        if target in UNBUILT and not returning:
            cancel_unwanted_blocked(connection, item, stamp, f"item {item} moved to {target} by {who}")
        if target == "done":
            cancel_done_lane(connection, item, stamp, f"item {item} moved to done by {who}")
        note = f"{current} -> {target} by {who}"
        if reason and target == PARKED:
            # A park's reason is typed text, and readers match phrases in status notes (`delivered at <commit>`,
            # `-> done`): it goes in a comment, which none of them read, never in the status note (sd:11275).
            if hand is None:
                connection.execute(
                    "INSERT INTO note (item, timestamp, kind, body, session) VALUES (?, ?, 'comment', ?, ?)",
                    (item, stamp, f"Parked by {who}: {reason}", session or who))
        elif reason:
            note += f": {reason}"
        # The wait lines go in a comment after the status note: readers match status notes whole (the Reports
        # Undo's `resolved action N`), so a tail on one breaks them (review of sd:13586).
        said = None
        if target == "done":
            said = done_hygiene(connection, item, stamp)
        if current == "done":
            # Read when the rule runs: `workflow` imports this module.
            from .workflow import reopen_waits

            # Before `reopen_waits`: a wait an open item held on this one wins over this item's stale set.
            said = restore_waits(connection, item, stamp)
            if waits := reopen_waits(connection, item, stamp):
                note += f"; {waits}"
        connection.execute(
            "INSERT INTO note (item, timestamp, kind, body, session) VALUES (?, ?, ?, ?, ?)",
            (item, stamp, STATUS_CHANGE, note, session or who),
        )
        if said:
            connection.execute("INSERT INTO note (item, timestamp, kind, body, session) VALUES (?, ?, 'comment', ?, ?)",
                               (item, stamp, said, session or who))
    return current


def done_hygiene(connection: sqlite3.Connection, item: int, stamp: str) -> str:
    """What a move of `item` to done leaves behind, settled; a comment line, "" for nothing (sd:13586).

    Each open action note no close kept (`fields.kept_followups`, sd:9869) is
    resolved: a done item's unkept followup is listed nowhere, so it was owed
    to nobody. The lane's `Post-merge: ` followup stays (`lane_post_merge`,
    sd:10407), as does every question (pack sd:6329); an item whose kept
    followups do not read resolves none (`reads.UNKEPT`, the rule migration
    062 and its dry run share). The item's id leaves every open item's
    `blocked_by`: a done item holds no build (pack sd:9570), so the entry
    only read as a wait. The waiting item keeps the id in its own
    `fields.cleared_waits`, so a reopen of either puts the wait back
    (`restore_waits`) and an edit of its set, which replaces the whole set,
    drops it (`workflow._blocked_by`). Waits that do not read
    (`reads.WAITS_READ`) are left for their repair: a build holds on them,
    and a rewrite could make them read. Migration 062 did the same once.
    """
    # Read when the rule runs: `workflow` imports this module.
    from .workflow import lane_post_merge

    for note in connection.execute(
            "SELECT note.id, note.kind, note.body, note.session FROM note JOIN item ON item.id = note.item "
            f"WHERE note.item = ? AND note.kind = 'action' AND note.resolved_at IS NULL AND {UNKEPT}",
            (item,)).fetchall():
        if not lane_post_merge(note):
            connection.execute("UPDATE note SET resolved_at = ? WHERE id = ?", (stamp, note["id"]))
    cleared: list[int] = []
    for other in connection.execute(
            "SELECT id, fields FROM item WHERE status != 'done' AND id != ? AND json_valid(fields) "
            f"AND json_type(fields, '$.blocked_by') = 'array' AND {WAITS_READ} "
            "AND EXISTS (SELECT 1 FROM json_each(fields, '$.blocked_by') WHERE value = ? AND type = 'integer') ORDER BY id",
            (item, item)).fetchall():
        fields = json.loads(other["fields"])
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
    if back and not _wait_again(connection, item, set(back), stamp):
        back = []
    said = []
    if restored:
        said.append(f"{', '.join(f'sd:{other}' for other in restored)} waits on it again")
    if back:
        said.append(f"Waits on {', '.join(f'sd:{other}' for other in back)} again")
    return "; ".join(said)


def _wait_again(connection: sqlite3.Connection, waiting: int, named: set[int], stamp: str) -> bool:
    """Move `named` from `waiting`'s `fields.cleared_waits` back to its `blocked_by`; False when its fields or
    waits do not read, which leaves them as they are."""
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
    fields["blocked_by"] = sorted({*waits, *named})
    left = sorted(set(cleared) - named)
    if left:
        fields[CLEARED_WAITS] = left
    else:
        fields.pop(CLEARED_WAITS, None)
    connection.execute("UPDATE item SET fields = ?, updated_at = ? WHERE id = ?",
                       (json.dumps(fields, sort_keys=True), stamp, waiting))
    return True


def _move_under_park(connection: sqlite3.Connection, item: int, row: Any, target: str, stamp: str, *,
                     who: str, reason: str | None, session: str | None) -> None:
    """Move the status a parked `row` returns to, keeping the park, with a status note (sd:11275).

    Fails closed: a park whose record does not read stays as it is, and the note says the move was not made."""
    held = park_record(row)
    if held is not None and held["from"] == target:
        return
    if held is None:
        note = f"parked; not moved to {target} by {who}: its park record does not read"
    else:
        fields = json.loads(row["fields"])
        fields[PARK] = {**held, "from": target}
        connection.execute("UPDATE item SET fields = ?, updated_at = ? WHERE id = ?",
                           (json.dumps(fields, sort_keys=True), stamp, item))
        note = f"{held['from']} -> {target} by {who}, under its park"
        if target in UNBUILT:
            cancel_unwanted_blocked(connection, item, stamp, f"item {item} moved to {target} by {who}")
    if reason:
        note += f": {reason}"
    connection.execute("INSERT INTO note (item, timestamp, kind, body, session) VALUES (?, ?, ?, ?, ?)",
                       (item, stamp, STATUS_CHANGE, note, session or who))


def _parked_fields(item: int, row: Any, target: str, stamp: str, hand: str | None,
                   restore: dict | None = None) -> str | None:
    """The `fields` text a move of `row` to `target` writes: `PARK` set on a park, dropped on a move out of one.

    A done item does not park: every reader that asks whether an item is done (a cancel's guard, a wait, a bundle,
    the runner) reads the status, so a set-aside published piece keeps `done` and marks its park in
    `writing.PIECE_PARK` (lead review round 2 of build/sd-3003). A park refuses fields that do not read as an
    object, which it would lose; a move out of a park leaves such fields as they are, since they hold no key to
    drop. `restore` is a park a move out of one left (`left_park`): an Undo of that move writes it back whole, so
    Unpark returns the status the first park left, not the one the move gave (sd:11275)."""
    held = row["fields"]
    if target == PARKED and row["status"] == "done":
        raise TransitionRefused(f"item {item} is done; only an open item parks")
    # A close from a park keeps its record (`closed_park`), so an Undo of the close returns the park; any move out
    # of done drops it (lead review round 3 of build/sd-3003).
    if target != PARKED and (row["status"] not in (PARKED, "done") or target == "done"):
        return held
    try:
        fields = json.loads(held or "{}")
    except (TypeError, ValueError, RecursionError):
        fields = None
    if not isinstance(fields, dict):
        if target == PARKED:
            raise TransitionRefused(f"item {item} has unreadable fields; it cannot be parked")
        return held
    if target == PARKED:
        fields[PARK] = restore if restore is not None else {
            "from": row["status"], "at": stamp, **({"hand": hand} if hand else {})}
    elif PARK not in fields:
        return held
    else:
        fields.pop(PARK, None)
    return json.dumps(fields, sort_keys=True) if fields else None


def closed_park(row: Any) -> dict | None:
    """The park a done `row` closed from, kept in `fields.park` (`_parked_fields`), or None: not done, closed from
    no park, or a record that does not read. Its `from` is an open status; `hand`, when present, is text."""
    if row["status"] != "done":
        return None
    held = park_record({"status": PARKED, "fields": row["fields"]})
    return held if held is not None and held["from"] != "done" else None


def park_record(row: Any) -> dict | None:
    """The `fields.park` of a parked `row`, or None: not parked, or a record that does not read.

    A record reads when `from` names a status other than `parked`; `hand`, when present, is text."""
    if row["status"] != PARKED:
        return None
    try:
        fields = json.loads(row["fields"] or "{}")
    except (TypeError, ValueError, RecursionError):
        return None
    held = fields.get(PARK) if isinstance(fields, dict) else None
    if not isinstance(held, dict) or held.get("from") not in STATUSES or held["from"] == PARKED:
        return None
    if "hand" in held and not isinstance(held["hand"], str):
        return None
    return held


def parked_since(row: Any) -> str | None:
    """When a parked `row` parked, or None when it is not parked; a park whose record does not read dates from the
    row's last change, so a reader still shows it parked (sd:11275)."""
    if row["status"] != PARKED:
        return None
    held = park_record(row)
    return held["at"] if held is not None and isinstance(held.get("at"), str) else row["updated_at"]



def status_under_park(row: Any) -> str:
    """The status `row` holds: a parked row's, the one its park left (`park.from`), which Unpark returns it to; a
    park whose record does not read stays `parked` (sd:11275). Read it where a path asks what state the work is in,
    not whether a list shows it: a merge closes in_progress work, a branch clear refuses it, parked or not."""
    if row["status"] != PARKED:
        return row["status"]
    held = park_record(row)
    return held["from"] if held is not None else PARKED


def park(connection: sqlite3.Connection, item: int, *, who: str, reason: str | None = None,
         hand: str | None = None, session: str | None = None, restore: dict | None = None) -> bool:
    """Park `item`: its status becomes `parked`, the status it left kept in `fields.park`; whether it parked.
    One parked already keeps its first park. `restore` is the record a move out of a park returned
    (`workflow.change_status`' `left_park`); it must read as one, and replaces the record a park writes."""
    if restore is not None:
        restore = _readable_park(restore)
    return _transition(connection, item, PARKED, who=who, reason=reason, session=session, hand=hand,
                       restore=restore) != PARKED


def _readable_park(held: Any) -> dict:
    """`held` as a park record `park_record` reads: `from` an open status, `at` text, `hand` text when present, and
    no other key. Refuses anything else, since the record decides which status Unpark returns."""
    if (not isinstance(held, dict) or set(held) - {"from", "at", "hand"}
            or held.get("from") not in STATUSES or held["from"] in (PARKED, "done")
            or not isinstance(held.get("at"), str) or not held["at"]
            or ("hand" in held and not isinstance(held["hand"], str))):
        raise TransitionRefused("a restored park needs `from` (an open status), `at` and, optionally, `hand` as text")
    return {key: held[key] for key in ("from", "at", "hand") if key in held}


def unpark(connection: sqlite3.Connection, item: int, *, who: str, reason: str | None = None,
           session: str | None = None) -> str | None:
    """Move a parked `item` back to the status its park left, the status restored; None when it is not parked.

    Fails closed: a park whose record does not read refuses, naming the plain status move, which drops the key."""
    with transaction(connection):
        row = connection.execute("SELECT status, fields FROM item WHERE id = ?", (item,)).fetchone()
        if row is None:
            raise TransitionRefused(f"no item {item}")
        if row["status"] != PARKED:
            return None
        held = park_record(row)
        if held is None:
            raise TransitionRefused(f"item {item} is parked with no status to return to; "
                                    "move it to a status by hand, which ends the park")
        _transition(connection, item, held["from"], who=who, reason=reason, session=session, unpark=True)
        return held["from"]


#: The statuses whose item wants no build: done (sd:6996), and back in planning (sd:8846).
UNBUILT = ("done", "planning")


def cancel_unwanted_blocked(connection: sqlite3.Connection, item: int, stamp: str, why: str) -> None:
    """Cancel the blocked builds of an item in an `UNBUILT` status that no unreleased run holds (sd:6996).

    A blocked row waits on an operator for work the item no longer needs, so
    left open it lingers on every surface; a dispatch tick that retries a
    blocked build would run an item the operator took back to planning. One whose run still holds its
    lease (its own, or its bundle lead's) stays the runner's; `build._release`
    calls this again once the lease is gone. A row keeps the time its build stopped, which
    `lane watch` reads (sd:10996).
    """
    connection.execute(
        "UPDATE build SET status = 'cancelled', ended = COALESCE(ended, ?), result = ? "
        "WHERE item = ? AND status = 'blocked' "
        f"AND EXISTS (SELECT 1 FROM item WHERE id = ? AND {UNDER_PARK} IN (?, ?)) "
        "AND NOT EXISTS (SELECT 1 FROM runner_run WHERE runner_run.released_at IS NULL "
        "AND runner_run.build IN (build.id, build.parent))",
        (stamp, why, item, item, *UNBUILT),
    )


def cancel_done_lane(connection: sqlite3.Connection, item: int, stamp: str, why: str) -> None:
    """Cancel a done item's failed or skipped lane entries newer than its last merge, in each repository's lane
    (pack sd:8850), by the rule `lane cancel` applies (`reads.stale_lane_ended`): left, Landing showed the closed
    item for ever."""
    lanes: dict[str, tuple[list[dict[str, Any]], dict[str, int]]] = {}
    for key, first, entry in item_lane_entries(connection, item):
        entries, order = lanes.setdefault(key.rpartition(":")[0], ([], {}))
        entries.append(entry)
        order[entry["id"]] = first
    finished = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    for prefix, (entries, order) in lanes.items():
        for entry in stale_lane_ended(entries, item, order):
            entry.update(status="cancelled", finished_at=finished,
                         reason=f"cancelled: {why}; it was {entry.get('status')}: "
                                f"{entry.get('reason') or 'no reason kept'}"[:2000])
            connection.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                               (f"{prefix}:{entry['id']}", stamp, json.dumps(entry, sort_keys=True)))


def set_item_fields(
    connection: sqlite3.Connection,
    item: int,
    **columns: Any,
) -> None:
    """Update an item's columns. `status` is refused here; use `transition`."""
    if "status" in columns:
        raise TransitionRefused(
            "status is written by `transition`, which writes its note in the "
            "same transaction; this function would leave the history with a hole"
        )
    allowed = {
        "kind", "repo", "branch", "path", "title", "stage", "priority", "due",
        "source", "external_id", "shipped_at", "fields", "body", "source_commit",
        "created_at",
        "piece", "gate_generation", "ready_digest",
        "recurrence", "recurrence_anchor", "recurrence_lead",
    }
    unknown = set(columns) - allowed
    if unknown:
        raise SdDbError(f"item has no column(s) {sorted(unknown)}")
    if not columns:
        return
    if columns.get("repo") is not None:
        columns["repo"] = paths.key(columns["repo"])
    for key in ("fields", "body"):
        if key in columns and not isinstance(columns[key], (str, type(None))):
            columns[key] = _json(columns[key])
    pairs = ", ".join(f"{key} = ?" for key in columns)
    with transaction(connection):
        connection.execute(
            f"UPDATE item SET {pairs}, updated_at = ? WHERE id = ?",
            (*columns.values(), now(), item),
        )



def item_by_external(
    connection: sqlite3.Connection, source: str, external_id: str
) -> sqlite3.Row | None:
    """The row a source already landed, or None. A read, kept beside its write."""
    return connection.execute(
        "SELECT * FROM item WHERE source = ? AND external_id = ?",
        (source, external_id),
    ).fetchone()


#: The columns of an idea's row that promotion keeps in `promoted_from.row` (sd:1994).
PROMOTED_COLUMNS = ("kind", "title", "status", "stage", "path", "created_at", "fields", "body")


def upsert_item(
    connection: sqlite3.Connection,
    *,
    source: str,
    external_id: str,
    kind: str,
    title: str,
    status: str,
    who: str,
    created_at: str | None = None,
    **columns: Any,
) -> tuple[int, str]:
    """Land a row a migration read from a source, once. Returns `(id, what)`.

    `what` is `inserted`, `updated` or `unchanged`, which is what makes the
    second run of a migration assertable: criterion 5 asks each one to report
    the same counts with zero new rows, and a function that returned only an
    id could not tell those apart.

    Identity is `(source, external_id)`, the pair the schema's unique index
    already enforces. A migration that keyed on the title would land a second
    row the day somebody renamed a heading.

    **The status still goes through `transition`.** An import that wrote
    `status` directly would be the one hole in the rule this file exists to
    keep, and it would open on the largest write the system ever makes.
    A source whose status changed since the last import therefore lands a
    `status_change` note like any other change, with `who` naming the
    migration -- which is how criterion 23's "a status change made through the
    old command after the import is read back by the next import" is visible
    at all.
    """
    if columns.get("repo") is not None:
        columns["repo"] = paths.key(columns["repo"])
    found = item_by_external(connection, source, external_id)
    if found is None:
        item = create_item(
            connection,
            kind=kind,
            title=title,
            status=status,
            source=source,
            external_id=external_id,
            created_at=created_at,
            session=who,
            **columns,
        )
        return item, "inserted"

    item = int(found["id"])
    # A source owns the keys it names, not the row's whole `fields`: a key
    # set by hand, such as an operator's `area` (pack sd:8010), outlives the
    # next import (sd:8036).
    if isinstance(columns.get("fields"), dict):
        try:
            held = json.loads(found["fields"] or "{}")
        except (TypeError, ValueError, RecursionError):
            held = None
        if isinstance(held, dict):
            columns["fields"] = {**held, **columns["fields"]}
    changed = {}
    for key, value in {"kind": kind, "title": title, **columns}.items():
        current = found[key] if key in found.keys() else None
        wanted = _json(value) if key in ("fields", "body") and not isinstance(
            value, (str, type(None))
        ) else value
        if current != wanted:
            changed[key] = value
    # A source that names a creation time owns it, as on insert; one that names
    # none keeps the row's, so a note dated after its first import verifies (sd:4624).
    if created_at is not None and found["created_at"] != created_at:
        changed["created_at"] = created_at
    if changed:
        set_item_fields(connection, item, **changed)
    moved = found["status"] != status
    if moved:
        _transition(connection, item, status, who=who, reason="read from the source")
    if not changed and not moved:
        return item, "unchanged"
    return item, "updated"


# ---------------------------------------------------------------- note


def add_note(
    connection: sqlite3.Connection,
    item: int,
    kind: str,
    body: str,
    *,
    session: str | None = None,
    started: str | None = None,
    ended: str | None = None,
    exit_code: int | None = None,
    output_path: str | None = None,
    harness_session: str | None = None,
    labelling: bool = False,
    timestamp: str | None = None,
) -> int:
    """Any note but a status change, which only `transition` writes.

    `timestamp` is when it happened, for a note that records the past, such
    as a backfilled pull-request lane (sd:7859); else now.

    `harness_session` is the harness session that wrote a note whose
    `session` names someone else, as a CLI ruling does (pack sd:6046).
    A question must pass `check_question`, but for a review batch's
    `labelling` one: Scoring asks it, and a pick would bias a blind batch.
    """
    if kind == STATUS_CHANGE:
        raise TransitionRefused(
            "a status_change note is written by `transition`, with the status, "
            "in one transaction"
        )
    if kind == "question" and not labelling:
        check_question(body)
    with transaction(connection):
        cursor = connection.execute(
            "INSERT INTO note (item, timestamp, kind, body, session, started, "
            "ended, exit_code, output_path, harness_session) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (item, stamp(timestamp) if timestamp else now(), kind, body, session, started, ended, exit_code,
             output_path, harness_session),
        )
    return int(cursor.lastrowid)


def resolve_note(connection: sqlite3.Connection, note: int) -> int:
    """Close an open note; the count it closed, 0 for an id that is absent or already closed (sd:3502)."""
    with transaction(connection):
        cursor = connection.execute(
            "UPDATE note SET resolved_at = ? WHERE id = ? AND resolved_at IS NULL",
            (now(), note),
        )
    return cursor.rowcount


def reopen_note(connection: sqlite3.Connection, note: int) -> None:
    """Undo `resolve_note`: the review queue's withdrawal reopens a ruled question (sd:3635)."""
    with transaction(connection):
        connection.execute("UPDATE note SET resolved_at = NULL WHERE id = ?", (note,))


def set_note_body(connection: sqlite3.Connection, note: int, body: str) -> None:
    """Rewrite a note's body: an `exec` record names its own id, known only after `add_note` (sd:4995)."""
    with transaction(connection):
        row = connection.execute("SELECT kind FROM note WHERE id = ?", (note,)).fetchone()
        if row is None:
            raise SdDbError(f"no note {note} to rewrite; add it with add_note first")
        if row[0] == STATUS_CHANGE:
            raise TransitionRefused("a status_change note is history that only `transition` writes")
        connection.execute("UPDATE note SET body = ? WHERE id = ?", (body, note))


# ---------------------------------------------------------------- state


def record_state(
    connection: sqlite3.Connection,
    kind: str,
    *,
    key: str | None = None,
    body: Any = None,
    timestamp: str | None = None,
    resolved: bool = False,
) -> int:
    """One operational record: a checkpoint, a restore, a watermark, a tick.

    These are not items. They live in `state` because a record kind written
    into a table named for something else is how a schema grows by
    convention, which requirement 1 forbids.

    Every body is serialised, a `str` included: a raw string was the one
    body a reader could not parse (sd:3578).

    A `SINGLE_ROW_STATE` key keeps one row: the write updates its newest row
    and drops any older ones, in one transaction. `resolved` stamps
    `resolved_at` in the same statement, so a cursor is never left half
    written between a write and its `resolve_state`.
    """
    if kind not in STATE_KINDS:
        raise SdDbError(
            f"no state kind {kind!r}; the kinds are {', '.join(STATE_KINDS)}. "
            f"A new kind is added to this list and the document first."
        )
    stamped, written = timestamp or now(), _json(body)
    settled = now() if resolved else None
    with transaction(connection):
        if any(kind == single and (key or "").startswith(prefix) for single, prefix in SINGLE_ROW_STATE):
            newest = connection.execute("SELECT max(id) FROM state WHERE kind = ? AND key IS ?",
                                        (kind, key)).fetchone()[0]
            if newest is not None:
                connection.execute("UPDATE state SET timestamp = ?, body = ?, resolved_at = ? WHERE id = ?",
                                   (stamped, written, settled, newest))
                connection.execute("DELETE FROM state WHERE kind = ? AND key IS ? AND id < ?", (kind, key, newest))
                return int(newest)
        cursor = connection.execute(
            "INSERT INTO state (kind, key, timestamp, body, resolved_at) VALUES (?, ?, ?, ?, ?)",
            (kind, key, stamped, written, settled),
        )
    return int(cursor.lastrowid)


def resolve_state(connection: sqlite3.Connection, row: int) -> None:
    """Mark a state record reconciled -- what `sd restore resume` does."""
    with transaction(connection):
        connection.execute(
            "UPDATE state SET resolved_at = ? WHERE id = ? AND resolved_at IS NULL",
            (now(), row),
        )


def unresolved_state(connection: sqlite3.Connection, kind: str) -> list[sqlite3.Row]:
    """Open records of one kind, oldest first. A read, kept beside its write."""
    return list(
        connection.execute(
            "SELECT * FROM state WHERE kind = ? AND resolved_at IS NULL "
            "ORDER BY timestamp",
            (kind,),
        )
    )


#: The longest a row stays hidden. A row snoozed for longer is a row nobody
#: will see again, which is a delete by another name.
SNOOZE_DAYS = 31
#: A row key is a page and the row's own id (`today:job:nightly:1`).
SNOOZE_KEY_LENGTH = 512
#: `seen` is the page's fingerprint of the row's problem, a short hash.
SNOOZE_SEEN_LENGTH = 128
#: A snooze with no end, Health's Ignore (system sd:5470): no time to judge,
#: so only a changed problem (`seen`) or a clear shows the row again.
SNOOZE_FOREVER = "forever"


def snooze(
    connection: sqlite3.Connection,
    key: str,
    until: str | None,
    *,
    seen: str | None = None,
    now: str | None = None,
) -> int:
    """Hide the Today or Health row `key` until `until`, or show it again (sd:1896).

    One `snooze` row per write, through `record_state`: the latest row for a
    key is the answer (`snoozed`), so clearing is the same write with
    `until=None`. Nothing expires a row; the reader compares the time with
    its own clock. `until` must be aware, after `now` and within
    `SNOOZE_DAYS`. `seen` is what the operator saw of the row's problem, the
    page's fingerprint: an id names a resource, not its problem, so a snooze
    holds only while the row still reads `seen` (the page's `snooze.split`).
    `until=SNOOZE_FOREVER` has no end, so it skips the time checks; it still
    needs `seen`. An earlier reader cannot parse it as a time and shows the row.
    """
    if not isinstance(key, str) or not key.strip() or len(key) > SNOOZE_KEY_LENGTH:
        raise SdDbError(f"a snooze needs the row's key, 1 to {SNOOZE_KEY_LENGTH} characters")
    if until is not None and (not isinstance(seen, str) or not seen.strip() or len(seen) > SNOOZE_SEEN_LENGTH):
        raise SdDbError(f"a snooze needs what the row showed (seen), 1 to {SNOOZE_SEEN_LENGTH} characters")
    if until not in (None, SNOOZE_FOREVER):
        until = stamp(until)
        moment = datetime.fromisoformat(until)
        start = datetime.fromisoformat(stamp(now)) if now else datetime.now(UTC)
        if moment <= start:
            raise SdDbError(f"snooze time {until} is already past; pick a later one")
        if moment - start > timedelta(days=SNOOZE_DAYS):
            raise SdDbError(f"snooze time {until} is more than {SNOOZE_DAYS} days away; pick a nearer one")
    return record_state(connection, "snooze", key=key, body={"until": until, "seen": seen if until else None})


def snoozed(connection: sqlite3.Connection, *, now: str) -> dict[str, dict[str, str]]:
    """Every row key hidden at `now`: the time it shows again, or `SNOOZE_FOREVER`, and what it showed when snoozed.

    The latest `snooze` row per key, read through `state_by_kind_key`. A body
    this cannot read hides nothing: an unreadable snooze shows its row, and so
    does one with no `seen`, which binds to no problem.
    """
    at = datetime.fromisoformat(stamp(now))
    found: dict[str, dict[str, str]] = {}
    for row in connection.execute(
        "SELECT key, body FROM state WHERE id IN "
        "(SELECT max(id) FROM state WHERE kind = 'snooze' GROUP BY key)"
    ):
        try:
            body = json.loads(row["body"])
            until = body.get("until")
            if until != SNOOZE_FOREVER:
                moment = datetime.fromisoformat(stamp(until))
                until = moment.isoformat(timespec="seconds") if moment > at else None
            seen = body["seen"]
        except (TypeError, ValueError, AttributeError, KeyError, SdDbError):
            continue
        if until and isinstance(seen, str) and seen:
            found[row["key"]] = {"until": until, "seen": seen}
    return found


#: A freeze window is short-lived: a release, an incident, a holiday.
FREEZE_DAYS = 31
FREEZE_REASON_LENGTH = 200


def set_freeze(
    connection: sqlite3.Connection,
    target: str,
    until: str | None,
    reason: str | None = None,
    *,
    now: str | None = None,
    except_item: int | None = None,
) -> int:
    """Freeze `target`, a repository's `owner/name`, until `until`, or lift it (sd:6879).

    `except_item` lets that one item's lane entry run inside the window, so a paid round keeps main still for
    everything else; the window then ends at `until` or when that item's entry merges (sd:13166).

    One `freeze` row per write, through `record_state`, as `snooze` writes:
    the latest row for a key is the answer (`freeze_window`), so a lift is the
    same write with `until=None`. Nothing expires a row; the reader compares the
    time with its own clock. A window needs a reason, so a held lane says why.
    """
    if not isinstance(target, str) or not re.fullmatch(r"[\w.-]+/[\w.-]+", target):
        raise SdDbError(f"a freeze needs the repository's owner/name, not {target!r}")
    if until is None:
        return record_state(connection, "freeze", key=target.lower(), body={"until": None, "reason": None})
    if not isinstance(reason, str) or not reason.strip() or len(reason) > FREEZE_REASON_LENGTH:
        raise SdDbError(f"a freeze needs a reason, 1 to {FREEZE_REASON_LENGTH} characters")
    if except_item is not None and (type(except_item) is not int or except_item <= 0):
        raise SdDbError(f"a freeze's exception is an item id, not {except_item!r}")
    until = stamp(until)
    moment = datetime.fromisoformat(until)
    start = datetime.fromisoformat(stamp(now)) if now else datetime.now(UTC)
    if moment <= start:
        raise SdDbError(f"freeze end {until} is already past; pick a later one")
    if moment - start > timedelta(days=FREEZE_DAYS):
        raise SdDbError(f"freeze end {until} is more than {FREEZE_DAYS} days away; pick a nearer one")
    body = {"until": until, "reason": reason.strip(), **({"except": except_item} if except_item is not None else {})}
    return record_state(connection, "freeze", key=target.lower(), body=body)


def freeze_window(connection: sqlite3.Connection, target: str, *, now: str | None = None) -> dict[str, Any] | None:
    """`target`'s open freeze window at `now`, `{"until", "reason", "except"}`, or None (sd:6879).

    `except` is the one item whose lane entry may run inside it, or None (sd:13166); once that item's entry
    of `target` merges after the window was set, the window is over. A body this cannot read freezes, with no
    exception: a window someone set is not lifted by a reader that cannot parse it.
    """
    found = _open_freeze(connection, target, now=now)
    return found[1] if found else None


def _open_freeze(connection: sqlite3.Connection, target: str, *,
                 now: str | None = None) -> tuple[int, dict[str, Any]] | None:
    """`freeze_window`'s answer with the id of the `freeze` row that set it, or None."""
    row = connection.execute("SELECT id, body FROM state WHERE id = (SELECT max(id) FROM state "
                             "WHERE kind = 'freeze' AND key = ?)", (target.lower(),)).fetchone()
    if row is None:
        return None
    try:
        body = json.loads(row["body"])
        if body["until"] is None:
            return None
        moment = datetime.fromisoformat(stamp(body["until"]))
        reason = str(body["reason"])
        excepted = body.get("except")
        if excepted is not None and (type(excepted) is not int or excepted <= 0):
            raise ValueError(excepted)
    except (TypeError, ValueError, AttributeError, KeyError, SdDbError):
        return row["id"], {"until": "unknown", "reason": f"an unreadable freeze row: {row['body']!r}", "except": None}
    at = datetime.fromisoformat(stamp(now)) if now else datetime.now(UTC)
    if moment <= at or excepted is not None and _merged_since(connection, target, excepted, row["id"]):
        return None
    return row["id"], {"until": moment.isoformat(timespec="seconds"), "reason": reason, "except": excepted}


def end_freeze_after_merge(connection: sqlite3.Connection, target: str, item: int | None, commit: str) -> bool:
    """Lift `target`'s window when it excepts `item` and `item` merged at `commit` after it; whether it lifted
    (sd:13166).

    `sd-ship merge` and `reconcile` call it on a verified merge by any path, a manual merge included: the lane's
    merged row (`_merged_since`) is only one of them. The merge's own event is its `ship.delivery_key` row,
    which `note_merge` writes once, at the first verification: a replay of a merge recorded before the window
    finds that row older than the window and lifts nothing (lane review of sd:13166). A run killed between
    that row and this write leaves the window up until a `reconcile` of the item, which reads the same row and
    lifts it, or its `until`."""
    from .ship import delivery_key  # noqa: PLC0415 - ship imports this module

    with transaction(connection):
        found = _open_freeze(connection, target)
        if item is None or found is None or found[1].get("except") != item:
            return False
        first = connection.execute("SELECT min(id) FROM state WHERE kind = 'verified' AND key = ?",
                                   (delivery_key(item, commit),)).fetchone()[0]
        if first is None or first <= found[0]:
            return False
        record_state(connection, "freeze", key=target.lower(), body={"until": None, "reason": None, "ended_by": item})
    return True


def _merged_since(connection: sqlite3.Connection, target: str, item: int, since: int) -> bool:
    """Whether a lane entry of `target` for `item` first read merged in a row stored after the state row `since`.
    The lane writes a row per change, so an entry merged before `since` gets later rows that still read merged
    (post-merge, release); its first merged row is the merge, and only that counts (lane review of sd:13166).
    Retention keeps a lane key's first and newest rows, and the newest of a merged entry reads merged, so a
    compacted entry's first merged row is still no later than its merge.
    The lane keys its rows `lane:v1:<owner/name>:<id>` (`workflow.LANE_PREFIX`); the name compares as the
    freeze keys it, lower case, and exactly: `owner/name` never matches `owner/name-two`."""
    prefix = f"lane:v1:{target.lower()}:"
    return connection.execute(
        "SELECT 1 FROM state WHERE kind = 'checkpoint' AND substr(lower(key), 1, ?) = ? "
        "AND json_valid(body) AND json_extract(body, '$.item') = ? AND json_extract(body, '$.status') = 'merged' "
        "GROUP BY key HAVING min(id) > ? LIMIT 1", (len(prefix), prefix, item, since)).fetchone() is not None


#: A view key is a Documents root key and a file under it (`system/index.html`).
VIEW_KEY_LENGTH = 512
#: A tag is a word or two the operator types, and a file carries a few.
VIEW_TAG_LENGTH = 64
VIEW_TAGS = 16
#: A file with no view row reads as this: shown, unpinned, untagged.
VIEW_CLEAR: dict[str, Any] = {"pinned": False, "hidden": False, "tags": []}
#: A root's label is the name the Documents page shows for it (sd:3986).
VIEW_LABEL_LENGTH = 60


def set_view(
    connection: sqlite3.Connection,
    key: str,
    *,
    pinned: bool | None = None,
    hidden: bool | None = None,
    tags: list[str] | None = None,
    label: str | None = None,
) -> dict[str, Any]:
    """Pin, hide or tag the Documents file `key`, or clear any of them (sd:3430).

    A root key (no `/`) also takes `label`, the name the page shows for the
    root, 1 to `VIEW_LABEL_LENGTH` characters; `""` clears it (sd:3986). A
    file key refuses one. The state carries `label` only while one is set.

    One `view` row per write, through `record_state`: the latest row for a
    key is the answer (`views`). A field left `None` keeps the value the
    latest row holds, read in the same transaction, so Undo is the same call
    with the value the page showed before. Tags are trimmed and kept once, in
    the order given; `tags=[]` untags. Nothing expires a row. Returns the
    state written, the shape `views` reads.
    """
    if not isinstance(key, str) or not key.strip() or len(key) > VIEW_KEY_LENGTH:
        raise SdDbError(f"a view needs the file's key, 1 to {VIEW_KEY_LENGTH} characters")
    if pinned is None and hidden is None and tags is None and label is None:
        raise SdDbError("a view write needs pinned, hidden, tags or label")
    if label is not None:
        if "/" in key:
            raise SdDbError("a label names a root; a file key takes none")
        if not isinstance(label, str) or len(label.strip()) > VIEW_LABEL_LENGTH:
            raise SdDbError(f"a label is 1 to {VIEW_LABEL_LENGTH} characters, or empty to clear it")
        label = label.strip()
    for name, flag in (("pinned", pinned), ("hidden", hidden)):
        if flag is not None and not isinstance(flag, bool):
            raise SdDbError(f"{name} is true or false")
    if tags is not None:
        tags = _view_tags(tags)
        if tags is None:
            raise SdDbError(f"tags is a list of up to {VIEW_TAGS} words of 1 to {VIEW_TAG_LENGTH} characters")
    with transaction(connection):
        row = connection.execute(
            "SELECT body FROM state WHERE kind = 'view' AND key = ? ORDER BY id DESC LIMIT 1", (key,)
        ).fetchone()
        state = (_view(row["body"]) if row else None) or VIEW_CLEAR
        kept = state.get("label") if label is None else label
        state = {
            "pinned": state["pinned"] if pinned is None else pinned,
            "hidden": state["hidden"] if hidden is None else hidden,
            "tags": list(state["tags"]) if tags is None else tags,
        }
        if kept:
            state["label"] = kept
        record_state(connection, "view", key=key, body=state)
    return state


def views(connection: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    """Every Documents file pinned, hidden or tagged: its `pinned`, `hidden` and `tags`.

    A root key carries its `label` too, and a root row with only a label is
    listed. The latest `view` row per key, read through `state_by_kind_key`.
    A key whose latest row clears all of them is not listed, and neither is one
    whose body this cannot read: an unreadable view pins, hides and tags
    nothing.
    """
    found: dict[str, dict[str, Any]] = {}
    for row in connection.execute(
        "SELECT key, body FROM state WHERE id IN "
        "(SELECT max(id) FROM state WHERE kind = 'view' GROUP BY key)"
    ):
        state = _view(row["body"])
        if state and state != VIEW_CLEAR:
            found[row["key"]] = state
    return found


def _view(body: str | None) -> dict[str, Any] | None:
    """A view row's body, or `None` when it is not one `set_view` would write.

    The tags pass the writer's own check, so a partial write never carries
    forward a tag the writer would refuse.
    """
    try:
        state = json.loads(body or "")
    except ValueError:
        return None
    if not isinstance(state, dict) or not all(isinstance(state.get(name), bool) for name in ("pinned", "hidden")):
        return None
    tags = _view_tags(state.get("tags"))
    if tags is None:
        return None
    found = {"pinned": state["pinned"], "hidden": state["hidden"], "tags": tags}
    label = state.get("label")
    if isinstance(label, str) and 0 < len(label) <= VIEW_LABEL_LENGTH:
        found["label"] = label
    return found


def _view_tags(tags: Any) -> list[str] | None:
    """`tags` trimmed and kept once, in the order given; `None` when they break a limit."""
    if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
        return None
    kept = list(dict.fromkeys(tag.strip() for tag in tags))
    if any(not tag or len(tag) > VIEW_TAG_LENGTH for tag in kept) or len(kept) > VIEW_TAGS:
        return None
    return kept


# ---------------------------------------------------------------- settings


#: A setting key is a dotted lower-case name: `sd.copilot_review`, `dashboard.home_tiles`.
SETTING_KEY = re.compile(r"[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+")
SETTING_KEY_LENGTH = 128
#: The longest value: the Home tile list's text is the largest one written.
SETTING_VALUE_LENGTH = 16384
#: `set_setting`'s `before` when the caller asks for no stale check.
UNCHECKED: Any = object()


class SettingStale(SdDbError):
    """`set_setting` was told what the value was, and the row says otherwise."""


#: Settings no write may change without naming who and why (sd:12628): auto-pickup and the paused repositories.
ATTRIBUTED = frozenset({"build.auto_pickup", "build.paused_repos"})


def setting_writer(connection: sqlite3.Connection, key: str) -> dict:
    """`{"who", "reason"}` of the latest row for `key`, each None when that row names none."""
    _setting_key(key)
    row = connection.execute(
        "SELECT body FROM state WHERE kind = 'setting' AND key = ? ORDER BY id DESC LIMIT 1", (key,)).fetchone()
    try:
        body = json.loads(row["body"] or "") if row else {}
    except ValueError:
        body = {}
    body = body if isinstance(body, dict) else {}
    return {name: body[name] if isinstance(body.get(name), str) else None for name in ("who", "reason")}


def set_setting(
    connection: sqlite3.Connection,
    key: str,
    value: str | None,
    *,
    before: Any = UNCHECKED,
) -> str | None:
    """Set the fleet-wide setting `key` to `value`, or clear it with `None` (sd:3989).

    One `setting` row per write, through `record_state`: the latest row for a
    key is the answer (`read_settings`), and a cleared key is a row too, so an old
    file value cannot come back. `before`, when given, is the value the caller
    showed (`None` for unset); a row that holds another refuses with
    `SettingStale`, read in the same transaction. Returns the value the key
    held before, `None` when unset or never held.

    A key in `ATTRIBUTED` refuses here (sd:12628): it takes `set_attributed_setting`.
    This verb has no `who` parameter, so no caller is named by default.
    """
    _setting_key(key)
    if key in ATTRIBUTED:
        raise SdDbError(f"{key} is written with who and reason (sd:12628); `sd builds pickup --reason` sets it")
    return _write_setting(connection, key, value, before, {})


def set_attributed_setting(
    connection: sqlite3.Connection,
    key: str,
    value: str | None,
    *,
    who: str,
    reason: str,
    before: Any = UNCHECKED,
) -> str | None:
    """`set_setting` for a key that names its writer: `who` and `reason` go on the row beside the value.

    Both are required text, keyword-only and without a default (sd:12628): auto-pickup went off
    once with no writer anyone could name. Blank text is refused. Returns the value the key held before.
    """
    _setting_key(key)
    said = {name: " ".join(text.split()) if isinstance(text, str) else None for name, text in (("who", who), ("reason", reason))}
    if not (said["who"] and said["reason"]):
        raise SdDbError(f"{key} is written with who and reason (sd:12628); `sd builds pickup --reason` sets it")
    return _write_setting(connection, key, value, before, said)


def _write_setting(connection: sqlite3.Connection, key: str, value: str | None, before: Any, said: dict) -> str | None:
    """The one write behind `set_setting` and `set_attributed_setting`; the value the key held before."""
    if value is not None and (not isinstance(value, str) or not value or len(value) > SETTING_VALUE_LENGTH):
        raise SdDbError(f"a setting value is text of 1 to {SETTING_VALUE_LENGTH} characters, or none to unset")
    if any(len(text) > SETTING_VALUE_LENGTH for text in said.values()):
        raise SdDbError(f"a setting's who and reason are text of up to {SETTING_VALUE_LENGTH} characters")
    with transaction(connection):
        was = _read_settings(connection, [key]).get(key)
        if before is not UNCHECKED and before != was:
            raise SettingStale(f"{key} changed since it was read; read it again")
        record_state(connection, "setting", key=key, body={"value": value, **said})
    return was


def setting_keys(connection: sqlite3.Connection, prefix: str) -> list[str]:
    """Each setting key starting with `prefix`, sorted, so a screen lists rows without SQL of its own (sd:11412)."""
    return [row[0] for row in connection.execute(
        "SELECT DISTINCT key FROM state WHERE kind = 'setting' AND substr(key, 1, ?) = ? ORDER BY key",
        (len(prefix), prefix))]


def read_settings(connection: sqlite3.Connection, keys: list[str]) -> dict[str, str | None]:
    """The latest `setting` row for each of `keys` the database has held: its value, `None` when cleared.

    A key with no row is absent from the answer, which is how a caller tells
    "never held" from "cleared" when it must. A body
    this cannot read raises: a setting nobody can read is unknown, not unset.
    """
    for key in keys:
        _setting_key(key)
    return _read_settings(connection, keys)


def _read_settings(connection: sqlite3.Connection, keys: list[str]) -> dict[str, str | None]:
    found: dict[str, str | None] = {}
    for key in keys:
        row = connection.execute(
            "SELECT body FROM state WHERE kind = 'setting' AND key = ? ORDER BY id DESC LIMIT 1", (key,)
        ).fetchone()
        if row is None:
            continue
        try:
            value = json.loads(row["body"] or "")["value"]
        except (ValueError, TypeError, KeyError):
            raise SdDbError(f"the {key} setting row does not read; set it again") from None
        if value is not None and not isinstance(value, str):
            raise SdDbError(f"the {key} setting row holds a {type(value).__name__}, not text; set it again")
        found[key] = value
    return found


def _setting_key(key: Any) -> None:
    if not isinstance(key, str) or len(key) > SETTING_KEY_LENGTH or not SETTING_KEY.fullmatch(key):
        raise SdDbError(f"a setting key is a dotted lower-case name of up to {SETTING_KEY_LENGTH} characters")


# ---------------------------------------------------------------- shadow


def upsert_shadow(
    connection: sqlite3.Connection,
    *,
    tracker: str,
    url: str,
    repo: str | None = None,
    number: int | None = None,
    kind: str | None = None,
    title: str | None = None,
    state: str | None = None,
    author: str | None = None,
    reason: str | None = None,
    merged_at: str | None = None,
    closed_at: str | None = None,
    branch: str | None = None,
    linked_issues: list[str] | None = None,
    updated_at: str | None = None,
    created_at: str | None = None,
    filed: bool | None = None,
    status: str | None = None,
    assignee: str | None = None,
    review_decision: str | None = None,
    checks: str | None = None,
    mergeable: str | None = None,
) -> None:
    """A tracker's row, keyed by `(tracker, url)`. Seen once, then kept current.

    `reason` (migration 34) is `assigned`, `filed` or `watched`. None is
    unknown and keeps the stored value: an importer names none, and a collect
    whose stronger bucket failed cannot say the row lost it.

    `merged_at` and `closed_at` (migration 38, sd:5303) follow the same rule,
    except that a row written `open` loses both: a reopened row is not settled.

    `branch` and `linked_issues` (migration 38, sd:5315) are a pull request's
    head branch and the urls of the issues it closes; None keeps the stored
    value, and `[]` says it closes none.

    `updated_at` (migration 39, pack sd:5357) is when the tracker last updated
    the row; None keeps the stored value.

    `created_at`, `filed`, `status` and `assignee` (migration 40, pack sd:5496)
    are when the tracker created the row, whether the operator filed it,
    Jira's status name and the assignee; None keeps the stored value, and an
    empty `assignee` says unassigned.

    `review_decision`, `checks` and `mergeable` (migration 44, pack sd:6711)
    are a pull request's review, check and merge state; None keeps the stored
    value.

    The conflict target is both columns, so this updates only the row this
    tracker already owns. Until sd:603 it was `url` alone and the update set
    `tracker = excluded.tracker`, which meant the last collector to see a url
    took the row from whoever held it -- silently, because reassigning an
    owner violates no constraint. A second tracker writing the same url now
    gets its own row instead.
    """
    stamp = now()
    with transaction(connection):
        connection.execute(
            "INSERT INTO shadow (tracker, repo, url, number, kind, title, state, "
            "author, reason, merged_at, closed_at, branch, linked_issues, updated_at, "
            "created_at, filed, status, assignee, review_decision, checks, mergeable, first_seen, last_seen) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(tracker, url) DO UPDATE SET "
            "repo = excluded.repo, number = excluded.number, kind = excluded.kind, "
            "title = excluded.title, state = excluded.state, "
            "author = excluded.author, reason = COALESCE(excluded.reason, shadow.reason), "
            "merged_at = CASE WHEN excluded.state = 'open' THEN NULL "
            "ELSE COALESCE(excluded.merged_at, shadow.merged_at) END, "
            "closed_at = CASE WHEN excluded.state = 'open' THEN NULL "
            "ELSE COALESCE(excluded.closed_at, shadow.closed_at) END, "
            "branch = COALESCE(excluded.branch, shadow.branch), "
            "linked_issues = COALESCE(excluded.linked_issues, shadow.linked_issues), "
            "updated_at = COALESCE(excluded.updated_at, shadow.updated_at), "
            "created_at = COALESCE(excluded.created_at, shadow.created_at), "
            "filed = COALESCE(excluded.filed, shadow.filed), "
            "status = COALESCE(excluded.status, shadow.status), "
            "assignee = COALESCE(excluded.assignee, shadow.assignee), "
            "review_decision = COALESCE(excluded.review_decision, shadow.review_decision), "
            "checks = COALESCE(excluded.checks, shadow.checks), "
            "mergeable = COALESCE(excluded.mergeable, shadow.mergeable), "
            "last_seen = excluded.last_seen",
            (tracker, repo, url, number, kind, title, state, author, reason, merged_at, closed_at, branch,
             None if linked_issues is None else json.dumps(list(linked_issues)), updated_at,
             created_at, None if filed is None else int(filed), status, assignee, review_decision, checks, mergeable,
             stamp, stamp),
        )


def open_shadow_issues(connection: sqlite3.Connection, *, tracker: str, repos: tuple[str, ...]) -> list[sqlite3.Row]:
    """The stored open issue rows of `repos`, matched in any case as GitHub reads them (sd:4880).

    Pull requests and other repositories are left out.
    """
    lowered = [repo.lower() for repo in repos]
    if not lowered:
        return []
    return connection.execute(
        "SELECT id, url FROM shadow WHERE tracker = ? AND kind = 'issue' AND state = 'open' "
        f"AND lower(repo) IN ({', '.join('?' * len(lowered))}) ORDER BY id", (tracker, *lowered)).fetchall()


def stale_shadow_rows(connection: sqlite3.Connection, *, tracker: str, outside: tuple[str, ...],
                      before: str) -> list[sqlite3.Row]:
    """The stored open rows last seen before `before`, oldest first: issues outside the repositories
    `outside`, and pull requests (pack sd:5415, sd:6091).

    The rows only the operator's windowed buckets keep current; the intake
    sweep reads the open issues of `outside`, and no sweep reads a pull request.
    """
    lowered = [repo.lower() for repo in outside]
    return connection.execute(
        "SELECT id, url, kind, last_seen FROM shadow WHERE tracker = ? AND state = 'open' AND last_seen < ? "
        f"AND (kind = 'pull' OR (kind = 'issue' AND lower(coalesce(repo, '')) NOT IN "
        f"({', '.join('?' * len(lowered))}))) ORDER BY last_seen, id",
        (tracker, before, *lowered)).fetchall()


def see_shadow(connection: sqlite3.Connection, *, tracker: str, urls) -> int:
    """Mark the open rows of `urls` seen now, each one a direct read said is open (pack sd:5415). Returns the count."""
    stamp = now()
    with transaction(connection):
        cursor = connection.executemany(
            "UPDATE shadow SET last_seen = ? WHERE tracker = ? AND url = ? AND state = 'open'",
            [(stamp, tracker, url) for url in urls])
    return cursor.rowcount


def restate_reasons(connection: sqlite3.Connection, *, tracker: str, repos: tuple[str, ...],
                    assigned: set[str], mentioned: set[str]) -> int:
    """Restate the `reason` of each stored open issue of `repos` from complete searches (pack sd:7672).

    `repos` are intake repositories whose `issues_scope` is `mine`, and whose
    unwindowed assignee and mention searches all completed this run, so
    `assigned` and `mentioned` hold every open issue there that reaches the
    operator. Each row reads `assigned`, else `filed` when the operator opened
    it (`filed`, or a stored `filed` from before migration 40 left that
    column empty), else `watched`, else no reason: one that no longer holds
    is taken back. Returns the count changed.
    """
    lowered = [repo.lower() for repo in repos]
    if not lowered:
        return 0
    changed = 0
    with transaction(connection):
        rows = connection.execute(
            "SELECT id, url, reason, filed FROM shadow WHERE tracker = ? AND kind = 'issue' AND state = 'open' "
            f"AND lower(repo) IN ({', '.join('?' * len(lowered))})", (tracker, *lowered)).fetchall()
        for row in rows:
            opened = row["filed"] == 1 or (row["filed"] is None and row["reason"] == "filed")
            want = ("assigned" if row["url"] in assigned else "filed" if opened
                    else "watched" if row["url"] in mentioned else None)
            if want != row["reason"]:
                connection.execute("UPDATE shadow SET reason = ? WHERE id = ?", (want, row["id"]))
                changed += 1
    return changed


def close_shadow(connection: sqlite3.Connection, *, tracker: str, closed: dict[str, str | None]) -> int:
    """Close the open rows of `closed`'s urls, each one a direct read said is no open issue (sd:4880).

    Each url maps to the close time that read gave, or None when it gave none
    (sd:5303). Returns the count.
    """
    with transaction(connection):
        cursor = connection.executemany(
            "UPDATE shadow SET state = 'closed', closed_at = ? WHERE tracker = ? AND url = ? AND state = 'open'",
            [(at, tracker, url) for url, at in closed.items()])
    return cursor.rowcount


def settle_shadow(connection: sqlite3.Connection, *, tracker: str, settled: dict[str, dict]) -> int:
    """Write what a direct read said of each open row of `settled`'s urls (pack sd:6091). Returns the count.

    Each url maps to `{state, closed_at, merged_at}`, and `url`, `repo` and
    `number` when the read answered under another url: the row moved there,
    so it takes that url; when a row already holds it, that row takes the
    read's lifecycle and this one is dropped. A row that is no longer open
    was written since the read, and is left alone.
    """
    stamp = now()
    count = 0
    with transaction(connection):
        for url, answer in settled.items():
            moved = answer.get("url")
            target = connection.execute(
                "SELECT id FROM shadow WHERE tracker = ? AND url != ? AND lower(rtrim(url, '/')) = ?",
                (tracker, url, moved.lower().rstrip("/"))).fetchone() if moved else None
            if target:
                cursor = connection.execute(
                    "DELETE FROM shadow WHERE tracker = ? AND url = ? AND state = 'open'", (tracker, url))
                if cursor.rowcount:
                    connection.execute(
                        "UPDATE shadow SET state = ?, closed_at = ?, merged_at = ?, last_seen = ? WHERE id = ?",
                        (answer["state"], answer.get("closed_at"), answer.get("merged_at"), stamp, target["id"]))
            elif moved:
                cursor = connection.execute(
                    "UPDATE shadow SET url = ?, repo = ?, number = ?, state = ?, closed_at = ?, merged_at = ?, "
                    "last_seen = ? WHERE tracker = ? AND url = ? AND state = 'open'",
                    (moved, answer["repo"], answer["number"], answer["state"], answer.get("closed_at"),
                     answer.get("merged_at"), stamp, tracker, url))
            else:
                cursor = connection.execute(
                    "UPDATE shadow SET state = ?, closed_at = ?, merged_at = ? "
                    "WHERE tracker = ? AND url = ? AND state = 'open'",
                    (answer["state"], answer.get("closed_at"), answer.get("merged_at"), tracker, url))
            count += cursor.rowcount
    return count


# ----------------------------------------------------------- build


def create_build(
    connection: sqlite3.Connection,
    *,
    role: str,
    status: str,
    item: int | None = None,
    provider: str | None = None,
    after: int | None = None,
    parent: int | None = None,
    lane: str = "serial",
    budget_minutes: int | None = None,
    budget_usd: float | None = None,
) -> int:
    with transaction(connection):
        cursor = connection.execute(
            "INSERT INTO build (item, role, provider, status, started, after, "
            "parent, lane, budget_minutes, budget_usd) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (item, role, provider, status, now(), after, parent, lane,
             budget_minutes, budget_usd),
        )
    return int(cursor.lastrowid)


def update_build(connection: sqlite3.Connection, build: int, **columns: Any) -> None:
    """Update build details; entering running is an atomic queue claim.

    A caller may dispatch only after this succeeds. A cancelled build is
    terminal, so a worker holding an old queue snapshot cannot resurrect it.
    """
    allowed = {"provider", "status", "started", "ended", "cost", "result",
               "after", "parent", "lane", "budget_minutes", "budget_usd", "phase"}
    unknown = set(columns) - allowed
    if unknown:
        raise SdDbError(f"build has no column(s) {sorted(unknown)}")
    if not columns:
        return
    pairs = ", ".join(f"{key} = ?" for key in columns)
    with transaction(connection):
        current = connection.execute("SELECT status FROM build WHERE id = ?", (build,)).fetchone()
        if current is None:
            raise SdDbError(f"no build {build}")
        if current["status"] == "cancelled" and columns.get("status", "cancelled") != "cancelled":
            raise SdDbError(f"build {build} is cancelled and cannot be reopened")
        if columns.get("status") == "running" and current["status"] != "queued":
            raise SdDbError(f"build {build} is not queued; cannot claim it")
        connection.execute(
            f"UPDATE build SET {pairs} WHERE id = ?",
            (*columns.values(), build),
        )


# ---------------------------------------------------------------- cost


def record_cost(
    connection: sqlite3.Connection,
    *,
    source: str,
    provider: str | None = None,
    bill: str | None = None,
    call_id: str | None = None,
    role: str | None = None,
    repo: str | None = None,
    build: int | None = None,
    pass_: str | None = None,
    owner_pid: int | None = None,
    tokens_in: int | None = None,
    tokens_out: int | None = None,
    usd: float | None = None,
    window_minutes: int | None = None,
    used_percent: float | None = None,
) -> int:
    """One cost row. `source` says what kind of number it is."""
    repo = paths.key(repo)
    with transaction(connection):
        cursor = connection.execute(
            "INSERT INTO cost (call_id, timestamp, provider, bill, role, repo, "
            "build, pass, owner_pid, tokens_in, tokens_out, usd, "
            "window_minutes, used_percent, source) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (call_id, now(), provider, bill, role, repo, build, pass_,
             owner_pid, tokens_in, tokens_out, usd, window_minutes,
             used_percent, source),
        )
    return int(cursor.lastrowid)


# ----------------------------------------------------- skills and trials


def record_skill_use(
    connection: sqlite3.Connection,
    skill: str,
    *,
    surface: str | None = None,
    mode: str | None = None,
    cwd: str | None = None,
    timestamp: str | None = None,
) -> int:
    """One use of one skill. `timestamp` defaults to now, and often must not.

    A `PreToolUse` hook records a use as it happens and takes the default.
    The nightly parse of `~/.codex/sessions` does not: it reads sessions that
    ran while it was asleep, and stamping them with the parse time would file
    a week of Codex use under the morning the parse first ran. The parameter
    exists for the reader that knows when the thing happened.
    """
    cwd = paths.key(cwd)
    with transaction(connection):
        cursor = connection.execute(
            "INSERT INTO skill_use (timestamp, skill, surface, mode, cwd) "
            "VALUES (?, ?, ?, ?, ?)",
            (now() if timestamp is None else stamp(timestamp), skill, surface, mode, cwd),
        )
    return int(cursor.lastrowid)


def start_trial(connection: sqlite3.Connection, skill: str, expires: str) -> None:
    with transaction(connection):
        connection.execute(
            "INSERT INTO trial (skill, started, expires) VALUES (?, ?, ?) "
            "ON CONFLICT(skill) DO UPDATE SET started = excluded.started, "
            "expires = excluded.expires",
            (skill, now(), stamp(expires)),
        )


def end_trial(connection: sqlite3.Connection, skill: str) -> bool:
    """Remove a trial row. True when there was one, so a caller can say so.

    The installer removes an expired trial that earned no use, and the
    sentence it prints is the reason the boolean is returned rather than
    discarded: "removed, no use in thirty days" is a different report from
    "nothing to remove", and a caller that cannot tell them apart prints the
    first one when the second is true.
    """
    with transaction(connection):
        cursor = connection.execute("DELETE FROM trial WHERE skill = ?", (skill,))
    return cursor.rowcount > 0


def trials(connection: sqlite3.Connection) -> list[sqlite3.Row]:
    """Every trial row, in skill order. The installer's second input.

    Unfiltered on purpose. The installer needs the expired ones too -- an
    expired trial with no use is what it removes -- so a reader that returned
    only the active ones would make the removal invisible to the one caller
    that has to perform it. `active_trials` is the filtered view, and it is
    built from this one rather than from a second query.
    """
    return list(connection.execute("SELECT * FROM trial ORDER BY skill"))


def active_trials(
    connection: sqlite3.Connection, moment: str | None = None
) -> list[sqlite3.Row]:
    """The trials that have not expired, at `moment` or now.

    Criterion 24's "the union of the paths plus active trials" is exactly
    this list. The comparison is a string comparison over ISO-8601 UTC
    stamps, which orders correctly because every stamp reaching a row went
    through `stamp()` and comes back out in one shape. It used to say the
    caller was *expected* to use that shape, which is not a property a
    reader can rely on; `start_trial` normalizes now, and so does the
    `moment` a caller passes here.
    """
    when = now() if moment is None else stamp(moment)
    return [row for row in trials(connection) if row["expires"] > when]


def skill_use_since(
    connection: sqlite3.Connection, skill: str, since: str
) -> int:
    """How many times a skill was used at or after `since`.

    Criterion 25 removes an expired trial "with no `skill_use` rows", and the
    window that matters is the trial's own: a row from before the trial
    started is not evidence the trial earned anything. So the caller passes
    the trial's `started`, never a bare zero, and the count answers a
    question about the trial rather than about the skill's whole history.

    `since` is normalized for the same reason the writes are: a `...Z` stamp
    and a `...+00:00` stamp of the same second compare differently, and this
    comparison is the one that lives on that boundary.
    """
    row = connection.execute(
        "SELECT count(*) AS uses FROM skill_use WHERE skill = ? AND timestamp >= ?",
        (skill, stamp(since)),
    ).fetchone()
    return int(row["uses"])


# --------------------------------------------------- providers and bills


def set_provider_state(
    connection: sqlite3.Connection,
    name: str,
    *,
    enabled: bool | None = None,
    reason: str | None = None,
    author_rank: int | None = None,
    reviewer_rank: int | None = None,
) -> None:
    """What the dashboard changes about a provider. Identity stays in the file."""
    columns: dict[str, Any] = {}
    if enabled is not None:
        columns["enabled"] = int(enabled)
    if reason is not None:
        columns["reason"] = reason
    if author_rank is not None:
        columns["author_rank"] = author_rank
    if reviewer_rank is not None:
        columns["reviewer_rank"] = reviewer_rank
    if not columns:
        return
    pairs = ", ".join(f"{key} = ?" for key in columns)
    with transaction(connection):
        connection.execute(
            f"UPDATE provider SET {pairs} WHERE name = ?",
            (*columns.values(), name),
        )


def set_bill_cap(connection: sqlite3.Connection, name: str, cap_usd_month: float | None) -> None:
    with transaction(connection):
        connection.execute(
            "UPDATE bill SET cap_usd_month = ? WHERE name = ?", (cap_usd_month, name)
        )
