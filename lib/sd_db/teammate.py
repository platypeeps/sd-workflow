"""Teammate runs: an in-session builder a lead spawned, on the build run's rows (pack sd:7221).

Design: `docs/work/archive/2026-11/2026-11-02-builder-heartbeat/design.md`.

A lead's Claude Code teammate builds in its own worktree and writes no row,
so Today could not list it beside the headless build runs. `start` writes
what a build claim writes, with no lease and no process: one `build`
per item (scope `teammate`, lead first, each member's `parent` the lead,
`budget_minutes` the lead's budget) and one `runner_run` on the lead, with
the worktree and branch the lead named. `beat` refreshes the run's
`heartbeat_at`; the builder calls it at its own checkpoints (a commit, a
report). `end` closes the run once the lead has the builder's report.

The builds hold `STATUS`, not `running`: a running build means
the runner owns the item, so every status write, cancel and merge guard
refuses it. A teammate's item stays the session's to move.

Only the lead's `end` releases a run. Neither silence nor every item done
proves the builder stopped: it beats only at checkpoints, and may still
write after its item lands. A run silent past its budget plus
`GRACE_MINUTES` reads `overdue` on Today and stays held. Each write is one
transaction, so a stop between two leaves either the old row or the new
one.
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timedelta
from typing import Literal

from . import build, reads
from .database import transaction
from .errors import SdDbError
from .repos import branch_tip
from .runner import IN_SESSION, restoration_pending
from .writes import add_note, create_build
from .writes import now as clock

SCOPE = "teammate"
#: A live teammate build's status: in `runner.OWNING`, so no pickup takes its item, and outside
#: `workflow.ACTIVE_BUILDS`, so the session's own status writes pass.
STATUS = IN_SESSION
#: Minutes past the budget a silent run waits before Today reads it overdue; it ends nothing.
GRACE_MINUTES = 30
#: The longest budget a start takes, a day: a seconds value read as minutes set a 15-day run (sd:13890).
MAX_BUDGET_MINUTES = 1440
#: The item statuses a run may not start on.
CLOSED = ("done", "cancelled")
#: A status note's move to done or ready, and who made it (`unlanded`).
MOVE = re.compile(r"\S+ -> (done|ready) by ([^\s,:]+)")
#: Why a repository may hold a second open branch beside its open bundle (pack sd:7737): a change that moves
#: state in steps gets its own PR, and a bundle already in the lane takes no more commits; an urgent item
#: (`fields.urgent`) builds beside it, alone or with items of its own area (operator ruling #64744, sd:9700).
#: Priority grants no branch (sd:11327).
SECOND_BRANCH = ("state-move", "in-lane", "urgent")


class TeammateRefused(SdDbError):
    """A start, beat or end refused, with nothing written."""


def open_runs(connection) -> list[dict]:
    """Every unreleased teammate run, oldest first, with its lead's budget."""
    return [dict(row) for row in connection.execute(
        "SELECT runner_run.*, build.budget_minutes FROM runner_run JOIN build "
        "ON build.id = runner_run.build WHERE runner_run.released_at IS NULL AND build.scope = ? "
        "ORDER BY runner_run.created_at, runner_run.id", (SCOPE,))]


def members(connection, lead: int) -> list[dict]:
    """The run's builds, the lead first, each with its item."""
    return [dict(row) for row in connection.execute(
        "SELECT id, item, status FROM build WHERE (id = ? OR parent = ?) AND scope = ? ORDER BY id = ? DESC, id",
        (lead, lead, SCOPE, lead))]


def due(run: dict) -> str | None:
    """When the run's budget ends: its start plus the lead's `budget_minutes`; None without a budget."""
    if not run.get("budget_minutes"):
        return None
    return (datetime.fromisoformat(run["created_at"]) + timedelta(minutes=run["budget_minutes"])).isoformat()


def holding(connection, item: int) -> dict | None:
    """The open teammate run that holds `item`, as its lead's or a member's item, or None."""
    row = connection.execute(
        "SELECT runner_run.id FROM build holder JOIN runner_run "
        "ON runner_run.build = COALESCE(holder.parent, holder.id) WHERE holder.item = ? AND holder.scope = ? "
        "AND runner_run.released_at IS NULL AND runner_run.outcome IS NULL LIMIT 1", (item, SCOPE)).fetchone()
    return dict(row) if row else None


