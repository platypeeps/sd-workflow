"""Who holds an item's ticket, as the shadow tells it (sd:13784, pack sd:15875).

An item whose ref is `github:<owner>/<repo>#N` or `jira:<KEY-N>` names a ticket, and the `shadow` row of that
ticket names its creator and its assignee. Tasks draws both (`shadow_people`). `ticket_hold` is the guard of
`docs/work/2026-12-25-team-hub/design.md`: the tracker is the team's shared store, so a take of an item
whose ticket another person holds refuses, once the setting row `sd.ticket_guard` is `on`. The reads are
`reads`' own, which names them: that module is at its line ceiling, so they live here. So do the notes the two
tracker jobs write under that key, `jira_moves` (slice 2) and `forge` (slice 3).
"""

from __future__ import annotations

import re
import sqlite3
from datetime import UTC, datetime
from urllib.parse import urlsplit

#: What a Jira or GitHub issue row says for a person no shadow row names (sd:13784, ruling #127200).
UNKNOWN = "unknown"
#: `issue_rows`' value for a GitHub ref only pull request rows name: no issue (sd:13784 re-review).
PULL = "pull"
#: The setting row that turns `ticket_hold` on. Unset, or any value but `on`, it is off (pack sd:15875).
GUARD = "sd.ticket_guard"
#: How a tracker job's note starts, before the ticket's ref: a take the ticket's assignee shows was lost (the
#: design's Measurement counts these), a ticket left where it is because another person holds it, and a Jira ticket
#: the tracker will not give.
TAKEN, HELD, UNREAD = "ticket-taken:", "ticket-held:", "ticket-unread:"


def guard_on(connection: sqlite3.Connection) -> bool:
    """Whether the setting row `sd.ticket_guard` is `on`."""
    from .writes import read_settings  # noqa: PLC0415 -- writes imports reads, which names this module's reads
    return read_settings(connection, [GUARD]).get(GUARD) == "on"


def note_once(connection: sqlite3.Connection, item: int, body: str, *, who: str) -> None:
    """Write `body` as a comment on `item` unless it holds that very note, so a run repeated after a stop adds none."""
    from .database import transaction  # noqa: PLC0415 -- as above
    from .writes import add_note  # noqa: PLC0415
    with transaction(connection):
        if connection.execute("SELECT 1 FROM note WHERE item = ? AND kind = 'comment' AND body = ?",
                              (item, body)).fetchone() is None:
            add_note(connection, item, "comment", body, session=who)


def unread(connection: sqlite3.Connection, item: int, name: str, *, since: str = "") -> bool:
    """Whether the job noted, at or after `since`, that Jira will not give the ticket `name` of `item`."""
    start = f"{UNREAD} jira:{name}: "
    return connection.execute(
        "SELECT 1 FROM note WHERE item = ? AND kind = 'comment' AND substr(body, 1, ?) = ? AND timestamp >= ? LIMIT 1",
        (item, len(start), start, since)).fetchone() is not None


def ref_of(row) -> tuple[str, str] | None:
    """The issue an item's ref names: `("github", "owner/repo#N")` or `("jira", "KEY-N")`; None for any other ref."""
    if row["source"] != "task-ref" or not isinstance(row["external_id"], str):
        return None
    found = re.fullmatch(r"(github):([A-Za-z0-9._-]+/[A-Za-z0-9._-]+#[1-9][0-9]*)|(jira):([A-Z][A-Z0-9_]+-[1-9][0-9]*)",
                         row["external_id"])
    return (found[1], found[2]) if found and found[1] else (found[3], found[4]) if found else None


def issue_shadows(connection: sqlite3.Connection, ref: tuple[str, str] | None = None) -> list[sqlite3.Row]:
    """Every GitHub and Jira shadow row's tracker, repo, url, number, kind, author and assignee, oldest first
    (sd:13784): a GitHub row's kind tells an issue from a pull request, whose numbers share one series. Its
    state, reason and `last_seen` too, for the take that reads one ticket: `ref`, as `ref_of` gives it, keeps
    only the rows that may name that ticket (pack sd:15875)."""
    where, values = "", ()  # type: tuple[str, tuple]
    if ref is not None and ref[0] == "github":
        repo, _, number = ref[1].rpartition("#")
        where, values = " AND tracker = 'github' AND repo = ? COLLATE NOCASE AND number = ?", (repo, int(number))
    elif ref is not None:
        # More than the ticket's own rows: `_` in a key is a LIKE wildcard, and `KEY-1` finds `KEY-12` too.
        # `issue_rows` matches each url whole.
        where, values = " AND tracker = 'jira' AND url LIKE ?", (f"%/browse/{ref[1]}%",)
    return list(connection.execute(
        "SELECT tracker, repo, url, number, kind, author, assignee, state, reason, last_seen FROM shadow"
        f" WHERE tracker IN ('github', 'jira'){where} ORDER BY id", values))


