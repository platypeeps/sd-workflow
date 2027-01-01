"""The sections `sd today`, `sd-status` and the dashboard show, as plain dicts (sd:5098).

Each function reads the shared database at run time and takes an optional
`repos` filter: the `item.repo` keys (`~/repos/name`) to keep, None among
them for the items in no repository, or None for every repository. A lane entry is keyed by its GitHub repository, so it is
matched to a key through the `repo` row's remote. Every row carries `id` (the
item), `repo` (its key, or None) and `title`; the rest is per section, as each
docstring says. `sections` reads them all in the one order the renderers use.
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

from . import hub
from .build import HEALTH, IN_LANE, rides, waiting_on
from .lane_rows import WAITS_ON_PR, lane_rows, lane_scan, waits_on_pr
from .reads import (
    _STATUS_SINCE,
    IDEA_KINDS,
    LANE_TRIPPED,
    MOVED,
    REVIEW_BATCH,
    WORK_KIND,
    _now,
    _parse,
    _unparked_clause,
    backlog_items,
    breaker_hold,
    done_delivered_at,
    lane_reviewers,
    newest_lane_rows,
    open_notes,
    repo_in,
    scheduled_clause,
    today_items,
)
from .reporting import _current_basis
from .runner import OWNING, RUNNABLE_KINDS
from .ship import this_host
from .workflow import BUILD_FOLLOWUP, is_item_id

#: `sd_lane.KEY_PREFIX`: a lane entry is the newest `checkpoint` row of its key.
LANE_KEY_PREFIX = "lane:v1:"
#: Lane states in the order `landing` lists them; the queue holds the first three. A held entry waits on a person.
LANE_ORDER = ("running", "held", "pending", "prepared", WAITS_ON_PR, "tripped", "handed_back", "failed", "skipped")
#: The section keys of `sections`, in the order every renderer prints them.
ORDER = ("attention", "operations", "decisions", "landing", "queues", "delivered", "planned", "blocked", "unscheduled", "actions", "work")
#: A choice line of a decision, as the dashboard's Decisions reads one (sd:3012).
OPTION_LINE = re.compile(r"^[ \t]*Option:[ \t]*\S", re.MULTILINE)
#: Kinds that are not work to schedule: ideas wait for promotion, reports for acknowledgement.
_UNSCHEDULED_SKIPS = (*IDEA_KINDS, "report")
_CODE_DELIVERY = re.compile(r"Code delivery (\S+) at ([0-9a-f]{40,64})\b")
_PULL = re.compile(r"/pull/([0-9]+)\b")
_BLOCKED_BECAUSE = re.compile(r"-> blocked by [^:\n]*: *(.*)")
_WAITING = re.compile(r"\s*(?:waiting|waits)\s+(?:on|for)\b", re.IGNORECASE)
#: The one line a set of `blocked_by` records (`workflow._blocked_by`): a whole list, so an id may leave it.
_SET_WAITS = re.compile(r"Waits on (sd:[0-9]{1,18}(?:, sd:[0-9]{1,18})*)(; set by \S+)")
#: An item a reason names, not yet marked done; 18 digits keep the id an int SQLite binds.
_NAMED_ITEM = re.compile(r"\bsd:([0-9]{1,18})\b(?! \(done\))")
#: A weekly grill: the task the KISS audit files under `sd task add --ref grill:<date>` (pack sd:6022).
GRILL = "(item.source IS 'task-ref' AND substr(item.external_id, 1, 6) IS 'grill:')"


def _keep(repos: Iterable[str | None] | None) -> set[str | None] | None:
    return None if repos is None else set(repos)


def _first_line(text: Any) -> str:
    return str(text or "").strip().partition("\n")[0]


def _attention_rows(connection: sqlite3.Connection, keep: set[str | None] | None) -> list[tuple[Any, Any]]:
    """Each open report whose fields say it needs attention, newest first, with that `attention` value."""
    where, values = repo_in("repo", keep)
    rows = connection.execute(
        f"SELECT * FROM item WHERE kind = 'report' AND source IS NOT 'brief' AND status != 'done' AND {where}"
        " ORDER BY created_at DESC, id DESC", values).fetchall()
    found = []
    for row in rows:
        try:
            why = json.loads(row["fields"] or "{}").get("attention")
        except (ValueError, AttributeError):
            why = "fields unreadable"
        if why:
            found.append((row, why))
    return found


#: A satellite's request for the hub's mail, Slack, Notion or Drive work: `sd task add --ref hub:<host>-<slug>`
#: (system sd:7324 H2). The exact source, so a mistyped ref is no request.
HUB_REQUEST = "(item.source IS 'task-ref' AND substr(item.external_id, 1, 4) IS 'hub:')"
#: A hub request's Attention `why`: what the hub session does with it.
HUB_WHY = "hub request: claim it, answer in a note, close it"


def _hub_rows(connection: sqlite3.Connection, keep: set[str | None] | None) -> list[tuple[Any, str]]:
    """Each open hub request, with its `why`, when this machine holds the hub role (pack sd:7358).

    The role is `sd db fence`'s (`hub.machine_role`), asked only when a
    request is open: `holder` and `off` (one machine, no hub named) list
    them, `elsewhere` (a satellite) lists none, and `unknown` lists them
    with the reason, as a failed read is no satellite.
    """
    where, values = repo_in("item.repo", keep)
    rows = connection.execute(
        f"SELECT * FROM item WHERE item.status != 'done' AND {HUB_REQUEST} AND {where}"
        " ORDER BY created_at DESC, id DESC", values).fetchall()
    if not rows:
        return []
    found = hub.machine_role(connection)
    if found.state == "elsewhere":
        return []
    why = HUB_WHY if found.state in ("holder", "off") else f"{HUB_WHY}; hub role unknown: {found.reason}"
    return [(row, why) for row in rows]


def attention(connection: sqlite3.Connection, *, repos: Iterable[str | None] | None = None,
              now: str | None = None) -> list[dict]:
    """Open reports whose fields say they need attention, and on the hub open hub requests (`_hub_rows`),
    newest first, then the stranded items (`stranded`): `status`, `why`, `at`.

    Unreadable fields count, as an unknown is no pass.
    """
    keep = _keep(repos)
    rows = sorted([*_attention_rows(connection, keep), *_hub_rows(connection, keep)],
                  key=lambda pair: (pair[0]["created_at"], pair[0]["id"]), reverse=True)
    return [*({"id": row["id"], "repo": row["repo"], "status": row["status"], "title": row["title"],
               "why": why if isinstance(why, str) else "", "at": row["created_at"]}
              for row, why in rows), *stranded(connection, repos=keep, now=now)]


#: How long an item may sit in_progress with no build and no lane entry before Attention lists it (pack sd:10167).
STRANDED_HOURS = 2
#: The lane entry states that still move an item: one in them holds it, not stranded.
LIVE_LANE = ("queued", "running", "pending")
#: The lane entry states a reader shows as landing: the live ones and `prepared`, a passed gate whose merge
#: waits, which Landing now lists too (sd:12339).
LANDING_LANE = (*LIVE_LANE, "prepared")


def _lane_states(connection: sqlite3.Connection,
                 states: tuple[str, ...] = LIVE_LANE) -> tuple[set[int], dict[int, str]]:
    """The items a current lane entry in `states` holds, as its item or a `closes` member, and each item's
    newest entry status.

    An entry is current while it is the newest of its repository and lead item, whatever a newer one's end:
    `sd_lane.retry` adds an entry, keeps the old one as history and takes only the newest (`newest_entry`),
    so an older prepared entry delivers nothing (sd:12339). A member's own entry is another lead's: it
    leaves the bundle that closes the member current. Newest is by the order the hub took the entries in.
    """
    # The store reads the three fields (sd:15865): a whole body is a few kB, and Today asks seven times a render. A
    # body that does not parse, or is no object, is no row; an `item` that is no integer and a `closes` that is no
    # list are none, as `is_item_id` and the list check below read them from the parsed body.
    rows = lane_scan(connection, "states", lambda: connection.execute(
        "SELECT state.key, json_extract(state.body, '$.status') AS status, "
        "CASE json_type(state.body, '$.item') WHEN 'integer' THEN json_extract(state.body, '$.item') END AS item, "
        "CASE json_type(state.body, '$.closes') WHEN 'array' THEN json_extract(state.body, '$.closes') END AS closes "
        "FROM state JOIN (SELECT MAX(id) AS last, MIN(id) AS first FROM state "
        "WHERE kind = 'checkpoint' AND substr(key, 1, ?) = ? GROUP BY key) ON state.id = last "
        "WHERE CASE WHEN json_valid(state.body) THEN json_type(state.body) END = 'object' ORDER BY first",
        (len(LANE_KEY_PREFIX), LANE_KEY_PREFIX)).fetchall())
    current: dict[tuple[str, Any], tuple[Any, list[int]]] = {}
    last: dict[int, str] = {}
    for row in rows:
        status, item = row["status"], row["item"]
        named = [number for number in [item, *(json.loads(row["closes"]) if row["closes"] else ())] if is_item_id(number)]
        for number in named:
            last[number] = str(status or "unknown")
        if is_item_id(item):  # as `landing`: an entry with no lead names no row
            repository = row["key"][len(LANE_KEY_PREFIX):].rpartition(":")[0]
            current[(repository, item)] = (status, named)
    return {number for status, named in current.values() if status in states for number in named}, last


def _laned(connection: sqlite3.Connection) -> set[int]:
    """The items a `LANDING_LANE` entry holds (`_lane_states`): their build state stays until delivery settles
    it, and readers show them as landing, not blocked (sd:11085, sd:12339). Enqueue writes nothing to them."""
    return _lane_states(connection, LANDING_LANE)[0]


#: The status a reader shows for a blocked item a live lane entry holds: the lane owns it (sd:11468).
LANDING = "landing"


def landing_ids(connection: sqlite3.Connection, rows: Iterable[Any]) -> set[int]:
    """The ids of `rows` (each with `id` and `status`) that a reader shows as `LANDING`: blocked, and held by a
    live lane entry (`_laned`) as its item or a `closes` member. The one projection every list of items reads
    (sd:11468): no lane move writes an item's status, so a requeued bundle's blocked members stay blocked in the
    store while the lane lands them. The lane is read only when a row is blocked."""
    blocked = {row["id"] for row in rows if row["status"] == "blocked"}
    return blocked & _laned(connection) if blocked else set()


def shown(connection: sqlite3.Connection, rows: list[dict]) -> list[dict]:
    """`rows` with `LANDING` as the status of each one `landing_ids` names (sd:11468)."""
    held = landing_ids(connection, rows)
    return [{**row, "status": LANDING} if row["id"] in held else row for row in rows]


def stranded(connection: sqlite3.Connection, *, repos: Iterable[str | None] | None = None,
             now: str | None = None) -> list[dict]:
    """Items in_progress for more than `STRANDED_HOURS` that a build took once, with no queued or running build and
    no live lane entry (`LIVE_LANE`): nothing moves them, so the operator must (pack sd:10167). Each names its
    last build and its last lane status, oldest first. A hand-worked item, which no build ever took, is no
    row: a session may hold it for days."""
    current = _parse(_now(now)) or datetime.now(timezone.utc)
    where, values = repo_in("item.repo", _keep(repos))
    rows = connection.execute(
        f"SELECT item.id, item.repo, item.status, item.title, {_STATUS_SINCE} AS since, "
        "build.id AS build, build.status AS assigned FROM item JOIN build ON build.id = "
        "(SELECT MAX(id) FROM build WHERE build.item = item.id) WHERE item.status = 'in_progress' "
        f"AND NOT EXISTS (SELECT 1 FROM build other WHERE other.item = item.id AND other.status IN ('queued', "
        f"'running')) AND {where} ORDER BY since, item.id", values).fetchall()
    if not rows:
        return []
    live, last = _lane_states(connection)
    found = []
    for row in rows:
        since = _parse(row["since"])
        if since is None or row["id"] in live or current - since <= timedelta(hours=STRANDED_HOURS):
            continue
        hours = int((current - since).total_seconds() // 3600)
        lane = f"last lane status {last[row['id']]}" if row["id"] in last else "no lane entry"
        found.append({"id": row["id"], "repo": row["repo"], "status": row["status"], "title": row["title"],
                      "why": f"in_progress {hours} h, no build or lane entry moves it: last build "
                             f"{row['build']} {row['assigned']}, {lane}", "at": row["since"]})
    return found


#: The finding of a report whose fields do not parse: it may name this machine, so it is a row, not a pass.
FIELDS_UNREAD = "fields unreadable; whether this report names this machine is unknown"


def _host_findings(basis: Any, host: str) -> list[str]:
    """The lines of a report's attention basis that name `host`, each cut to its finding.

    A cron report writes `<job> on <host>: <finding>` per line, and a failed
    run `job exited N on <host>`, with a grade in brackets and the job's
    first line after a colon when it has them (`reporting.ingest_log`). That
    line keeps all but ` on <host>`, so its finding names the exit code
    (pack sd:7399). A line that only heads the next ones (`App Store updates
    pending:` over `App Store updates pending: <app>`) is dropped, as the
    lines under it say it.
    """
    host = re.escape(host)
    exited = re.compile(rf"^(?P<head>job exited -?[0-9]+) on {host}(?P<rest>(?:[ \t]+\(.*|:.*)?)$")
    pattern = re.compile(rf"^(?P<head>.*?) on {host}(?::[ \t]*(?P<finding>.*)|[ \t]*)$")
    found = []
    for line in str(basis or "").splitlines():
        if match := exited.match(line):
            found.append((match["head"] + match["rest"]).strip())
        elif match := pattern.match(line):
            found.append((match["finding"] or match["head"]).strip())
    return [text for text in found
            if not (text.endswith(":") and any(other != text and other.startswith(text) for other in found))]


def machine_gate(gate: Any) -> dict | None:
    """`_gate`'s holders and waiters, with the slot cap, the load and its limit when the snapshot has them."""
    found = _gate(gate)
    if found is not None and isinstance(gate, dict):
        found.update({key: gate.get(key) for key in ("slots", "load", "load_max")})
    return found