def unlanded(connection, item: int, lanes: dict | None = None) -> bool:
    """Whether `item`'s newest teammate run holds it: open, or ended with its branch not proved landed (sd:15958).

    A lead ends the run once its builder reports, then reviews and lands the branch by hand, with no build and no
    lane entry to read: a build from main would only repeat that work. What settles the branch, each since the run
    ended: a merged lane entry of `item` from the run's branch or the one it merges into, its linked pull request
    merged, its done, a person's move to ready, or a later build of it that ran. A time or record that does not read
    settles nothing, so the item stays held; Build still takes it by hand. `lanes` is as in `build.lane_waits`.
    """
    from . import contributions  # noqa: PLC0415 -- it imports `build`
    run = connection.execute(
        "SELECT runner_run.id, runner_run.build, runner_run.branch, runner_run.released_at, holder.id AS row "
        "FROM build holder JOIN runner_run ON runner_run.build = COALESCE(holder.parent, holder.id) "
        "WHERE holder.item = ? AND holder.scope = ? ORDER BY holder.id DESC LIMIT 1", (item, SCOPE)).fetchone()
    if run is None:
        return False
    ended = run["released_at"]
    if ended is None:
        return True

    def since(stamp) -> bool:
        try:
            return datetime.fromisoformat(stamp) >= datetime.fromisoformat(ended)
        except (TypeError, ValueError):
            return False

    if connection.execute("SELECT 1 FROM build WHERE item = ? AND scope = ? AND id > ? AND run_count > 0 LIMIT 1",
                          (item, build.SCOPE, run["row"])).fetchone():
        return False
    for note in connection.execute("SELECT timestamp, body FROM note WHERE item = ? AND kind = 'status_change'", (item,)):
        move = MOVE.match(note["body"] or "")
        if move and since(note["timestamp"]) and (
                move[1] == "done" or move[2] not in (*build.MACHINE_CLAIMANTS, build.PICKUP)):
            return False
    branches = [name for name in (run["branch"], _into(connection, dict(run))) if name is not None]
    entries = (reads.lane_entries_by_item(connection) if lanes is None else lanes).get(item, [])
    if any(entry.get("status") == "merged" and entry.get("branch") in branches and since(entry.get("finished_at"))
           for _key, _first, entry in entries):
        return False
    try:
        url = build._pull_url(connection, item)
    except SdDbError:
        return True
    return not (url and since(contributions._shadow_times(connection, url).get("merged_at")))


def design_left(connection, items) -> str | None:
    """Why delivering `items` may not ship, or None: a delivered item's newest teammate run took a design it
    waits on as a ride (`start`), and the delivery leaves that design out while it is open (`build.design_left`,
    review of build/sd-3449)."""
    delivered = list(dict.fromkeys(items))
    for item in delivered:
        row = connection.execute("SELECT COALESCE(parent, id) AS lead FROM build WHERE item = ? AND scope = ? "
                                 "ORDER BY id DESC LIMIT 1", (item, SCOPE)).fetchone()
        if row is None:
            continue
        left = build.design_left(connection, delivered, [member["item"] for member in members(connection, row["lead"])])
        if left:
            return left
    return None


def lane_holding(connection, item: int) -> str | None:
    """Why a lane entry still delivers `item`, or None (pack sd:7288).

    A pending, running or prepared entry holds its item, closes and slices
    (`reads.lane_carried`). A merged entry that claimed delivery owes each
    of them a close until a status note on it records `delivered at` the
    merge commit, the sentence every delivering transition writes
    (`reads.done_delivered_at`), or the comment a second delivery of a done
    item leaves (sd:13776); a reopen after that close owes nothing. A
    failed delivering entry whose ship receipt reached `merge_dispatch` may
    have published, so it owes the close the same way, at the receipt's
    commit (`_dispatched`, pack sd:7295). An entry or a receipt that does
    not parse may deliver the item, so it refuses too.
    """
    for row in reads.lane_entries(connection):
        try:
            entry = json.loads(row["body"])
        except (TypeError, ValueError):
            entry = None
        if not isinstance(entry, dict) or not all(
                isinstance(entry.get(name) or [], list) for name in ("closes", "slices")):
            return f"lane entry {row['key']} is unreadable, so whether it delivers item {item} is unknown"
        if item not in reads.lane_carried(entry):
            continue
        status, where = entry.get("status"), f"lane entry {entry.get('id')} of sd:{entry.get('item')}"
        if status in reads.LANE_LIVE:
            return f"item {item} is delivered by {status} {where}; wait for it to merge or end"
        if status == reads.LANE_TRIPPED:  # it lands once released (pack sd:13602)
            return (f"item {item} is delivered by tripped {where}; release it with `sd-ship lane release` "
                    "or cancel it with `sd-ship lane cancel`")
        if entry.get("claim") != "deliver" or status not in ("merged", "failed") or item not in reads.lane_delivered(entry):
            continue
        commit = entry.get("merge_commit")
        if status == "failed":
            receipt = _dispatched(connection, entry)
            if receipt is None:
                continue
            if receipt is False:
                return (f"item {item}: the ship receipt of failed {where} cannot be read, so whether it "
                        "published is unknown; settle it with `sd-ship reconcile` first")
            commit = receipt.get("merge_commit")
        paid = isinstance(commit, str) and bool(commit) and _paid(connection, item, commit)
        if not paid:
            return (f"item {item} has its close owed by {status} {where} at {commit or 'an unrecorded commit'}; "
                    "settle it with `sd-ship reconcile` first")
    return None


