"""Tasks: the rows and the Details reading behind the default UI's Tasks page (sd:2124).

The page is `v2/tasks.html`; it holds no rows. It reads two JSON documents,
both built here from the reads v1 already makes, so the port adds no second
query of the store:

- `/api/tasks` is `document`: every row `reads.backlog_items` returns for v1
  /backlog (unparked open items; `done` for the week only with `done=1`, and no open idea, sd:15881), then the open items
  the nightly prune parked (`parked`, its stamp; None on every other row), each with the
  revision a write sends back and the statuses `workflow.allowed_statuses`
  accepts for it, so the board refuses a move for the reason the library
  would, before it posts. Each row carries its `reads.age_bucket` key and the
  document names the buckets (`ages`), so the page's age filter is the one
  Operations' histogram counts with (sd:2589). Each row also carries whether `workflow.edit_item`
  takes its fields (`_edit_capability`), so Edit, P2, recurrence and a
  matrix drop are off, with the library's reason, where the edit would fail.
  The document's `attention` is the page's rail badge (sd:3446, `_attention`).
  A vault base row (sd:3977) also carries its `base` (`fields.kind`), `stage` and `score`; every other row has None.
  A repeating row carries its `recurrence_lead` and, from `backlog_items` (pack sd:5648), `opens_on` and `scheduled`:
  the page lists a scheduled occurrence only under its Scheduled scope (sd:5649). The document's `lead` says whether
  the store takes a lead; a store before schema 41 does not, and the page then shows no Lead field or column.
- `/api/tasks/<id>` is `details`: what `sd task show <id> --json` prints
  (`item`, `notes`, `revision`, from `workflow.item_state`), split into the
  status history and the other notes as v1's item page splits them, plus the
  item's builds (`reads.item_builds`, with the cancel capability
  and revision `sd builds cancel` checks), and its
  external context (`reads.item_shadow` and `progress.tracker_freshness`,
  v1's "External context" block), or `null` when the item has none. A vault base row's
  `base` is its stage moves, declared fields and body (`_base`), or `null` for any other row.
  `preview` is the item page's Preview panel (`preview.panel`, sd:16350), or `null` for any other item.
  `row` is the item as `/api/tasks` would list it, and `left_out` why that list does not, or `null` (sd:5462).

Every write the page makes goes through a route `server.action_route`
already answered for v1: status, edit (priority, due, recurrence), note
resolve, task cancel (`/cancel-task`, the bulk
Close of sd:3012), Unpark (the edit route with `parked: false`, sd:3012), and Park (the
same route with `parked: true`, sd:5906, sd:11275).
Fix (`/api/sessions/items/<id>/fix`, sd:3456) is new, and Reports and Today post it too: `fix_session`
starts a herdr session for the item and adds a note. Draft email (`/draft-email`, sd:3463) is Tasks' alone:
the mail plugin's `sd_mail_email_draft` has claude write an email about a task or followup and saves it as a Gmail draft, never sent, with a note
naming it. File GitHub issue and File Jira issue (`/file-issue`, sd:5103) are `issue_filing`'s: each row carries
`issue_targets`, where each would file or why it is off, and `issue_link`, the issue its ref names. Nothing here writes.
"""

from __future__ import annotations

import json
import re
import subprocess
from datetime import date, datetime, timedelta
from pathlib import Path

from sd_db import reads, repos, workflow
from sd_db.protection import github_slug
from sd_db.reads import PULL, UNKNOWN, shadow_people
from sd_db.records import DOCUMENT_VIEWS
from sd_db.runner import WATCH_SOURCE
from sd_db.sources.vault import SOURCE as VAULT
from sd_db.workflow import WorkflowError
from sd_db.writes import parked_since, status_under_park

from . import issue_filing, pack_module, sweep
from .markup import href
from .now_screen import ADVISORY_REFS

__all__ = ["details", "document", "has_lead", "owed_by"]

#: The board's columns, in order: `workflow.TASK_STATUSES`. Keys 1-5 follow it.
STATUSES = workflow.TASK_STATUSES


def repo_labels(paths):
    """Each path's shortest distinct suffix, as a function of the path; full paths remain in filters and Details."""
    parts = {path: Path(path).parts for path in set(paths) if path}
    labels = {}
    for path, components in parts.items():
        for depth in range(1, len(components) + 1):
            suffix = components[-depth:]
            if sum(other[-depth:] == suffix for other in parts.values()) == 1:
                labels[path] = path if suffix[0] == "/" else "/".join(suffix)
                break
        else:
            labels[path] = path
    return lambda path: labels.get(path, "—")


def _build_states(connection, *, now: str) -> dict[int, str]:
    """Item id -> `running` or `queued`, for an item with a live build; running wins.

    The lanes `reads.runner_board` gives v1's runner board, so no query here.
    """
    board = reads.runner_board(connection, now=now)
    live = {row["item"]: "queued" for row in board["queued"] if row["item"] is not None}
    live.update({row["item"]: "running" for row in board["running"] if row["item"] is not None})
    return live


def _edit_capability(row) -> dict:
    """Whether `workflow.edit_item` takes this row's fields, with the reason it gives when it refuses.

    The refusal `edit_item` makes for a field edit before it reads the changes: a kind outside
    `workflow.DETAIL_KINDS`. Without this, such a row showed Edit, P2 and the matrix drop, and every save failed
    (review, PR #46). `test_v2_tasks` checks it against `edit_item` itself.
    """
    reason = None
    if row["kind"] not in workflow.DETAIL_KINDS:
        reason = f"{row['kind']} items use their own editing workflow"
    return {"allowed": reason is None, "reason": reason}


def hotfix_unread(row) -> str | None:
    """Why `edit_item` refuses a hotfix mark (`workflow._hotfix`), or None: fields it cannot read back, or a
    repository outside the pack and system with no mark to clear (sd:12792)."""
    try:
        fields = json.loads(row["fields"] or "{}")
    except (TypeError, ValueError, RecursionError):
        fields = None
    if not isinstance(fields, dict):
        return "the item's fields do not read, so its hotfix mark cannot be set"
    return None if workflow.item_hotfix(row) else workflow.hotfix_scope(row)