def operations(connection: sqlite3.Connection, *, host: str | None = None, gate: Any = None,
               repos: Iterable[str | None] | None = None) -> dict:
    """This machine's findings and gate (pack sd:5432): `host`, `findings` and `gate` (`machine_gate`).

    The reports are `attention`'s, of `repos` (pack sd:6488); the gate is the
    machine's, whatever the filter. Each finding row is one line of a report's current basis
    (`reporting._current_basis`) that names `host`, by default `this_host`,
    `hostname -s` lower-cased: `id`, `repo`, `title`, `job` (the
    `external_id` before `:`) and `finding`. A report with no `fields.report`
    names no host; one whose fields do not parse is a `FIELDS_UNREAD` row.
    """
    host = host or this_host()
    findings = []
    for row, _ in _attention_rows(connection, _keep(repos)):
        try:
            lines = _host_findings(_current_basis({"fields": row["fields"] or "{}"}), host)
        except KeyError:
            lines = []
        except (ValueError, TypeError, AttributeError):
            lines = [FIELDS_UNREAD]
        job = str(row["external_id"] or "").partition(":")[0] or "-"
        findings += [{"id": row["id"], "repo": row["repo"], "title": row["title"], "job": job, "finding": text}
                     for text in lines]
    return {"host": host, "findings": findings, "gate": machine_gate(gate)}