def _paid(connection, item: int, commit: str) -> bool:
    """Whether a note settles the close `commit` owes `item`: a move to done whose reason leads with `delivered at
    <commit>`, or the receipt `sd-ship` writes for a second delivery of a done item, that exact line from its own
    session (`sd_ship_cli_close.close_task`, sd:13776). A comment or reason that only names the commit is text, not
    a receipt (lane review of build/sd-13732-split). The rule is `reads`', which the close path uses too."""
    for note in connection.execute("SELECT kind, body, session FROM note WHERE item = ? AND instr(body, ?) > 0",
                                   (item, commit)):
        if note["kind"] == "status_change" and reads.done_delivered_at(note["body"]) == commit:
            return True
        if reads.is_again_receipt(note["kind"], note["body"], note["session"], commit, item):
            return True
    return False


def _dispatched(connection, entry: dict) -> dict | Literal[False] | None:
    """The ship receipt of a failed `entry` that reached `merge_dispatch`, so may have published (pack sd:7295).

    None when its receipt never dispatched, or when the entry has no branch,
    which no pull request merges. False when the receipt cannot be read:
    unknown, not "never published". The lane's `check_unmerged` reads the
    same receipt and the same two phases.
    """
    # Read at the call: `ship` reaches `runner` through `ledger`.
    from . import ship  # noqa: PLC0415
    branch, repository, number = entry.get("branch"), entry.get("repository"), entry.get("item")
    if not isinstance(branch, str) or not branch:
        return None
    if not isinstance(repository, str) or type(number) is not int:
        return False
    try:
        receipt = ship.read(connection, ship.receipt_key(repository, branch, number))[1]
    except ship.WorkflowError:
        return False
    return receipt if receipt.get("phase") in ("merge_dispatch", "merged") else None


#: The tail `start` gives a side branch's start note: the run keeps its `--into` there, so runs started
#: before pack sd:7748 read the same way and the run row needs no column.
INTO = "; merges into "


def _into(connection, run: dict) -> str | None:
    """The branch an open run's side branch merges into, from its lead item's start note; None for a bundle."""
    prefix = f"Teammate run {run['id']} started by "
    row = connection.execute(
        "SELECT note.body FROM note JOIN build ON build.item = note.item WHERE build.id = ? "
        "AND note.kind = 'comment' AND substr(note.body, 1, ?) = ? ORDER BY note.id LIMIT 1",
        (run["build"], len(prefix), prefix)).fetchone()
    _, found, target = (row["body"] if row else "").rpartition(INTO)
    return target if found and target and not any(c.isspace() for c in target) else None


