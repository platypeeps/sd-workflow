"""The Build queue and its claim, on the retired runner's tables (pack sd:6093).

Design: system `docs/work/2026-10-24-build-dispatcher/design.md`, step 1.

A Build queues one `build` per item: role `author`, lane
`parallel`, scope `build`. A claim takes up to `BUNDLE_MAX` queued builds of
one repository as a bundle, more when they are small (`bundled`): one
`runner_run` (the attempt) and one `runner_lease` on branch `build/sd-<lead>`, every member `running` with its
`parent` the lead, and every item `in_progress`. While a build is
queued or running, `workflow.change_status` refuses the item's status writes
(criterion 7.19); a cancel is the way out.

Every write a supervisor makes is a compare-and-set on its own run, open and
unreleased (`write`, `enqueued`), so a late old supervisor writes nothing.
`reap` ends a run that fails `alive` in three steps, each safe to stop after:
the compare-and-set of its outcome, the kill of its builder's process group,
and one transaction that releases it and retries, blocks or cancels. A tick
that dies between them leaves an ended, unreleased run, and the next `reap`
starts at the kill.

Nothing here runs a process but the kill and the liveness probe; the
dispatcher (`build_run`, step 2) reads the load and the interactive builders,
which are not in the database, and passes them in.

Split by verb into sibling `build_*` modules (pack sd:11310): `build_base` holds the
constants and the item, host and run reads and writes. This module imports, by name,
only what it and callers outside the family read; a sibling never imports it.
"""

# `area_rounds` loops over a name `run`, which shadows the re-exported `run` until
# `build_claim` takes it (pack sd:11310).
# ruff: noqa: F402

from __future__ import annotations

import fnmatch
import json
import math
import os
import re
import signal
import subprocess
import time
from collections.abc import Collection
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from . import pack, paths, reads
from .build_base import (
    _REPO,
    _SAME,
    AGAIN,
    ASKED,
    AUTO_PICKUP,
    BUDGET_MINUTES,
    BUNDLE_MAX,
    BUNDLE_MAX_LOW,
    CANCEL_PARKED,
    DESIGN_KIND,
    DRAFT,
    HEALTH,
    HEARTBEAT,
    HOLD,
    HOLD_MAX_SECONDS,
    HOLD_SECONDS,
    LANE_STEPS,
    LEAD_FIELDS,
    LEFT_OUT,
    LOSSES,
    MACHINE_CAP,
    MISMATCH_SECONDS,
    OPUS,
    PARKED,
    PAUSED,
    PICKUP,
    RATE_HELD,
    RATE_LIMITED,
    REAP_READS,
    REPO_CAP,
    RESTORING,
    RESUME,
    RETRIES,
    RISK_DAYS,
    RISK_ROUNDS,
    SCOPE,
    SLOT,
    SONNET,
    STALE_SECONDS,
    UNREAD,
    WAIT_PARKED,
    BuildRefused,
    _age,
    _ahead,
    _beat,
    _beat_moves,
    _block,
    _cancel_unwanted,
    _checked_out,
    _current,
    _done,
    _held,
    _holding,
    _holds_slot,
    _home,
    _in_work_repo,
    _kept_host,
    _lead,
    _lead_age,
    _leads_beside,
    _members,
    _move,
    _needed,
    _open_run,
    _pull_url,
    _pull_waits,
    _ran_on,
    _repo_refusal,
    _rides,
    _riding,
    _route,
    _strays,
    _work_repo,
    asked_since,
    beside,
    branch,
    design_waits,
    dispatcher_gone,
    dispatcher_stuck,
    dispatcher_why,
    draft_design,
    kin,
    lane_hosts,
    lane_of,
    lane_waits,
    mine,
    mismatched_build,
    open_runs,
    overloaded,
    park,
    paused,
    picked,
    riders,
    run,
    run_host,
    run_owner,
    waiting_on,
    work_kind,
    worktree,
)
from .build_base import ACTIVE as ACTIVE
from .build_base import CANCELLABLE as CANCELLABLE
from .build_base import CONFLICT_REBUILDS as CONFLICT_REBUILDS
from .build_base import DRAFT_PULL as DRAFT_PULL
from .build_base import DRAFT_STEPS as DRAFT_STEPS
from .build_base import DROP_HOW as DROP_HOW
from .build_base import DROPPED as DROPPED
from .build_base import FINDING as FINDING
from .build_base import FINDING_MAX as FINDING_MAX
from .build_base import IN_LANE as IN_LANE
from .build_base import REBUILD as REBUILD
from .build_base import REVIEW_CLASS_PASS as REVIEW_CLASS_PASS
from .build_base import REVIEWED as REVIEWED
from .build_base import ROUND_BLOCKERS as ROUND_BLOCKERS
from .build_base import SKIPPED_ALONE as SKIPPED_ALONE
from .build_base import SPLIT as SPLIT
from .build_base import STUCK_TICKS as STUCK_TICKS
from .build_base import WAS as WAS
from .build_base import _free as _free
from .build_base import _hand_back as _hand_back
from .build_base import _inside as _inside
from .build_base import _leave as _leave
from .build_base import _refuse_in_lane as _refuse_in_lane
from .build_base import _resumes as _resumes
from .build_base import aboard as aboard
from .build_base import beat as beat
from .build_base import branch_run as branch_run
from .build_base import briefed as briefed
from .build_base import design_left as design_left
from .build_base import dispatcher_beat as dispatcher_beat
from .build_base import dispatcher_refusal as dispatcher_refusal
from .build_base import ended_runs as ended_runs
from .build_base import finished_seconds as finished_seconds
from .build_base import github_repository as github_repository
from .build_base import hand_park as hand_park
from .build_base import held as held
from .build_base import hub_host as hub_host
from .build_base import item_host as item_host
from .build_base import open_question as open_question
from .build_base import parked_why as parked_why
from .build_base import parks as parks
from .build_base import pull_url as pull_url
from .build_base import register as register
from .build_base import rides as rides
from .build_base import run_spent as run_spent
from .build_base import stop_step as stop_step
from .build_base import unmanaged as unmanaged
from .build_base import unpark as unpark
from .build_base import waits as waits
from .build_base import worded as worded
from .build_base import work_elsewhere as work_elsewhere
from .build_base import write as write
from .build_lane import LANE_PENDING_CAP as LANE_PENDING_CAP
from .build_lane import _last_builds as _last_builds
from .build_lane import _rebuild as _rebuild
from .build_lane import _sent_back as _sent_back
from .build_lane import _skip, lane_holds, takes_ride
from .build_lane import _waiting as _waiting
from .build_lane import changed_paths as changed_paths
from .build_lane import crowded_lane as crowded_lane
from .build_lane import delivery_hold as delivery_hold
from .build_lane import draft_pull as draft_pull
from .build_lane import enqueued as enqueued
from .build_lane import enqueuing as enqueuing
from .build_lane import lane_failed as lane_failed
from .build_lane import lane_failed_start as lane_failed_start
from .build_lane import lane_fix as lane_fix
from .build_lane import lane_fix_check as lane_fix_check
from .build_lane import merged as merged
from .build_lane import names_path as names_path
from .build_lane import outside_rebuild as outside_rebuild
from .build_lane import pull_merged as pull_merged
from .build_lane import queue_again as queue_again
from .build_lane import take_over as take_over
from .build_queue import (
    _alone,
    _item,
    left_mark,
    left_with_commits,
    queue,
    waits_on_operator,
)
from .build_queue import _blocking_run as _blocking_run
from .build_queue import _build_blocked as _build_blocked
from .build_queue import _part as _part
from .build_queue import _pressed_rides as _pressed_rides
from .build_queue import _queue_members as _queue_members
from .build_queue import _rebuild_since as _rebuild_since
from .build_queue import _retry_row as _retry_row
from .build_queue import _retry_takes as _retry_takes
from .build_queue import _send_back as _send_back
from .build_queue import _split_holds as _split_holds
from .build_queue import blocked_members as blocked_members
from .build_queue import design_rulings as design_rulings
from .build_queue import drop_committed as drop_committed
from .build_queue import drop_plan as drop_plan
from .build_queue import drop_release as drop_release
from .build_queue import drop_reserve as drop_reserve
from .build_queue import drop_writes as drop_writes
from .build_queue import left as left
from .build_queue import left_out as left_out
from .build_queue import note_brief as note_brief
from .build_queue import parked_finding as parked_finding
from .build_queue import queue_row as queue_row
from .build_queue import queued_members as queued_members
from .build_queue import retry as retry
from .build_queue import retry_state as retry_state
from .build_queue import split as split
from .build_queue import split_held as split_held
from .build_queue import split_left as split_left
from .database import transaction
from .errors import SdDbError
from .runner import ALONE, OWNING, RUNNABLE_KINDS, queue_state, restoration_pending
from .ship import this_host
from .workflow import item_area
from .writes import (
    UNCHECKED,
    TransitionRefused,
    add_note,
    create_item,
    read_settings,
    set_item_fields,
    set_setting,
    transition,
)
from .writes import now as clock


def bundle_of(connection, rows, riders: Collection[int], item=lambda row: row["item"]) -> dict:
    """Each fresh row's bundle within one repository, by row id: an urgent lead's row id, or None for the ordinary
    bundle. `rows` come in claim order, and `item` gives a row's item id. `riders` are the repository's design
    rides (`_riding`), sized into every bundle as pickup sizes them: a ride reading normal keeps an urgent bundle
    at `bundle_max`, and a kin past it is ordinary (lead review of sd:11299).

    The one rule auto-pickup and the claim share (review of sd:11327): an urgent row leads a bundle beside the
    ordinary one; a later row of its area joins it while it fits (`bundled`); every other row is ordinary. A kin
    that sorts before its urgent lead, or past its cap, is ordinary. Priority no longer puts an urgent lead
    first, so a claim that formed its bundles by another rule stranded a row pickup had queued.
    """
    leads: list[tuple[Any, list[int]]] = []
    out = {}
    for row in rows:
        near = next((entry for entry in leads if kin(entry[0], row)
                     and bundled(connection, [*entry[1], item(row)], riders) > len(entry[1])), None)
        if near is not None:
            near[1].append(item(row))
            out[row["id"]] = near[0]["id"]
        elif beside(row):
            leads.append((row, [item(row)]))
            out[row["id"]] = row["id"]
        else:
            out[row["id"]] = None
    return out


def unclaimed(connection) -> dict[str, str]:
    """Each queued build of another host's lane whose fresh beat names why it claims nothing, by id, to
    "<host> claims nothing: <why>": the hub's claim leaves those rows queued, and the Builds panel names the reason
    (review round 5). A build of a paused repository says so: it waits for Resume (sd:11820)."""
    found = {}
    halted = paused_repos(connection)["paused"]
    for row in connection.execute(
            "SELECT build.id, build.parent, build.run_count, item.repo, repo.lane_host FROM build "
            "JOIN item ON item.id = build.item LEFT JOIN repo ON repo.path = item.repo "
            "WHERE build.scope = ? AND build.status = 'queued'", (SCOPE,)):
        if is_paused(halted, row["repo"]):
            found[str(row["id"])] = "its repository's builds are paused: Resume on the Queue page claims it"
            continue
        host = _route(connection, row["lane_host"], _lead(row))
        why = dispatcher_why(connection, host) if host and not dispatcher_gone(connection, host) else None
        if why:
            found[str(row["id"])] = f"{host} claims nothing: {why}"
    return found


def eligible(connection, *, now: str | None = None) -> list[dict]:
    """The ready items a build may take, highest priority first: auto-pickup's selection.

    `reads.backlog_items` gives the unparked rows in priority order; a
    recurring row, every row `queue` would refuse and another host's lane
    are left out: each lane host's dispatcher picks for its own lanes,
    under its own caps, and its claim takes the row (sd:8393, pack sd:7933).
    A recurring row is a chore, not code: a weekly one was picked up and
    skipped (pack sd:8861); a press still takes one by hand.
    """
    hosts, found = lane_hosts(connection), []
    # An item whose own build the hub blocked on a quiet dispatcher waits for that build to queue again
    # (`_requeue_beat_blocked`): a fresh one from main drops its branch's work (sd:9774).
    # Only one recovery would queue (`_recoverable`): pickup builds any other fresh, as one stranded on a
    # satellite its lane left (round 4 of sd:9774).
    waiting = {row["item"] for row in _recoverable(connection)}
    halted = paused_repos(connection)["paused"]  # a paused repository's items wait for Resume (sd:11820)
    lanes: dict | None = None
    for row in reads.backlog_items(connection, status="ready", now=now):
        if row["recurrence"] or row["id"] in waiting:  # a scheduled occurrence recurs too
            continue
        if is_paused(halted, row["repo"]):
            continue
        try:
            taken = _item(connection, row["id"])
        except BuildRefused:
            continue
        if lane_of(connection, taken["lane_host"]) not in hosts:  # first: another host's items cost no reads
            continue
        # Its work already waits in the lane or on its pull request: a fresh build from main is empty and
        # blocks the item (sd:11980). The lane is read once per call, not once per item (sd:12336).
        if lanes is None:
            lanes = reads.lane_entries_by_item(connection)
        if lane_waits(connection, row["id"], lanes) or _pull_waits(connection, row["id"]):
            continue
        if work_kind(connection, row["id"]) == DESIGN_KIND and connection.execute(
                "SELECT 1 FROM build WHERE id = (SELECT MAX(id) FROM build WHERE item = ? AND scope = ?) "
                "AND status = 'blocked'", (row["id"], DRAFT)).fetchone():
            # A blocked design run waits on the operator's Build, as a blocked build does; picked again, it
            # ran again every tick (review of sd:10096).
            continue
        found.append({"id": row["id"], "title": row["title"], "repo": row["repo"], "priority": row["priority"],
                      "fields": row["fields"]})
    return found


def pickup_state(connection, *, now: str | None = None) -> dict:
    """Auto-pickup now: `on`, `value` (the text stored, or None) and `since` (when the setting was last written).

    Only "on" reads on: any other value, such as an old build's end, is off, never on. `now` is unused and kept
    for the callers that pass the tick's clock."""
    value = read_settings(connection, [AUTO_PICKUP]).get(AUTO_PICKUP)
    row = connection.execute("SELECT timestamp FROM state WHERE kind = 'setting' AND key = ? ORDER BY id DESC LIMIT 1",
                             (AUTO_PICKUP,)).fetchone()
    return {"on": value == "on", "value": value, "since": row["timestamp"] if row else None}