def issue_rows(connection: sqlite3.Connection, ref: tuple[str, str] | None = None) -> dict:
    """Each shadow issue's row by the ref that names it (sd:13784): `("github", "owner/repo#N")`, the
    repository lowercased as GitHub matches it, or `("jira", "KEY-N")` from the url's `/browse/KEY-N`. A ref two
    rows share is None: neither is known to be its issue. A GitHub ref only pull request rows name is PULL: GitHub
    Merge files a pull request's task under the same `github:owner/repo#N` form (pr_merge), and it is no issue."""
    issues: dict = {}
    pulls: set = set()
    for row in issue_shadows(connection, ref):
        if row["tracker"] == "github":
            if not isinstance(row["repo"], str) or not isinstance(row["number"], int):
                continue
            key = ("github", f"{row['repo'].lower()}#{row['number']}")
        else:
            try:
                found = re.fullmatch(r".*/browse/([A-Z][A-Z0-9_]+-[1-9][0-9]*)", urlsplit(str(row["url"])).path)
            except ValueError:
                continue
            if not found:
                continue
            key = ("jira", found[1])
        if row["tracker"] == "github" and row["kind"] == "pull":
            pulls.add(key)
            continue
        issues.setdefault(key, []).append(row)
    out: dict = {key: PULL for key in pulls - issues.keys()}
    # A ref an issue row and a pull request row both name is still an issue, but neither row is known to be it.
    out.update({key: rows[0] if len(rows) == 1 and key not in pulls else None for key, rows in issues.items()})
    return out


def shadow_people(connection: sqlite3.Connection) -> dict:
    """Each shadow issue's creator and owner (`by`, `owner`) by the ref that names it, as `issue_rows` keys them:
    "unknown" for a person the row does not name, None for a ref two rows share, PULL for a pull request."""
    person = lambda value: value.strip() if isinstance(value, str) and value.strip() else UNKNOWN  # noqa: E731
    return {key: {"by": person(row["author"]), "owner": person(row["assignee"])} if isinstance(row, sqlite3.Row) else row
            for key, row in issue_rows(connection).items()}


def ticket_hold(connection: sqlite3.Connection, item: int, *, now: datetime | None = None) -> str | None:
    """Why no session or build takes `item`, or None: its ticket is open and other people hold it (pack sd:15875).

    Off until the setting row `sd.ticket_guard` is `on`: unset, this reads that row and returns. On, it refuses on
    two things. One is a shadow row that shows an open ticket assigned to other people only: it names the ticket,
    its assignee and, while the tracker's sync is not fresh, the row's age. The other is a Jira ref no row names yet
    (`_not_read`). Every other case passes and says nothing: an item that names no ticket, a pull request, a closed
    row, a GitHub ref with no row, two rows for one ref, an assignee that did not read, and a GitHub repository
    outside intake (`_mine`). A Jira ticket the job noted as unread since its row passes, so the guard never refuses
    a ticket the sync cannot read. An item an open build owns passes too (`_building`): the claim is no new take.
    So does each Jira ticket while Jira is off here: no sync would end the wait (sd:16365).
    It reads the shadow alone, in the caller's transaction, and calls no tracker.
    """
    from .shadow_sync import trackers  # noqa: PLC0415 -- as above
    if not guard_on(connection):
        return None
    named = connection.execute("SELECT source, external_id FROM item WHERE id = ?", (item,)).fetchone()
    ref = ref_of(named) if named is not None else None
    if ref is None:
        return None
    tracker, name = ref
    if tracker == "jira" and tracker not in trackers():
        return None
    rows = issue_rows(connection, ref)
    if tracker == "jira" and ref not in rows:
        return _not_read(connection, item, name, now or datetime.now(UTC))
    row = rows.get((tracker, name.lower()) if tracker == "github" else ref)
    if not isinstance(row, sqlite3.Row) or row["state"] != "open":
        return None
    # Jira's assignee is one name, which may hold a comma; GitHub's is the logins, joined (`shadow_sync.assignees`).
    held = (row["assignee"] or "").strip()
    holders = [held] if tracker == "jira" else [login.strip() for login in held.split(",") if login.strip()]
    if not held or _mine(connection, row, name, holders) or _building(connection, item):
        return None
    if tracker == "jira" and unread(connection, item, name, since=row["last_seen"]):
        return None
    return (f"item {item}'s ticket {tracker}:{name} is assigned to {', '.join(holders)}"
            f"{_as_read(connection, row, now or datetime.now(UTC))}; take it once the tracker names you or nobody, "
            f"after the next sync ({GUARD})")