def document(connection, *, now: str, decide: bool = False, done: bool = False) -> dict:
    """The Tasks rows: one object per `reads.backlog_items` row, in its order. `decide` keeps only the rows Decide's
    Ideas and Followups list (`on_decide`), which is all that page reads of it (sd:15863); its counts cover those rows.
    The Tasks read leaves out the open ideas, which it only counts, and the rows done this week, which only the list and
    the board's Done column show: `done` adds those. The two were 2.1 of the read's 2.8 MB (sd:15881).

    One read snapshot holds every read below (`operations_screen.one_snapshot`). Each was its own before, so an edit
    committed between the row read and its `item_state` paired the old fields with the new revision, and a write chosen
    from the old fields passed the revision check (review, PR #46).
    """
    from .operations_screen import one_snapshot

    with one_snapshot(connection):
        return _document(connection, now=now, decide=decide, done=done)


def _document(connection, *, now: str, decide: bool = False, done: bool = False) -> dict:
    from .places import realms

    found = realms(connection)
    # The parked rows follow the listed ones (sd:3012): the page shows them only under its Parked chip, for Unpark.
    rows = reads.backlog_items(connection, now=now) + reads.backlog_items(connection, now=now, parked=True)
    # Before a row is dropped: a repository keeps one name whether or not the done rows are read.
    label = repo_labels(row["repo"] for row in rows)
    repos = {label(row["repo"]): row["repo"] for row in rows if row["repo"]}
    if not done:
        rows = [row for row in rows if row["status"] != "done"]
    if decide:  # by kind before the per-row reads, then by the rule itself
        rows = [row for row in rows if row["kind"] == "followup" or row["kind"] in reads.IDEA_KINDS]
    out = [row for row in _rows(connection, rows, found, now=now, label=label) if not decide or on_decide(row)]
    # sd:15863: a repository's filing targets once, under its path, not on each of its rows; Details' row keeps its own.
    targets = {row["repo_path"] or "": row.pop("issue_targets") for row in out}
    counts = _decide_counts(out)
    if not decide:
        out = [row for row in out if on_decide(row) != "ideas"]
    # The histogram's buckets with nothing counted: their keys and the labels Operations draws on its bars.
    ages = [{"key": bucket.key, "label": bucket.label} for bucket in reads.age_histogram([], now=now)]
    # sd:11216: open ideas and followups have their Decide tabs; Tasks lists neither, so its badge counts neither.
    listed = [row for row in out if on_decide(row) is None]
    return {"read": now, "statuses": list(STATUSES), "ages": ages, "rows": out, "attention": _attention(listed, now=now),
            "decide": counts, "issue_targets": targets,
            # Every repository the capture box takes as #name, one whose rows were left out too.
            "repos": repos,
            "lead": has_lead(connection),
            # pack sd:6743: the idea kinds, off every row and count until Kind picks one (the Vault view).
            "ideas": list(reads.IDEA_KINDS),
            "realms": {key: found[key] for key in ("state", "source", "problems")},
            # The Personal and Work views' Run sweep (sd:5096, sd:5097): each realm's last run, and whether one runs now.
            "sweeps": sweeps()}


def sweeps() -> dict:
    """Each realm sweep's state, read by the mail plugin (sd:13652); without it, each names why it was not read."""
    try:
        read = pack_module("sd_mail_sweep").status
    except ImportError as error:
        return {realm: {"running": False, "last": None, "error": str(error), "command": ""} for realm in sweep.REALMS}
    return {realm: read(realm) for realm in sweep.REALMS}


def mail_module(name: str):
    """The mail plugin's `name` for a POST; without it `ValueError`, a 400 that names the plugin."""
    try:
        return pack_module(name)
    except ImportError as error:
        raise ValueError(str(error)) from error


def _swept_by(row) -> str | None:
    """The realm sweep that filed the item, by its ref's source part exactly (`<realm>-sweep:...`), or None."""
    ref = row["external_id"] if row["source"] == "task-ref" and isinstance(row["external_id"], str) else ""
    source = ref.split(":", 1)[0]
    return next((realm for realm in sweep.REALMS if source == f"{realm}-sweep"), None)


#: The followup `fields.owed_by` value of a followup someone else owes the operator (sd:11216); any other is the
#: operator's own: Decide's Followups splits "I owe" from "Others owe me" on it.
OWED_BY_OTHERS = "others"

#: The `--ref` sources a session or job run files a followup under (sd:11218): the skills' runs (advisory, open
#: threads, consolidate, triage, closeout, deep and research reviews), a review batch, and a satellite's request to
#: the hub. Such a followup is work for a session, not one the operator owes, so Tasks keeps it and Decide does not.
MACHINE_REFS = frozenset({"advisory", "open-threads", "consolidate", "triage", "closeout", "deep-review",
                          "research-review", "review", "hub"})


#: An idea untouched this many days, by its row and its notes, sits in Decide's Stale ideas group, out of the queue
#: (sd:11220). It is read, not written: no job parks it, and Revive's note is the touch that brings it back.
STALE_DAYS = 90


def stale_idea(row, state: dict, *, now: str) -> bool:
    """Whether an idea row has gone untouched `STALE_DAYS` days: its `updated_at` and every note's time are all older.
    A stamp that does not read counts as touched now, so an unreadable row stays in the queue (sd:11220)."""
    if row["kind"] not in reads.IDEA_KINDS:
        return False
    stamps = [state["item"].get("updated_at"), state["item"].get("created_at"),
              *(note.get("timestamp") for note in state["notes"])]
    parsed = [reads._parse(stamp) for stamp in stamps if stamp]
    current = reads._parse(now)
    if current is None or not parsed or any(stamp is None for stamp in parsed):
        return False
    return current - max(parsed) >= timedelta(days=STALE_DAYS)