def set_pickup(connection, on: bool, *, now: str | None = None, before: Any = UNCHECKED) -> dict:
    """On writes "on"; Off writes none. The state after. `before`, when given, is the value the caller read:
    one that moved since is `SettingStale`, and nothing is written (pack sd:10001)."""
    set_setting(connection, AUTO_PICKUP, "on" if on else None, before=before)
    return pickup_state(connection, now=now)


def paused_repos(connection) -> dict:
    """Paused repositories: `paused`, each path key to `{"since", "by"}`, and `value`, the text stored, which
    a write is bound to. A value that does not read raises: unknown is not unpaused."""
    value = read_settings(connection, [PAUSED]).get(PAUSED)
    if value is None:
        return {"paused": {}, "value": None}
    try:
        found = json.loads(value)
    except ValueError:
        found = None
    if not isinstance(found, dict) or not all(isinstance(key, str) and isinstance(entry, dict)
                                              for key, entry in found.items()):
        raise SdDbError(f"the {PAUSED} setting does not read; set it again with `sd builds pickup`")
    return {"paused": found, "value": value}


def is_paused(paused: dict, repo: str | None) -> bool:
    """Whether `repo` is a key of `paused` (`paused_repos`), compared as one repository, not by text."""
    return repo is not None and any(paths.same(repo, key) for key in paused)


def set_paused(connection, repo: str, paused: bool, *, by: str, before: Any = UNCHECKED) -> dict:
    """Pause or resume `repo`, a registered repository; the state after. `before` binds the write to the value
    the caller read, as `set_pickup` does: one that moved since is `SettingStale`."""
    with transaction(connection):
        found = connection.execute(f"SELECT path FROM repo WHERE path IN ({paths.placeholders(paths.keys(repo))})",
                                   paths.keys(repo)).fetchone()
        if found is None:
            raise BuildRefused(f"{repo} is not a registered repository; `sd db repo list` names them")
        state = paused_repos(connection)
        held = {key: entry for key, entry in state["paused"].items() if not paths.same(key, found["path"])}
        if paused:
            held[found["path"]] = state["paused"].get(found["path"]) or {"since": clock(), "by": by}
        set_setting(connection, PAUSED, json.dumps(held, sort_keys=True) if held else None,
                    before=state["value"] if before is UNCHECKED else before)
    return paused_repos(connection)


def pickup(connection, available: dict, *, now: str | None = None) -> list[int]:
    """One tick of auto-pickup while it is on: queue `eligible` items, as `PICKUP`, to fill the room; the items.

    The press queue goes first: while any build of this host's lanes is
    queued in a repository with room, nothing is picked and the claim
    drains it. A press waiting on a full repository holds no other one: at
    one bundle building per repository it may wait a whole build (pack sd:8158).
    Each free builder slot takes one bundle (`bundled`) of
    one repository, each repository at most its `room_for`. No room, or no
    item, queues nothing.
    """
    if available["why"] or not pickup_state(connection, now=now)["on"]:
        return []
    # Only this host's presses hold it: the hub never claims a satellite's.
    hosts = lane_hosts(connection)
    with transaction(connection):  # a build blocked on a quiet beat is this host's press again (sd:9775)
        _requeue_beat_blocked(connection, hosts)
    # A ride row waits for a code bundle, not the claim, so it holds no pickup (review of sd:10096); nor does
    # a row the claim holds for a bundle in the lane (`lane_holds`), or one such row would stop every repository.
    queued = connection.execute(
        f"SELECT build.id, build.item, build.parent, build.run_count, item.repo, item.fields, "
        f"{LEAD_FIELDS}, "
        "repo.lane_host "
        "FROM build JOIN item ON item.id = build.item "
        "LEFT JOIN repo ON repo.path = item.repo WHERE build.status = 'queued' AND build.scope = ?",
        (SCOPE,)).fetchall()
    held = lane_holds(connection, [row for row in queued if row["parent"] is None and not row["run_count"]
                                   and not _rides(connection, row)])
    # A paused repository's press waits for Resume, so it holds no pickup elsewhere (sd:11820).
    halted = paused_repos(connection)["paused"]
    if any(not is_paused(halted, row["repo"]) and _route(connection, row["lane_host"], _lead(row)) in hosts
           and room_for(available, row["repo"], urgent=_leads_beside(row)) > 0 and not _rides(connection, row)
           and row["id"] not in held for row in queued):
        return []
    slots, chosen = available["machine"], []
    bundles: dict[str, list[list[int]]] = {}
    urgent: list[tuple[dict, list[int]]] = []  # each urgent bundle's lead and items, as the claim forms them
    from . import draft  # noqa: PLC0415 -- draft imports this module
    # Design runs start one at a time (`draft.running`): one may start now only while none runs, and only the
    # first this tick takes a builder; a later one waits its turn and keeps none from code (review of sd:11299).
    drafts = 0 if draft.running(connection) else 1
    rows = eligible(connection, now=now)
    # The claim sizes a fresh bundle with every design ride of its repository (`_bundle`): the queued rides and
    # the written designs this tick queues to ride. Pickup sizes each bundle with them too, or a ride reading
    # normal left the claim at `bundle_max` and pickup's low-risk bundle queued past it (lane review of sd:11326).
    # A ride takes no slot and leads nothing, so pickup only queues it.
    rides = {row["id"] for row in rows if work_kind(connection, row["id"]) == DESIGN_KIND
             and draft_design(connection, row["id"]) is not None}
    riders: dict[str, list[int]] = {}
    for row in rows:
        if row["repo"] not in riders:
            # The claim's own rides (`_riding`): no design a question or a pause holds (lead review of sd:11299).
            riders[row["repo"]] = sorted(_riding(connection, row["repo"]))
        if row["id"] in rides:
            riders[row["repo"]].append(row["id"])
    # An item a bundle in the lane would hold stays ready: queued, the claim would only hold it (sd:11408).
    held = lane_holds(connection, [
        {"id": row["id"], "item": row["id"], "repo": row["repo"], "lead_fields": fields, "fields": fields}
        for row in rows if row["id"] not in rides
        for fields in [connection.execute("SELECT fields FROM item WHERE id = ?", (row["id"],)).fetchone()[0]]])
    for row in rows:
        repo = row["repo"]
        if row["id"] in held:
            continue
        if row["id"] in rides:
            chosen.append(row["id"])
            continue
        taken = bundles.setdefault(repo, [])
        if work_kind(connection, row["id"]) == DESIGN_KIND:
            # Selected apart from code bundles, as the claim leaves rides out of `bundle_of`: a design leads no
            # bundle, urgent or not, and gathers no code (lane review of sd:11299). A design run that may start
            # now takes a builder, not the repository's slot; a written design rides the next code bundle and
            # takes none.
            if draft_design(connection, row["id"]) is None and drafts:
                if slots <= 0:
                    continue
                slots, drafts = slots - 1, 0
            chosen.append(row["id"])
            continue
        near = next((items for lead, items in urgent if lead["repo"] == repo and kin(lead, row)
                     and bundled(connection, [*items, row["id"]], riders[repo]) > len(items)), None)
        if near is not None:
            near.append(row["id"])
        elif beside(row):
            if slots <= 0 or room_for(available, repo, urgent=True) <= 0:
                continue
            urgent.append((row, [row["id"]]))
            slots -= 1
        elif taken and bundled(connection, [*taken[-1], row["id"]], riders[repo]) > len(taken[-1]):
            taken[-1].append(row["id"])
        elif slots > 0 and len(taken) < room_for(available, repo):
            taken.append([row["id"]])
            slots -= 1
        else:
            continue
        chosen.append(row["id"])
    if not chosen:
        return []
    try:
        queue(connection, chosen, who=PICKUP)
    except BuildRefused:
        return []  # an item moved since `eligible` read it: the next tick reads again
    return chosen


#: How long an in_progress item no live build holds and no note touched stays claimed (sd:11251).
STALE_CLAIM_SECONDS = 2 * 3600
#: A claim's status note: `<status> -> in_progress by <who>[: <reason>]`, `who` not a machine's for a hand claim;
#: one made while parked reads `<status> -> in_progress by <who>, under its park[: <reason>]`
#: (`writes._move_under_park`).
HAND_CLAIM = re.compile(r"-> in_progress by ([^\s,:]+)(?:, under its park)?(: \S)?")
#: An Unpark back to in_progress, with no reason: it restores the claim its park left and makes none, so the claim
#: read is the one before it (review of build/sd-3003).
UNPARKED_CLAIM = re.compile(r"^parked -> in_progress by [^:]+$")
#: The actors whose claims are a build's or the lane's, never a hand claim.
MACHINE_CLAIMANTS = ("build", "runner", "sd-ship")


def _claim_held(connection, item: int, cutoff: str) -> bool:
    """Whether something still holds `item`'s in_progress claim, so `release_stale_claims` leaves it.

    An owning build; a run of any of its builds open, or its standing build's ended `lane_failed` and
    waiting on Fix (`lane_fix_check`); a live lane entry, or its newest uncancelled one failed or skipped (Retry);
    a note since `cutoff`; an item it waits on not done; a hand claim with a reason; or its own pull request open
    (`_pull_waits`). A hand claim no build followed holds too (sd:12399, sd:12567: a study run or a hand-opened PR
    has no build to watch), until its linked pull request or a lane entry ends after it (`_ended_after`). Each of
    those is judged by its time against the claim's: an end older than the claim says nothing of the work the claim
    began."""
    if connection.execute(
            f"SELECT 1 FROM build WHERE item = ? AND status IN ({', '.join('?' for _ in OWNING)}) UNION ALL "
            "SELECT 1 FROM note WHERE item = ? AND timestamp > ? LIMIT 1", (item, *OWNING, item, cutoff)).fetchone():
        return True
    # Every build is read, not the newest alone: a newer build cancelled before it ran owns nothing
    # (`_current`), so the bundle behind it still waits on Fix.
    for row in connection.execute("SELECT id, parent, scope FROM build WHERE item = ?", (item,)).fetchall():
        run = connection.execute("SELECT outcome FROM runner_run WHERE build = ? ORDER BY run DESC LIMIT 1",
                                 (row["parent"] or row["id"],)).fetchone()
        if run is not None and (run["outcome"] is None or run["outcome"] == "lane_failed" and row["scope"] == SCOPE
                                and _current(connection, {"item": item, "id": row["id"]})):
            return True
    if lane_waits(connection, item):
        return True
    # An item it waits on that is not done holds it: ready would offer work that cannot start, such as an item
    # waiting on another's open pull request (sd:12089). Unreadable fields hold too (`waiting_on` fails closed).
    # A queued written design rides the item's bundle and leads none, so it holds nothing, as at the press
    # (`_riding`): else the claim strands, since pickup reads ready items only (lane review of sd:12374).
    row = connection.execute("SELECT id, repo, fields FROM item WHERE id = ?", (item,)).fetchone()
    if waiting_on(connection, row, riding=_riding(connection, row["repo"])):
        return True
    # An Unpark that returns a claim its park left (`in_progress -> parked`, then `parked -> in_progress`) makes no
    # claim, so the one before it is read; a claim of an item parked from another status is a claim of its own
    # (lead review of build/sd-3003).
    changes = connection.execute("SELECT body, timestamp FROM note WHERE item = ? AND kind = 'status_change' "
                                 "ORDER BY id DESC", (item,)).fetchall()
    claim = next((change for at, change in enumerate(changes) if "-> in_progress by " in (change["body"] or "")
                  and not (UNPARKED_CLAIM.match(change["body"]) and at + 1 < len(changes)
                           and (changes[at + 1]["body"] or "").startswith("in_progress -> parked"))), None)
    hand = HAND_CLAIM.search(claim["body"]) if claim else None
    if hand and hand[1] not in MACHINE_CLAIMANTS and hand[2]:
        return True
    if _pull_waits(connection, item):
        return True
    if claim is None or not hand or hand[1] in MACHINE_CLAIMANTS:
        return False
    # Strictly after, each: a build cancelled in the claim's second came before it (sd:12567).
    # A build with no time reads as after the claim, and releases as before sd:12399.
    return not _ended_after(connection, item, claim["timestamp"]) and not connection.execute(
        "SELECT 1 FROM build WHERE item = ? AND (COALESCE(ended, started, queued_at) IS NULL "
        "OR COALESCE(ended, started, queued_at) > ?) LIMIT 1", (item, claim["timestamp"])).fetchone()