def _note_row(note: sqlite3.Row) -> dict:
    return {"id": note["item"], "note": note["id"], "repo": note["item_repo"], "status": note["item_status"],
            "title": _first_line(note["body"]), "item_title": note["item_title"], "at": note["timestamp"]}


def decisions(connection: sqlite3.Connection, *, repos: Iterable[str | None] | None = None) -> list[dict]:
    """Open questions with two or more `Option:` lines, oldest first: `note` (what `--answers` takes),
    `title` (the question's first line), `item_title`, `at`.

    A review batch's questions are `review_questions`' count, not rows: the
    dashboard's Review page labels them, and `sd-next` walks these rows (sd:5130).
    The read has no cap, as `decisions.document`'s (pack sd:6338): plain and
    grill questions it leaves out filled one and hid rows (pack sd:7400).
    """
    grilled = {row["id"] for row in grill(connection, repos=repos)}
    notes = open_notes(connection, "question", batches=False, limit=None, repos=_keep(repos))
    return shown(connection, [_note_row(note) for note in notes
                              if len(OPTION_LINE.findall(note["body"] or "")) >= 2 and note["item"] not in grilled])


def grill(connection: sqlite3.Connection, *, repos: Iterable[str | None] | None = None) -> list[dict]:
    """Open grill items with open questions, oldest first: `questions` (how many wait), `at` (when filed).

    Their questions are no `decisions` rows: the operator answers them in one
    fresh session by saying 'grill', and `sd today` says the grill is ready
    (pack sd:6022).
    """
    where, values = repo_in("item.repo", _keep(repos))
    return [dict(row) for row in connection.execute(
        f"""
        SELECT item.id, item.repo, item.title, item.created_at AS at, COUNT(note.id) AS questions
          FROM item JOIN note ON note.item = item.id AND note.kind = 'question' AND note.resolved_at IS NULL
         WHERE item.status != 'done' AND {_unparked_clause(connection)} AND {GRILL} AND {where}
         GROUP BY item.id ORDER BY item.created_at ASC, item.id ASC
        """, values)]


def review_questions(connection: sqlite3.Connection, *, repos: Iterable[str | None] | None = None) -> int:
    """How many open questions review batches hold, on items neither done nor parked (sd:5130)."""
    where, values = repo_in("item.repo", _keep(repos))
    return connection.execute(
        f"SELECT COUNT(*) FROM note JOIN item ON item.id = note.item"
        f" WHERE note.kind = 'question' AND note.resolved_at IS NULL AND item.status != 'done'"
        f" AND {_unparked_clause(connection)} AND {REVIEW_BATCH} AND {where}", values).fetchone()[0]


#: `reads.open_notes`' default cap, kept for the shown followups (sd:11085).
FOLLOWUPS_SHOWN = 200


def followups(connection: sqlite3.Connection, *, repos: Iterable[str | None] | None = None) -> list[dict]:
    """Open action notes, oldest first, except a report's own, which is the report's attention row, and a build's
    own `Build blocked: ` one on an item a live lane entry holds, which the lane answers (sd:11085):
    `note`, `title` (the followup's first line), `item_title`, `at`."""
    keep = _keep(repos)
    reports = {row["id"] for row, _ in _attention_rows(connection, keep)}
    # The cap applies after the laned build followups go, so a hidden one takes no shown one's place.
    notes = open_notes(connection, "action", repos=keep, without=reports, limit=None)
    laned = _laned(connection) if any(_build_followup(note) for note in notes) else set()
    return shown(connection, [_note_row(note) for note in notes
                              if not (_build_followup(note) and note["item"] in laned)][:FOLLOWUPS_SHOWN])



def _build_followup(note: sqlite3.Row) -> bool:
    """A build's own followup, as `workflow.machine_followup` reads one: no session, its exact opening."""
    return note["session"] is None and str(note["body"] or "").startswith(BUILD_FOLLOWUP)


def _closed(connection: sqlite3.Connection, repos: Iterable[str | None] | None, now: str | None,
            hours: int, before: str | None = None) -> list[dict]:
    """Every item closed or merged in the last `hours`, newest first, with its `pr` and `commit` or None. With `before`,
    UTC text to the second, no note from then on is read: a later landing hides none in the window (sd:16702).

    `at` is its newest closing note's time, which `sd today`'s Delivered and its window read. `landed` is the time of
    its newest note that carries the delivery, or None: a later close by hand moves `at`, not the day it landed
    (outside review, sd:15862)."""
    cutoff = (_parse(_now(now)) or datetime.now(timezone.utc)) - timedelta(hours=hours)
    where, values = repo_in("item.repo", _keep(repos))
    rows = connection.execute(
        f"""
        SELECT note.item, note.body, note.timestamp, item.title, item.repo
          FROM note JOIN item ON item.id = note.item
         WHERE substr(note.timestamp, 1, 19) >= ? AND (? IS NULL OR substr(note.timestamp, 1, 19) < ?) AND {where}
           AND ((note.kind = 'status_change' AND {_moved_to('done')})
             OR (note.kind = 'comment' AND note.body LIKE 'Code delivery %'))
         ORDER BY note.id DESC
        """,
        (cutoff.strftime("%Y-%m-%dT%H:%M:%S"), before, before, *values),
    ).fetchall()
    found: dict[int, dict] = {}
    for row in rows:
        entry = found.setdefault(row["item"], {"id": row["item"], "repo": row["repo"], "title": row["title"],
                                               "at": row["timestamp"], "pr": None, "commit": None, "landed": None})
        if merge := _CODE_DELIVERY.match(row["body"]):
            pull = _PULL.search(merge.group(1))
            entry["pr"] = entry["pr"] or (int(pull.group(1)) if pull else None)
            entry["commit"] = entry["commit"] or merge.group(2)
        elif done := done_delivered_at(row["body"]):  # the sentence leads the close's reason (pack sd:14488)
            entry["commit"] = entry["commit"] or done
        else:
            continue
        entry["landed"] = entry["landed"] or row["timestamp"]  # the rows come newest first
    return list(found.values())