def ideas_waiting(connection, *, now: str) -> int:
    """How many ideas Decide's Ideas queue holds, as its tab counts them (`_decide_counts`): open, unparked, not
    scheduled, not stale and no writing piece. Today's "to decide" line reads it (sd:11222) without the whole Tasks document: one read of
    the ideas and one of their notes' times."""
    rows = [row for row in reads.backlog_items(connection, now=now) if row["kind"] in reads.IDEA_KINDS
            and row["piece"] is None and row["status"] != "done" and not is_scheduled(row)]
    if not rows:
        return 0
    times = reads.note_times(connection, [row["id"] for row in rows])
    return sum(not stale_idea(row, {"item": dict(row), "notes": [{"timestamp": stamp} for stamp in times[row["id"]]]},
                              now=now) for row in rows)


def machine_filed(source, external_id) -> bool:
    """Whether an item's ref names a run that filed it (`MACHINE_REFS`), by its source part exactly (sd:11218)."""
    return source == "task-ref" and isinstance(external_id, str) and external_id.split(":", 1)[0] in MACHINE_REFS


def decide_queue(row: dict) -> str | None:
    """The Decide tab that lists a Tasks row, `ideas` or `followups`, or None for a row Tasks keeps (sd:11216).

    Every idea kind (`reads.IDEA_KINDS`, a vault plugin row is one with its `base`) is an idea, unless it is a writing
    piece: one is decided, and its kind stays idea (sd:15336); a `followup` is a followup, unless a run filed it
    (`machine`, sd:11218): Tasks keeps both. With the Decide plugin off (sd:16357) no tab lists a row, so Tasks keeps every one."""
    from . import v2

    if "Decide" not in v2.SECTIONS:
        return None
    if row["kind"] in reads.IDEA_KINDS:
        return "ideas" if row.get("piece") is None else None
    return "followups" if row["kind"] == "followup" and not row.get("machine") else None


def on_decide(row: dict) -> str | None:
    """The Decide tab that lists `row` now, or None for a row Tasks lists: an idea or followup leaves its tab once
    done, parked or scheduled, and Tasks takes it back, where Parked and Unpark, Done and Scheduled only reach it
    (class pass of sd:11216: a parked idea was on no page)."""
    if row["status"] == "done" or row["parked"] or row.get("scheduled"):
        return None
    return decide_queue(row)


def _decide_counts(rows: list[dict]) -> dict:
    """What waits on each Decide tab (sd:11216): the rows `on_decide` gives each, as each tab lists them."""
    counts = {"ideas": 0, "followups": 0}
    for row in rows:
        queue = on_decide(row)
        # A stale idea (sd:11220) waits in its own group, not the queue the count says waits on the operator.
        if queue and not row.get("stale"):
            counts[queue] += 1
    return counts


def owed_by(item) -> str | None:
    """A followup's `fields.owed_by`, `others` or None (the operator's own); None for any other kind (sd:11216)."""
    if item["kind"] != "followup":
        return None
    try:
        fields = json.loads(item["fields"] or "{}")
    except (TypeError, ValueError, RecursionError):
        return None
    return OWED_BY_OTHERS if isinstance(fields, dict) and fields.get("owed_by") == OWED_BY_OTHERS else None


def issue_people(people: dict, item) -> dict | None:
    """A Jira or GitHub issue item's creator and owner (`by`, `owner`), "unknown" where no one shadow row says;
    None for an item whose ref names no such issue, or a pull request only (sd:13784 re-review)."""
    ref = issue_filing.ref_of(item)
    if ref is None:
        return None
    key = ("github", ref[1].lower()) if ref[0] == "github" else ref
    found = people.get(key)
    return None if found == PULL else found or {"by": UNKNOWN, "owner": UNKNOWN}