def _ended_after(connection, item: int, at: str) -> bool:
    """Whether work of `item` that holds nothing now ended after `at`, a hand claim's time: one of its lane entries
    took its present status since, or its linked pull request merged or closed since.

    An end is dated by a time stored once, not by its newest row: the lane stores a merged entry again when it
    settles post-merge work, the observer writes an ended state again on each sync, and retention prunes the
    older rows, so the oldest row left can read after the claim (sd:12655). A lane entry's end is its stored
    `finished_at`, which every path that ends an entry writes again. A pull request ended after `at` when an
    observation in its checkpoints read it open after `at`, by its own `observed_at`, or holds a close event
    after `at`, or when the shadow's
    `merged_at` or `closed_at` is after `at`; a PR lane note or a row's time dates neither an open read nor an end. An entry with no `finished_at` is dated by the oldest of the
    unbroken run of its rows. A time that does not read is after `at`: the end decides, as before the hold."""
    from . import contributions  # noqa: PLC0415 -- it imports this module

    def after(stamp) -> bool:
        try:
            return datetime.fromisoformat(stamp) > datetime.fromisoformat(at)
        except (TypeError, ValueError):
            return True

    def read(body, *path):
        try:
            value = json.loads(body)
            for name in path:
                value = value[name]
            return value if isinstance(value, str) else None
        except (TypeError, ValueError, KeyError, RecursionError):
            return None

    def zoned(stamp) -> bool:
        try:
            return datetime.fromisoformat(stamp).tzinfo is not None
        except (TypeError, ValueError):
            return False

    for key, _first, entry in reads.item_lane_entries(connection, item):
        if zoned(entry.get("finished_at")):
            if after(entry["finished_at"]):
                return True
            continue
        rows = connection.execute("SELECT timestamp, body FROM state WHERE kind = 'checkpoint' AND key = ? "
                                  "ORDER BY id DESC", (key,)).fetchall()
        began = None
        for row in rows:
            if read(row["body"], "status") != read(rows[0]["body"], "status"):
                break
            began = row["timestamp"]
        if after(began):
            return True
    try:
        url = _pull_url(connection, item)
    except SdDbError:
        return False  # not reached: `_pull_waits` holds on a link that does not read
    if url is None:
        return False
    # The sources are read together, not first hit wins: an old end in one must not hide a later open read in
    # another (a reopening no note recorded, a shadow not yet synced), or the claim would hold for ever.
    # An open read is dated by the observation's own `observed_at`, and one that names none is no read: a
    # notification or an acknowledgement stores the cached observation again, and a lane note of its state, long
    # after the observer read it, so neither a row's time nor a note's says when the pull request was open.
    bodies = [row["body"] for row in connection.execute(
        "SELECT body FROM state WHERE kind = 'checkpoint' AND key = ?",
        ("contribution:" + contributions._key("github:" + url),))]
    seen = [(read(body, "observation", "state"), read(body, "observation", "observed_at")) for body in bodies]
    ended = ("merged", "closed")
    if any(state is not None and state not in ended and zoned(stamp) and after(stamp) for state, stamp in seen):
        return True  # seen open after `at`, and ended now (`_pull_waits`): it ended after `at`

    def closes(body) -> list:
        # GitHub's own close times: a pull request closed after the claim, before any read saw it open.
        try:
            events = json.loads(body)["observation"]["events"]
        except (TypeError, ValueError, KeyError, RecursionError):
            return []
        return [event["at"] for event in events if isinstance(event, dict) and event.get("kind") == "closed"
                and isinstance(event.get("at"), str)] if isinstance(events, list) else []
    if any(zoned(stamp) and after(stamp) for body in bodies for stamp in closes(body)):
        return True
    seen += [(note["state"], None) for note in contributions.lane_notes(connection, item, url)]
    times = contributions._shadow_times(connection, url)
    closed = next((stamp for stamp in (times.get("merged_at"), times.get("closed_at")) if zoned(stamp)), None)
    if closed:
        return after(closed)
    # A record of the end is when the store first saw it, not when it happened (a pull request linked already
    # closed, a late sync's first read): it dates nothing. With no record at all, the end decides, as before.
    return not any(state in ended for state, _stamp in seen)


def release_stale_claims(connection, *, now: str | None = None) -> list[int]:
    """Return each stale claim to ready, with a note naming its last build; the items (sd:10876, sd:11251).

    Stale: a build kind in a registered repository, in_progress, that nothing
    holds (`_claim_held`). Each item is judged and moved in one transaction,
    so a build, note or lane end since the select keeps the claim.
    """
    cutoff = (datetime.fromisoformat(now or clock()) - timedelta(seconds=STALE_CLAIM_SECONDS)).isoformat(
        timespec="seconds")
    kinds = ", ".join("?" for _ in RUNNABLE_KINDS)
    rows = connection.execute(
        f"SELECT item.id FROM item JOIN repo ON repo.path = item.repo WHERE item.status = 'in_progress' "
        f"AND item.kind IN ({kinds}) AND item.recurrence IS NULL ORDER BY item.id", RUNNABLE_KINDS).fetchall()
    released = []
    for row in rows:
        item = row["id"]
        try:
            with transaction(connection):
                if connection.execute("SELECT status FROM item WHERE id = ?", (item,)).fetchone()[0] != "in_progress" \
                        or _claim_held(connection, item, cutoff):
                    continue
                last = connection.execute("SELECT id, status FROM build WHERE item = ? ORDER BY id DESC LIMIT 1",
                                          (item,)).fetchone()
                named = f"{last['id']} ({last['status']})" if last else "none"
                transition(connection, item, "ready", who=PICKUP,
                           reason=f"stale claim: no queued or running build and no note for "
                                  f"{STALE_CLAIM_SECONDS // 3600} h; last build {named}")
                released.append(item)
        except TransitionRefused:
            continue  # a row only its source moves (a vault base row): the next tick reads it again
    return released


def stop_on_blocks(connection, *, now: str | None = None) -> str | None:
    """Two auto-pickup bundles in a row that end blocked, since On was written, turn auto-pickup off with no push.

    A bundle ends `done` (it reached the lane) or `blocked`; a blocked run,
    a second loss and a denied run each end it blocked. A cancel is the
    operator's and does not count, nor does a build the claim refused before
    it started (`started` NULL): a dependency wait, a moved item or a quiet
    lane is no build failure (review of pack sd:9570). The note on the
    latest one's item says why. The reason, or None.
    """
    state = pickup_state(connection, now=now)
    if not state["on"]:
        return None
    rows = connection.execute(
        "SELECT id, item, status FROM build WHERE scope IN (?, ?) AND parent IS NULL "
        "AND status IN ('done', 'blocked') AND started IS NOT NULL AND ended >= ? ORDER BY ended DESC, id DESC",
        (SCOPE, DRAFT, state["since"])).fetchall()
    ended = [row for row in rows if picked(connection, row["id"])][:2]
    if len(ended) < 2 or any(row["status"] != "blocked" for row in ended):
        return None
    reason = (f"auto-pickup is off: builds {ended[1]['id']} and {ended[0]['id']} ended blocked in a row; "
              f"turn it on again on Queue once they are looked at")
    with transaction(connection):
        set_setting(connection, AUTO_PICKUP, None)
        add_note(connection, ended[0]["item"], "comment", reason[0].upper() + reason[1:])
    return reason


def health_failed(connection, ident: str, why: str) -> int:
    """A failed health check after an auto-pickup merge: auto-pickup off first, then one item filed per branch,
    in one transaction; the tick's push reads the item (`today.push_due`). No revert. The item's id."""
    row = run(connection, ident)
    title = f"{HEALTH}{row['branch']}"
    with transaction(connection):
        set_setting(connection, AUTO_PICKUP, None)
        found = connection.execute("SELECT id FROM item WHERE title = ? AND status != 'done'", (title,)).fetchone()
        if found:
            return found["id"]  # a check run again after a kill files nothing twice
        filed = create_item(connection, kind="task", title=title, repo=row["repo"])
        add_note(connection, filed, "comment",
                 f"Build run {ident} merged {row['branch']}, and the health check after it failed: {why}. Auto-pickup "
                 f"({AUTO_PICKUP}) is off; nothing was reverted. Look at `dashboard.sh health`, then turn it on again.")
        for member in row["members"]:
            add_note(connection, member["item"], "comment",
                     f"Build run {ident}: health failed after the merge; auto-pickup is off, item {filed} filed")
        return filed


def _key(repo: str | None) -> str | None:
    return paths.key(repo) if isinstance(repo, str) and repo.startswith("/") else repo


def unread(load: float | None, load_cap: float | None, interactive: list[dict] | None) -> str:
    """`room`'s `UNREAD` answer for these inputs, or "": the tick reads it before its beat, `room` after."""
    if not (isinstance(load, (int, float)) and isinstance(load_cap, (int, float))
            and math.isfinite(load) and math.isfinite(load_cap)):
        return UNREAD[0]
    return UNREAD[1] if interactive is None else ""


#: Builders start only while load5 is at most this many times the cores: the builder's own cap, apart from the
#: gate's `sd.gate_load_max`, which is off since sd:2607 as macOS load counts disk waits (operator, sd:9094).
LOAD_FACTOR = 1.5


def load_cap() -> float:
    """The five-minute load builders start under, `LOAD_FACTOR` times the cores; NaN, unread, when no count."""
    cores = os.cpu_count()
    return LOAD_FACTOR * cores if cores else math.nan


def builder_load(answer: object) -> float | None:
    """The load a builder start reads from an `sd gate status --json` answer: the higher of the raw load1 and
    load5, or None when either is missing or not finite. Not the gate's `load_counted`: that let a builder start
    at raw load5 37 (sd:11491, ruling note #100463); the gates keep the counted load (sd:9946)."""
    load = answer.get("load") if isinstance(answer, dict) else None
    if not isinstance(load, list) or len(load) < 2:
        return None
    try:
        pair = [float(x) for x in load[:2] if isinstance(x, (int, float)) and not isinstance(x, bool)]
    except OverflowError:  # a JSON integer past the float range
        return None
    return max(pair) if len(pair) == 2 and all(map(math.isfinite, pair)) else None


def over_load(load: float, cap: float) -> str:
    """Why no builder starts under this load, `builder_load`, or "" (pack sd:6111).

    `cap` is `load_cap`; a cap of 0 or less is none.
    """
    return f"the load is {load:g}, above the cap of {cap:g}" if 0 < cap < load else ""


def hold_key(host: str) -> str:
    """The setting that holds `host`'s builds after a usage limit: `HOLD` and the host as a key segment."""
    name = re.sub(r"[^a-z0-9_]", "_", host.lower())
    return HOLD + (name if name[:1].isalpha() else f"h_{name}")


def hold_until(final: str | None, stamp: str) -> str:
    """When a hold that starts at `stamp` ends, read from the run's result line `final`: its
    `rate_limit_info.resetsAt`, epoch seconds, when that is after `stamp` and at most `HOLD_MAX_SECONDS` on;
    any other value or shape holds `HOLD_SECONDS` (pack sd:9907)."""
    start = datetime.fromisoformat(stamp)
    try:
        line = json.loads(final or "null")
    except (ValueError, RecursionError):
        line = None
    info = line.get("rate_limit_info") if isinstance(line, dict) else None
    reset = info.get("resetsAt") if isinstance(info, dict) else None
    if isinstance(reset, (int, float)) and not isinstance(reset, bool):
        try:
            at = datetime.fromtimestamp(reset, UTC)
        except (OverflowError, OSError, ValueError):
            at = None
        if at is not None and start < at <= start + timedelta(seconds=HOLD_MAX_SECONDS):
            return at.isoformat(timespec="seconds")
    return (start + timedelta(seconds=HOLD_SECONDS)).isoformat(timespec="seconds")


def rate_hold(connection, *, now: str | None = None) -> str:
    """Why this host claims nothing after a usage limit (`RATE_HELD` and its end), or "" when no hold is ahead.
    A hold that does not read holds: an unread value says nothing about the limit."""
    key = hold_key(this_host())
    try:
        until = read_settings(connection, [key]).get(key)
        if not until or datetime.fromisoformat(until) <= datetime.fromisoformat(now or clock()):
            return ""
    except (SdDbError, ValueError, TypeError) as error:
        return f"{RATE_HELD}an unknown time: {key} does not read ({error}); unset it or set an ISO time"
    return f"{RATE_HELD}{until} ({key}; unset it to build sooner)"


def room(connection, *, load: float | None, load_cap: float | None, interactive: list[dict] | None,
         hosts: Collection[str | None] | None = None) -> dict:
    """Builders that may start now: `machine`, `used` and `held` by repository, and `why` there is none.

    `load` and `load_cap` are the five-minute load and its cap from `sd gate
    status --json`, a cap of 0 or less meaning none; `interactive` is one
    `{repo, session_id}` per interactive builder, `repo` its key or None
    when its cwd names none. Either unread
    (None) is no room, never room. A headless run's own session is not counted
    twice. A repository holding an exclusive or quarantined lease of any other
    kind has no room (`held`). Only the runs of `hosts` (`lane_hosts` when
    None) count: each host's dispatcher has its own caps (pack sd:7933).
    """
    hosts = lane_hosts(connection) if hosts is None else hosts
    why = unread(load, load_cap, interactive)
    leases = connection.execute(
        "SELECT lease.repo, lease.exclusive, run.quarantine, run.session_id, run.owner, build.scope, "
        f"item.fields, json_extract(CASE WHEN json_valid(item.fields) THEN item.fields END, '$.{SLOT}') "
        "AS slot FROM runner_lease lease JOIN runner_run run ON run.id = lease.run "
        "LEFT JOIN build ON build.id = run.build LEFT JOIN item ON item.id = build.item "
        "WHERE lease.released_at IS NULL").fetchall()
    builds = [row for row in leases if row["scope"] == SCOPE and mine(row, hosts)]
    drafts = [row for row in connection.execute(
        "SELECT runner_run.session_id, runner_run.owner FROM runner_run JOIN build "
        "ON build.id = runner_run.build WHERE runner_run.released_at IS NULL AND build.scope = ?",
        (DRAFT,)).fetchall() if mine(row, hosts)]
    # A run at a lane step released its lease and holds no slot: the lane is serial on its own, so the next
    # bundle builds while it lands (sd:8277). Its session is still headless, not an interactive builder.
    marks = ", ".join("?" for _ in LANE_STEPS)
    lane = [row for row in connection.execute(
        f"SELECT runner_run.session_id, runner_run.owner FROM runner_run JOIN build "
        f"ON build.id = runner_run.build WHERE runner_run.released_at IS NULL "
        f"AND build.scope = ? AND runner_run.step IN ({marks})",
        (SCOPE, *LANE_STEPS)).fetchall() if mine(row, hosts)]
    headless = {row["session_id"] for row in [*builds, *drafts, *lane] if row["session_id"]}
    used: dict[str, int] = {}
    # Every host's builds hold a repository's slot: the hub may build a satellite's lane (sd:8991). An urgent-led
    # run builds beside the bundle and holds none (sd:9700).
    for row in leases:
        if row["scope"] == SCOPE and _holds_slot(row):
            used[row["repo"]] = used.get(row["repo"], 0) + 1
    others = [entry for entry in interactive or [] if not (entry.get("session_id") and entry["session_id"] in headless)]
    for entry in others:
        repo = _key(entry.get("repo"))
        if repo:
            used[repo] = used.get(repo, 0) + 1
    held = sorted({row["repo"] for row in leases if row["scope"] != SCOPE and (row["exclusive"] or row["quarantine"])})
    cap = machine_cap()
    machine = cap - len(builds) - len(drafts) - len(others)
    if not why and isinstance(load, (int, float)) and isinstance(load_cap, (int, float)):
        why = over_load(load, load_cap)
    why = why or rate_hold(connection)
    if not why and machine <= 0:
        why = f"{cap - machine} builders run already; the cap is {cap}"
    return {"machine": 0 if why else machine, "used": used, "held": held, "why": why}


def room_for(available: dict, repo: str, *, urgent: bool = False) -> int:
    """`room`'s answer for one repository: at most `repo_cap()` builders there, and none while it is held.

    `urgent` asks for an urgent bundle, which builds beside the repository's own under the machine cap alone (sd:9700).
    """
    if available["why"] or repo in available["held"]:
        return 0
    if urgent:
        return available["machine"]
    return max(0, min(available["machine"], repo_cap() - available["used"].get(repo, 0)))