def start(connection, items: list[int], *, worktree: str, branch: str, budget_minutes: int, owner: str,
          into: str | None = None, reason: str | None = None) -> dict:
    """Register one teammate run for `items`, the first its lead; the run, as `build.run` reads it.

    pack sd:7737: one open bundle branch per repository. Another open run of
    the repository on another branch, a teammate's or a headless build's
    (sd:8821), refuses the start, naming its branch and
    worktree, unless `into` names that branch (a side branch that merges into
    the bundle) or `reason` is one of `SECOND_BRANCH`, which each item records.
    An open run is never in the lane: enqueue refuses an item one holds.
    pack sd:7748: runs share a bundle when their branch or `into` meet, so
    sibling side branches into one bundle are not beside each other.
    """
    if not items or len(set(items)) != len(items) or any(type(item) is not int for item in items):
        raise TeammateRefused("name one or more distinct items")
    if type(budget_minutes) is not int or budget_minutes <= 0:
        raise TeammateRefused("the budget is a positive number of minutes")
    if budget_minutes > MAX_BUDGET_MINUTES:
        raise TeammateRefused(f"the budget is minutes: {budget_minutes} minutes is "
                              f"{budget_minutes / 1440:.1f} days; at most {MAX_BUDGET_MINUTES}")
    for name, value in (("worktree", worktree), ("branch", branch), ("owner", owner)):
        if not isinstance(value, str) or not value.strip():
            raise TeammateRefused(f"a teammate run names its {name}")
    if into is not None and (not isinstance(into, str) or not into or any(c.isspace() for c in into)):
        raise TeammateRefused(f"--into names a branch, not {into!r}")
    if reason is not None and reason not in SECOND_BRANCH:
        raise TeammateRefused(f"a second open branch's reason is state-move, in-lane or urgent, not {reason!r}")
    with transaction(connection):
        if restoration_pending(connection):
            raise TeammateRefused("database restore awaits `sd restore resume`; teammate runs are held")
        if stopped := build.stop_said(connection):  # a lead's builder is a new start too (sd:16451)
            raise TeammateRefused(stopped)
        if limited := build.limit_said(connection):  # its run counts, so it waits as well (sd:16528)
            raise TeammateRefused(limited)
        repos, rows = set(), []
        # A written design started with code that waits on it rides that code's run, as at the press (sd:12794).
        riding = build._pressed_rides(connection, items)
        for item in items:
            row = connection.execute(build._REPO, (item,)).fetchone()
            if row is None:
                raise TeammateRefused(f"no item {item}")
            rows.append(row)
            if row["repo_path"] is None:
                raise TeammateRefused(f"item {item} needs a registered repository")
            if row["status"] in CLOSED:
                raise TeammateRefused(f"item {item} is {row['status']}")
            waiting = build.paused(connection, item, riding=riding)  # as the Build reads it (pack sd:9570, sd:11231)
            if waiting:
                raise TeammateRefused(f"item {item} {waiting}")
            held = holding(connection, item)
            if held:
                raise TeammateRefused(f"item {item} is held by teammate run {held['id']}; end it first")
            retained = build._held(connection, item)  # a build run not yet released, bundle members too
            if retained:
                raise TeammateRefused(retained)
            delivering = lane_holding(connection, item)
            if delivering:
                raise TeammateRefused(delivering)
            if ticketed := reads.ticket_hold(connection, item):  # another person holds its ticket (pack sd:15875)
                raise TeammateRefused(ticketed)
            active = connection.execute(
                f"SELECT id, status, scope FROM build WHERE item = ? AND status IN {build.ACTIVE} LIMIT 1",
                (item,)).fetchone()
            if active:
                raise TeammateRefused(f"item {item} has {active['status']} {active['scope']} build {active['id']}")
            repos.add(row["repo"])
        if len(repos) != 1:
            raise TeammateRefused("a teammate run's items share one repository")
        if reason == "urgent" and not (build.beside(rows[0]) and all(build.kin(rows[0], row) for row in rows[1:])):
            raise TeammateRefused("--reason urgent takes an urgent item first (sd task edit N --urgent), then only items of its own area")
        repo = repos.pop()
        mine = {branch, into} - {None}
        beside = []
        # A headless build holds the repository's one branch too (sd:8821).
        live = [*open_runs(connection), *({**run, "scope": build.SCOPE} for run in build.open_runs(connection))]
        for open_run in live:
            if open_run["repo"] != repo or open_run["outcome"] is not None:
                continue
            target = _into(connection, open_run)
            if not mine & ({open_run["branch"], target} - {None}):
                beside.append(open_run | {"into": target})
        if beside and reason is None:
            other = beside[0]
            bundle = other["into"] or other["branch"]
            side = f", a side branch of {other['into']}" if other["into"] else ""
            raise TeammateRefused(
                f"{repo} has open branch {other['branch']} in {other['work_path']} ({other.get('scope', SCOPE)} run {other['id']}"
                f"{side}): one open bundle branch per repository; build these items there, pass --into "
                f"{bundle} for a side branch that merges into it, or --reason state-move, "
                "--reason in-lane or --reason urgent for a second pull request")
        stamp = clock()
        lead = None
        for item in items:
            ident = create_build(connection, item=item, role="author", status=STATUS, lane="parallel",
                                      parent=lead, budget_minutes=budget_minutes)
            connection.execute("UPDATE build SET scope = ?, started = ?, run_count = 1 WHERE id = ?",
                               (SCOPE, stamp, ident))
            lead = lead or ident
        run = uuid.uuid4().hex
        connection.execute(
            "INSERT INTO runner_run (id, build, run, repo, branch, owner, work_path, retained_path, start_step, "
            "step, heartbeat_at, created_at, updated_at) "
            "VALUES (?, ?, 1, ?, ?, ?, ?, ?, 'building', 'building', ?, ?, ?)",
            (run, lead, repo, branch, owner, worktree, worktree, stamp, stamp, stamp))
        for item in items:
            if beside:
                add_note(connection, item, "comment",
                         f"Second open branch {branch} of {repo} beside "
                         f"{', '.join(sorted({run['branch'] for run in beside}))}: {reason}")
            add_note(connection, item, "comment",
                     f"Teammate run {run} started by {owner}: worktree {worktree}, branch {branch}, "
                     f"budget {budget_minutes} min" + (f"{INTO}{into}" if into else ""))
        return run_state(connection, run)