def delivered(connection: sqlite3.Connection, *, repos: Iterable[str | None] | None = None,
              now: str | None = None, hours: int = 24, before: str | None = None) -> list[dict]:
    """Items a merged PR or a verified delivery landed in the last `hours`, newest first:
    `pr`, `commit`, `at` (its newest closing note) and `landed` (when it landed).

    The commit comes from `sd-ship`'s `delivered at` transition or its
    `Code delivery` note. An item closed by hand has neither and is
    `closed_by_hand`'s, so a bulk close is not a screen of rows.
    """
    return [row for row in _closed(connection, repos, now, hours, before) if row["commit"]]


def closed_by_hand(connection: sqlite3.Connection, *, repos: Iterable[str | None] | None = None,
                   now: str | None = None, hours: int = 24) -> list[dict]:
    """Items closed in the last `hours` with no PR or delivered commit, newest first: `delivered`'s fields."""
    return [row for row in _closed(connection, repos, now, hours) if not row["commit"]]


def repo_paths(connection: sqlite3.Connection) -> dict[str, list[str]]:
    """Every registered repository's key by its lower-case GitHub `owner/name`; two checkouts can share one."""
    from .repos import parse_remote

    paths: dict[str, list[str]] = {}
    for row in connection.execute("SELECT path, remote FROM repo WHERE remote IS NOT NULL"):
        found = parse_remote(row["remote"])
        if found.kind == "github":
            paths.setdefault(f"{found.owner}/{found.name}".lower(), []).append(row["path"])
    return paths


def repo_keys(connection: sqlite3.Connection) -> dict[str, str]:
    """Each registered repository's key by its lower-case GitHub `owner/name`, the last registered of a shared one."""
    return {slug: found[-1] for slug, found in repo_paths(connection).items()}


#: A research repository's tracked sources (the research-repo standard); `watched` reads it.
WATCHLIST = Path("20-map") / "MAP-source-watchlist.md"
_WATCHED = re.compile(r"(?:github\.com/|`)([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)")


def watched(connection: sqlite3.Connection, root: Path | str) -> list[str]:
    """The registered repositories `root`'s watchlist names, by `owner/name`, in its order; `[]` without one.

    A research repository's companions for `sd today --here` (sd:8844): no setting row, the file says.
    """
    try:
        text = (Path(root) / WATCHLIST).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return []
    keys = repo_keys(connection)
    named = (keys.get(slug.lower().removesuffix(".git")) for slug in _WATCHED.findall(text))
    return list(dict.fromkeys(path for path in named if path))


def issues(connection: sqlite3.Connection, *, repos: Iterable[str | None]) -> list[dict]:
    """The open GitHub issues of `repos`' remotes for `sd today --here` (sd:8844), the operator's first.

    Each row is `id` (the issue number), `repo`, `status`, `why` (`needs you` for an issue assigned to or filed
    by the operator, `repos.MINE`), `title`, `url` and `at` (last seen); newest seen first within each group.
    """
    from .repos import MINE

    keep = set(repos)
    by_slug = {slug: path for slug, path in repo_keys(connection).items() if path in keep}
    if not by_slug:
        return []
    rows = connection.execute(
        "SELECT repo, number, url, title, reason, last_seen FROM shadow WHERE tracker = 'github' "
        f"AND kind = 'issue' AND state = 'open' AND lower(repo) IN ({', '.join('?' for _ in by_slug)}) "
        "ORDER BY last_seen DESC, id DESC", list(by_slug)).fetchall()
    found = [{"id": row["number"], "repo": by_slug[row["repo"].lower()], "status": "open",
              "why": "needs you" if row["reason"] in MINE else "", "title": row["title"], "url": row["url"],
              "at": row["last_seen"], "ref": f"github:{row['repo']}#{row['number']}".lower()} for row in rows]
    return sorted(found, key=lambda row: not row["why"])


def fold_issues(connection: sqlite3.Connection, found: dict, shown: dict[str, int | None]) -> None:
    """sd:12224: an issue an open item shown above is filed under (`--ref github:<owner>/<repo>#N`) is that item's row.

    `shown` names each section the view prints and how many of its rows, None for all: a row past that cut, or in a
    section the view never prints, names no issue (review of sd:12224). The issue leaves `found["issues"]` and every
    printed row of the item names it, `aura#832 · <title>`; an issue whose item is done or not printed stays listed.
    The header count follows the list.
    """
    refs = {row["ref"]: row for row in found.get("issues") or []}
    if not refs:
        return
    linked = {row["id"]: str(row["external_id"]).lower() for row in connection.execute(
        "SELECT id, external_id FROM item WHERE source = 'task-ref' AND status != 'done' "
        f"AND lower(external_id) IN ({', '.join('?' for _ in refs)})", list(refs))}
    named = set()
    for key, rows in found.items():
        if key == "issues" or key not in shown or not isinstance(rows, list):
            continue
        for row in rows[:shown[key]]:
            ref = linked.get(row.get("id")) if isinstance(row, dict) else None
            if ref and row.get("title") is not None:
                slug, _, number = ref.removeprefix("github:").partition("#")
                tag = f"{slug.rpartition('/')[2]}#{number} · "
                if not str(row["title"]).startswith(tag):  # one row dict can sit in two sections
                    row["title"] = tag + str(row["title"])
                named.add(ref)
    found["issues"] = [row for row in found["issues"] if row["ref"] not in named]
    if "issues" in found.get("summary", {}):
        found["summary"]["issues"] = len(found["issues"])


def _gate(gate: Any) -> dict | None:
    """`sd gate status --json`'s holders and waiters, or the reason they could not be read."""
    if gate is None:
        return None
    if isinstance(gate, str):
        return {"holders": [], "waiters": [], "error": gate}
    return {"holders": [{key: entry.get(key) for key in ("slot", "label", "since")} for entry in gate.get("holders", [])],
            "waiters": [{key: entry.get(key) for key in ("place", "label", "since")} for entry in gate.get("waiters", [])],
            "error": None}