def _mechanical(connection, item: int) -> bool:
    """Whether `item`'s `fields.work_kind` is `mechanical`: the one size signal an item carries."""
    return work_kind(connection, item) == "mechanical"


#: What `sd.build_model` may hold: a model alias or id the builder's `--model` takes (sd:9942).
BUILD_MODEL = r"[a-z][a-z0-9.-]{0,63}"


def build_model(environ: dict[str, str] | None = None) -> str | None:
    """This machine's `sd.build_model`, or None when unset or malformed (sd:9942)."""
    return pack.machine_value("build_model", BUILD_MODEL, environ)


def _model(connection, items: list[int]) -> str:
    """The builder's model: `sd.build_model` when set; else sonnet for an all-mechanical bundle, opus otherwise."""
    return build_model() or (SONNET if all(_mechanical(connection, item) for item in items) else OPUS)


def _machine_setting(key: str, pattern: str, default: int, environ: dict[str, str] | None) -> int:
    """This machine's `sd.<key>` as a number, `default` when unset or malformed."""
    value = pack.machine_value(key, pattern, environ)
    return int(value) if value is not None else default


def bundle_max(environ: dict[str, str] | None = None) -> int:
    """This machine's `sd.bundle_max`, 1 to 99; `BUNDLE_MAX` when unset (sd:9109)."""
    return _machine_setting("bundle_max", "[1-9][0-9]?", BUNDLE_MAX, environ)


def bundle_max_low(environ: dict[str, str] | None = None) -> int:
    """This machine's `sd.bundle_max_low`, 1 to 99; `BUNDLE_MAX_LOW` when unset (sd:11326)."""
    return _machine_setting("bundle_max_low", "[1-9][0-9]?", BUNDLE_MAX_LOW, environ)


def machine_cap(environ: dict[str, str] | None = None) -> int:
    """This machine's `sd.machine_cap`, builders at once, 1 to 16; `MACHINE_CAP` when unset (sd:9891)."""
    return _machine_setting("machine_cap", "[1-9]|1[0-6]", MACHINE_CAP, environ)


def overload_fallback(environ: dict[str, str] | None = None) -> bool:
    """Whether this machine's `sd.overload_fallback` reads 1: the hub then builds an overloaded satellite's fresh
    rows itself (sd:8991). Unset or 0, they wait for the satellite (sd:10823)."""
    return _machine_setting("overload_fallback", "[01]", 0, environ) == 1


def repo_cap(environ: dict[str, str] | None = None) -> int:
    """This machine's `sd.repo_cap`, bundles building per repository, 1 to 6; `REPO_CAP` when unset (sd:9172)."""
    return _machine_setting("repo_cap", "[1-6]", REPO_CAP, environ)


def _slots(connection, item: int) -> float:
    kind = work_kind(connection, item)
    return 0 if kind == DESIGN_KIND else 0.5 if kind == "mechanical" else 1


def budget_minutes(connection, items: list[int]) -> int:
    """A build child's budget for the bundle `items`: `BUDGET_MINUTES` per `BUNDLE_MAX` slots, never less.

    Fixed at claim from the bundle taken, not the machine's cap, so a small cap never cuts one item below
    120 minutes and a cap changed later moves no claimed bundle (sd:9109 review).
    """
    slots = sum(_slots(connection, item) for item in items)
    return max(BUDGET_MINUTES, math.ceil(BUDGET_MINUTES * slots / BUNDLE_MAX))


#: The extensionless root files an item names by name alone (review of sd:11326): a word with no `/` and no
#: extension is a file only when it is one of these.
ROOT_FILES = ("Makefile", "GNUmakefile", "Dockerfile", "Containerfile", "Jenkinsfile", "Procfile", "Gemfile",
              "Rakefile", "Vagrantfile", "Brewfile", "Justfile", "LICENSE", "CODEOWNERS", "README", "NOTICE")
#: A repository-relative file path an item's title or body names: a word with a `/` or a file extension, a
#: dotfile of five or more letters (`.gitignore`; `.py` is an extension, not a file), or a `ROOT_FILES` name;
#: never inside a URL (sd:11326).
_PATH = re.compile(r"(?<![\w/:.@-])((?:[\w.-]+/)*[\w-][\w.-]*\.[A-Za-z][A-Za-z0-9]{1,7}|(?:[\w.-]+/)+[\w.-]+"
                   r"|\.[A-Za-z][\w-]{4,}(?:\.[\w-]+)*|(?:" + "|".join(ROOT_FILES) + r"))(?![\w/])", re.ASCII)


def _shared(named: set[str], files: set[str]) -> list[str]:
    """The files of `named` that `files` names too (review of sd:11326): the same path, or a bare name such as
    `build.py` and a path ending in that name, compared exactly per path part."""
    def same(one: str, other: str) -> bool:
        return one == other or ("/" not in one and other.rsplit("/", 1)[-1] == one) or (
            "/" not in other and one.rsplit("/", 1)[-1] == other)
    return sorted(name for name in named if any(same(name, other) for other in files))


#: Dashboard state and lane code: an item naming one of these builds alone, as bundles of them failed 3-8 review
#: rounds each (sd:12662). A named path matches a pattern's trailing parts, each part by `fnmatchcase`.
STATE_CODE = ("dashboard/sd_dashboard/v2/static/*.js", "lib/sd_db/build*.py", "lib/sd_db/retention.py",
              "lib/sd_db/writing.py", "bin/sd_lane.py")


#: Database migrations: low items naming one never group into a same-file bundle (sd:12703).
MIGRATIONS = ("lib/sd_db/schema/*.sql",)
#: Members of a bundle that holds two low items naming one file (sd:12703).
SAME_FILE_MAX = 3


def state_code(named: set[str], patterns: tuple[str, ...] = STATE_CODE) -> list[str]:
    """The files of `named` that are `STATE_CODE` (sd:12662): the full path, or a bare or partial one such as
    `home.js` or `static/home.js`, matched part by part against a pattern's last parts (review of sd:12662).
    ponytail: a bare `*.js` name in any repository reads as state code; it only keeps that item alone."""
    def hit(name: str) -> bool:
        parts = name.split("/")
        return any(len(parts) <= len(pattern) and all(map(fnmatch.fnmatchcase, parts, pattern[-len(parts):]))
                   for pattern in (pattern.split("/") for pattern in patterns))
    return sorted(name for name in named if hit(name))


def named_files(connection, item: int) -> set[str]:
    """The files `item`'s title and body name, compared exactly (sd:11326): its likely files in a bundle."""
    row = connection.execute("SELECT title, body FROM item WHERE id = ?", (item,)).fetchone()
    if row is None:
        return set()
    texts, pending = [row["title"] or ""], [row["body"]]
    try:
        pending = [json.loads(row["body"])] if row["body"] else []
    except (TypeError, ValueError, RecursionError):
        pass
    while pending:  # the strings of a body's sections, however nested
        value = pending.pop()
        if isinstance(value, str):
            texts.append(value)
        elif isinstance(value, dict):
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
    return {path.removeprefix("./").rstrip(".") for text in texts for path in _PATH.findall(text)} - {""}


def area_rounds(connection, *, now: datetime | None = None) -> dict[str, float]:
    """Per area, the blocking build rounds per item over the last `RISK_DAYS` (sd:11326), from the build runs of
    that window: each run's blocking rounds (`reads._run_rounds`) count for every item of its bundle."""
    since = ((now or datetime.now(UTC)) - timedelta(days=RISK_DAYS)).isoformat(timespec="seconds")
    from .runner import ALONE  # noqa: PLC0415 -- as `reads.review_costs` reads it

    # Per lead, each member's area with the last run it is in: a member a subset Retry cancelled on its own
    # (`ALONE`) is in the released runs up to its `run_count` and no later one, as `reads.review_costs` reads it
    # (review of sd:11326).
    members: dict[int, list[tuple[str, int | None]]] = {}
    for row in connection.execute("SELECT COALESCE(build.parent, build.id) AS lead, build.parent, "
                                  "build.result, build.run_count, item.fields "
                                  "FROM build JOIN item ON item.id = build.item WHERE build.scope = ?",
                                  (SCOPE,)):
        area = item_area(row)
        if area is not None:
            alone = row["parent"] is not None and (row["result"] or "").startswith(ALONE)
            members.setdefault(row["lead"], []).append((area, (row["run_count"] or 0) if alone else None))
    blocking: dict[str, int] = {}
    items: dict[str, int] = {}
    seen: set[tuple[int, int]] = set()
    prev = None
    for run in connection.execute("SELECT id, build, run, review_round, session_id, step, created_at, "
                                  "released_at FROM runner_run "
                                  "WHERE build IN (SELECT id FROM build WHERE scope = ?) "
                                  "ORDER BY build, run", (SCOPE,)):
        rounds, _ = reads._run_rounds(run, prev)  # noqa: SLF001 -- one count of a run's rounds
        prev = run
        if (run["created_at"] or "") < since:
            continue
        for index, (area, last_run) in enumerate(members.get(run["build"], ())):
            if last_run is not None and (run["released_at"] is None or run["run"] > last_run):
                continue
            blocking[area] = blocking.get(area, 0) + rounds
            if (run["build"], index) not in seen:
                seen.add((run["build"], index))
                items[area] = items.get(area, 0) + 1
    return {area: blocking.get(area, 0) / items[area] for area in items}


#: The `fields.risk` value of an item that adds a new mechanism (a command, flag, config key, state store, gate,
#: check, file kind or document type): it builds alone and carries a failure table before review round 1
#: (sd:11508); three such members of shared bundles drew most of their blockers from missing table rows.
MECHANISM = "mechanism"


def _fields(connection, item: int) -> dict:
    row = connection.execute("SELECT fields FROM item WHERE id = ?", (item,)).fetchone()
    try:
        fields = json.loads(row["fields"] or "{}") if row else {}
    except (TypeError, ValueError, RecursionError):
        fields = {}
    return fields if isinstance(fields, dict) else {}


def mechanism(connection, item: int) -> bool:
    """Whether `item` is marked `fields.risk` `mechanism`: it adds a new mechanism (sd:11508)."""
    return _fields(connection, item).get("risk") == MECHANISM


def risk(connection, item: int, history: dict[str, float]) -> tuple[bool, str]:
    """Whether `item` reads low risk for a big bundle, and why (sd:11326), `history` from `area_rounds`.

    `fields.risk` `low` or `normal` decides; else an item that names a `docs/work/` design (it moves state in
    steps, so it carries a failure table) is normal, and an item is low only when its area has build history in
    the window at no more than `RISK_ROUNDS` blocking rounds per item: an area with none is no evidence.
    """
    row = connection.execute("SELECT fields FROM item WHERE id = ?", (item,)).fetchone()
    try:
        fields = json.loads(row["fields"] or "{}") if row else {}
    except (TypeError, ValueError, RecursionError):
        fields = {}
    marked = fields.get("risk") if isinstance(fields, dict) else None
    if marked in ("low", "normal", MECHANISM):
        return marked == "low", f"marked risk={marked}"
    if any(path.startswith("docs/work/") for path in named_files(connection, item)):
        return False, "it names a docs/work design: a change that moves state in steps"
    area = item_area(row) if row else None
    if area is None:
        return False, "it has no area, so no review history"
    if area not in history:
        return False, f"area {area} has no build in the last {RISK_DAYS} days"
    rounds = history[area]
    if rounds > RISK_ROUNDS:
        return False, f"area {area} averaged {rounds:.2f} blocking rounds per item over {RISK_DAYS} days"
    return True, f"area {area} averaged {rounds:.2f} blocking rounds per item over {RISK_DAYS} days"


def bundle_plan(connection, items: list[int], riders: Collection[int] = ()) -> list[tuple[int, bool, str]]:
    """Which of `items`, in order, one bundle takes, and why: `(item, joined, why)` up to and with the first item
    left out (sd:11326). The bundle takes `bundle_max` slots, a mechanical item half of one (sd:8992), and
    `bundle_max_low` while every member reads low risk (`risk`). Low items whose named files (`named_files`)
    overlap group into one bundle of at most `SAME_FILE_MAX` members; a low item's overlap past that, on a
    `MIGRATIONS` file, or with a normal member's files, stops it (sd:12703, sd:12799). An item naming `STATE_CODE`
    builds alone (sd:12662). `riders`, the design rides that join it whatever its size, take no slot but
    are members all the same: one that reads normal keeps the bundle at `bundle_max` (review of sd:11326).

    The first item always joins, whatever the caps, the riders and the files say: a plan that took none left
    the claim a design-only bundle, its ride leading (class pass of sd:11326). A ride is the design of code in
    the bundle, so its files stop no code item: only code items' files overlap."""
    normal, low_cap = bundle_max(), max(bundle_max(), bundle_max_low())
    history = area_rounds(connection) if low_cap > normal else {}
    spent, all_low = 0.0, True
    plan: list[tuple[int, bool, str]] = []
    files: set[str] = set()
    normal_files: set[str] = set()  # a normal member's files: no low item shares them (sd:12799)
    capped = ""  # why a member keeps the bundle at `bundle_max`
    grouped: list[str] = []  # the files two low members share: the bundle stays at `SAME_FILE_MAX` (sd:12703)
    alone = ""  # why the bundle's first item takes no other: it is state code (sd:12662)
    for ride in riders:
        low, why = risk(connection, ride, history) if low_cap > normal else (False, "")
        if not low and all_low and why:
            capped = f"design ride sd:{ride} reads normal risk, {why}"
        all_low = all_low and low
    # A mechanism member that leads: nothing joins it (sd:11508). Its own name: `alone` is the state-code reason.
    mechanism_lead: int | None = None
    for item in items:
        if plan and (mechanism_lead or mechanism(connection, item)):
            why = (f"sd:{mechanism_lead} adds a new mechanism, so it builds alone" if mechanism_lead
                   else "it adds a new mechanism, so it builds alone")
            plan.append((item, False, why))
            return plan
        mechanism_lead = item if mechanism(connection, item) else None
        low, why = risk(connection, item, history) if low_cap > normal else (False, "")
        named = named_files(connection, item)
        shared = _shared(named, files)
        own = state_code(named)
        if plan and (alone or own):
            plan.append((item, False, alone or f"it names {', '.join(own[:3])}, state code that builds alone"))
            return plan
        if own:
            alone = f"sd:{item} names {', '.join(own[:3])}, state code that builds alone"
        if plan and low and (overlap := _shared(named, normal_files)):
            plan.append((item, False, f"it names {', '.join(overlap[:3])}, which normal-risk work in the "
                         "bundle changes"))
            return plan
        if plan and low and shared and (len(plan) >= SAME_FILE_MAX or state_code(set(shared), MIGRATIONS)):
            plan.append((item, False, f"it names {', '.join(shared[:3])}, already in the bundle"
                         + ("" if len(plan) < SAME_FILE_MAX else f" of {len(plan)}")))
            return plan
        if plan and grouped and len(plan) >= SAME_FILE_MAX:
            plan.append((item, False, f"the bundle groups {', '.join(grouped[:3])} and is full at {SAME_FILE_MAX}"))
            return plan
        if low and shared and not grouped:
            grouped = shared
        cap = low_cap if all_low and low else normal
        spent += _slots(connection, item)
        if plan and spent > cap:
            because = why if not low else capped
            plan.append((item, False, f"the bundle is full at {cap:g} slots" + (f": {because}" if because else "")))
            return plan
        if not low and all_low and why:
            capped = f"sd:{item} reads normal risk, {why}"
        files |= named
        if not low:
            normal_files |= named
        all_low = all_low and low
        plan.append((item, True, f"{'low' if low else 'normal'} risk" + (f": {why}" if why else "")))
    return plan


