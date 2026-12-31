"""Build reap verbs: the liveness probe, the kill, reap and settle, the end of a run, and abandon.

Part of `build`, split by verb (pack sd:11310); it imports the other `build_*` modules and
none imports it.
"""

from __future__ import annotations

import os
import signal
import subprocess
import time
from collections.abc import Collection, Iterable
from pathlib import Path

from .build_asked import bundle_asked, run_cap_question, waits_on_operator
from .build_base import (
    _SAME,
    AUTO_PICKUP,
    CANCEL_PARKED,
    DRAFT,
    LANE_STEPS,
    LOSSES,
    MISMATCH_SECONDS,
    NO_CHANGE,
    OPUS,
    PARKED,
    PICKUP_GUARD,
    RATE_LIMITED,
    REAP_READS,
    RESUME,
    RETRIES,
    SCOPE,
    STALE_SECONDS,
    STOPPED,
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
from .build_claim import hold_key, hold_until
from .build_lane import _skip
from .build_paused import stop_marked
from .database import transaction
from .runner import restoration_pending
from .ship import this_host
from .workflow import change_status
from .writes import (
    add_note,
    create_item,
    set_attributed_setting,
    set_setting,
    transition,
)
from .writes import now as clock


def end(connection, ident: str, outcome: str, detail: str, *, question: str | None = None,
        skipped: Collection[int] = (), empty: Iterable[tuple[int, str]] | None = None) -> dict | None:
    """The supervisor ends its own run, its groups confirmed gone; `_settle`'s answer, or None once the run moved.

    One compare-and-set from an open outcome, then `_settle` in the same
    transaction: `cancelled` ends the bundle and moves its items to ready, parked,
    a `LOSSES` outcome retries once at the `RESUME` step, `blocked` blocks
    the bundle with `detail` (held until a reap reads the supervisor gone),
    `RATE_LIMITED` queues it again and holds its host, and `done` releases
    it. `question` adds a question note on the lead (sd:13852). `skipped` names
    the members no commit cites while another's does: a block leaves them
    out (`_settle`, sd:11248). `empty` ends a run that rightly left no commit `done`: the `(item, reason)` of
    each member that needs no change; every other member waits on its question (`_empty`, sd:16345).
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
            # On the lead alone (sd:13852): the question is the run's, and Retry leaves out each member whose copy
            # still waits, parked, with its commits on the branch, once the lead's copy is answered.
            for member in _members(connection, row["build"], "done" if row["step"] in LANE_STEPS else "running")[:1]:
                add_note(connection, member["item"], "question", question)
        # An empty run is still building, so a cancel may have come since its last beat: `_settle` ends it. The
        # emergency stop's mark ends no builder that finished (sd:16550).
        if outcome == "done" and not (empty is not None and row["cancel_requested"]
                                      and not stop_marked(row["cancel_requested"])):
            stamp = clock()
            if empty is not None:
                _empty(connection, row, dict(empty), stamp)
            connection.execute("UPDATE runner_run SET released_at = ?, updated_at = ? WHERE id = ?",
                               (stamp, stamp, ident))
            connection.execute("UPDATE runner_lease SET released_at = ? WHERE run = ? AND released_at IS NULL",
                               (stamp, ident))
            _cancel_unwanted(connection, row["build"], ident, stamp)
            return {"run": ident, "outcome": "done", "retry": None, "blocked": None}
        return _settle(connection, row, block=detail if outcome == "blocked" else None, skipped=skipped)


def _empty(connection, row: dict, unchanged: dict[int, str], stamp: str) -> None:
    """End each build of run `row`, which rightly left no commit (sd:16345): a member in `unchanged` is done with
    its reason; any other goes back to ready, unparked, where its question holds every fresh build
    (`build_asked.asked`). A close is a delivery's (sd:16448): an open action stays owed, and a recurring task
    opens its next occurrence. An item moved by hand since the claim stays where it was put."""
    for member in _members(connection, row["build"]):
        reason = unchanged.get(member["item"])
        connection.execute("UPDATE build SET status = ?, ended = ?, result = ? WHERE id = ?",
                           ("cancelled" if reason is None else "done", stamp,
                            row["detail"] if reason is None else NO_CHANGE + reason, member["id"]))
        if connection.execute("SELECT status FROM item WHERE id = ?", (member["item"],)).fetchone()[0] != "in_progress":
            continue
        if reason is None:
            transition(connection, member["item"], "ready", who="build",
                       reason=f"build run {row['id']} left no commit; it waits on its question")
        else:
            change_status(connection, member["item"], "done", who="build", followups=(),
                          reason=f"build run {row['id']}: {NO_CHANGE}{reason}")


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
    One the emergency stop marked (`stop_marked`) is queued again, unparked,
    in place of a cancel or a loss, and the claim after Resume goes on where
    it stopped; a block of its own still blocks (sd:16550).

    `read` is the row the reap decided on; nothing happens unless every
    `REAP_READS` column still holds its value (a cancel since then moves it).

    `block` names processes the reap could not end or could not judge: the
    bundle ends blocked, never retried, whatever the outcome. A member in
    `skipped` that waits on no question, its own or the run's on the lead
    (sd:13852), goes back to ready instead (`_skip`, sd:11248), never the lead, which stays to hold the block.
    The run's own round-cap question does not hold it (sd:15286).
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
            # The run's round-cap question rules the delivered work's blockers, none of a skipped member's
            # (sd:15286): it does not hold one with the capped members.
            on = next((member["item"] for member in members if member["id"] == lead), None)
            cap = run_cap_question(connection, on, ident) if on is not None and skipped else None
            left = [member for member in members if member["item"] in skipped and member["id"] != lead
                    and not waits_on_operator(connection, member["item"], since)
                    and not bundle_asked(connection, member["item"], passing=cap)]
            if len(left) < len(members):
                for member in left:
                    _skip(connection, member, ident, row["final"], stamp)
                members = [member for member in members if member not in left]
            _block(connection, members, reason, stamp)
            return {"run": ident, "outcome": "blocked", "retry": None, "blocked": block}
        connection.execute("UPDATE runner_run SET released_at = ?, updated_at = ? WHERE id = ?", (stamp, stamp, ident))
        connection.execute("UPDATE runner_lease SET released_at = ? WHERE run = ? AND released_at IS NULL", (stamp, ident))
        _cancel_unwanted(connection, lead, ident, stamp)
        retry, outcome, stopped = None, row["outcome"], stop_marked(row["cancel_requested"])
        if (outcome == "cancelled" or row["cancel_requested"]) and not stopped:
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
        elif stopped:
            outcome = STOPPED
            connection.execute("UPDATE runner_run SET outcome = ? WHERE id = ?", (outcome, ident))
            for member in members:
                connection.execute("UPDATE build SET status = 'queued', started = NULL, ended = NULL, "
                                   "result = NULL WHERE id = ?", (member["id"],))
                _move(connection, member["item"], "ready", f"build run {ident} {row['cancel_requested']}")
                add_note(connection, member["item"], "comment",
                         f"Build run {ident} was {row['cancel_requested']} at step {row['step']}; build "
                         f"{member['id']} goes on at Resume, on its branch; worktree {row['work_path']} kept")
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
                                  session_id=row["session_id"], review_round=row["review_round"],
                                  builds=_built(connection, row, members))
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
        return {"run": ident, "outcome": outcome, "retry": retry, "blocked": block}


def _built(connection, row, members: list[dict]) -> list[int]:
    """The rows of `members` lost run `row` built, which its retry builds (`_open_run`). Before a lane step a
    member runs only in the run that claimed it; at one, each done row of the bundle reads as a member, and
    only those whose count reached the run rode it: not a done row a Fix left out (sd:14930)."""
    if row["step"] not in LANE_STEPS:
        return [member["id"] for member in members]
    return [member["id"] for member in members if connection.execute(
        "SELECT run_count FROM build WHERE id = ?", (member["id"],)).fetchone()[0] >= row["run"]]


def _health_unknown(connection, row, members: list[dict], stamp: str) -> str:
    """A second loss at `checking`: the merge's health is unknown, so auto-pickup goes off first, an item is filed,
    and a fresh row goes on to `cleaning` (design, "Run ownership by step"); the fresh row's id."""
    set_attributed_setting(connection, AUTO_PICKUP, None, who=PICKUP_GUARD,
                           reason=f"build run {row['id']} lost at checking a second time; its health is unknown")
    filed = create_item(connection, kind="task", title=f"Build run {row['id']}: health unknown after its merge",
                        repo=row["repo"])
    add_note(connection, filed, "comment",
             f"Build run {row['id']} was lost at checking a second time, so the health check after its merge has no "
             f"answer. Auto-pickup ({AUTO_PICKUP}) is off. Run `repo-sync refresh` and `dashboard.sh health`, "
             f"then turn it on again. Log {row['log_path'] or 'none'}.")
    retry = _open_run(connection, row["build"], repo=row["repo"], owner=row["owner"], step="cleaning",
                      model=row["model"] or OPUS, work=Path(row["work_path"]), stamp=stamp,
                      session_id=row["session_id"], review_round=row["review_round"],
                      builds=_built(connection, row, members))
    for member in members:
        add_note(connection, member["item"], "comment",
                 f"Build run {row['id']} lost at checking a second time; auto-pickup is off, item {filed} filed, "
                 f"run {retry} cleans up")
    return retry


def _blocked(row, block: str) -> str:
    """The reason a blocked run `row` records for its `block`."""
    return (f"build run {row['id']} ended at step {row['step']}: {block}; check the group, then requeue or "
            f"cancel; log {row['log_path'] or 'none'}, worktree {row['work_path']}")


def _park(connection, ident: str, lead: int, stamp: str) -> None:
    """Park each item of a blocked run, once the run and its lease are released, as the nightly prune parks an idle
    one (pack sd:6132, sd:6008), but no item whose own pull request
    waits (`_pull_waits`): it is in review, and a park hid it (sd:12225). Only this park skips one: a cancel's or
    a wait's park holds auto-pickup, which must not take the item once its pull request closes (review of
    sd:12225)."""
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