def run_state(connection, ident: str) -> dict:
    """One teammate run with its lead's budget, its due time and its members, the lead first."""
    row = connection.execute(
        "SELECT runner_run.*, build.budget_minutes FROM runner_run JOIN build "
        "ON build.id = runner_run.build WHERE runner_run.id = ? AND build.scope = ?",
        (ident, SCOPE)).fetchone()
    if row is None:
        raise TeammateRefused(f"no teammate run {ident}")
    found = dict(row)
    return found | {"due": due(found), "members": members(connection, found["build"])}


def overdue(run: dict, now: str) -> str:
    """Why Today reads `run` overdue: no beat for its budget plus `GRACE_MINUTES`; '' otherwise.

    It ends nothing. A builder beats only at commits and reports, so silence
    is no proof it stopped; only the lead's `--end` ends a run. A beat
    stamped too far ahead has no age (`build._lead_age`) and reads overdue
    (sd:7986).
    """
    if not run.get("budget_minutes"):
        return ""
    stamp = run["heartbeat_at"] or run["created_at"]
    quiet = build._lead_age(stamp, now)
    if quiet is None:
        return (f"overdue: its beat {stamp} is ahead of this clock past {build.STALE_SECONDS} s, so it has "
                f"no age; check that machine's clock; its lead ends it")
    if quiet < (run["budget_minutes"] + GRACE_MINUTES) * 60:
        return ""
    return (f"overdue: no beat for {int(quiet // 60)} min, past its {run['budget_minutes']} min budget and "
            f"{GRACE_MINUTES} min grace; its lead ends it")


def _open(connection, item: int) -> str:
    held = holding(connection, item)
    if held is None:
        raise TeammateRefused(f"no open teammate run holds item {item}")
    return held["id"]


def beat(connection, item: int) -> str:
    """Refresh the beat of the open teammate run that holds `item`; the run's id."""
    with transaction(connection):
        run = _open(connection, item)
        stamp = clock()
        connection.execute("UPDATE runner_run SET heartbeat_at = ?, updated_at = ? WHERE id = ? "
                           "AND released_at IS NULL AND outcome IS NULL", (stamp, stamp, run))
        return run


def end(connection, item: int, *, reason: str = "") -> str:
    """End and release the open teammate run that holds `item`, `done`, in one write; the run's id.

    The one release: the items keep their status. Its branch's tip stays on the row (sd:16624): once the branch is
    deleted, only that tells what the run built.
    """
    detail = reason.strip() or "ended by its lead"
    run = connection.execute("SELECT * FROM runner_run WHERE id = ?", (_open(connection, item),)).fetchone()
    tip = branch_tip(run["repo"], run["branch"])  # git runs before the write lock is taken
    with transaction(connection):
        if _open(connection, item) != run["id"]:
            raise TeammateRefused(f"another teammate run took item {item} meanwhile; end it again")
        stamp = clock()
        connection.execute("UPDATE runner_run SET outcome = 'done', detail = ?, released_at = ?, updated_at = ?, "
                           "authored_head = ? WHERE id = ?",
                           (detail, stamp, stamp, tip, run["id"]))
        for member in members(connection, run["build"]):
            connection.execute("UPDATE build SET status = 'done', ended = ?, result = ? WHERE id = ? AND status = ?",
                               (stamp, detail, member["id"], STATUS))
            add_note(connection, member["item"], "comment", f"Teammate run {run['id']} ended done: {detail}")
        return run["id"]