def bundled(connection, items: list[int], riders: Collection[int] = ()) -> int:
    """How many of `items`, in order, one bundle with the design rides `riders` takes (`bundle_plan`); the
    claim, auto-pickup and the Build dialog split bundles by it."""
    return sum(joined for _, joined, _ in bundle_plan(connection, items, riders))


class _Moved(Exception):
    """A member's item moved after the press; the claim's writes roll back."""


_RECHECK = (f"EXISTS (SELECT 1 FROM item WHERE item.id = build.item AND item.status = 'ready' "
            f"AND item.kind IN ({', '.join(repr(kind) for kind in RUNNABLE_KINDS)})) "
            f"AND NOT EXISTS (SELECT 1 FROM build other WHERE other.item = build.item "
            f"AND other.id != build.id AND other.status IN {OWNING}) "
            f"AND NOT EXISTS ({_holding('build.item')})")


def claim(connection, *, owner: str, load: float | None, load_cap: float | None, interactive: list[dict] | None,
          root: Path | None = None, hosts: Collection[str | None] | None = None) -> dict | None:
    """Claim one bundle under one `BEGIN IMMEDIATE`; None when nothing may start now.

    The repository with room whose best queued build ranks first (priority,
    then queue time) gives up to `BUNDLE_MAX` of its queued builds. A member
    whose item moved after the press fails the re-check: the claim's writes
    roll back, that member ends `blocked` with the reason, and nothing else
    changes, so the next claim takes the rest.

    Each member's `item.branch` becomes the run's branch, so a design-only
    build is not left with an empty one (pack sd:6756).

    A claim takes only the rows whose repository's lane runs on one of
    `hosts` (`lane_hosts` when None), and skips the rest, unblocked, for
    their lane host's dispatcher; the run's owner names that host
    (`run_owner`, pack sd:7933). A queued build of its own whose repository
    `queue` would now refuse (unmanaged, no remote: `_repo_refusal`) ends
    `blocked` with that reason before the bundle is picked, its item left as
    it is, and the same claim goes on to the next repository (pack sd:6103).
    """
    hosts = lane_hosts(connection) if hosts is None else hosts
    with transaction(connection):
        if restoration_pending(connection):
            raise BuildRefused(RESTORING)
        _requeue_beat_blocked(connection, hosts)
        queued = connection.execute(
            "SELECT build.id, build.item, build.parent, build.run_count, item.repo, "
            f"item.priority, item.fields, {LEAD_FIELDS}, repo.lane_host "
            "FROM build JOIN item ON item.id = build.item "
            "LEFT JOIN repo ON repo.path = item.repo "
            "WHERE build.status = 'queued' AND build.scope = ? AND item.repo IS NOT NULL "
            "ORDER BY item.priority IS NULL, item.priority, build.queued_at, build.id", (SCOPE,)).fetchall()
        lanes = {row["id"]: _route(connection, row["lane_host"], _lead(row)) for row in queued}
        if None in hosts and overload_fallback():
            # A satellite over its load cap claims nothing: with `sd.overload_fallback` set to 1, the hub builds its
            # fresh rows of a repository checked out here, under the hub's caps (sd:8991); unset, they wait for the
            # satellite (sd:10823). A retry stays on its lane: its work is in that lane's worktree.
            over = {host for host in set(lanes.values()) - set(hosts) if host and overloaded(connection, host)}
            lanes = {row["id"]: None if (lanes[row["id"]] in over and _lead(row) is None
                                         and _checked_out(row["repo"])) else lanes[row["id"]]
                     for row in queued}
        if None in hosts:
            # The hub blocks another host's row once that host's dispatcher went quiet: a lane moved after the
            # press, or a dispatcher that died after it, would leave the item locked with no word. A fresh beat
            # that names a `why` leaves the row queued, as that reason may last one tick (review round 5), until
            # `STUCK_TICKS` beats in a row name one (sd:8081). Only once every row is routed (sd:8991).
            for row in queued:
                away = lanes[row["id"]]
                gone = (dispatcher_gone(connection, away) or dispatcher_stuck(connection, away)
                        if away is not None and away not in hosts else None)
                if gone:
                    _refuse(connection, row, f"item {row['item']}'s lane runs on {away}, and {gone}")
        available = room(connection, load=load, load_cap=load_cap, interactive=interactive, hosts=hosts)
        if available["why"]:
            return None
        # A bundle drop's new lead has no run, so it routes by the lane as it reads now; its kept work is in a
        # worktree on the host that ran the ended run. A lane moved since would build it there fresh (round 16).
        for row in queued:
            kept = _kept_host(connection, row)
            if kept is not None and lanes[row["id"]] in hosts and lanes[row["id"]] != lane_of(connection, kept[1]):
                _refuse(connection, row, f"its kept work is in a worktree on {kept[1] or 'the hub'}, which ran build "
                                         f"run {kept[0]}, but its lane moved; drop or Build its items again there")
        # A bundle a usage limit queued again resumes its worktree and session (below), which stay on the host
        # that ran it: a lane moved since would claim it where neither is, so the whole bundle blocks, saying
        # where its work is (review of build/sd-1557).
        for row in queued:
            lead = _lead(row)
            last = connection.execute("SELECT id, owner, step, outcome FROM runner_run WHERE build = ? "
                                      "ORDER BY run DESC LIMIT 1", (lead,)).fetchone() if lead else None
            if (last is not None and last["outcome"] == RATE_LIMITED and last["step"] not in LANE_STEPS
                    and lanes[row["id"]] in hosts and lanes[row["id"]] != lane_of(connection, run_host(last["owner"]))):
                ran_on = run_host(last["owner"]) or "the hub"
                _refuse(connection, row, f"build run {last['id']} hit the usage limit on {ran_on}, whose worktree "
                                         f"and session it resumes, but its lane moved; move its lane back to "
                                         f"{ran_on} and Retry it, or Build its items again here")
        # A paused repository's builds stay queued, unclaimed, until Resume (sd:11820).
        halted = paused_repos(connection)["paused"]
        queued = [row for row in queued if lanes[row["id"]] in hosts and not _refused_repo(connection, row)
                  and not is_paused(halted, row["repo"])]
        # A bundle's work is on its lead's branch in the repository of the run that made it, not wherever its item
        # reads now: a lead moved since would build fresh there, and a member moved since would still be briefed and
        # delivered from the old one (round 20). The lead blocks; the member leaves the bundle (`ALONE`). Its commits
        # stay on the lead's branch: once the lead ran, it is left out of that run as a subset Retry leaves one
        # (`LEFT_OUT`), so the next run's split check holds the branch; a drop's kept lead that never ran blocks
        # below, and Build takes its items fresh (round 21).
        for row in queued:
            home = _work_repo(connection, row)
            if home is None or paths.same(home, row["repo"]):
                continue
            if row["parent"] is None:
                _refuse(connection, row, f"its work is on branch {branch(row['id'])} in {home}, but its item moved "
                                         f"to {row['repo']}; move it back, or Build it again there")
                continue
            reason = (f"{ALONE}build: its item moved to {row['repo']}, away from its bundle's work in {home}; "
                      f"Build it again there")
            reason += left_mark(connection, row["parent"])
            connection.execute("UPDATE build SET status = 'cancelled', ended = ?, result = ? "
                               "WHERE id = ? AND status = 'queued'", (clock(), reason, row["id"]))
            add_note(connection, row["item"], "comment", f"Build {row['id']} left its bundle: {reason}")
        # A member that left a bundle with work after it queued (moved above, cancelled, refused at a claim) leaves
        # its commits on the lead's branch, which the lane would ship with the lead's: the lead blocks (round 21).
        # A done item's commits may stay: the merge closes nothing open; one left out (`LEFT_OUT`) the split check
        # reads at the run's start. A queued member is checked here against the work's repository too, as its item
        # reads now: one whose item lost its repository (round 22), or moved to one whose lane runs on another host
        # (round 23), is not in `queued`, so no check above saw it. It blocks, and counts as left.
        for row in queued:
            home = _work_repo(connection, row) if row["parent"] is None else None
            if home is None:
                continue
            found = _strays(connection, row["id"], home, ("queued",))
            for one in found:
                if one["status"] == "queued":
                    _refuse(connection, one, f"item {one['item']} has no repository; set one, then Build it again"
                            if one["repo"] is None else f"its item moved to {one['repo']}, away from its bundle's "
                            f"work in {home}; Build it again there")
            strays = [one["item"] for one in found]
            if strays:
                _refuse(connection, row, left_with_commits(strays, branch(row["id"])))
        queued = [row for row in queued if connection.execute(
            "SELECT status FROM build WHERE id = ?", (row["id"],)).fetchone()[0] == "queued"]
        # A member whose lead is not in this claim's group (moved to planning, refused, or the member moved to another
        # repository) would lead its own fresh branch, past the lead's branch, which holds the bundle's work, a bundle
        # drop's cherry-picks alone (rounds 15 and 19).
        leads = {row["id"]: row["repo"] for row in queued}
        for row in queued:
            if row["parent"] is not None and leads.get(row["parent"]) != row["repo"]:
                _refuse(connection, row, f"its lead, build {row['parent']}, is no longer queued in "
                                         f"{row['repo']}, and its branch {branch(row['parent'])} holds the "
                                         f"bundle's work")
        queued = [row for row in queued if row["parent"] is None or leads.get(row["parent"]) == row["repo"]]
        # A ride whose design was written for another repository, its item moved since, joins no bundle: it
        # would close with that repository's design (review of sd:10096). Build runs its design again here.
        for row in queued:
            if _rides(connection, row) and draft_design(connection, row["item"]) is None:
                _refuse(connection, row, f"item {row['item']} has no design written for {row['repo']}; "
                                         f"Build it again to run its design there")
        queued = [row for row in queued if connection.execute(
            "SELECT status FROM build WHERE id = ?", (row["id"],)).fetchone()[0] == "queued"]
        # A fresh item that touches what a bundle in the lane changes waits for that merge (sd:11408).
        passing: dict[str, tuple[int, Any]] = {}
        held_back = lane_holds(connection, [row for row in queued if row["parent"] is None and not row["run_count"]
                                            and not _rides(connection, row)], passing)
        for row in queued:
            if row["id"] in held_back:
                note_once(connection, row["item"], held_back[row["id"]])
        queued = [row for row in queued if row["id"] not in held_back]
        # A fresh design row rides a code bundle and never leads one (sd:10096); one that ran leads its Retry.
        best = next((row for row in queued if room_for(available, row["repo"], urgent=_leads_beside(row)) > 0
                     and not _rides(connection, row)), None)
        if best is None:
            return None
        repo, past = best["repo"], None
        others = [row for row in queued if row["repo"] == repo and row["id"] != best["id"]]
        if best["parent"] is None and not best["run_count"]:
            # A fresh urgent lead takes its own area's later items; an ordinary one leaves them and urgent items to
            # their own (sd:9700), split as pickup split them (`bundle_of`, review of sd:11327).
            # A ride never leads and takes no slot, so it joins either, or an urgent one waited on an urgent lead forever
            # (review of sd:10096).
            slot = bundle_of(connection, [row for row in queued if row["repo"] == repo and row["parent"] is None
                                      and not row["run_count"] and not _rides(connection, row)],
                             _riding(connection, repo))
            others = [row for row in others if _rides(connection, row) or (
                row["id"] in slot and slot[row["id"]] == slot[best["id"]])]
            # The ordinary bundle a P1 leads past a lane hold takes only its own rides (sd:13585).
            past = passing[repo][1] if repo in passing and slot[best["id"]] is None else None
        bundle, plan = _bundle(connection, [best, *others], past)
        # A dependency reopened since the press holds the build: dispatch's start reads it too (pack sd:9570).
        # So does a design member whose ruling was taken back since its Retry: a bundle that ran before claims
        # whole (`_bundle`), so it holds as one a dependency holds (class pass of sd:10096).
        # A design that rides this bundle holds none of its members (review of sd:10096).
        # Fresh or retried: a retried design row is no ride, and it is aboard all the same (class pass).
        # A paused design is aboard but no ride: a member that waits on it waits (`riders`, sd:11231).
        riding = riders(connection, [row["item"] for row in bundle])
        waiting = [(row, why) for row in bundle if (why := paused(connection, row["item"], riding=riding)
                                                    or design_waits(connection, row["item"]))]
        # Ran before means work to resume: a run, a drop's kept work, or members on the lead's branch. A drop's
        # solo row counts a run with no run row (`drop_writes`); held as a retry it would park with nothing for
        # Retry to resume, so it holds as a fresh build does (review of build/sd-1306).
        resumable = (queue_state(connection, bundle[0]["id"])["run"] is not None
                     or _kept_host(connection, bundle[0]) is not None)
        retried = bool(waiting) and (resumable or any(row["parent"] is not None for row in bundle))
        held = "; ".join(f"item {row['item']} {why}" for row, why in waiting)
        stamp = clock()
        if retried:
            # A member the waiting ones need leaves the bundle, as a subset Retry leaves one out (`LEFT_OUT`):
            # held with them it could never build, and its Build would retry this bundle (review of sd:9570).
            # It leaves before any row is refused, so one that waits itself leaves too (review of build/sd-1306).
            # A drop's kept lead that never ran leaves its member too: its Retry resumes the split branch once the
            # member is done (review of build/sd-1306).
            needed = _needed(connection, [row["item"] for row, _ in waiting], riding=riding)
            # A kept lead's marker names the kept run, which `left_out` reads as run 0. Unlike a member that leaves
            # before the claim (round 21), this one may be marked done by hand, and the lead then resumes the
            # split branch: only the marker makes its first run check that branch (review of build/sd-1306).
            mark = left_mark(connection, bundle[0]["id"]) or (
                f": {LEFT_OUT}{kept[0]}" if (kept := _kept_host(connection, bundle[0])) else ": its lead waits on it")
            for row in bundle[1:]:
                if row["item"] in needed and resumable and connection.execute(
                        "UPDATE build SET status = 'cancelled', ended = ?, result = ? "
                        "WHERE id = ? AND status = 'queued'",
                        (stamp, f"{ALONE}build{mark}", row["id"])).rowcount:
                    add_note(connection, row["item"], "comment",
                             f"Build {row['id']} left its bundle: its lead waits on it ({held}); "
                             f"Build it to build it on its own")
        for row, why in waiting:
            if not _alone(connection, row["id"]):
                _refuse(connection, row, f"item {row['item']} {why}")
        if retried:
            # A bundle that ran before holds whole: a member left queued would lead a new branch and worktree, and
            # Retry would lose the checkout it resumes (review of sd:9570).
            for row in [row for row in bundle if not _alone(connection, row["id"])]:
                _refuse(connection, row, f"its bundle waits: {held}")
                # Parked, as a blocked run parks its items: auto-pickup takes unparked items only, so no member is
                # built alone on a new branch; Retry unparks them onto this one (review of sd:9570).
                park(connection, row["item"], ("ready",), stamp, WAIT_PARKED.format(lead=bundle[0]["id"], held=held))
        if waiting:
            return None
        lead = bundle[0]["id"]
        ids = [row["id"] for row in bundle]
        marks = ", ".join("?" for _ in ids)
        try:
            with transaction(connection):
                stamp = clock()
                taken = connection.execute(
                    f"UPDATE build SET status = 'running', started = ?, ended = NULL, "
                    f"parent = CASE WHEN id = ? THEN NULL ELSE ? END "
                    f"WHERE id IN ({marks}) AND status = 'queued' AND scope = ? AND {_RECHECK}",
                    (stamp, lead, lead, *ids, SCOPE)).rowcount
                if taken != len(ids):
                    raise _Moved
                connection.execute("UPDATE build SET budget_minutes = ? WHERE id = ?",
                                   (budget_minutes(connection, [row["item"] for row in bundle]), lead))
                # A bundle a usage limit queued again resumes as a loss retry does: its step, session and round
                # (advisory of pack sd:9907, sd:9973). Any other claim starts fresh.
                last = connection.execute("SELECT step, session_id, review_round, outcome FROM runner_run "
                                          "WHERE build = ? ORDER BY run DESC LIMIT 1", (lead,)).fetchone()
                limited = last is not None and last["outcome"] == RATE_LIMITED and last["step"] not in LANE_STEPS
                # A limit in a fix resumes that fix, not the review after it: a review there would charge its
                # blockers another round (review of build/sd-1557).
                step = (last["step"] if last["step"] == "fixing" else RESUME.get(last["step"] or "claimed",
                        last["step"] or "claimed")) if limited else "claimed"
                ident = _open_run(connection, lead, repo=repo, owner=run_owner(owner, lanes[lead]),
                                  step=step,
                                  model=_model(connection, [row["item"] for row in bundle]),
                                  work=worktree(repo, lead, root=root), stamp=stamp,
                                  session_id=last["session_id"] if limited else None,
                                  review_round=last["review_round"] if limited else None)
                for row in bundle:
                    transition(connection, row["item"], "in_progress", who="build",
                               reason=f"build run {ident} claimed build {row['id']}")
                    set_item_fields(connection, row["item"], branch=branch(lead))
                # Why each item joined the bundle or stopped it, for the operator (sd:11326).
                for item, joined, why in plan:
                    add_note(connection, item, "comment",
                             f"Bundle of build {lead}: {'joined' if joined else 'left out'}, {why}")
                # The slot this claim took, kept on the lead for `room` (`SLOT`): an urgent edit later moves no run.
                connection.execute(f"UPDATE item SET fields = json_set(COALESCE(fields, '{{}}'), '$.{SLOT}', ?) "
                                   "WHERE id = ? AND json_valid(COALESCE(fields, '{}'))",
                                   ("beside" if _leads_beside(best) else "bundle", bundle[0]["item"]))
        except _Moved:
            moved = connection.execute(
                f"SELECT build.id, build.item, item.status FROM build JOIN item ON item.id = build.item "
                f"WHERE build.id IN ({marks}) AND NOT ({_RECHECK})", ids).fetchall()
            for row in moved:
                _refuse(connection, row, _held(connection, row["item"])
                        or f"item {row['item']} moved to {row['status']} after the press")
            return None
        return run(connection, ident)