def _rows(connection, rows, found, *, now: str, label=None) -> list[dict]:
    """One Tasks row per item row, in order: the shape `/api/tasks` lists and `details` gives an item it leaves out.

    `found` is `places.realms`, the realm rules each row's `realm` follows; `label` names a repository, by default
    among those of `rows`.
    """
    from sd_db import build
    from sd_db.today import landing_ids

    from .places import (
        area_of,
        own_area,
        placed_repo,
        placer,
        realm_of,
        report_area,
        report_realm,
    )

    label = label or repo_labels(row["repo"] for row in rows)
    live = _build_states(connection, now=now)
    # sd:11468: a blocked row a live lane entry holds shows as landing; its `status` stays the store's for writes.
    landing = landing_ids(connection, rows)
    rules = None if found["state"] == "error" else found["list"]  # a row never set names no realm: Personal (sd:15785)
    mine = placer(connection)
    out = []
    filing = {}
    people = shadow_people(connection)
    sources = None
    lane = None  # `reads.lane_entries_by_item`, read once for the page's split rows (sd:12761)
    for row in rows:
        state = workflow.item_state(connection, row["id"])
        if row["status"] == "in_progress" and lane is None:
            lane = reads.lane_entries_by_item(connection)
        if row["kind"] == "report" and sources is None:
            sources = _report_sources(connection)
        if row["repo"] not in filing:
            filing[row["repo"]] = issue_filing.targets(connection, row["repo"])
        out.append({
            "id": row["id"], "title": row["title"], "kind": row["kind"], "status": row["status"],
            "priority": row["priority"], "due": row["due"],
            "repo": label(row["repo"]) if row["repo"] else None, "repo_path": row["repo"],
            "recurrence": row["recurrence"], "piece": row["piece"], "recurrence_anchor": state["item"]["recurrence_anchor"],
            # pack sd:5648: the lead in days (None is 0), and the day a scheduled occurrence opens. A store before 041 or
            # a pack before sd:5648 has neither: None and 0, and `_document`'s `lead` turns the Lead field off.
            "recurrence_lead": state["item"].get("recurrence_lead"),
            "opens_on": _column(row, "opens_on"), "scheduled": is_scheduled(row),
            "build": live.get(row["id"]), "landing": row["id"] in landing,
            # The due date a completion today gives the next occurrence, for the confirm to name before it writes.
            "next_due": workflow.next_occurrence_due(state["item"]) if row["recurrence"] else None,
            "status_since": row["status_since"], "age": reads.age_bucket(row, now=now), "revision": state["revision"],
            # The matrix's urgency is `reads.is_urgent`, decided here. Without the due-date rule it is
            # `urgent_otherwise`, which the page keeps for a due edit made before the rows are read again.
            "urgent": reads.is_urgent(row, now=now),
            "urgent_otherwise": reads.is_urgent({**dict(row), "due": None}, now=now),
            # The row's own `item_state`, so each row reads its history once (sd:2380).
            "allowed": (allowed := workflow.allowed_statuses(connection, row["id"], state=state)),
            "edit": _edit_capability(row),
            "parked": parked_since(row),
            # The status a park left (`park.from`), which a Parked row names (sd:12744); `parked` when unread.
            "park_from": status_under_park(row) if row["status"] == "parked" else None,
            # Build takes a blocked item whose bundle a split holds (pack sd:9581); its Retry refuses. And one
            # its own build blocked whose bundle Retry no longer takes (pack sd:10294): `build._item`'s two
            # blocked cases, so the row's Build is on exactly where the press takes the item.
            # And an in_progress member a hand split left behind (`build.split_left`, lead review round 5 of
            # sd:12374): the Build Fix's refusal names takes it fresh, so Tasks offers it, unless its own work
            # is held (`build._split_holds`), which the press refuses (sd:12761).
            "split_held": (row["status"] == "blocked" and (
                build.split_held(connection, row["id"]) or build._rebuild_since(connection, row["id"]) is not None))
                or (row["status"] == "in_progress"
                    and (away := build.split_left(connection, row["id"], lane=lane)) is not None
                    and not build._split_holds(connection, row["id"], away, lane)),
            # A park a build or prune set lifts at the press to the status it left (`build._item(lift=True)`), so
            # Build is on where that status takes one; a park by hand holds (lead review of build/sd-3003).
            "park_builds": _park_builds(connection, row, allowed),
            # sd:15863: the one area the Area pick lists the row under, by the rule of every page (`places.placer`):
            # the item's own area, a house chore's Home, else its repo's; a row with no repo is Personal's alone.
            # A report is where Reports puts it. None is unknown: the realm row did not read.
            "place": (report_area(mine, *_job_basis(state["item"])) if row["kind"] == "report"
                      else mine(item=state["item"])),
            # pack sd:8010: an item's own area (`fields.area`, or a house chore's home), and `area_set` says the item
            # carries one itself: Details' Area shows and sets that one.
            "area": area_of(placed := placed_repo(row["repo"], state["item"]), row["kind"], own=own_area(row["repo"], state["item"])),
            "area_set": bool(workflow.item_area(state["item"])) and row["kind"] != "report",
            # The operator's hotfix mark (`fields.hotfix`), `off` for none: Details' Hotfix control sets it.
            "hotfix": workflow.item_hotfix(state["item"]) or "off",
            "hotfix_off": hotfix_unread(state["item"]),
            # The realm Tasks' Realm filter narrows to: Personal, Work and the others (sd:5064, `places.realm_of`).
            "realm": (report_realm(*_job_basis(state["item"]), rules, **sources) if row["kind"] == "report"
                      else realm_of(placed, row["kind"], rules)),
            # File GitHub issue and File Jira issue (sd:5103): where each would file, or why it is off; and the
            # issue the item's ref names, for the row's link icon.
            "issue_targets": filing[row["repo"]], "issue_link": issue_filing.link_of(state["item"]),
            # sd:13784: a Jira or GitHub issue item's creator and owner from its shadow row; the Queue's External
            # filter hides the rows that have one.
            "external": issue_people(people, state["item"]),
            # sd:10915: an advisory item, so a refresh hides one filed after /api/now's `advisories.ids` read.
            "advisory": row["source"] == "task-ref" and str(row["external_id"] or "").startswith(ADVISORY_REFS),
            # sd:16261: a watched repository's digest item, which the Queue's Parked leaves out and Tasks' Parked lists.
            "watch": row["source"] == WATCH_SOURCE,
            # sd:11977: a converted work row keeps its folder's repository, as edit_item refuses the move.
            "repo_locked": workflow.folder_row(row),
            # sd:11216: Decide's Ideas shows the oldest first and each card's age; Followups splits on who owes it.
            "created": state["item"]["created_at"], "owed_by": owed_by(state["item"]),
            # sd:11218: a followup a run filed stays on Tasks, off Decide's Followups and Today's count.
            "machine": machine_filed(row["source"], row["external_id"]),
            # Review of build/sd-3481: a realm sweep's wait drafts in the account its ref names, area or none.
            "swept": _swept_by(row) is not None,
            # sd:11220: an idea untouched 90 days waits in Decide's Stale ideas group, where Revive brings it back.
            "stale": stale_idea(row, state, now=now),
            **_base_fields(state["item"]),
        })
    return out


def _report_sources(connection) -> dict:
    """What `places.report_realm` reads (pack sd:7774): each registered GitHub checkout by lower-case `owner/name`,
    and the report families; a family list that did not read is None, so no report gets a family's realm or Personal
    by it: its realm is unknown (pack sd:7792)."""
    from sd_db.today import repo_keys

    from .reports_screen import families

    read = families(connection)
    return {"checkouts": repo_keys(connection), "families": None if read["state"] == "error" else read["list"]}


def _job_basis(item) -> tuple[str | None, str | None]:
    """A report item's job and current attention basis, or Nones when its fields do not read. The basis is
    `repeats.basis` once a later run stored one, else the first run's, as `sd_db.reporting.CURRENT_BASIS` reads it; any
    failure to read the fields, such as nesting too deep or a value that is not text, is Nones (pack sd:7792)."""
    try:
        fields = json.loads(item["fields"] or "{}")
    except (ValueError, TypeError, RecursionError):
        return None, None
    report = fields.get("report") if isinstance(fields, dict) else None
    if not isinstance(report, dict):
        return None, None
    repeats = fields.get("repeats")
    basis = repeats.get("basis") if isinstance(repeats, dict) else None
    return report.get("job"), report.get("attention_basis") if basis is None else basis