def landing(connection: sqlite3.Connection, *, repos: Iterable[str | None] | None = None, gate: Any = None) -> dict:
    """The lane: `entries`, each item's newest entry that neither merged nor was cancelled, running first,
    and `gate`, the machine's gate slots.

    An entry carries `entry` (its lane id), `repository` (GitHub `owner/name`),
    `status` (`waits on PR` for a merge its pull request holds, `lane_rows.waits_on_pr`; `held` for a
    pending entry the runner skips until its release, sd:15382),
    `step`, `place`, `since` and `why`: what a prepared entry's item
    waits on (`_wait_reason`), written after the entry's enqueue, a held entry's release command, else "". Newest is by the order the hub took
    the entries in, as `sd_lane.newest_entry` reads it; an entry of a done
    item shows only while it is still queued. `place` counts the
    repository's running and pending entries by position. `since` is when
    the entry started running, else when the hub queued it. The lane records
    no ETA, so none is given.

    `gate` is what the caller read from `sd gate status --json` (the slots
    are files on this machine, not rows), or the text of why that read
    failed; it returns as `holders`, `waiters` and `error`, or None.
    """
    keys, keep = repo_keys(connection), _keep(repos)
    newest: dict[tuple[str, Any], tuple[int, dict]] = {}
    # A bundle entry's `closes` supersede each member's older entries too (pack sd:9694).
    closed: dict[tuple[str, Any], int] = {}
    unread = 0
    for stored in lane_rows(connection):
        entry = stored.entry
        # One bad checkpoint is counted, never the end of every other row (pack sd:8822).
        # An item that is no item id, or a `closes` member that is none, names no row (pack sd:9694 class pass).
        if entry is None or not is_item_id(entry.get("item")):
            unread += 1
            continue
        repository = stored.key[len(LANE_KEY_PREFIX):].rpartition(":")[0]
        # An unregistered repository's entry has no key: it is no repository's, not one of no repository.
        if keep is not None and (keys.get(repository.lower()) is None or keys[repository.lower()] not in keep):
            continue
        key = (repository, entry.get("item"))
        if entry.get("status") == "cancelled":
            continue
        if stored.first > newest.get(key, (0, {}))[0]:
            newest[key] = (stored.first, {**entry, "repository": repository, "queued_at": stored.queued_at})
        closes = entry.get("closes")
        for member in closes if isinstance(closes, list) else ():
            if is_item_id(member):
                closed[(repository, member)] = max(closed.get((repository, member), 0), stored.first)
    # A newer bundle hides only a member's failed or skipped history: its own live entry still lands.
    live = [entry for key, (first, entry) in newest.items()
            if entry.get("status") != "merged"
            and (entry.get("status") not in FAILED_LANE or closed.get(key, 0) < first)]
    items = {row["id"]: row for row in connection.execute(
        f"SELECT item.id, item.title, item.status, {_WAIT_COLUMNS} FROM item "
        f"WHERE item.id IN ({', '.join('?' for _ in live)})", [entry.get("item") for entry in live]).fetchall()}
    queued = LANE_ORDER[:3]
    for entry in live:
        if entry.get("status") == "pending" and entry.get("held"):
            entry["status"] = "held"
    # A tripped entry shows whatever its item's status: it waits on the lead's release or cancel (pack sd:13602).
    live = [entry for entry in live
            if entry.get("status") in (*queued, LANE_TRIPPED) or items.get(entry.get("item"), {"status": ""})["status"] != "done"]
    live.sort(key=lambda entry: (entry.get("position") or 0, entry["id"]))
    places: dict[str, int] = {}
    found = []
    for entry in live:
        row, repository = items.get(entry.get("item")), entry["repository"]
        place = None
        if entry.get("status") in queued:
            place = places[repository] = places.get(repository, 0) + 1
        found.append({"id": entry.get("item"), "repo": keys.get(repository.lower()), "entry": entry["id"],
                      "repository": repository, "step": entry.get("step"),
                      # A merge held for an approval or a running check waits; it did not fail (sd:15119).
                      "status": WAITS_ON_PR if waits_on_pr(entry) else entry.get("status"),
                      "reviewers": lane_reviewers(entry),
                      "place": place, "since": entry.get("started_at") or entry["queued_at"],
                      "title": row["title"] if row is not None else entry.get("title", ""),
                      # A prepared entry waits on its merge: what the item waits on, which Blocked leaves to this
                      # row (sd:12275). A moving entry's older wait is stale.
                      "why": (_open_waits(connection, row["status"],
                                          _wait_reason(row, after=entry["queued_at"])) or "")
                      if row is not None and entry.get("status") == "prepared"
                      else f"sd-ship lane release {entry['item']}" if entry.get("status") == "held"
                      else breaker_hold(entry) or ""})  # a tripped entry waits on the lead (pack sd:13602)
    rank = {status: index for index, status in enumerate(LANE_ORDER)}
    found.sort(key=lambda entry: rank.get(str(entry["status"]), len(rank)))
    return {"entries": found, "gate": _gate(gate), "unread": unread}


#: The stored build states the Queues panel lists (pack sd:6946), beside the landing ones (`builds`).
BUILD_STATES = ("queued", "running", "blocked")


def queues(connection: sqlite3.Connection, *, repos: Iterable[str | None] | None = None,
           now: str | None = None, lane: dict | None = None) -> list[dict]:
    """The three queues in one list, as Today's Queues panel and `sd today` show it (pack sd:6946):
    `queue` is `ready`, `build` or `lane`, with `status`, `detail` and `since`.

    Ready is each ready item in the backlog's order (priority first) that no
    build holds and a build takes (`RUNNABLE_KINDS`): a followup is the
    operator's step, which Suggested offers instead (sd:12010). Build is each queued, running, blocked or
    landing build (`builds`): `detail` is its newest run's step, or the reason the run ended. Lane is
    `landing`'s entries (`lane`, when the caller read it already), with the
    entry's `why`, else the step a stopped entry stopped at, `place` for a queued one, and the entry's own `step`,
    which the lane track places it by (sd:15855).
    """
    keep = _keep(repos)
    built = builds(connection, repos=keep)
    # A laned item's blocked build is no row (`builds`), but the item is still held: the lane's, not Ready's.
    building = {row["item"] for row in built} | _laned(connection)
    found = [{"queue": "ready", "id": row["id"], "repo": row["repo"], "title": row["title"], "status": "ready",
              "detail": " · ".join(part for part in (f"P{row['priority']}" if row["priority"] is not None else "-",
                                                     waiting_on(connection, row)) if part),
              "since": row["status_since"]}
             for row in backlog_items(connection, status="ready", now=now)
             if (keep is None or row["repo"] in keep) and row["id"] not in building and not row["scheduled"]
             and row["kind"] in RUNNABLE_KINDS]
    found += [{"queue": "build", "id": row["item"], "repo": row["repo"], "title": row["title"], "status": row["status"],
               "detail": row["why"] if row["status"] == "blocked" and row["why"] else row["step"] or "-",
               "since": row["since"]} for row in built]
    entries = (lane if lane is not None else landing(connection, repos=keep))["entries"]
    found += [{"queue": "lane", "id": entry["id"], "repo": entry["repo"], "title": entry["title"],
               "status": entry["status"], "since": entry["since"], "step": entry.get("step"),
               "detail": " · ".join(part for part in (entry.get("why") or entry.get("step") or "-",
                                                      entry.get("reviewers")) if part),
               "place": entry["place"]} for entry in entries]
    return found