def note_once(connection, item: int, body: str) -> None:
    """`body` as a comment on `item` unless it already carries that exact one: a claim runs every tick."""
    if connection.execute("SELECT 1 FROM note WHERE item = ? AND kind = 'comment' AND body = ? LIMIT 1",
                          (item, body)).fetchone() is None:
        add_note(connection, item, "comment", body)


def queued_fresh(connection, repo: str) -> list[dict]:
    """`repo`'s queued fresh builds (no parent, never run), as `{id, title, priority, fields}` in queue order: the
    rows a claim bundles with a new press, for the Build dialog's plan (pack sd:9484)."""
    return [dict(row) for row in connection.execute(
        "SELECT item.id, item.title, item.priority, item.fields FROM build JOIN item ON item.id = build.item "
        "WHERE build.status = 'queued' AND build.scope = ? AND build.parent IS NULL "
        "AND build.run_count = 0 AND item.repo = ? ORDER BY build.queued_at, build.id",
        (SCOPE, repo))]


def _bundle(connection, rows: list, past=None) -> tuple[list, list[tuple[int, bool, str]]]:
    """The queued rows of one repository a claim takes, best first, and the plan that sized it (`bundle_plan`).

    A bundle that ran before claims alone, its old lead first, so its run
    gets the lead's branch and worktree back (pack sd:6020), with no plan;
    fresh rows bundle with fresh rows only, as many as `bundled` takes. `past`, the P1 item row that leads a
    fresh bundle past a lane hold, limits its rides (`takes_ride`).
    """
    best = rows[0]
    group = best["parent"] or (best["id"] if best["run_count"] else None)
    if group is None:
        # A design whose question reopened since its press waits for the ruling (sd:10096).
        fresh = [row for row in rows if row["parent"] is None and not row["run_count"] and not (
            _rides(connection, row) and design_waits(connection, row["item"]))]
        # A paused design is no ride (`riders`): it stays queued, out of the bundle, until Unpark (sd:11231).
        ride = riders(connection, [row["item"] for row in fresh if _rides(connection, row)])
        fresh = [row for row in fresh if not _rides(connection, row) or row["item"] in ride]
        # A ride takes no slot, so the cap counts code rows only and every ride joins: one cut past the
        # cap lost a later ride its code item waits on (review of sd:10096).
        code = [row for row in fresh if not _rides(connection, row)]
        plan = bundle_plan(connection, [row["item"] for row in code],
                           [row["item"] for row in fresh if _rides(connection, row)])
        taken = {row["id"] for row in code[:sum(joined for _, joined, _ in plan)]}
        rides = {row["item"] for row in fresh if _rides(connection, row)}
        if code and mechanism(connection, code[0]["item"]):
            # A mechanism lead builds alone (sd:11508): only the designs it waits on join it, directly or through
            # other open items, as every dependency reader follows them (`_needed`): a design of its design too.
            rides &= _needed(connection, [code[0]["item"]])
        if past is not None:  # led past a lane hold by the P1 item row `past`: only its own rides (sd:13585)
            joined = [row for row in code if row["id"] in taken]
            rides = {row["item"] for row in fresh if row["item"] in rides
                     and takes_ride(connection, past, joined, row)}
        return [row for row in fresh if row["id"] in taken or row["item"] in rides], plan
    return sorted((row for row in rows if group in (row["id"], row["parent"])),
                  key=lambda row: row["id"] != group), []


def _refuse(connection, row, reason: str) -> None:
    """End one queued build `blocked` with why the claim did not take it; its item stays as it is. A row no longer
    queued, such as one this claim refused already, writes no second note (pack sd:9862)."""
    reason += "; not built"
    if connection.execute("UPDATE build SET status = 'blocked', ended = ?, result = ? "
                          "WHERE id = ? AND status = 'queued'", (clock(), reason, row["id"])).rowcount:
        add_note(connection, row["item"], "comment", f"Build {row['id']} blocked: {reason}")


#: The result `_refuse` writes on a build the hub blocked on another host's quiet dispatcher.
_BEAT_RESULT = "%'s lane runs on %, and %"
#: An item's newest build that stands (a newer one that ended before it ran owns nothing, as `_current` reads:
#: review round 5 of sd:9775), blocked with `_BEAT_RESULT`, no other build owning the item; binds SCOPE,
#: _BEAT_RESULT.
_BEAT_BLOCKED = (f"build.scope = ? AND build.status = 'blocked' AND build.result LIKE ? "
                 f"AND NOT EXISTS (SELECT 1 FROM build newer WHERE newer.item = build.item "
                 f"AND newer.scope = build.scope AND newer.id > build.id "
                 f"AND NOT (newer.status IN {AGAIN} AND newer.run_count = 0)) "
                 f"AND NOT EXISTS (SELECT 1 FROM build other WHERE other.item = build.item "
                 f"AND other.status IN {OWNING})")


def _stranded(connection, row) -> bool:
    """Whether the blocked build `row` keeps a worktree on a host other than the one its lane routes to now: its
    lead's last run's, or a bundle drop's kept lead's ended run's (`_kept_host`), whatever host the block names, so
    no host requeues it (review round 3 of sd:9775), and pickup builds its item fresh rather than wait on it
    (round 4 of sd:9774). A lane moved to the hub counts too: the hub holds no satellite's worktree (pack sd:9964).
    A fresh row, or a lead with no run row and no kept work, ran nowhere: not stranded."""
    lead = _lead(row)
    if lead is None:
        return False
    if connection.execute("SELECT 1 FROM runner_run WHERE build = ?", (lead,)).fetchone() is not None:
        held = _ran_on(connection, lead)
    else:
        lead_row = connection.execute("SELECT id, item, parent FROM build WHERE id = ?", (lead,)).fetchone()
        kept = _kept_host(connection, lead_row) if lead_row is not None else None
        if kept is None:
            return False
        held = lane_of(connection, kept[1])
    return (held != _route(connection, row["lane_host"], lead)
            and not _home(connection, lane_of(connection, row["lane_host"]), lead))


def _recoverable(connection) -> list:
    """The builds blocked on a quiet beat that recovery may queue again once a beat is back, a build that ran first:
    the one reader recovery and pickup's wait share, so pickup never waits on a row recovery leaves (class pass,
    review round 7). Its item `ready` and not parked: a park is the operator's pause, as a cancel of a newer press
    leaves it; not `_stranded`. A member of a bundle that ran only with its lead: alone, the claim would make it a
    lead on a new branch."""
    rows = connection.execute(
        f"SELECT build.id, build.item, build.parent, build.run_count, build.result, "
        f"repo.lane_host FROM build "
        f"JOIN item ON item.id = build.item LEFT JOIN repo ON repo.path = item.repo "
        f"WHERE {_BEAT_BLOCKED} AND item.status = 'ready' "
        f"ORDER BY build.run_count > 0 DESC, build.id DESC", (SCOPE, _BEAT_RESULT)).fetchall()
    # No row here is an item marked design since: the edit refuses one while its build is blocked on a beat
    # (`workflow._work_kind`), so no filter drops a bundle out of recovery and pickup's wait (round 3, build/sd-2922).
    rows = [row for row in rows if not _stranded(connection, row)
            and ((lead := _lead(row)) is None or _in_work_repo(connection, lead, "blocked"))]
    # A bundle that ran queues again whole or not at all: each blocked member the claim takes with its lead, its
    # lead first. A member left out by any filter above (parked, its item owned by another build, not ready) keeps
    # its commits on the lead's branch, so the claim would refuse the lead and replace the beat result, and no
    # later tick could recover it (class pass, review round 23). A member whose item is done leaves, as in `retry`.
    # A member that left after the block (cancelled when its item went to planning) is a stray the claim refuses
    # the lead for, as it reads `_strays` (pack sd:9865).
    ids = {row["id"] for row in rows}
    leads: set[int] = {lead for row in rows if (lead := _lead(row)) is not None}
    whole = {lead for lead in leads
             if lead in ids and all(member["id"] in ids for member in _members(connection, lead, "blocked")
                                    if not _done(reads.items_by_ids(connection, [member["item"]]), member["item"]))
             and ((home := _work_repo(connection, {"id": lead, "parent": None})) is None
                  or not _strays(connection, lead, home, ("blocked",)))}
    return [row for row in rows if (lead := _lead(row)) is None or lead in whole]


