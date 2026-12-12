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

from __future__ import annotations

import os
import re
import signal
import subprocess
import time
from collections.abc import Collection
from datetime import UTC as UTC
from pathlib import Path

from . import paths as paths
from . import reads as reads
from .build_base import _REPO as _REPO
from .build_base import (
    _SAME,
    ASKED,
    AUTO_PICKUP,
    CANCEL_PARKED,
    DRAFT,
    LANE_STEPS,
    LOSSES,
    MISMATCH_SECONDS,
    OPUS,
    PARKED,
    RATE_LIMITED,
    REAP_READS,
    RESUME,
    RETRIES,
    SCOPE,
    STALE_SECONDS,
    BuildRefused,
    _age,
    _ahead,
    _beat,
    _beat_moves,
    _block,
    _cancel_unwanted,
    _lead_age,
    _members,
    _move,
    _open_run,
    _pull_waits,
    asked_since,
    dispatcher_gone,
    lane_hosts,
    mine,
    mismatched_build,
    open_runs,
    park,
    run_host,
)
from .build_base import ACTIVE as ACTIVE
from .build_base import BUDGET_MINUTES as BUDGET_MINUTES
from .build_base import BUNDLE_MAX as BUNDLE_MAX
from .build_base import BUNDLE_MAX_LOW as BUNDLE_MAX_LOW
from .build_base import CANCELLABLE as CANCELLABLE
from .build_base import CONFLICT_REBUILDS as CONFLICT_REBUILDS
from .build_base import DESIGN_KIND as DESIGN_KIND
from .build_base import DRAFT_PULL as DRAFT_PULL
from .build_base import DRAFT_STEPS as DRAFT_STEPS
from .build_base import DROP_HOW as DROP_HOW
from .build_base import DROPPED as DROPPED
from .build_base import FINDING as FINDING
from .build_base import FINDING_MAX as FINDING_MAX
from .build_base import HEALTH as HEALTH
from .build_base import HEARTBEAT as HEARTBEAT
from .build_base import HOLD_MAX_SECONDS as HOLD_MAX_SECONDS
from .build_base import IN_LANE as IN_LANE
from .build_base import LEFT_OUT as LEFT_OUT
from .build_base import MACHINE_CAP as MACHINE_CAP
from .build_base import PAUSED as PAUSED
from .build_base import PICKUP as PICKUP
from .build_base import REBUILD as REBUILD
from .build_base import REPO_CAP as REPO_CAP
from .build_base import RESTORING as RESTORING
from .build_base import REVIEW_CLASS_PASS as REVIEW_CLASS_PASS
from .build_base import REVIEWED as REVIEWED
from .build_base import RISK_DAYS as RISK_DAYS
from .build_base import ROUND_BLOCKERS as ROUND_BLOCKERS
from .build_base import SKIPPED_ALONE as SKIPPED_ALONE
from .build_base import SPLIT as SPLIT
from .build_base import STUCK_TICKS as STUCK_TICKS
from .build_base import UNREAD as UNREAD
from .build_base import WAS as WAS
from .build_base import _free as _free
from .build_base import _hand_back as _hand_back
from .build_base import _held as _held
from .build_base import _inside as _inside
from .build_base import _kept_host as _kept_host
from .build_base import _leave as _leave
from .build_base import _ran_on as _ran_on
from .build_base import _refuse_in_lane as _refuse_in_lane
from .build_base import _repo_refusal as _repo_refusal
from .build_base import _resumes as _resumes
from .build_base import _rides as _rides
from .build_base import _riding as _riding
from .build_base import _route as _route
from .build_base import aboard as aboard
from .build_base import beat as beat
from .build_base import beside as beside
from .build_base import branch as branch
from .build_base import branch_run as branch_run
from .build_base import briefed as briefed
from .build_base import design_left as design_left
from .build_base import design_waits as design_waits
from .build_base import dispatcher_beat as dispatcher_beat
from .build_base import dispatcher_refusal as dispatcher_refusal
from .build_base import dispatcher_why as dispatcher_why
from .build_base import draft_design as draft_design
from .build_base import ended_runs as ended_runs
from .build_base import finished_seconds as finished_seconds
from .build_base import github_repository as github_repository
from .build_base import hand_park as hand_park
from .build_base import held as held
from .build_base import hub_host as hub_host
from .build_base import item_host as item_host
from .build_base import kin as kin
from .build_base import lane_of as lane_of
from .build_base import lane_waits as lane_waits
from .build_base import open_question as open_question
from .build_base import parked_why as parked_why
from .build_base import parks as parks
from .build_base import paused as paused
from .build_base import picked as picked
from .build_base import pull_url as pull_url
from .build_base import register as register
from .build_base import riders as riders
from .build_base import rides as rides
from .build_base import run as run
from .build_base import run_spent as run_spent
from .build_base import stop_step as stop_step
from .build_base import unmanaged as unmanaged
from .build_base import unpark as unpark
from .build_base import waiting_on as waiting_on
from .build_base import waits as waits
from .build_base import worded as worded
from .build_base import work_elsewhere as work_elsewhere
from .build_base import work_kind as work_kind
from .build_base import write as write
from .build_claim import _BEAT_RESULT as _BEAT_RESULT
from .build_claim import LOAD_FACTOR as LOAD_FACTOR
from .build_claim import _bundle as _bundle
from .build_claim import _model as _model
from .build_claim import _refuse as _refuse
from .build_claim import _requeue_beat_blocked as _requeue_beat_blocked
from .build_claim import _slots as _slots
from .build_claim import _stranded as _stranded
from .build_claim import area_rounds as area_rounds
from .build_claim import budget_minutes as budget_minutes
from .build_claim import build_model as build_model
from .build_claim import builder_load as builder_load
from .build_claim import bundle_max as bundle_max
from .build_claim import bundle_max_low as bundle_max_low
from .build_claim import bundle_of as bundle_of
from .build_claim import bundle_plan as bundle_plan
from .build_claim import bundled as bundled
from .build_claim import claim as claim
from .build_claim import eligible as eligible
from .build_claim import health_failed as health_failed
from .build_claim import hold_key, hold_until
from .build_claim import is_paused as is_paused
from .build_claim import load_cap as load_cap
from .build_claim import machine_cap as machine_cap
from .build_claim import mechanism as mechanism
from .build_claim import named_files as named_files
from .build_claim import over_load as over_load
from .build_claim import overload_fallback as overload_fallback
from .build_claim import paused_repos as paused_repos
from .build_claim import pickup as pickup
from .build_claim import pickup_state as pickup_state
from .build_claim import queued_fresh as queued_fresh
from .build_claim import rate_hold as rate_hold
from .build_claim import release_stale_claims as release_stale_claims
from .build_claim import repo_cap as repo_cap
from .build_claim import risk as risk
from .build_claim import room as room
from .build_claim import room_for as room_for
from .build_claim import set_paused as set_paused
from .build_claim import set_pickup as set_pickup
from .build_claim import stop_on_blocks as stop_on_blocks
from .build_claim import unclaimed as unclaimed
from .build_claim import unread as unread
from .build_lane import LANE_PENDING_CAP as LANE_PENDING_CAP
from .build_lane import _last_builds as _last_builds
from .build_lane import _rebuild as _rebuild
from .build_lane import _sent_back as _sent_back
from .build_lane import _skip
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
from .build_lane import lane_holds as lane_holds
from .build_lane import merged as merged
from .build_lane import names_path as names_path
from .build_lane import outside_rebuild as outside_rebuild
from .build_lane import pull_merged as pull_merged
from .build_lane import queue_again as queue_again
from .build_lane import take_over as take_over
from .build_queue import _blocking_run as _blocking_run
from .build_queue import _build_blocked as _build_blocked
from .build_queue import _item as _item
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
from .build_queue import left_mark as left_mark
from .build_queue import left_out as left_out
from .build_queue import note_brief as note_brief
from .build_queue import parked_finding as parked_finding
from .build_queue import queue as queue
from .build_queue import queue_row as queue_row
from .build_queue import queued_members as queued_members
from .build_queue import retry as retry
from .build_queue import retry_state as retry_state
from .build_queue import split as split
from .build_queue import split_held as split_held
from .build_queue import split_left as split_left
from .build_queue import waits_on_operator
from .database import transaction
from .runner import ALONE as ALONE
from .runner import OWNING as OWNING
from .runner import restoration_pending
from .ship import this_host
from .writes import add_note, create_item, set_setting
from .writes import now as clock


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