def _column(row, name: str):
    """`row[name]`, or None when the read has no such column: `reads.backlog_items` before pack sd:5648, or `item_by_id`."""
    return row[name] if name in row.keys() else None


def is_scheduled(row) -> bool:
    """Whether a `reads.backlog_items` row is a scheduled occurrence (pack sd:5648), which a list shows only once it opens.

    An area's Tasks, Metrics' age, Start next, Scoring and Decisions hide it, as Tasks does (sd:5670).
    A pack before sd:5648 gives no `scheduled`: nothing is scheduled, and every row shows as before.
    """
    return bool(_column(row, "scheduled"))


def _scheduled(connection, row, *, now: str):
    """`row` with the `opens_on` `reads.item_opens_on` gives (pack sd:5648) and `scheduled`, so Details' row is the list's.

    A pack before sd:5648 has no `item_opens_on`: the row as it is, which `_column` reads as not scheduled.
    """
    opens = getattr(reads, "item_opens_on", None)
    opens_on = opens(connection, row["id"]) if opens else None
    return {**dict(row), "opens_on": opens_on, "scheduled": int(opens_on > now[:10])} if opens_on else row


def has_lead(connection) -> bool:
    """Whether an edit can write `recurrence_lead` (pack sd:5648): the store has the column and `edit_item` takes it."""
    columns = {row[1] for row in connection.execute("PRAGMA table_info(item)")}
    return "recurrence_lead" in columns and "recurrence_lead" in getattr(workflow, "RECURRENCE_FIELDS", ())


def _left_out(row, *, now: str) -> str | None:
    """Why `/api/tasks` leaves the item out, for Details to say when a link opens it there (sd:5462); None if it lists it.

    These are `reads.backlog_items`' rules: no report without `attention` (`_NOT_A_QUIET_REPORT`), nothing done before
    the week (`include_done_days`), no parked writing piece, and no row in a Documents view (`reads.NOT_A_DOCUMENT`,
    pack sd:6262). `test_v2_tasks` checks them against the rows it lists.
    """
    try:
        fields = json.loads(row["fields"] or "{}")
    except (TypeError, ValueError):
        fields = None
    if row["kind"] == "report" and not (isinstance(fields, dict) and fields.get("attention") is True):
        return "a report that needs no attention"
    view = reads.document_view(fields)
    if view:
        return f"a document: it shows under Files > {DOCUMENT_VIEWS.get(view, view)}"
    cutoff = (datetime.fromisoformat(now.replace("Z", "+00:00")) - timedelta(days=7)).strftime("%Y-%m-%d")
    if row["status"] == "done" and not (row["status_since"] and row["status_since"] >= cutoff):
        return "done before the week"
    if row["status"] == "parked" and row["piece"] is not None:
        return "a parked writing piece, which revives through its own workflow"
    return None


def _base_fields(item) -> dict:
    """A vault base row's kind, stage and score (sd:3977), None for every other row."""
    if item["source"] != VAULT:
        return {"base": None, "stage": None, "score": None}
    fields = json.loads(item["fields"] or "{}")
    return {"base": fields.get("kind"), "stage": item["stage"], "score": fields.get("score")}


def _attention(rows, *, now: str) -> dict:
    """The rail badge (sd:3446): open, unparked rows past their due day are warning, and those due within 2 days caution.

    A scheduled occurrence (pack sd:5648) counts once it opens, as Tasks lists it only then.

    Days are calendar days in this machine's zone, as the page's row glyphs count them in the browser on the same machine.
    """
    today = datetime.fromisoformat(now.replace("Z", "+00:00")).astimezone().date()

    def state(row) -> str:
        if row["status"] == "done" or row["parked"] or row.get("scheduled") or not row["due"]:
            return ""
        days = (date.fromisoformat(row["due"][:10]) - today).days
        return "warning" if days < 0 else "caution" if days <= 2 else ""

    from .v2.pages import attention

    return attention(map(state, rows), {"warning": "overdue tasks", "caution": "tasks due within 2 days", "ok": "nothing due"})


def _note(note) -> dict:
    return {"id": note["id"], "kind": note["kind"], "at": note["timestamp"], "body": note["body"],
            "session": note["session"], "resolved": note["resolved_at"]}


def _external(connection, row, *, now: str) -> dict | None:
    """The item's External context as data: None when the item has no tracker reference."""
    from sd_db import progress

    shadow = reads.item_shadow(connection, row["id"])
    if shadow is None and row["source"] not in ("github", "jira"):
        return None
    url = shadow["url"] if shadow else row["external_id"]
    if not url:
        return None
    tracker = shadow["tracker"] if shadow else row["source"]
    freshness = progress.tracker_freshness(connection, tracker=tracker,
                                          now=datetime.fromisoformat(now.replace("Z", "+00:00")))
    return {"tracker": tracker, "url": url, "state": shadow["state"] if shadow else None,
            "last_seen": shadow["last_seen"] if shadow else None,
            "freshness": {"state": freshness["state"], "last_success_at": freshness["last_success_at"],
                          "reason": freshness["reason"]}}


def _pull(connection, state) -> dict | None:
    """The item's linked pull request (its contribution `pull_url`), with the lane the contribution projection reads.

    A build in an unmanaged repository links its draft here (pack sd:7868); `needs_you` and `reasons` are the
    projection's, so an open draft the operator wrote reads "mark it ready for review". None when the item links none.
    """
    from sd_db import contributions

    try:
        url = (json.loads(state["item"]["fields"] or "{}").get("contribution") or {}).get("pull_url")
    except (ValueError, AttributeError):
        return None
    if not isinstance(url, str) or not url.startswith("https://github.com/"):
        return None
    try:
        found = next((row for row in contributions.projection(connection) if row.get("item_id") == state["item"]["id"]
                      and row.get("url") == url), None)
    except (contributions.WorkflowError, ValueError) as error:
        return {"url": url, "lane": None, "state": None, "needs_you": False, "reasons": [],
                "error": f"the contribution lane was not read: {error}"}
    found = found or {}
    return {"url": url, "lane": found.get("lane"), "state": found.get("external_state"),
            "needs_you": bool(found.get("needs_you")), "reasons": list(found.get("reasons") or []), "error": ""}