def _requeue_beat_blocked(connection, hosts: Collection[str | None]) -> None:
    """Put back to queued each build the hub's claim blocked on another host's quiet dispatcher, once that host's
    beat is fresh and not stuck again (pack sd:8745): a slow-DB stretch blocked them for good before.

    Only the item's newest build, its item still `ready`, no other build
    owning it, and its lane (`_route`) on the host holding its worktree, or
    any host for one that never ran (`_stranded`, pack sd:9964): an item moved on, or a build
    requeued by hand since, stays as it is. A satellite takes its own on its
    first tick back, before its pickup reads, so a hub outage that left its
    beat stale requeues its bundles as they were (sd:9775).
    """
    for row in _recoverable(connection):
        away = _route(connection, row["lane_host"], _lead(row))
        # Not stranded, a retry's lane is on the host it ran on, which holds its worktree: that host owns the block
        # whatever host it names, as one blocked while its lane was away (review round 5 of sd:9775).
        names = away is not None and (_lead(row) is not None
                                      or row["result"].startswith(f"item {row['item']}'s lane runs on {away}, "))
        # This host ticks, so its beat is back: a satellite takes the rows its own quiet beat blocked (sd:9775), not
        # one another satellite ran, whose worktree is there (review of sd:9775); a lane moved to this host takes
        # one that never ran, with no worktree to keep (review round 2).
        if away in hosts and (names or None in hosts or _lead(row) is None):
            why = f"the {HEARTBEAT}@{away} beat is fresh" if names else "its lane runs on this host now"
        elif (away is None or None not in hosts or not names
              or dispatcher_gone(connection, away) or dispatcher_stuck(connection, away)):
            continue
        else:
            why = f"the {HEARTBEAT}@{away} beat is fresh"
        # The rows were read before any write: two blocked builds of one item that never ran both pass the read,
        # so the write itself queues one per item, a build that ran first (review round 6 of sd:9775).
        if connection.execute(f"UPDATE build SET status = 'queued', ended = NULL, result = NULL "
                              f"WHERE id = ? AND status = 'blocked' AND NOT EXISTS (SELECT 1 FROM build other "
                              f"WHERE other.item = ? AND other.status IN {OWNING})",
                              (row["id"], row["item"])).rowcount:
            add_note(connection, row["item"], "comment", f"Build {row['id']} queued again: {why}")


def _refused_repo(connection, row) -> bool:
    """End a queued build whose repository turned ineligible after the press (`_repo_refusal`); True if it did."""
    refused = _repo_refusal(connection.execute(_REPO, (row["item"],)).fetchone(), connection)
    if refused:
        _refuse(connection, row, f"{refused} after the press")
    return refused is not None


def end(connection, ident: str, outcome: str, detail: str, *, question: str | None = None,
        skipped: Collection[int] = ()) -> dict | None:
    """The supervisor ends its own run, its groups confirmed gone; `_settle`'s answer, or None once the run moved.

    One compare-and-set from an open outcome, then `_settle` in the same
    transaction: `cancelled` ends the bundle and moves its items to ready, parked,
    a `LOSSES` outcome retries once at the `RESUME` step, `blocked` blocks
    the bundle with `detail` (held until a reap reads the supervisor gone),
    `RATE_LIMITED` queues it again and holds its host, and `done` releases
    it. `question` adds a question note on each item. `skipped` names
    the members no commit cites while another's does: a block leaves them
    out (`_settle`, sd:11248).
    """
    if outcome not in ("cancelled", "blocked", "done", RATE_LIMITED, *LOSSES):
        raise BuildRefused(f"no supervisor outcome {outcome!r}")
    with transaction(connection):
        if connection.execute("UPDATE runner_run SET outcome = ?, detail = ?, updated_at = ? WHERE id = ? "
                              "AND outcome IS NULL AND released_at IS NULL",
                              (outcome, detail, clock(), ident)).rowcount != 1:
            return None
        row = dict(connection.execute("SELECT * FROM runner_run WHERE id = ?", (ident,)).fetchone())
        if question:
            for member in _members(connection, row["build"], "done" if row["step"] in LANE_STEPS else "running"):
                add_note(connection, member["item"], "question", question)
        if outcome == "done":
            stamp = clock()
            connection.execute("UPDATE runner_run SET released_at = ?, updated_at = ? WHERE id = ?",
                               (stamp, stamp, ident))
            connection.execute("UPDATE runner_lease SET released_at = ? WHERE run = ? AND released_at IS NULL",
                               (stamp, ident))
            _cancel_unwanted(connection, row["build"], ident, stamp)
            return {"run": ident, "outcome": "done", "retry": None, "blocked": None}
        return _settle(connection, row, block=detail if outcome == "blocked" else None, skipped=skipped)


class Probe:
    """The liveness probe: `alive` and `group` are True, False (ESRCH) or None (EPERM, unknown); `started` is `ps -o lstart=`."""

    @staticmethod
    def alive(pid: int) -> bool | None:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except OSError:
            return None
        return True

    @staticmethod
    def group(pgid: int) -> bool | None:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            # macOS answers EPERM for a group of zombies only (sd:6406): one runs nothing, so it is gone.
            return False if _zombies_only(pgid) else None
        except OSError:
            return None
        return True

    @staticmethod
    def started(pid: int) -> str | None:
        try:
            done = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True,
                                  timeout=10, check=False, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            return None
        if done.returncode != 0:
            return None
        return " ".join(done.stdout.split()) or None