def _not_read(connection: sqlite3.Connection, item: int, name: str, now: datetime) -> str | None:
    """The refusal of a Jira ticket no shadow row names: it may be another person's, and the next sync reads it
    (`jira_moves`). It passes once the job noted that Jira will not give the ticket, while an open build owns the
    item, and on a hub whose Jira sync never succeeded, where no next sync would end the wait."""
    from .progress import tracker_freshness  # noqa: PLC0415 -- progress imports reads
    sync = tracker_freshness(connection, "jira", now=now)
    if sync["last_success_at"] is None or unread(connection, item, name) or _building(connection, item):
        return None
    late = "" if sync["state"] == "fresh" else f" (the jira sync is {sync['state']})"
    return (f"item {item}'s ticket jira:{name} is not read yet{late}, so who holds it is not known; take it after "
            f"the next sync, or run `sd shadow sync` on the hub ({GUARD})")


def _mine(connection: sqlite3.Connection, row: sqlite3.Row, name: str, holders: list[str]) -> bool:
    """Whether the open, assigned ticket `row` is the operator's, or one the guard has no say on.

    Jira: the row's `reason` is `assigned`, which each read restates from the ticket's own fields. GitHub: the
    operator's login is among the assignees; the reason does not serve there, since a row only the open sweep saw
    has none or keeps an old one (`writes.upsert_shadow`). The login is the author of the `filed` rows, as
    `repos.intake_issues` reads it; while no row names one, whose an issue is cannot be said. A repository outside
    intake holds only the rows that involve the operator, and the operator cannot assign there: no claim exists.
    """
    if row["tracker"] == "jira":
        return row["reason"] == "assigned"
    from .repos import intake_repos  # noqa: PLC0415 -- repos imports writes, which imports reads
    if name.rpartition("#")[0].lower() not in {slug.lower() for slug in intake_repos(connection).values()}:
        return True
    logins = {found[0].lower() for found in connection.execute(
        "SELECT DISTINCT author FROM shadow WHERE tracker = 'github' AND reason = 'filed' AND author IS NOT NULL")}
    return not logins or not logins.isdisjoint(login.lower() for login in holders)


def _building(connection: sqlite3.Connection, item: int) -> bool:
    """Whether an open build owns `item`. Its press, pickup or teammate start was the take, and the guard ran
    there; the claim's move into `in_progress` is no new take, so a ticket that changed hands since stops no
    build. Asked last, before a refusal alone. A build queued before the key went on passes unchecked."""
    from .runner import OWNING  # noqa: PLC0415 -- runner imports writes, which imports reads
    return connection.execute(f"SELECT 1 FROM build WHERE item = ? AND status IN {OWNING} LIMIT 1",
                              (item,)).fetchone() is not None


def _as_read(connection: sqlite3.Connection, row: sqlite3.Row, now: datetime) -> str:
    """The age of `row` for a refusal, or "" while its tracker's sync is fresh: a stale row still decides."""
    from .progress import tracker_freshness  # noqa: PLC0415 -- progress imports reads
    state = tracker_freshness(connection, row["tracker"], now=now)["state"]
    if state == "fresh":
        return ""
    sync = f"the {row['tracker']} sync " + ("has never run" if state == "never" else f"is {state}")
    try:
        seconds = max(0, int((now - datetime.fromisoformat(row["last_seen"])).total_seconds()))
    except (TypeError, ValueError):
        return f": {sync}"
    age = f"{seconds // 86400} d" if seconds >= 172800 else f"{seconds // 3600} h" if seconds >= 3600 else f"{seconds // 60} min"
    return f", as read {age} ago: {sync}"