#: A file path a body or note names: absolute, `~/`, or repo-relative with at least one folder.
_NAMED_PATH = re.compile(r"(?<![\w./~-])((?:~?/)?[\w.-]+(?:/[\w.-]+)+\.(?:md|html))")


def _documents(connection, state) -> list[dict]:
    """The item's design and related documents: its path, its work folder, `docs/work` files naming `sd:<id>`,
    and files its body or notes name. A file in the checkout links to GitHub at the default branch; one in
    the gitignored `docs/dashboard` or outside the checkout shows its path only."""
    item = state["item"]
    root = Path(item["repo"]).expanduser() if item["repo"] else None
    registered = repos.row_for(connection, item["repo"]) if root else None
    slug = github_slug(registered["remote"]) if registered else None
    web = f"https://github.com/{slug[0]}/{slug[1]}" if slug else ""
    found: dict[Path, tuple[Path, str]] = {}  # resolved path -> (path as named, why)

    def add(path: Path, why: str) -> None:
        if path.is_file():
            found.setdefault(path.resolve(), (path, why))

    if root:
        if item["path"]:
            own = root / item["path"]
            add(own, "the item's path")
            if item["path"].startswith("docs/work/"):
                for sibling in sorted(own.parent.glob("*.md")):
                    add(sibling, "its work folder")
        names = re.compile(rf"\bsd:{item['id']}\b")
        for doc in sorted((root / "docs" / "work").rglob("*.md")):
            try:
                if names.search(doc.read_text(encoding="utf-8", errors="replace")[:200_000]):
                    add(doc, f"names sd:{item['id']}")
            except OSError:
                continue
    text = "\n".join([item["body"] or ""] + [note["body"] or "" for note in state["notes"]])
    for raw in _NAMED_PATH.findall(text):
        path = Path(raw).expanduser()
        if not path.is_absolute():
            if root is None:
                continue
            path = root / raw
        add(path, "named in a note")
    base = root.resolve() if root else None
    rows = []
    for resolved, (named, why) in found.items():
        rel = resolved.relative_to(base).as_posix() if base and resolved.is_relative_to(base) else None
        url = f"{web}/blob/HEAD/{rel}" if web and rel and not rel.startswith("docs/dashboard/") else ""
        rows.append({"path": rel or str(named), "why": why, "url": url})
    return rows


def details(connection, item: int, *, now: str) -> dict:
    """One item's Details sections. Raises `workflow.MissingItem` for an id with no item.

    `row` is the item as `/api/tasks` would list it, and `left_out` why that list leaves it out (`_left_out`): a link to
    an item the list leaves out opens it in Details from these (sd:5462). One read snapshot, as `document` has.
    """
    from .operations_screen import one_snapshot

    with one_snapshot(connection):
        return _details(connection, item, now=now)


BRIEF_SOURCE = re.compile(r"^source:\s*[\"']?(https://[^\s\"']+)[\"']?\s*$", re.M)


def _brief(item) -> dict | None:
    """A routine brief's read state and the https source its frontmatter names, for its item page (sd:11229); None
    for any other item."""
    if item["source"] != "brief":
        return None
    from sd_db import routine_briefs

    try:
        fields, body = json.loads(item["fields"] or "{}"), json.loads(item["body"] or "{}")
    except ValueError:
        fields, body = {}, {}
    text = body.get("text") if isinstance(body, dict) else None
    head = re.match(r"\A---\r?\n(.*?)\r?\n---", text, re.S) if isinstance(text, str) else None
    found = BRIEF_SOURCE.search(head[1]) if head else None
    brief = fields.get("brief") if isinstance(fields, dict) else None
    sha = brief.get("sha256") if isinstance(brief, dict) else None
    # The text this read shows: the page's Mark read sends it back, so a brief that grew since stays new.
    return {"new": routine_briefs.is_new(fields if isinstance(fields, dict) else {}), "source": found[1] if found else None,
            "sha256": sha if isinstance(sha, str) else None}


PROPOSAL_KEYS = frozenset({"path", "line_start", "line_end", "body"})


def _proposals(state) -> list[dict]:
    """A skill review's open proposal notes, which Details' Apply proposals sends (sd:13654: the item page's form went);
    [] for any other item. A note whose body is not a proposal's object is left out, as the form left it out."""
    item = state["item"]
    try:
        fields = json.loads(item["fields"] or "{}")
    except (TypeError, ValueError):
        return []
    review = fields.get("skill_review") if isinstance(fields, dict) else None
    # A skill review, as `runner.delivery_candidates` tests it in SQL (sd:7004).
    if not (item["kind"] == "task" and item["source"] == "skill-request" and isinstance(review, dict) and review.get("action") == "review"):
        return []
    out = []
    for note in state["notes"]:
        if note["kind"] != "proposal" or note["resolved_at"]:
            continue
        try:
            detail = json.loads(note["body"])
        except (TypeError, ValueError):
            continue
        if isinstance(detail, dict) and PROPOSAL_KEYS <= set(detail):
            out.append({"note": note["id"], "path": str(detail["path"]),
                        "lines": f"{detail['line_start']}–{detail['line_end']}", "body": str(detail["body"])})
    return out


def _fields(connection, item) -> dict | None:
    """The item's fields as an object, or None when they do not read (sd:13654 blocker 1). A report's verdict is
    `reporting.fields_document`'s, so NULL and '' do not read there, as retention reads them (sd:873); any other item's
    NULL or '' is empty."""
    from sd_db import reporting

    if item["kind"] != "report" and not item["fields"]:
        return {}
    try:
        fields = reporting.fields_document(connection, item["fields"])
    except reporting.UnreadableFields:
        return None
    return fields if isinstance(fields, dict) else None


#: A recorded commit `git show` may take: a hex id, never text git would read as an option.
COMMIT = re.compile(r"[0-9a-f]{7,40}")