def _zombies_only(pgid: int) -> bool:
    """Whether `ps` reads every member of the group as a zombie (none left counts); False when unread."""
    try:
        done = subprocess.run(["ps", "-A", "-o", "pgid=,stat="], capture_output=True, text=True,
                              timeout=10, check=False, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return False
    if done.returncode != 0:
        return False
    rows = [line.split() for line in done.stdout.splitlines()]
    return all(row[1].startswith("Z") for row in rows if len(row) == 2 and row[0] == str(pgid))


def alive(row: dict, *, now: str, probe=Probe) -> bool:
    """Whether a run's supervisor lives: a beat (or, before the first, the claim) under `STALE_SECONDS` old,
    and its pid answering with the process start it recorded.

    A probe that cannot answer is no verdict: the run counts as alive until
    its beat goes stale, which needs no probe.
    """
    if _age(row["heartbeat_at"] or row["created_at"], now) >= STALE_SECONDS:
        return False
    pid = row["supervisor_pid"]
    if pid is None:
        return True
    answer = probe.alive(pid)
    if answer is not True:
        return answer is None
    started = probe.started(pid)
    return started is None or started == row["supervisor_start"]


def same_process(pid: int | None, start: str | None, *, probe=Probe) -> bool:
    """Whether `pid` is the process a run recorded: alive, and started at `start`.

    Anything less is not proof: no pid or start recorded, a pid gone, a start
    that differs (the pid was reused) or one the probe cannot read. Nothing is
    signalled without it.
    """
    if pid is None or not start or probe.alive(pid) is not True:
        return False
    return probe.started(pid) == start


GONE, OURS, UNSURE = "gone", "ours", "unsure"
#: Outcomes of a run that ended unretried while a process may live: it keeps its lease until `_release`.
HELD = ("blocked", "abandoned")
#: Unsure reaps in a row before a run ends blocked.
DOUBTS = 3


def _side(pid: int | None, start: str | None, pgid: int | None, *, probe=Probe) -> str:
    """One process of a run, and its group, as gone, ours or unsure: the one probe `verdict` takes twice.

    - Gone: nothing recorded (no process was spawned), or ESRCH on the group
      with the pid dead or now started at another time.
    - Ours: the pid answers with the start the run recorded, and its group
      is recorded, so a kill can reach every child.
    - Unsure: anything else, such as a pid with no group recorded, a group
      with members while its leader is dead or reused, EPERM, an unread
      start or an unknown probe.
    """
    if pid is None and pgid is None:
        return GONE
    if pid is not None and same_process(pid, start, probe=probe):
        return OURS if pgid is not None else UNSURE
    if pgid is None or probe.group(pgid) is not False:
        return UNSURE
    if pid is None:
        return GONE
    answer = probe.alive(pid)
    if answer is False:
        return GONE
    started = probe.started(pid) if answer is True else None
    return GONE if started is not None and started != start else UNSURE


def verdict(row: dict, *, probe=Probe) -> tuple[str, list[int]]:
    """What a reap may do to an ended run's processes, and the groups to kill: every gone, release or retry asks it.

    The supervisor (`supervisor_pid`, `supervisor_pgid`) and the builder
    (`builder_pgid` and its leader) are each a `_side`; the run is `UNSURE`
    when either is, else `OURS` when either is, else `GONE`. So nothing is
    released or retried until ESRCH answers on both groups, and a paused
    supervisor, or a child of a dead one, cannot run beside a replacement.
    """
    sides = [(_side(row["supervisor_pid"], row["supervisor_start"], row["supervisor_pgid"], probe=probe),
              row["supervisor_pgid"]),
             (_side(row["builder_pgid"], row["builder_start"], row["builder_pgid"], probe=probe), row["builder_pgid"])]
    states = [state for state, _ in sides]
    state = UNSURE if UNSURE in states else OURS if OURS in states else GONE
    return state, [group for side, group in sides if side == OURS] if state == OURS else []


def descendant_groups(pgid: int) -> dict[int, str] | None:
    """The groups that descendants of `pgid`'s members run in now, apart from `pgid`, each with its leader's
    start (`ps lstart`, "" when no leader lives); None when `ps` did not answer.

    `sd gate run` puts an unmanaged run's check in a group of its own, so a kill of the recorded groups alone
    left it running beside the retry (review of pack sd:7868). Read live, every group is one the run's own
    processes started, not a recorded number a reused pid may hold now.
    """
    try:
        listing = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,pgid=,lstart="], capture_output=True, text=True,
                                 timeout=10, check=False, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None
    if listing.returncode != 0:
        return None
    children: dict[int, list[tuple[int, int]]] = {}
    starts: dict[int, str] = {}
    todo: list[int] = []
    for line in listing.stdout.splitlines():
        fields = line.split()
        if len(fields) < 3 or not all(field.isdigit() for field in fields[:3]):
            continue
        pid, parent, group = map(int, fields[:3])
        starts[pid] = " ".join(fields[3:])
        children.setdefault(parent, []).append((pid, group))
        if group == pgid:
            todo.append(pid)
    found: dict[int, str] = {}
    seen = set(todo)
    while todo:
        for pid, group in children.get(todo.pop(), []):
            if pid not in seen:
                seen.add(pid)
                todo.append(pid)
                if group not in (pgid, os.getpgrp()) and group > 1:
                    found[group] = starts.get(group, "")
    return found


def kill_group(pgid: int) -> bool:
    """SIGKILL a builder's process group and each group its members' descendants run in; True once ESRCH
    answers on every one, False while one may live.

    A `ps` that did not answer leaves only the recorded group to signal and
    read: its ESRCH is True, as `end_group` reads it. A failed read blocked
    every reap, of managed builds too, with every group gone (review of
    3072db937).
    """
    if not isinstance(pgid, int) or pgid <= 1 or pgid == os.getpgrp():
        return False
    below = descendant_groups(pgid)
    groups = [pgid, *sorted(below or ())]
    for group in groups:
        try:
            os.killpg(group, signal.SIGKILL)
        except OSError:
            pass  # ESRCH: gone; EPERM may be a group of zombies only: the probe decides
    for _ in range(20):
        if all(Probe.group(group) is False for group in groups):
            return True
        time.sleep(0.1)
    return False


def reap(connection, *, now: str | None = None, probe=Probe, kill=kill_group,
         hosts: Collection[str | None] | None = None) -> list[dict]:
    """End every open build run that fails `alive`; the runs settled, each `{run, outcome, retry}`.

    1. Compare-and-set `outcome` (`interrupted`, or `cancelled` when a cancel
       was asked) where every `REAP_READS` column is the value read; a lost
       race means a writer moved the run (a beat, a registration, `enqueued`,
       a cancel), and the run is left alone this tick.
    2. Take the `verdict`. `OURS`: kill the supervisor's group, then the
       builder's; a group that still has a process after the SIGKILL ends
       the run `blocked`, not retried, unreleased with its lease until
       `_release` finds every group gone. `UNSURE`:
       the run stays ended and unreleased, its lease held, nothing killed;
       the `DOUBTS`th unsure reap in a row ends it blocked, not retried.
    3. `_settle` it in one transaction.

    A held run (`HELD`) goes to `_release` at any step, `enqueued` too. An
    open run at `enqueued` is left alone: it waits on the lane, and no
    supervisor runs until the merge; `checking` and `cleaning` run under a
    fresh supervisor and take the verdict like any step. Nothing is reaped while a restore
    awaits `sd restore resume`: `abandon` ended
    every run the restore found, and a run it did not find is not this
    store's to judge.

    Only the runs of `hosts` (`lane_hosts` when None) are judged: a pid or a
    group of another machine's run means nothing here (pack sd:7933). The
    hub then blocks another host's quiet runs without a probe, their leases kept (`_strand`).
    """
    hosts = lane_hosts(connection) if hosts is None else hosts
    settled = _reap(connection, open_runs, _settle, now=now, probe=probe, kill=kill, hosts=hosts)
    if None in hosts and not restoration_pending(connection):
        settled += _strand(connection, hosts, now=now or clock())
    return settled


def _strand(connection, hosts: Collection[str | None], *, now: str) -> list[dict]:
    """The hub ends another host's open runs blocked once both its dispatcher and the run went quiet (review
    rounds 3 and 4).

    Quiet is `dispatcher_gone` for the run's host and no run beat for
    `STALE_SECONDS`, read by `_lead_age`: that host stamps the beat on its
    own clock, so one too far ahead has no age and is no beat (pack
    sd:7970). A dispatcher beat too far ahead (`_ahead`) is a fast clock,
    not a dead dispatcher: that host's ticks still reap its own runs, so
    the hub leaves them while `_beat_moves` reads new beats recorded; once
    they stop, the runs strand as any quiet host's (pack sd:8001). A missing beat does not prove that host's processes
    stopped, so the run keeps its lease: it ends `blocked` with the reason
    (a pending cancel named in it), unreleased, and no Retry or claim takes
    its items until that host's own reap reads its groups gone and releases
    it. A held run stays held. No pid or group is probed or signalled: they
    are another machine's. A run at a lane step waits on that host's lane.
    """
    settled: list[dict] = []
    for row in open_runs(connection):
        host = run_host(row["owner"])
        if mine(row, hosts) or host is None or row["outcome"] is not None or row["step"] in LANE_STEPS:
            continue
        quiet = _lead_age(row["heartbeat_at"] or row["created_at"], now)
        if quiet is not None and quiet < STALE_SECONDS:
            continue
        gone = dispatcher_gone(connection, host)
        if gone is None:
            continue
        beat = _beat(connection, host)
        other = mismatched_build(beat["body"]) if beat else None
        if other is not None:
            # sd:10934: a host on another build is refused until it follows the pins; its runs pause.
            age = _lead_age(beat["timestamp"], now)
            if age is not None and age < MISMATCH_SECONDS:
                continue
            gone = f"{gone}; its last beat ran sd_db build {other}, not this hub's, over {MISMATCH_SECONDS} s ago"
        if _ahead(connection, host) is not None:
            if _beat_moves(connection, host, now):
                continue  # a beat too far ahead is skew: that host's ticks still reap its own runs
            gone = f"{gone}, and the hub recorded no beat from it for {STALE_SECONDS} s"
        detail = f"{host}'s dispatcher went quiet ({gone}) and the run sent no beat for {STALE_SECONDS} s"
        if row["cancel_requested"]:
            detail = f"{row['cancel_requested']}, but {detail}"
        with transaction(connection):
            if connection.execute(
                    f"UPDATE runner_run SET outcome = 'interrupted', detail = ?, updated_at = ? WHERE id = ? "
                    f"AND {_SAME}", (detail, clock(), row["id"], *(row[name] for name in REAP_READS))).rowcount != 1:
                continue
        result = _settle(connection, {**row, "outcome": "interrupted", "detail": detail},
                         block=f"the hub ended it on {host}: {detail}; it releases once {host} reads its groups gone")
        if result is not None:
            settled.append(result)
    return settled


def _reap(connection, runs, settle, *, now: str | None, probe, kill,
          hosts: Collection[str | None] | None = None) -> list[dict]:
    """`reap` over `runs(connection, hosts)`, each ended run passed to `settle`: a draft run's reap is this one too."""
    now = now or clock()
    settled: list[dict] = []
    if restoration_pending(connection):
        return settled
    for row in runs(connection, lane_hosts(connection) if hosts is None else hosts):
        if row["outcome"] in HELD:
            _release(connection, row, probe=probe)
            continue
        if row["step"] == "enqueued" and row["outcome"] is None:
            continue
        if row["outcome"] is None:
            if alive(row, now=now, probe=probe):
                continue
            outcome = "cancelled" if row["cancel_requested"] else "interrupted"
            detail = (row["cancel_requested"] if outcome == "cancelled"
                      else f"supervisor lost at step {row['step']}: no live beat for {STALE_SECONDS} s")
            with transaction(connection):
                if connection.execute(
                        f"UPDATE runner_run SET outcome = ?, detail = ?, updated_at = ? WHERE id = ? AND {_SAME}",
                        (outcome, detail, clock(), row["id"], *(row[name] for name in REAP_READS))).rowcount != 1:
                    continue
            row = {**row, "outcome": outcome, "detail": detail}
        (state, groups), block = verdict(row, probe=probe), None
        if state == UNSURE:
            doubts = _doubt(connection, row["id"])
            if doubts < DOUBTS:
                continue
            block = (f"{doubts} reaps in a row could not tell whether builder group {row['builder_pgid']} "
                     f"or supervisor {row['supervisor_pid']} still runs; nothing was killed")
        elif state == OURS:
            survivors = [group for group in groups if not kill(group)]
            if survivors:
                block = f"process group {', '.join(map(str, survivors))} still had a process after SIGKILL"
        result = settle(connection, row, block=block)
        if result is not None:
            settled.append(result)
    return settled


def _release(connection, read: dict, *, probe=Probe) -> bool:
    """Release a held run (`blocked` or `abandoned`), and its lease, once `verdict` reads it gone; True if released.

    The probe alone decides: no kill, no retry, no note. Unsure or alive
    leaves the run as it is for the next tick. The write matches the row
    read, as the reap's compare-and-set does.
    """
    if verdict(read, probe=probe)[0] != GONE:
        return False
    with transaction(connection):
        stamp = clock()
        if connection.execute(f"UPDATE runner_run SET released_at = ?, updated_at = ? WHERE id = ? AND {_SAME}",
                              (stamp, stamp, read["id"], *(read[name] for name in REAP_READS))).rowcount != 1:
            return False
        connection.execute("UPDATE runner_lease SET released_at = ? WHERE run = ? AND released_at IS NULL",
                           (stamp, read["id"]))
        _cancel_unwanted(connection, read["build"], read["id"], stamp)
        if read["outcome"] == "blocked":
            _park(connection, read["id"], read["build"], stamp)
        return True


def _doubt(connection, ident: str) -> int:
    """Count one unsure reap on an ended, unreleased run; the count so far (0 when the run moved on)."""
    with transaction(connection):
        connection.execute("UPDATE runner_run SET doubts = COALESCE(doubts, 0) + 1, updated_at = ? "
                           "WHERE id = ? AND released_at IS NULL", (clock(), ident))
        row = connection.execute("SELECT doubts FROM runner_run WHERE id = ? AND released_at IS NULL",
                                 (ident,)).fetchone()
        return 0 if row is None else row["doubts"]


def _settle(connection, read: dict, *, block: str | None = None, skipped: Collection[int] = ()) -> dict | None:
    """Release an ended run and its lease, then retry it, block it, or end it cancelled, in one transaction.

    A retry is a fresh row: `run` + 1, the same worktree and branch, the
    `RESUME` step, the old `review_round` and `session_id`, no outcome; the
    old row's outcome stays set, so a late old supervisor writes nothing. A
    second loss at the same step blocks the bundle. A run with
    `cancel_requested` ends cancelled whatever its outcome: no fresh row,
    and each item back at ready parked, so auto-pickup leaves it (sd:9222).

    `read` is the row the reap decided on; nothing happens unless every
    `REAP_READS` column still holds its value (a cancel since then moves it).

    `block` names processes the reap could not end or could not judge: the
    bundle ends blocked, never retried, whatever the outcome. A member in
    `skipped` that waits on no question goes back to ready instead (`_skip`,
    sd:11248), never the lead, which stays to hold the block.
    """
    ident = read["id"]
    with transaction(connection):
        row = connection.execute(f"SELECT * FROM runner_run WHERE id = ? AND outcome IS NOT NULL AND {_SAME}",
                                 (ident, *(read[name] for name in REAP_READS))).fetchone()
        if row is None:
            return None
        stamp = clock()
        lead = row["build"]
        members = _members(connection, lead, "done" if row["step"] in LANE_STEPS else "running")
        if block is not None:
            # A process may live: the run stays unreleased and keeps its
            # lease, so it still counts in `room`, until `_release` finds
            # every group gone.
            reason = _blocked(row, block)
            connection.execute("UPDATE runner_run SET outcome = 'blocked', detail = ?, updated_at = ? WHERE id = ?",
                               (reason, stamp, ident))
            since = asked_since(connection, lead, row["run"])
            # Never the lead: its row is the bundle's status and its worktree holds the work, so a Retry of a
            # skipped lead left the blocked co-member out (review of sd:11248).
            left = [member for member in members if member["item"] in skipped and member["id"] != lead
                    and not waits_on_operator(connection, member["item"], since)]
            if len(left) < len(members):
                for member in left:
                    _skip(connection, member, ident, row["final"], stamp)
                members = [member for member in members if member not in left]
            _block(connection, members, reason, stamp, followup=not asked(row, reason))
            return {"run": ident, "outcome": "blocked", "retry": None, "blocked": block}
        connection.execute("UPDATE runner_run SET released_at = ?, updated_at = ? WHERE id = ?", (stamp, stamp, ident))
        connection.execute("UPDATE runner_lease SET released_at = ? WHERE run = ? AND released_at IS NULL", (stamp, ident))
        _cancel_unwanted(connection, lead, ident, stamp)
        retry = None
        if row["outcome"] == "cancelled" or row["cancel_requested"]:
            for member in members:
                connection.execute("UPDATE build SET status = 'cancelled', ended = ?, result = ? WHERE id = ?",
                                   (stamp, row["detail"], member["id"]))
                _move(connection, member["item"], "ready", f"build run {ident} {row['detail']}; worktree {row['work_path']} kept")
                # Parked, so auto-pickup does not queue it again on its next tick (sd:9222).
                park(connection, member["item"], ("ready",), stamp, CANCEL_PARKED.format(run=ident))
        elif row["outcome"] == RATE_LIMITED:
            # No loss and no block (pack sd:9907): the account, not the work, stopped it. The bundle queues again
            # as it was, its place kept, and its host claims nothing until the limit resets (`rate_hold`).
            host = run_host(row["owner"]) or this_host()
            until = hold_until(row["final"], stamp)
            set_setting(connection, hold_key(host), until)
            for member in members:
                connection.execute("UPDATE build SET status = 'queued', started = NULL, ended = NULL, "
                                   "result = NULL WHERE id = ?", (member["id"],))
                _move(connection, member["item"], "ready", f"build run {ident} hit the usage limit; queued again")
                add_note(connection, member["item"], "comment",
                         f"Build run {ident} hit the builder account's usage limit at step {row['step']}; "
                         f"build {member['id']} queued again; {host} builds from {until}")
        elif row["outcome"] in LOSSES:
            marks = ", ".join("?" for _ in LOSSES)
            losses = connection.execute(f"SELECT COUNT(*) FROM runner_run WHERE build = ? AND step IS ? "
                                        f"AND outcome IN ({marks})", (lead, row["step"], *LOSSES)).fetchone()[0]
            if not members:
                # Nothing of the bundle runs any more (a hand edit, an old
                # restore): released, and nothing to retry.
                pass
            elif losses <= RETRIES:
                step = row["step"] or "claimed"
                retry = _open_run(connection, lead, repo=row["repo"], owner=row["owner"], step=RESUME.get(step, step),
                                  model=row["model"] or OPUS, work=Path(row["work_path"]), stamp=stamp,
                                  session_id=row["session_id"], review_round=row["review_round"])
                for member in members:
                    add_note(connection, member["item"], "comment",
                             f"Build run {ident} lost at step {row['step']}; retried as run {retry}")
            elif row["step"] == "checking":
                retry = _health_unknown(connection, row, members, stamp)
            elif row["step"] == "cleaning":
                # Merged, and the lane owns the items: nothing is blocked, the worktree just stays.
                connection.execute("UPDATE runner_run SET outcome = 'done', updated_at = ? WHERE id = ?",
                                   (stamp, ident))
                for member in members:
                    add_note(connection, member["item"], "comment",
                             f"Build run {ident} lost at cleaning a second time; worktree {row['work_path']} kept: "
                             f"remove it by hand once it is clean")
                return {"run": ident, "outcome": "done", "retry": None, "blocked": None}
            else:
                reason = (f"build run {ident} lost at step {row['step']} a second time; "
                          f"log {row['log_path'] or 'none'}, worktree {row['work_path']}")
                _block(connection, members, reason, stamp)
                _park(connection, ident, lead, stamp)
        return {"run": ident, "outcome": row["outcome"], "retry": retry, "blocked": block}


def _health_unknown(connection, row, members: list[dict], stamp: str) -> str:
    """A second loss at `checking`: the merge's health is unknown, so auto-pickup goes off first, an item is filed,
    and a fresh row goes on to `cleaning` (design, "Run ownership by step"); the fresh row's id."""
    set_setting(connection, AUTO_PICKUP, None)
    filed = create_item(connection, kind="task", title=f"Build run {row['id']}: health unknown after its merge",
                        repo=row["repo"])
    add_note(connection, filed, "comment",
             f"Build run {row['id']} was lost at checking a second time, so the health check after its merge has no "
             f"answer. Auto-pickup ({AUTO_PICKUP}) is off. Run `repo-sync.sh refresh` and `dashboard.sh health`, "
             f"then turn it on again. Log {row['log_path'] or 'none'}.")
    retry = _open_run(connection, row["build"], repo=row["repo"], owner=row["owner"], step="cleaning",
                      model=row["model"] or OPUS, work=Path(row["work_path"]), stamp=stamp,
                      session_id=row["session_id"], review_round=row["review_round"])
    for member in members:
        add_note(connection, member["item"], "comment",
                 f"Build run {row['id']} lost at checking a second time; auto-pickup is off, item {filed} filed, "
                 f"run {retry} cleans up")
    return retry


def _blocked(row, block: str) -> str:
    """The reason a blocked run `row` records for its `block`."""
    return (f"build run {row['id']} ended at step {row['step']}: {block}; check the group, then requeue or "
            f"cancel; log {row['log_path'] or 'none'}, worktree {row['work_path']}")


def asked(row, reason: str) -> bool:
    """Whether `reason` is, whole, run `row`'s reason for an `ASKED` block, its list `sd:N, sd:N` read from the
    reason itself. The recorded reason alone decides: members and notes move after the run ends (class pass of
    sd:9219), and a reason that only quotes `ASKED`, such as a review finding, is another block."""
    head, tail = _blocked(row, ASKED + "\0").split("\0")
    return re.fullmatch(re.escape(head) + r"sd:\d+(, sd:\d+)*" + re.escape(tail), reason) is not None


def _park(connection, ident: str, lead: int, stamp: str) -> None:
    """Park each item of a blocked run, once the run and its lease are released, as the nightly prune parks an idle
    one (pack sd:6132, sd:6008). A run blocked by its questions (`ASKED`) parks none: its items wait on the
    operator's answers, and a park would hide them (sd:9219). Nor does it park an item whose own pull request
    waits (`_pull_waits`): it is in review, and a park hid it (sd:12225). Only this park skips one: a cancel's or
    a wait's park holds auto-pickup, which must not take the item once its pull request closes (review of
    sd:12225)."""
    row = connection.execute("SELECT * FROM runner_run WHERE id = ?", (ident,)).fetchone()
    if asked(row, row["detail"] or ""):
        return
    for member in _members(connection, lead, "blocked"):
        if _pull_waits(connection, member["item"]):
            continue
        park(connection, member["item"], ("blocked",), stamp, PARKED.format(run=ident))


def abandon(connection, reason: str) -> list[str]:
    """End every unreleased build or draft run `abandoned`, never retried; the ids.

    A restore and a promotion call it in the transaction that blocks the
    builds: the rows came from a store, or a machine, that is no longer
    this one, so nothing may signal or retry them from here. Each keeps its
    lease, as a `blocked` run does, until a reap's `_release` finds its
    groups gone: a supervisor of the old store may still run here.
    """
    with transaction(connection):
        stamp = clock()
        runs = [row["id"] for row in connection.execute(
            "SELECT runner_run.id, runner_run.outcome FROM runner_run JOIN build "
            "ON build.id = runner_run.build WHERE runner_run.released_at IS NULL AND build.scope IN (?, ?) "
            "ORDER BY runner_run.created_at, runner_run.id", (SCOPE, DRAFT)) if row["outcome"] not in HELD]
        for ident in runs:
            connection.execute("UPDATE runner_run SET outcome = 'abandoned', detail = COALESCE(detail, ?), "
                               "updated_at = ? WHERE id = ?", (reason, stamp, ident))
        return runs