def builds(connection: sqlite3.Connection, *, repos: Iterable[str | None] | None = None) -> list[dict]:
    """Each queued, running, blocked or landing build, oldest first: the Queues panel's build rows, and the
    blocked build rows Queue lists (system sd:8651), from this one read.

    Each is `build`, `lead` (its bundle's lead, itself when it leads), `item`, `repo`, `title`, `status`,
    `since`, `step` (its own newest run's), and `why`: for a blocked one the first line of the reason its own newest
    run ended with, else of its own result, which a member with no run of its own, or one never built, carries.
    `landing` is a `done` build whose run is open at a lane step, its bundle's run and step for a member: enqueue
    ends the build, and the run holds no builder slot (sd:8277; operator ruling, sd:13980; sd:15133).
    A blocked or landing one whose item a live lane entry holds is no row: the lane's row shows it (sd:11085).
    """
    where, values = repo_in("item.repo", _keep(repos))
    rows = connection.execute(
        f"""
        SELECT build.id AS build, COALESCE(build.parent, build.id) AS lead,
               build.item, item.repo, item.title, build.queued_at AS since, build.result, run.detail,
               CASE WHEN runner_run.id IS NULL THEN build.status ELSE '{LANDING}' END AS status,
               COALESCE(runner_run.step, run.step) AS step
          FROM build JOIN item ON item.id = build.item
          LEFT JOIN runner_run AS run ON run.id = (SELECT id FROM runner_run
                                                WHERE runner_run.build = build.id
                                                ORDER BY run DESC LIMIT 1)
          LEFT JOIN runner_run ON build.status = 'done' AND {rides()} AND runner_run.released_at IS NULL AND {IN_LANE}
         WHERE build.scope = 'build'
           AND (build.status IN ({', '.join('?' for _ in BUILD_STATES)}) OR runner_run.id IS NOT NULL)
           AND {where}
         ORDER BY build.queued_at, build.id
        """, (*BUILD_STATES, *values)).fetchall()
    held = ("blocked", LANDING)
    laned = _laned(connection) if any(row["status"] in held for row in rows) else set()
    return [{"build": row["build"], "lead": row["lead"], "item": row["item"], "repo": row["repo"],
             "title": row["title"], "status": row["status"], "since": row["since"], "step": row["step"],
             "why": _first_line(row["detail"] or row["result"]) if row["status"] == "blocked" else ""}
            for row in rows if not (row["status"] in held and row["item"] in laned)]


#: The state key prefix of a failure already pushed, one `watermark` row per entry or run (pack sd:6946).
PUSHED = "pushed:"
#: The build run outcomes a push reports.
FAILED_OUTCOMES = ("blocked", "lane_failed", "timed_out", "error_max_turns")
#: The lane states a push reports.
FAILED_LANE = ("failed", "skipped")


#: How far back the push of an end reads (sd:15855): an older end is no news, so the first tick after `sd.auto` names
#: `push` sends no day of landings.
END_HOURS = 2


def _ends_due(connection: sqlite3.Connection, now: str | None) -> list[dict]:
    """The three ends `sd.auto`'s `push` turns on (sd:15855), from events that exist: a lane entry whose newest
    checkpoint reads merged (`landed:<repository>:<entry>`), a teammate run its lead ended (`ended:<run>`), and an open
    teammate run silent past its budget and grace (`overdue:<run>`, `teammate.overdue`).

    Each reads the last `END_HOURS`: a landing by its `finished_at`, so a later checkpoint of an old one is no news;
    an overdue run by when it became overdue, so a beat stamped ahead of this clock is none. Each is `key`, `title`,
    `item` and `body`. The title is the item's ref and what happened, never the item's title: a push leaves the
    machine. The caller makes the body the item's dashboard link.
    """
    from . import teammate

    current = _parse(_now(now)) or datetime.now(timezone.utc)
    since = current - timedelta(hours=END_HOURS)

    def end(key: str, repo: Any, item: int, said: str) -> dict:
        return {"key": key, "title": f"{str(repo).rstrip('/').rpartition('/')[2]} sd:{item} {said}", "item": item, "body": f"sd:{item}"}

    found = []
    for row in newest_lane_rows(connection, since.strftime("%Y-%m-%dT%H:%M:%S")):
        try:
            entry = json.loads(row["body"])
        except (TypeError, ValueError):
            continue
        if not isinstance(entry, dict) or entry.get("status") != "merged" or not is_item_id(entry.get("item")):
            continue
        finished = _parse(entry["finished_at"]) if isinstance(entry.get("finished_at"), str) else None
        if finished is not None and finished < since:
            continue
        repository, _, ident = row["key"][len(LANE_KEY_PREFIX):].rpartition(":")
        found.append(end(f"landed:{repository}:{ident}", repository, entry["item"], "landed"))
    found += [end(f"ended:{row['id']}", row["repo"], row["item"], "builder ended") for row in connection.execute(
        "SELECT run.id, run.repo, build.item FROM runner_run AS run JOIN build ON build.id = run.build "
        "WHERE build.scope = ? AND run.outcome IS NOT NULL AND run.released_at >= ? ORDER BY run.released_at, run.id",
        (teammate.SCOPE, since.isoformat(timespec="seconds")))]
    for run in teammate.open_runs(connection):
        beat = _parse(run["heartbeat_at"] or run["created_at"])
        if beat is None or not teammate.overdue(run, current.isoformat()):
            continue
        late = beat + timedelta(minutes=run["budget_minutes"] + teammate.GRACE_MINUTES)
        if since <= late <= current:
            found.append(end(f"overdue:{run['id']}", run["repo"], teammate.members(connection, run["build"])[0]["item"],
                             "builder over budget"))
    return found


def push_due(connection: sqlite3.Connection, *, now: str | None = None, ends: bool = False) -> list[dict]:
    """Each failure the operator has not had a push for (pack sd:6946): a lane entry that failed or was
    skipped, a build run that ended blocked or failed in the last day, and an item a failed health check
    after an auto-pickup merge filed in the last day. Each is `key`, `title` and `body`.

    A success pushes nothing unless `ends`: then a landing, a builder's end and a run over its budget are rows too
    (`_ends_due`, sd:15855). Each key is pushed once: the caller records `PUSHED + key` after a send.
    """
    found = [{"key": f"lane:{entry['repository']}:{entry['entry']}", "title": f"Lane {entry['status']}: sd:{entry['id']}",
              "body": f"{entry['title']} (step {entry.get('step') or '-'})"}
             for entry in landing(connection)["entries"] if entry["status"] in FAILED_LANE]
    since = ((_parse(_now(now)) or datetime.now(timezone.utc)) - timedelta(days=1)).isoformat(timespec="seconds")
    runs = connection.execute(
        f"""
        SELECT run.id, run.outcome, run.detail, build.item, item.title
          FROM runner_run AS run JOIN build ON build.id = run.build
          JOIN item ON item.id = build.item
         WHERE build.scope = 'build' AND run.updated_at >= ?
           AND run.outcome IN ({', '.join('?' for _ in FAILED_OUTCOMES)})
         ORDER BY run.updated_at, run.id
        """, (since, *FAILED_OUTCOMES)).fetchall()
    found += [{"key": f"build:{row['id']}", "title": f"Build {row['outcome']}: sd:{row['item']}",
               "body": f"{row['title']}: {_first_line(row['detail'])[:300]}"} for row in runs]
    # The critical push of a failed health check after an auto-pickup merge (pack sd:6097, system sd:5997).
    found += [{"key": f"health:{row['id']}", "title": f"Auto-pickup off: health failed, sd:{row['id']}",
               "body": row["title"]} for row in connection.execute(
        "SELECT id, title FROM item WHERE substr(title, 1, ?) = ? AND created_at >= ? ORDER BY id",
        (len(HEALTH), HEALTH, since))]
    if ends:
        found += _ends_due(connection, now)
    pushed = {row[0] for row in connection.execute(
        "SELECT key FROM state WHERE kind = 'watermark' AND substr(key, 1, ?) = ?", (len(PUSHED), PUSHED))}
    return [row for row in found if PUSHED + row["key"] not in pushed]