def _artifact(item) -> dict | None:
    """A `docs/work` row's file at its recorded commit (HEAD when none is recorded), as v1's item page read it
    (sd:13654 blocker 2); `text` is None when git cannot read it there. None for any other item."""
    if item["source"] != "docs/work" or not item["repo"] or not item["path"]:
        return None
    from sd_db.paths import disk

    commit = item["source_commit"] or "HEAD"
    out = {"path": item["path"], "commit": commit, "text": None}
    if commit != "HEAD" and not COMMIT.fullmatch(commit):
        return out
    try:
        done = subprocess.run(["git", "-C", str(disk(item["repo"])), "show", f"{commit}:{item['path']}"],
                              capture_output=True, text=True, timeout=20, check=False)
    except (OSError, subprocess.SubprocessError):
        return out
    return {**out, "text": done.stdout} if done.returncode == 0 else out


def _writing(connection, item) -> dict | None:
    """A writing piece's current draft and its review checks, read from one snapshot as v1's item page read them
    (sd:14818). `draft` is None when the file does not read (item-view.js's `markdown` drops its frontmatter), and
    `problems` names a read that failed. None for any other item."""
    if item["kind"] != "idea" or item["piece"] is None:
        return None
    from sd_db import writing

    try:
        detail = writing.piece_state(connection, item["id"])["writing"]
    except (WorkflowError, ValueError, KeyError) as error:
        # The page still opens, and says the checks were not read rather than that they pass.
        return {"stage": item["stage"], "ok": False, "problems": [f"not read: {error}"], "draft": None}
    return {"stage": detail["stage"], "ok": detail["gates"]["ok"], "problems": detail["gates"]["problems"],
            "draft": detail["document"]}


def _report_truncated(item, fields: dict | None) -> bool | None:
    """Whether a report's kept output is cut, for the item page's notice (sd:14819); None for any other item."""
    from .reports_screen import _cut

    if item["kind"] != "report":
        return None
    fields = fields or {}
    report, repeats = fields.get("report"), fields.get("repeats")
    return _cut(report if isinstance(report, dict) else {}, repeats)


def _details(connection, item: int, *, now: str) -> dict:
    from sd_db import build, contributions, operations

    from . import feedback, preview
    from .places import realms

    state = workflow.item_state(connection, item)
    fields = _fields(connection, state["item"])
    row = reads.item_by_id(connection, item)
    # A contribution followup still on the operator: Resolve answers it, and a closed one offers Acknowledge (sd:13740).
    answerable = contributions.answerable_notes(connection, item)
    builds = []
    for build_row in reads.item_builds(connection, item):
        held = operations.build_state(connection, build_row["id"])
        queued_build = build_row["scope"] == build.SCOPE and build_row["status"] == "queued"
        # A blocked build lead's cancel ends its blocked members with it, none parked (sd:11049).
        blocked_build = build_row["scope"] == build.SCOPE and build_row["status"] == "blocked"
        members = (build.queued_members(connection, build_row["id"]) if queued_build
                   else build.blocked_members(connection, build_row["id"]) if blocked_build else [])
        ending = (build_row["id"], *(ident for ident, _ in members))
        builds.append({
            "id": build_row["id"], "role": build_row["role"], "provider": build_row["provider"],
            "scope": build_row["scope"], "status": build_row["status"], "started": build_row["started"], "ended": build_row["ended"],
            "usd": build_row["usd"], "estimated": bool(build_row["estimated"]),
            "revision": held["revision"], "cancel": held["capabilities"]["cancel"],
            # The items a cancel of this queued or blocked build lead also cancels (sd:9222, sd:11049), and of its
            # own item and those, the ones the cancel parks, by `build.park`'s rule (pack sd:9290).
            "members": [member for _, member in members if member is not None],
            # The lead a build member's own cancel takes it out of the bundle of (`build.ALONE`, sd:11049).
            "lead": build_row["parent"] if build_row["scope"] == build.SCOPE else None,
            "parks": [one for one in (build_row["item"], *(member for _, member in members))
                      if queued_build and one is not None and build.parks(connection, one, ("ready",), ending)],
        })
    return {
        "read": now, "item": state["item"], "revision": state["revision"],
        "history": [_note(note) for note in state["notes"] if note["kind"] == "status_change"],
        "notes": [{**_note(note), "answerable": note["id"] in answerable} for note in state["notes"]
                  if note["kind"] != "status_change"],
        "builds": builds, "allowed": workflow.allowed_statuses(connection, item, state=state),
        "external": _external(connection, row, now=now),
        "pull": _pull(connection, state),
        "documents": _documents(connection, state),
        "published": _published(connection, state, fields or {}),
        # False when the fields do not read: Details says so and names the terminal's command, as v1's page did.
        "fields_read": fields is not None,
        "report_truncated": _report_truncated(state["item"], fields),
        "blocked_by": _blocked_by(connection, state),
        "base": _base(state),
        "brief": _brief(state["item"]),
        "artifact": _artifact(state["item"]),
        "writing": _writing(connection, state["item"]),
        "proposals": _proposals(state),
        "snapshot": feedback.held(item, state["notes"]),
        "experiment": _experiment(connection, state, fields),
        "preview": preview.panel(connection, item, now),
        "row": _rows(connection, [_scheduled(connection, row, now=now)], realms(connection), now=now)[0],
        "left_out": _left_out(row, now=now),
        # The item page (sd:11215) reads this alone: whether an edit writes the lead, as the list document says.
        "lead": has_lead(connection),
    }


def _published(connection, state, fields: dict) -> list[dict]:
    """Where the item's work was published (sd:3465), in the design's order: each document in `fields.published`
    with its channel links, then `fields.writing.published_urls`, then each publication claim's url.

    The item row holds each URL (`channels.record_url`); `href` is the URL when it is a link the page may open, else None.
    """
    from sd_db.channels import CHANNELS

    link = lambda channel, url: {"channel": channel, "url": url, "href": href(url, ("https", "http", "obsidian"))}  # noqa: E731
    out = []
    published = fields.get("published")
    for key, entry in (published.items() if isinstance(published, dict) else ()):
        if not isinstance(entry, dict):
            continue
        repo, _, document = key.rpartition("::")
        order = [c for c in CHANNELS if c in entry] + sorted(c for c in entry if c not in CHANNELS and c != "title")
        out.append({"title": str(entry.get("title") or document), "where": f"{Path(repo).name} · {document}",
                    "links": [link(c, str(entry[c])) for c in order]})
    writing = fields.get("writing")
    urls = writing.get("published_urls") if isinstance(writing, dict) else None
    if isinstance(urls, dict) and urls:
        out.append({"title": "Writing piece", "where": "writing targets",
                    "links": [link(str(target), str(url)) for target, url in urls.items()]})
    # sd:4639: the row a drain recorded in the team experiments database (pack sd:3982); sd owns its Status there
    # until `off`, which keeps the row and drops its database.
    experiments = fields.get("experiments")
    if isinstance(experiments, dict) and experiments.get("url"):
        where = {"experiment": "experiments database · sd keeps Status", "task": "tasks database · sd keeps Status"}.get(
            experiments.get("as"), "projection off · sd no longer writes it")
        out.append({"title": "Experiments row", "where": where,
                    "links": [link("notion-row", str(experiments["url"]))]})
    # A publication claim belongs to a writing piece; `writing.piece_state` reads them. A read that fails says so.
    item = state["item"]
    if item["kind"] == "idea" and item["piece"] is not None:
        from sd_db import writing as pieces

        try:
            claims = pieces.piece_state(connection, item["id"])["writing"].get("publications") or []
        except (WorkflowError, ValueError, KeyError) as error:
            return out + [{"title": "Publication claims", "where": f"not read: {error}", "links": []}]
        out += [{"title": f"Publication claim {claim['id'][:8]}", "where": str(claim["phase"] or ""),
                 "links": [link("claim", str(claim["url"]))]} for claim in claims if claim["url"]]
    return out


def _blocked_by(connection, state) -> list[dict]:
    """Each item the item waits on (pack sd:9570), in id order: its id, title, status and repo; None for an id no item
    holds. Fields that cannot be read show as none here; a build still refuses them."""
    try:
        named = workflow.item_blocked_by(state["item"])
    except ValueError:
        return []
    out = []
    for other in named:
        row = reads.item_by_id(connection, other)
        out.append({"id": other, "title": row["title"] if row else None, "status": row["status"] if row else None,
                    "repo": row["repo"] if row else None})
    return out


def _experiment(connection, state, fields: dict | None) -> dict | None:
    """The item's experiments designation (sd:4639, pack sd:3982), as `sd task edit --experiment` spells it.

    `value` is `yes`, `of:<m>`, `off` or None; `choices` are the `of:<m>` values for each other designated experiment,
    none for an experiment with tasks (one level). A pack without the projection, or a designation that cannot be read,
    is `reason`, never read as no designation. None while the Experiments part is off (sd:16364): no field is drawn.
    """
    from .v2 import part

    if not part("Experiments"):
        return None
    item = state["item"]
    try:
        import sd_db.projection as projection
    except ImportError:
        return {"value": None, "row": None, "choices": [], "reason": "this sd_db has no projection; update the command pack"}
    try:
        if fields is None:
            raise ValueError("the item's fields do not read")
        held = projection.designation(fields, item["id"])
        designated = projection.designated_rows(connection)
    except (projection.ProjectionRefusal, ValueError) as error:
        return {"value": None, "row": None, "choices": [], "reason": f"the designation cannot be read: {error}"}
    value = None if held is None else {"experiment": "yes", "off": "off"}.get(held["as"], f"of:{held.get('of')}")
    parent = any(other.get("of") == item["id"] and other["as"] == "task" for _, other in designated)
    choices = [] if parent else [{"value": f"of:{row['id']}", "label": f"task of #{row['id']} {row['title']}"}
                                 for row, other in designated if other["as"] == "experiment" and row["id"] != item["id"]]
    return {"value": value, "row": None if held is None else held.get("row"), "choices": choices, "reason": None}


def _base(state) -> dict | None:
    """A vault base row's panel (sd:3977): its stage moves, declared fields and body.

    The moves and fields are the kind's rules (`records.rules_for`); a refusal there is `reason`, and the page offers no move.
    """
    item = state["item"]
    if item["source"] != VAULT:
        return None
    fields = json.loads(item["fields"] or "{}")
    kind = fields.pop("kind", None)
    out = {"kind": kind, "stage": item["stage"], "fields": fields,
           "body": json.loads(item["body"] or "{}").get("markdown", ""),
           "stages": [], "declared": [], "reason": None}
    try:
        from sd_db import records

        rules = records.rules_for(kind, home=Path.home())
    except (ImportError, workflow.WorkflowError) as refused:
        out["reason"] = str(refused)
        return out
    out["declared"] = [name for name in rules.fields if name != "status"]
    if rules.driver != "db":
        out["reason"] = f"plugin {rules.prefix} still keeps {kind} rows in the vault: edit the note"
    else:
        graph = rules.transitions
        out["stages"] = list(graph.get(item["stage"], []) if graph is not None else
                             [stage for stage in rules.stages if stage != item["stage"]])
    return out


def _park_builds(connection, row, allowed: list[str]) -> bool:
    """Whether a press lifts `row`'s park and builds it: parked by a build or prune, from ready or from a blocked
    status the press takes (`build._item`), or from planning where the press's ready step is a move the workflow
    takes (`allowed`, the rule `change_status` asks; sd:15858)."""
    from sd_db import build, writes  # noqa: PLC0415 -- as the row's other build reads

    if row["status"] != writes.PARKED or build.hand_park(connection, row["id"]):
        return False
    record = writes.park_record(row)
    if record is None:
        return False
    if record["from"] == "ready":
        return True
    if record["from"] == "planning":
        return "ready" in allowed
    return record["from"] == "blocked" and (
        build.split_held(connection, row["id"]) or build._rebuild_since(connection, row["id"]) is not None)