def planned(connection: sqlite3.Connection, *, repos: Iterable[str | None] | None = None,
            now: str | None = None) -> list[dict]:
    """Open unparked work items (`reads.WORK_KIND`) due after today, soonest first: `status`, `due`, `priority`.

    Today's and overdue ones are `work`. A scheduled occurrence of a recurring
    series (`reads.opens_on_clause`) is in neither until its lead brings it
    back (pack sd:5648).
    """
    where, values = repo_in("item.repo", _keep(repos))
    return shown(connection, [{"id": row["id"], "repo": row["repo"], "status": row["status"], "title": row["title"],
                               "due": row["due"], "priority": row["priority"], "kind": row["kind"]}
                              for row in connection.execute(
        f"""
        SELECT item.* FROM item
         WHERE item.status != 'done' AND item.due > ? AND {WORK_KIND} AND {_unparked_clause(connection)}
           AND NOT {scheduled_clause(connection, "?")} AND {where}
         ORDER BY item.due ASC, item.priority IS NULL, item.priority ASC, item.id ASC
        """,
        (_now(now)[:10], _now(now)[:10], *values),
    )])


def unscheduled(connection: sqlite3.Connection, *, repos: Iterable[str | None] | None = None) -> list[dict]:
    """Open work with no due date, lane entry or active build, highest priority first:
    `status`, `priority`, `created_at`.

    Blocked items are `blocked`'s, and in-progress ones are `work`'s.
    """
    laned = {entry["id"] for entry in landing(connection, repos=repos)["entries"]}
    where, values = repo_in("item.repo", _keep(repos))
    rows = connection.execute(
        f"""
        SELECT item.* FROM item
         WHERE item.status IN ('planning', 'ready') AND item.due IS NULL
           AND item.kind NOT IN ({', '.join('?' for _ in _UNSCHEDULED_SKIPS)})
           AND {_unparked_clause(connection)} AND {where}
           AND NOT EXISTS (SELECT 1 FROM build WHERE build.item = item.id
                            AND build.status IN ({', '.join('?' for _ in OWNING)}))
         ORDER BY item.priority IS NULL, item.priority ASC, item.id ASC
        """,
        (*_UNSCHEDULED_SKIPS, *values, *OWNING),
    ).fetchall()
    return [{"id": row["id"], "repo": row["repo"], "status": row["status"], "title": row["title"],
             "priority": row["priority"], "created_at": row["created_at"], "kind": row["kind"]}
            for row in rows if row["id"] not in laned]


def suggested(connection: sqlite3.Connection, *, repos: Iterable[str | None] | None = None, now: str | None = None,
              queued: list[dict] | None = None) -> list[dict]:
    """What sd-next offers next (pack sd:7314), in its order: `queues`' ready items, then `work`'s open items due
    today or before, oldest due first (pack sd:8238), then `planned` soonest first, then `unscheduled` highest
    priority first. Each row is `id`, `repo`, `title`, `status`, `why` (`ready`, `due`, `planned` or
    `unscheduled`), `due`, `priority` and `kind` (the Queue's Build reads it, pack sd:8532).

    An item counts once, under its first reason. One with a lane entry or a build is left out: the
    Queue view shows it as a merging, next, blocked or working row. `queued` is `queues`' rows when the caller
    read them already. Live items and the per-repo cap are the caller's: they depend on what it shows.
    """
    queued = queues(connection, repos=repos, now=now) if queued is None else queued
    # A lane entry's members too: a blocked member hides from building but the lane holds it (sd:11085).
    taken = {row["id"] for row in queued if row["queue"] in ("build", "lane")} | _laned(connection)
    ready = [row for row in queued if row["queue"] == "ready"]
    fields = {row["id"]: row for row in connection.execute(
        f"SELECT id, due, priority, kind FROM item WHERE id IN ({', '.join('?' for _ in ready)})",
        [row["id"] for row in ready])} if ready else {}
    # A ready idea or report is a vault reference note, not work (sd:8281).
    ready = [row for row in ready if fields[row["id"]]["kind"] not in _UNSCHEDULED_SKIPS]
    due = [row for row in work(connection, repos=repos, now=now)
           if row["due"] is not None and row["kind"] not in _UNSCHEDULED_SKIPS]
    found = []
    for why, rows in (("ready", [{**row, **dict(fields[row["id"]])} for row in ready]),
                      ("due", due),
                      ("planned", planned(connection, repos=repos, now=now)),
                      ("unscheduled", unscheduled(connection, repos=repos))):
        for row in rows:
            if row["id"] not in taken:
                taken.add(row["id"])
                found.append({"id": row["id"], "repo": row["repo"], "title": row["title"], "status": row["status"],
                              "why": why, "due": row.get("due"), "priority": row.get("priority"), "kind": row["kind"]})
    return found


def _moved_to(status: str) -> str:
    """SQL true for a status note `<old> -> <status> by ...`: the first ` -> ` is the move's, as `<old>` is one
    word; a reason that names a move, `In Progress -> Done failed`, is no move (lane review of sd:13971)."""
    return f"substr(note.body, instr(note.body, ' -> '), {len(status) + 8}) = ' -> {status} by '"


#: An item's newest move to blocked and its newest comment, each with when, which `_wait_reason` reads.
_WAIT_COLUMNS = f"""(SELECT body FROM note WHERE note.item = item.id AND note.kind = 'status_change'
                      AND {_moved_to('blocked')} ORDER BY note.id DESC LIMIT 1) AS moved,
                   (SELECT timestamp FROM note WHERE note.item = item.id AND note.kind = 'status_change'
                      AND {_moved_to('blocked')} ORDER BY note.id DESC LIMIT 1) AS blocked_at,
                   (SELECT body FROM note WHERE note.item = item.id AND note.kind = 'comment'
                     ORDER BY note.id DESC LIMIT 1) AS comment,
                   (SELECT timestamp FROM note WHERE note.item = item.id AND note.kind = 'comment'
                     ORDER BY note.id DESC LIMIT 1) AS comment_at"""


def _wait_reason(row: Any, after: Any = None) -> str | None:
    """What an item (`status` and `_WAIT_COLUMNS`) waits on: the reason on its newest move to blocked, else its
    newest comment when that says it waits; "" for a blocked one that names nothing; None when it waits on nothing.

    With `after`, a source written at or before it, or at no time it can read, names nothing: a lane entry's
    reason must be newer than its enqueue, or a build's resolved block reads as the merge's wait (sd:12275)."""
    bound = None if after is None else _parse(after)

    def fresh(stamp: Any) -> bool:
        written = _parse(stamp) if after is not None else None
        return after is None or (bound is not None and written is not None and written > bound)

    waiting = row["comment"] if row["comment"] and _WAITING.match(row["comment"]) and fresh(row["comment_at"]) else ""
    if row["status"] != "blocked" and not waiting:
        return None
    moved = row["moved"] if fresh(row["blocked_at"]) else None
    because = _BLOCKED_BECAUSE.search(moved or "") if row["status"] == "blocked" else None
    return _first_line(because.group(1) if because and because.group(1).strip() else waiting)


def _open_waits(connection: sqlite3.Connection, status: str, why: str | None) -> str | None:
    """`why` as its items stand now (sd:15362): a done blocker holds nothing, and the close leaves the note that
    named it. The recorded set line (`_SET_WAITS`) drops each done item; naming only done ones, a blocked item
    says so and any other waits on nothing, None. A handwritten wait may name more than its ids, so it keeps
    every word and marks each done item; any other reason is `why` as it is."""
    if not why or not _WAITING.match(why):
        return why
    named = [int(number) for number in _NAMED_ITEM.findall(why)]
    done = {row[0] for row in connection.execute(
        "SELECT id FROM item WHERE status = 'done' AND id IN (SELECT value FROM json_each(?))", (json.dumps(named),))}
    if not done:
        return why
    recorded = _SET_WAITS.fullmatch(why)
    if recorded is None:
        return _NAMED_ITEM.sub(lambda item: f"{item[0]} (done)" if int(item[1]) in done else item[0], why)
    if still := ", ".join(f"sd:{number}" for number in named if number not in done):
        return f"Waits on {still}{recorded[2]}"
    return f"Blocker done: {recorded[1]}" if status == "blocked" else None


def blocked(connection: sqlite3.Connection, *, repos: Iterable[str | None] | None = None,
            landing: bool = False) -> list[dict]:
    """Open work items (`reads.WORK_KIND`) that are blocked or whose newest comment says they wait on someone:
    `status`, `why` (the reason on the newest move to blocked, else that comment), `since`. One a live lane
    entry holds is no row: it is landing (sd:11085); with `landing`, it is one too."""
    where, values = repo_in("item.repo", _keep(repos))
    rows = connection.execute(
        f"""
        SELECT item.id, item.title, item.status, item.repo, {_WAIT_COLUMNS},
               (SELECT timestamp FROM note WHERE note.item = item.id AND note.kind = 'status_change'
                 AND {MOVED} ORDER BY note.id DESC LIMIT 1) AS moved_at,
               item.updated_at
          FROM item
         WHERE item.status != 'done' AND {WORK_KIND} AND {_unparked_clause(connection)} AND {where}
         ORDER BY item.id ASC
        """,
        values,
    ).fetchall()
    laned = _laned(connection) if rows and not landing else set()
    found = []
    for row in rows:
        why = None if row["id"] in laned else _open_waits(connection, row["status"], _wait_reason(row))
        if why is None:
            continue
        found.append({"id": row["id"], "repo": row["repo"], "status": row["status"], "title": row["title"],
                      "why": why, "since": row["moved_at"] or row["updated_at"]})
    return found



#: A blocked item that rides another's pull request says so on its move to blocked: `rides draft #60 (sd:12510)`,
#: the PR's number and its lead item (sd:12922). Exact at the start, so a reason that only mentions one is none.
_RIDES = re.compile(r"rides (?:draft )?(?:PR )?#(\d+) \(sd:(\d+)\b")


def riders(connection: sqlite3.Connection, *, repos: Iterable[str | None] | None = None) -> dict[int, list[dict]]:
    """Each lead item and the `blocked` items that ride its pull request, `{lead: [{id, title, pr}]}` (sd:12922):
    the Queue folds the riders under the lead's row. An item that names itself rides nothing.

    sd:13216: a rider a lane entry holds rides too: an old prepared entry of its own, left when its work moved
    to the lead's draft, still holds it, and `blocked` alone leaves it out."""
    found: dict[int, list[dict]] = {}
    for row in blocked(connection, repos=repos, landing=True):
        match = _RIDES.match(row["why"] or "")
        if match and int(match.group(2)) != row["id"]:
            found.setdefault(int(match.group(2)), []).append(
                {"id": row["id"], "title": row["title"], "pr": int(match.group(1))})
    return found

def work(connection: sqlite3.Connection, *, repos: Iterable[str | None] | None = None,
         now: str | None = None) -> list[dict]:
    """`today_items` as dicts, in its order: every item column, and `status_since`. A blocked one a live lane
    entry holds has `LANDING` as its status (`shown`, sd:11468)."""
    keep = _keep(repos)
    return shown(connection, [dict(row) for row in today_items(connection, now=now)
                              if keep is None or row["repo"] in keep])


def sections(connection: sqlite3.Connection, *, repos: Iterable[str | None] | None = None,
             now: str | None = None, gate: Any = None) -> dict[str, Any]:
    """Every section in `ORDER`, read once, with `summary` counts first, then `closed_by_hand` and `grill`.

    `summary["review_questions"]` and `summary["grill"]` count what `decisions` leaves out.
    """
    keep = None if repos is None else list(dict.fromkeys(repos))
    found: dict[str, Any] = {
        "attention": attention(connection, repos=keep, now=now),
        "operations": operations(connection, gate=gate, repos=keep),
        "decisions": decisions(connection, repos=keep),
        "landing": landing(connection, repos=keep, gate=gate),
        "queues": [],
        "delivered": delivered(connection, repos=keep, now=now),
        "planned": planned(connection, repos=keep, now=now),
        "blocked": blocked(connection, repos=keep),
        "unscheduled": unscheduled(connection, repos=keep),
        "actions": followups(connection, repos=keep),
        "work": work(connection, repos=keep, now=now),
    }
    found["queues"] = queues(connection, repos=keep, now=now, lane=found["landing"])
    by_hand = closed_by_hand(connection, repos=keep, now=now)
    week = ((_parse(_now(now)) or datetime.now(timezone.utc)) + timedelta(days=7)).strftime("%Y-%m-%d")
    summary = {key: len(found[key]) for key in ORDER if key not in ("landing", "operations")}
    summary["landing"] = len(found["landing"]["entries"])
    summary["operations"] = len(found["operations"]["findings"])
    summary["planned_this_week"] = sum(1 for row in found["planned"] if row["due"] <= week)
    summary["closed_by_hand"] = len(by_hand)
    summary["review_questions"] = review_questions(connection, repos=keep)
    grilled = grill(connection, repos=keep)
    summary["grill"] = sum(row["questions"] for row in grilled)
    return {"summary": summary, **{key: found[key] for key in ORDER}, "closed_by_hand": by_hand, "grill": grilled}
