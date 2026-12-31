"""Lane runner: run the lane, one entry or checkout, hosted lanes, parallel lanes and their children.

Part of `sd_lane`, split by verb (pack sd:11310); it imports lower lane siblings only.
"""

from __future__ import annotations

import dataclasses
import fcntl
import functools
import json
import math
import os
import pathlib
import secrets
import signal
import subprocess
import sys
import time
from typing import Any, Callable, Collection, Iterable

import sd_lib
import sd_ship_workflow
from sd_lane_base import (
    BIN,
    CANCEL_SECONDS,
    GATE_END,
    HEAD_MOVED,
    JOB_SECONDS,
    POST_MERGE_OWED,
    PREPARE_SECONDS,
    PUBLISH_UNKNOWN,
    REASON_CHARS,
    RELEASE_OWED,
    WATCH_MINUTES,
    WATCH_PAUSE,
    Gate,
    LaneError,
    Note,
    Queue,
    Ship,
    Stop,
    hub_database,
    lane_dir,
    lane_root,
    on_hub,
    queue_for,
    read_queue,
    refresh_waiting,
    repository_of,
    run_budget_seconds,
    runnable,
    runner_lock,
    runner_write,
    stamp_now,
    stored,
    this_host,
    update,
)
from sd_lane_git import prepared_rebase, pushed_catch_up
from sd_lane_land import (
    advance,
    claim_entry,
    dead_here,
    finish_entry,
    lane_root_lock,
    owe_post_merge,
    post_merge,
    record_hub_stop,
    refuse_elsewhere,
    release_chain,
    renew,
    resolve_ended,
    settle,
)
from sd_lane_process import default_ship, process
from sd_lane_prune import (
    checkout_for,
    drop_lane_worktree,
    kept_landed,
    put_back,
    requeue,
    settle_checkout,
    train_may_have_landed,
)
from sd_lane_queue import (
    TRAIN_LANDED,
    ask_wait,
    default_note,
    file_flakes,
    note_ended,
    train_marked,
)
from sd_lane_train import (
    SpeculativeGate,
    clock,
    default_gate,
    fetched_tip,
    freeze_of,
    freeze_said,
    held,
    hub_fault_of,
    landed_in_train,
    sent_train_settled,
    settle_mark,
    speculate,
    start_train,
)


def load_stop(environ: dict[str, str]) -> str | None:
    """Why a second lane may not start under this load, or None (`lane_room`, sd:3479).

    The gate's own limit, `sd.gate_load_max` or `SD_GATE_LOAD_MAX`
    (`sd_gate_slots.load_rule`), read against load5 as
    `sd_gate_slots.counted_load` counts it: the CPU's own use while it is
    not busy, averaged over at least a minute (`steady_busy`, sd:9946). Off while the limit is
    0, as the gate queue's rule is. A limit or a load that cannot be read is
    no room: unknown is not low. A lane already running claims under any
    load; its gate waits in the gate queue (pack sd:7412).
    """
    import sd_gate_slots  # noqa: PLC0415 -- stdlib only, and only the runner reads it
    try:
        limit = sd_gate_slots.load_rule(environ, sd_lib.core_setting("gate_load_max", environ)).limit
        if limit <= 0:
            return None
        share = sd_gate_slots.steady_busy(sd_gate_slots.directory(environ), time.time())
        load5 = sd_gate_slots.counted_load(float(os.getloadavg()[1]), share)
    except (ValueError, OSError, sd_lib.ConfigError) as error:
        return f"cannot read the load average ({error}); the next run takes the pending entries"
    if load5 >= limit:
        return f"load5 {load5:.1f} is at or above {limit:g}, the gate's load limit; the next run takes the pending entries"
    return None


def run_lane(root: pathlib.Path, environ: dict[str, str], ship: Ship = default_ship,
             gate: Gate = default_gate, note: Note | None = None, deadline: float | None = None,
             skip: Iterable[pathlib.Path] = ()) -> dict[str, Any]:
    """Drain this repository's queue in order under its runner lock; never wait for the lock.

    It first reclaims dead holders here
    (`settle_checkout`). Up to `DEPTH` speculative gates run (`speculate`);
    after a merge the runner lands the entry (`land`), then waits for the
    next entry's gate, so the next prepare finds its receipt (`settle_gates`). `note` defaults to
    `default_note`, read at the call, so a suite can replace it. Off the lane
    host it refuses before any of that (sd:3003). Each claim reads the host
    in its own transaction (`claim_entry`): after a move it claims nothing and
    says why in `stopped`. After a hub fault it puts the entry back and stops
    the same way (`requeue`, sd:3239). A runner write it cannot land stops
    the run (`Stop`), and the next run settles the entry. With its lock held
    it tries the lane root once: `other_lanes_idle` holds that root while
    the serving tree or the tools checkout moves, and then the runner runs
    nothing (sd:3273). Once `clock` passes `deadline`, by default
    `run_budget_seconds()` from now, it claims no next entry and says so in
    `stopped`; an entry it started still finishes (sd:3287). So does a run
    a refresh waits on (`refresh_waiting`, sd:11207), seen before it waits
    for the next entry's gate and before each train member (sd:13983). After each
    entry it yields to another hosted lane that waits with an older entry
    (`older_waiting`, sd:14064), or that waited through a whole entry
    (sd:15281), seen at the same point, but never to a
    `skip` lane, which the hosted run that started it leaves to its own
    job (sd:14109); a `skip` that names its own lane, by any of its
    worktrees (`lane_checkout`), refuses before its lock. A stopped run
    cancels its speculative gates (`SpeculativeGate.cancel_gate`) rather than wait
    on it, and says how that went in `speculative_gate` (sd:3361). So does a
    run that ends on SIGTERM or an exception; the TERM reaches the gate's group
    as it arrives, before prepare's group ends (sd:5776). A run that
    merged runs `post_merge` once its runner lock is released (sd:3566).
    """
    refuse_elsewhere(root, environ)
    skipped = skipped_lanes(root, skip)  # read before any claim
    queue = queue_for(root, environ)
    own_lock = queue.lock_file
    with runner_lock(queue) as locked:
        if not locked:
            return {"ran": [], "busy": f"another runner holds {own_lock}"}
        try:
            with lane_root_lock(lane_root(environ), fcntl.LOCK_SH | fcntl.LOCK_NB):
                pass
        except BlockingIOError:
            return {"ran": [], "busy": "the tools this lane runs are moving; the next run retries"}
        ran: list[dict[str, Any]] = []
        answer: dict[str, Any] = {"ran": ran, **settle_checkout(root, queue)}
        # each other lane's runnable ids at the last check, as `older_waiting` read them (sd:15281)
        gates, waiting = list[SpeculativeGate](), dict[str, frozenset[str]]()
        deadline = clock() + run_budget_seconds(environ) if deadline is None else deadline

        def term_gate() -> None:
            for held in gates:
                held.signal_gate(signal.SIGTERM)
        with sd_lib.term_ends_group(first=term_gate):
            try:
                while True:
                    entry, token = next_claim(queue, environ, deadline, answer)
                    if entry is None:
                        break
                    row, stopped = run_beside(root, queue, entry, token, environ, ship, note or default_note, deadline,
                                              gate, gates)
                    if row is not None:
                        ran.append(row)
                    if stopped is None:  # before the next gate's wait, which a waiting refresh outwaits too (sd:13983)
                        stopped = refresh_waiting(environ)
                    if stopped is None:  # between entries only: the first claim never yields (sd:14064)
                        stopped = older_waiting(queue, environ, skipped, waiting)
                    if stopped is not None:
                        answer["stopped"] = stopped
                        break
                    settle_gates(gates, entry, row, deadline, queue)
                answer = finish_speculation(gates, answer, deadline)
            except BaseException:  # a SIGTERM among them: no speculative gate outlives the run (sd:5776)
                for held in gates:
                    held.cancel_gate()
                raise
        answer = release_chain(root, queue, environ, answer)
    return post_merge(root, queue, environ, answer)


def lane_checkout(path: pathlib.Path) -> pathlib.Path:
    """The main checkout of `path`'s lane, resolved: a linked worktree shares its lane (`lane_dir`, sd:14109).

    A folder inside a checkout names its lane, as `-C` does: the run's root is
    the top level (`repo_root`). A path outside a repository is its own lane.
    A git that gives no answer raises: the path it kept named no lane, so a
    `--skip` under load matched nothing and the lane ran (sd:14109).
    """
    path = pathlib.Path(path).expanduser().resolve()
    try:
        top = sd_lib.repo_root(path) if path.is_dir() else None
    except sd_lib.GitUnavailable as error:
        raise LaneError(f"git gave no answer for {path}'s lane: {error}") from None
    if top is None:
        return path
    dirs = sd_lib.git_dirs(top)
    if dirs is None:
        raise LaneError(f"git gave no answer for {top}'s lane: git rev-parse --git-dir failed")
    return sd_lib.main_worktree_root(top, dirs).resolve()  # one read: a second could time out (sd:14932)


def is_skipped(checkout: pathlib.Path, skipped: Collection[pathlib.Path]) -> bool:
    """Whether `checkout`'s lane is in `skipped`. A lane git cannot name may be one, so it counts (sd:14109)."""
    if not skipped:
        return False
    try:
        return lane_checkout(checkout) in skipped
    except LaneError:
        return True


def skipped_lanes(root: pathlib.Path, skip: Iterable[pathlib.Path]) -> frozenset[pathlib.Path]:
    """`skip`'s lanes (`lane_checkout`); a run whose own lane is among them refuses: its own job runs it."""
    skipped = frozenset(lane_checkout(path) for path in skip)
    if lane_checkout(root) in skipped:
        raise LaneError(f"--skip names this lane, {root}'s, by a worktree of it: its own `lane run -C` job runs it")
    return skipped


def older_waiting(queue: Queue, environ: dict[str, str], skipped: frozenset[pathlib.Path],
                  waiting: dict[str, frozenset[str]]) -> str | None:
    """Why the runner claims no next entry while another lane waits with an older one, or None (sd:14064).

    A runner claims entry after entry until its queue is empty or its budget
    ends. Two lanes that kept refilling held both gate slots tick after tick,
    so `lane_room` deferred every other lane, and an entry waited over 3 h.
    After each entry the runner reads the other lanes this machine hosts
    (`split_hosted`, as `run_hosted` lists them) in one hub read. A lane
    whose oldest runnable entry was enqueued before this lane's next one
    (`entry_stamp`, the stamp `longest_waiting_first` reads), that is not
    frozen and whose runner lock is free, waits for the room this runner
    holds: the runner claims nothing more and ends, its entries pending,
    and the next tick starts the waiting lane first (`ran_last_tick_last`).
    A lane with a runner drains itself and makes none yield, else two busy
    lanes would yield to each other. A read that fails is unknown, and the
    runner claims on as it did before: no lane is known to wait.

    A lane with older entries never yielded, so it held every slot to its
    budget's end while each tick deferred the other lanes (sd:15281). So
    the runner also yields to such a lane whose runnable entry it saw at
    its last check, `waiting`, which each read replaces: that lane waited
    through a whole entry of this one. Ids, not clocks, tell it.

    Two lanes wait for no room this runner holds, and make none yield
    (sd:14109). A lane in `skipped` (`lane_checkout`) is started by its
    own job, never by the hosted tick (`run_hosted`, which names its
    skips to each runner). A lane with an entry running under a holder
    its next run cannot settle claims nothing: `claim_entry` refuses
    beside it. That is a holder on another machine, or one here whose
    pid lives (`dead_here`).
    """
    imported = sd_lib.import_sd_db()
    if imported.module is None:
        return None
    from sd_db.database import connect  # noqa: PLC0415
    from sd_db.repos import registered  # noqa: PLC0415
    from sd_db.writes import freeze_window  # noqa: PLC0415
    try:
        database = hub_database(environ)
        connection = connect(database, write=False, check_build=True)
        try:
            hosted, _, _ = split_hosted(connection, database, sd_lib.managed_rows(registered(connection)))
        finally:
            connection.close()
    except Exception:  # noqa: BLE001 -- lanes it cannot list make none wait; the runner claims on
        return None
    others: dict[str, tuple[str, Queue]] = {}
    for path, checkout in hosted:
        if is_skipped(checkout, skipped):
            continue
        try:
            other = queue_for(checkout, environ)
        except (LaneError, sd_lib.ConfigError, OSError):
            continue
        if other.repository != queue.repository:
            others.setdefault(other.repository, (path, other))
    if not others:
        return None

    def stamps(connection: Any) -> tuple[str | None, dict[str, tuple[str, frozenset[str]]]]:
        mine = next((entry_stamp(row) for row in stored(connection, queue.repository) if runnable(row)), None)
        host, theirs = this_host(), dict[str, tuple[str, frozenset[str]]]()
        for repository in others:
            rows = stored(connection, repository)
            if freeze_window(connection, repository) is None and not any(
                    row.get("status") == "running" and not dead_here(row, host) for row in rows):
                theirs[repository] = (oldest_stamp(rows), frozenset(
                    str(row["id"]) for row in rows if runnable(row) and row.get("id")))
        return mine, theirs
    try:
        mine, theirs = on_hub(queue, stamps, write=False)
    except LaneError:
        return None
    if mine is None:  # nothing left to claim: `next_claim` ends the run itself
        return None
    seen = dict(waiting)
    waiting.clear()
    waiting.update((repository, ids) for repository, (_, ids) in theirs.items())
    return yielded_to(others, theirs, mine, seen)


def yielded_to(others: dict[str, tuple[str, Queue]], theirs: dict[str, tuple[str, frozenset[str]]],
               mine: str, seen: dict[str, frozenset[str]]) -> str | None:
    """Why the runner yields to the first lane of `theirs`, by its oldest stamp, that waits longer than
    `mine` or kept a runnable entry of `seen`, and whose runner lock is free; None for none (`older_waiting`)."""
    for repository, (stamp, ids) in sorted(theirs.items(), key=lambda pair: pair[1][0]):
        through = sorted(ids & seen.get(repository, frozenset()))
        if stamp >= mine and not through:
            continue
        path, other = others[repository]
        try:
            with runner_lock(other) as free:
                if not free:  # its runner drains it
                    continue
        except OSError:
            continue
        why = (f"waits with an entry enqueued {stamp}, before this lane's next ({mine})" if stamp < mine
               else f"waited with entry {through[0]} through this lane's last entry")
        return f"yielded: {path} {why}; the next run takes the pending entries, the waiting lane first"
    return None


def next_claim(queue: Queue, environ: dict[str, str], deadline: float,
               answer: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
    """The entry `run_lane` claims next and its token, or None, with why the run stops in `answer` when it does."""
    if clock() >= deadline:
        answer["stopped"] = "the run spent its budget; the next run takes the pending entries"
        return None, ""
    try:
        window = freeze_of(queue)
    except LaneError as error:
        answer["stopped"] = str(error)
        return None, ""
    only = window.get("except") if window is not None else None
    if window is not None and only is None:
        answer["stopped"] = freeze_said(queue, window)
        return None, ""
    if waiting := refresh_waiting(environ):
        answer["stopped"] = waiting
        return None, ""
    token = secrets.token_hex(16)
    try:
        # sd:13166: a window that excepts one item claims that item's entry alone; the rest wait in order.
        entry = claim_entry(queue, token, only=only)
        if window is not None and entry is None:
            answer["stopped"] = freeze_said(queue, window)
        return entry, token
    except Stop as error:  # the claim may have landed unseen
        answer["stopped"] = record_hub_stop(queue, token, error)
    except LaneError as error:  # moved, unknown or busy
        answer["stopped"] = str(error)
    return None, token


def settle_gates(gates: list[SpeculativeGate], entry: dict[str, Any], row: dict[str, Any] | None,
                 deadline: float, queue: Queue | None = None) -> None:
    """After `entry` ends: wait for the next claim's gate, and cancel each gate a failed landing fed.

    The next prepare reads the receipt of the gate that predicted `entry`
    last, so the runner waits for it when its entry is the next claim;
    a gate farther ahead runs on beside that claim, as a train's top does
    past a dropped member still first (sd:9899). Should that member fail,
    the top's gate is the landing after all, so it is waited for then.
    An entry that did not merge makes every prediction through it wrong,
    so those gates end and leave `gates`, and the next claim gates their
    entries again (pack sd:7412). Only a queue read that names the
    gate's entry next proves a wait: one that fails waits for no gate,
    so a transient fault cannot spend the run's budget on it. An entry
    that merged outside a gate's chain, other than the gate's own entry,
    lands under that entry where the gate predicted it would not, as a
    dropped train member does, so that gate ends as well. So does a gate
    whose entry the queue now holds ahead of a pending entry it predicted
    to land first: a move put it there, and its receipt binds a tree its
    prepare will not see (note #71950). A wait needs every entry the gate
    predicted merged, in its order; one held, ended or gone ends the gate
    (`gate_stale`, note #72581).
    """
    merged = row is not None and row.get("status") == "merged"
    rows = queue_rows(queue)
    up = next_up(rows)
    for held in list(gates):
        if merged and entry["id"] in held.chain:
            held.landed.append(entry["id"])
        if why := gate_stale(held, entry, merged, rows):
            held.why = why
            if not held.is_alive() or held.cancel_gate():
                gates.remove(held)
        elif held.landed == list(held.chain) and up == held.follower[0]:
            held.join(remaining(deadline, PREPARE_SECONDS))


def gate_stale(held: SpeculativeGate, entry: dict[str, Any], merged: bool,
               rows: list[dict[str, Any]] | None) -> str | None:
    """Why `held` predicts a landing that will not happen once `entry` ended, or None while it still may.

    Each predicted entry must land, in the gate's order, before its
    follower is claimed. One that did not merge, merged out of that
    order, or that `rows` hold neither pending nor running, held, or
    pending behind the follower, cannot (notes #71950, #72581). Nor does
    a follower a train landed (sd:16560). Unread rows (None) prove nothing.
    """
    if merged and entry["id"] not in held.chain and entry["id"] != held.follower[0]:
        return f"sd:{entry['item']} merged outside the landing this gate predicted"
    if not merged and entry["id"] in held.chain:
        return f"sd:{entry['item']} did not merge, so the landing this gate predicted will not happen"
    if held.landed != list(held.chain[:len(held.landed)]):
        return f"sd:{entry['item']} merged out of the order this gate predicted"
    if rows is None:
        return None
    order = [queued["id"] for queued in rows if queued.get("status") == "pending"]
    by_id = {queued["id"]: queued for queued in rows}
    if landed_in_train(own := by_id.get(held.follower[0], {})):
        return f"sd:{own['item']} landed in a train, so this gate has nothing left to prove"
    for wanted in held.chain[len(held.landed):]:
        queued = by_id.get(wanted)
        if queued is None:
            return f"an entry this gate predicted ({wanted}) left the queue, so it cannot land first"
        if queued.get("status") not in ("pending", "running") or queued.get("held"):
            state = "held" if queued.get("held") else queued.get("status")
            return f"sd:{queued['item']} is {state}, so it cannot land before this gate's entry"
        if held.follower[0] in order and wanted in order[order.index(held.follower[0]) + 1:]:
            return f"sd:{queued['item']} now lands after the entry this gate predicted on it"
    return None


#: The next claim when the queue cannot be read.
UNREAD = object()


def next_up(rows: list[dict[str, Any]] | None) -> object:
    """The id of the entry the runner claims next from `rows`, None for none, or `UNREAD` when unread."""
    return UNREAD if rows is None else next((queued["id"] for queued in rows if runnable(queued)), None)


def queue_rows(queue: Queue | None) -> list[dict[str, Any]] | None:
    """The queue's rows in order, or None when there is no queue or it cannot be read."""
    try:
        return read_queue(queue) if queue is not None else None
    except LaneError:
        return None


def finish_speculation(gates: list[SpeculativeGate], answer: dict[str, Any],
                       deadline: float = math.inf) -> dict[str, Any]:
    """`answer` once the speculative gates are done: waited for, or cancelled when the run stopped (sd:3361).

    A stopped run waits on no check, so it frees its runner lock now. Any
    other waits until `deadline` at most, then cancels them too: a gate queued
    behind builders' tickets would hold the lock past the job (pack sd:7412).
    """
    if "stopped" not in answer:
        for held in gates:
            held.join(remaining(deadline, PREPARE_SECONDS))
    alive = [held for held in gates if held.is_alive()]
    if alive:
        ended = all([held.cancel_gate() for held in alive])
        answer["speculative_gate"] = ("cancelled" if ended else
                                      f"still ending {2 * CANCEL_SECONDS}s after SIGKILL; the lock is freed anyway")
    return answer


def remaining(deadline: float, cap: float) -> float:
    """The seconds from `clock` to `deadline`, from 0 to `cap`: NaN, a past deadline or an unknown clock is 0."""
    left = deadline - clock()
    return min(float(cap), left) if left > 0 else 0.0


def run_beside(root: pathlib.Path, queue: Queue, entry: dict[str, Any], token: str, environ: dict[str, str],
               ship: Ship, note: Note, deadline: float, gate: Gate, gates: list[SpeculativeGate]
               ) -> tuple[dict[str, Any] | None, str | None]:
    """`run_entry`, with its train's gate and the next entries' gates started beside it and added to `gates`.

    One gate slot stays free of them until the entry ends, so its own gate finds one (sd:16560).
    """
    import sd_slot_pool  # noqa: PLC0415 -- only the runner reads it
    with sd_slot_pool.entry_runs(environ):
        train = start_train(entry, queue, gate, environ, gates, deadline)
        if train is not None:  # beside the prepare, as a speculative gate (sd:9899)
            gates.append(train)  # held before it starts: a TERM in its start ends it
            train.start()
        for made in speculate(entry, queue, gate, gates, deadline):
            gates.append(made)  # held before it starts: a TERM in its start ends it
            made.start()
        return run_entry(root, queue, entry, token, environ, ship, note, deadline)


def run_entry(root: pathlib.Path, queue: Queue, entry: dict[str, Any], token: str, environ: dict[str, str],
              ship: Ship, note: Note, deadline: float = math.inf) -> tuple[dict[str, Any] | None, str | None]:
    """Find a checkout here (`checkout_for`), then prepare, merge and record one claimed entry.

    Its row for `ran`, and why the run stops, or None. An `origin` that did
    not answer puts the entry back at its place and stops the run. A lane
    worktree the runner made goes once the entry ends, whatever its outcome.
    """
    try:
        entry = sent_train_settled(queue, settle_mark(queue, entry, token, root), token, root)
        found = train_reconciled(entry) or checkout_for(root, queue, entry)
        if found.get("code") == HEAD_MOVED:
            entry, found = followed_rebase(root, queue, entry, token, found)
    except Stop as stop:
        return None, record_hub_stop(queue, token, stop, entry)
    except LaneError as error:
        if error.code == PUBLISH_UNKNOWN:
            return unknown_checkout(queue, entry, token, error)
        found = {"status": "failed", "step": "worktree", "reason": str(error)[:600]}
    tree = found.pop("tree", None)
    ran: tuple[dict[str, Any] | None, str | None] = (None, None)
    try:
        ran = run_checkout(root, queue, entry, token, environ, ship, note, tree, found, deadline)
        return ran
    finally:
        # sd:9923: `sd-ship reconcile` runs in a held merge's worktree. A run that answered no row (a stop, an
        # interrupt) may have merged with its delivery pending, so the worktree stays: the next claim reuses it.
        if tree is not None and found.get("made") and ran[0] is not None and not delivery_owed(ran[0], entry):
            drop_lane_worktree(sd_lib.main_worktree_root(root), tree, found.get("branch_made"), made=True)


def followed_rebase(root: pathlib.Path, queue: Queue, entry: dict[str, Any], token: str,
                    skipped: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """The claimed `entry` moved to the rebase its prepare pushed, and where it runs; else `skipped` (sd:10312).

    A put-back with no answer from the hub, or a reclaim, leaves the row at
    the pre-prepare head while `origin/<branch>` holds prepare's rewrite of
    it. The ship receipt's `rebase_tip` proves that rewrite
    (`prepared_rebase`), so the queued commit need not be fetchable. A read
    that fails raises `PUBLISH_UNKNOWN`: unknown is not a skip.
    """
    branch, expected = str(entry.get("branch") or ""), str(entry["expected_head"])
    tip = fetched_tip(sd_lib.main_worktree_root(root), branch)
    try:
        rewritten = prepared_rebase(queue, branch, entry["item"], expected, tip)
    except Stop:
        raise
    except LaneError as error:
        raise LaneError(str(error), code=PUBLISH_UNKNOWN) from None
    if not rewritten:
        return entry, skipped
    runner_write(queue, lambda entries: held(entries, entry, token).update(expected_head=tip))
    entry["expected_head"] = tip  # the claim's copy too, so a put-back after a failed read keeps the rewrite
    return entry, checkout_for(root, queue, entry)


def delivery_owed(row: dict[str, Any], entry: dict[str, Any]) -> bool:
    """Whether the run's `row` leaves `entry`'s delivery owed, so its lane worktree stays (sd:9923).

    A merge whose delivery is pending, or an entry not merged whose train
    may have landed (`kept_landed`'s rule): only a reconcile ends either.
    """
    if row.get("delivery_pending"):
        return True
    return row.get("status") != "merged" and (train_marked(entry) or train_may_have_landed(row)
                                              or TRAIN_LANDED in row)


def unknown_checkout(queue: Queue, entry: dict[str, Any], token: str,
                     error: LaneError) -> tuple[dict[str, Any] | None, str]:
    """Put `entry` back at its place after a git read with no answer, and stop the run: unknown is not a skip."""
    try:
        put_back(queue, entry, token, entry["expected_head"], checkout_fault={"reason": str(error)[:600],
                                                                              "at": stamp_now()})
    except Stop as stop:
        return None, record_hub_stop(queue, token, stop, entry)
    return {"item": entry["item"], "status": "pending"}, f"sd:{entry['item']}: {error} It is pending again."


def train_reconciled(entry: dict[str, Any]) -> dict[str, Any] | None:
    """The merged fields of a member its train's landing reconciled, or None (sd:10105).

    `land_joined` ran `sd-ship reconcile` for it once GitHub confirmed the
    train, and that answered merged with nothing pending: the train
    delivered it. Its claim then needs no checkout, prepare or merge, and
    GitHub may have deleted its branch at that merge, so `checkout_for`
    would skip it. Any other record, delivery held included, runs as before.
    """
    train = entry.get("train")
    commit = train.get("merge_commit") if isinstance(train, dict) else None
    if not (isinstance(train, dict) and train.get("status") == "landed" and train.get("reconciled") is True
            and isinstance(commit, str) and commit):
        return None
    return {"status": "merged", "step": "merge", "merge_commit": commit,
            "reason": f"merged in train pull request #{train.get('pull')}; reconciled at its landing"[:REASON_CHARS]}


def run_checkout(root: pathlib.Path, queue: Queue, entry: dict[str, Any], token: str, environ: dict[str, str],
                 ship: Ship, note: Note, tree: pathlib.Path | None,
                 found: dict[str, Any], deadline: float = math.inf) -> tuple[dict[str, Any] | None, str | None]:
    """`run_entry` in `tree`, or the skip `found` holds when there is none.

    `stage` follows `advance`, so a raise after the before-merge write names
    merge in the note and the finish record, not the claim's prepare (sd:5968).
    """
    outcome, stage, local = found, {"step": entry.get("step") or "prepare"}, entry

    def advanced(step: str = "merge", members: list[dict[str, Any]] | None = None,
                 train: dict[str, str] | None = None) -> None:
        head = advance(queue, local, token, step, members, train)
        entry["expected_head"] = local["expected_head"] = head  # every later write starts from the fenced head
        stage["step"] = step
    def processed() -> dict[str, Any]:
        """`process`'s outcome; a raise in an entry whose train may have landed is a failure `kept_landed` reads."""
        try:
            return process(local, queue, ship, advanced, functools.partial(renew, queue, local, token), deadline)
        except Stop:
            raise
        except Exception as error:
            unknown = isinstance(error, LaneError) and error.code == PUBLISH_UNKNOWN
            if unknown or not (train_marked(entry) or stage["step"] == "train"):
                raise
            return {"status": "failed", **stage, "reason": f"{type(error).__name__}: {error}"[:600]}
    try:
        if tree is not None:
            built = {"lane_worktree": True, "builder_worktree": entry.get("worktree"),
                     "builder_host": entry.get("enqueued_on")}
            local = {**entry, "worktree": str(tree), **(built if found.get("made") else {})}
            outcome = processed()
            if outcome.get("moved"):
                put_back(queue, entry, token, pushed_catch_up(tree, str(entry.get("branch") or ""),
                                                              entry["expected_head"], queue, entry["item"]),
                         moved_off={"host": this_host(), "at": stamp_now(), "step": "merge"})
                return ({"item": entry["item"], **outcome, "status": "pending"},
                        f"{outcome['moved']} sd:{entry['item']} is pending again at its place, for that host.")
        outcome = kept_landed(entry, stage["step"], outcome)
        met = requeue(queue, local, token, outcome)
        if met is not None:
            return ({"item": entry["item"], **outcome, "status": "pending"},
                    f"sd:{entry['item']} met {met} in {outcome.get('step')}")
        if tree is not None:
            if outcome.get("status") == "merged":  # before the landing, so a kill in it still owes the target
                outcome["post_merge"] = POST_MERGE_OWED
                outcome["release"] = RELEASE_OWED
                owe_post_merge(queue, entry, token, outcome)
            outcome.update(settle(local, outcome, environ, note, queue.lock_file, root))
    except Stop as error:
        return None, record_hub_stop(queue, token, error, entry, tree=tree)
    except LaneError as error:
        if error.code == PUBLISH_UNKNOWN:  # the head check had no answer; prepare has not started
            return unknown_checkout(queue, entry, token, error)
        outcome = {"status": "failed", **stage, "reason": f"{type(error).__name__}: {error}"[:600]}
    except Exception as error:  # a broken entry is marked; the next one still runs
        outcome = {"status": "failed", **stage, "reason": f"{type(error).__name__}: {error}"[:600]}
    # Before the finish write, so a hub stop keeps it.
    noted = note_ended({**entry, **outcome}, root, note, queue=queue)
    if noted:
        outcome["note"] = noted
    resolved = resolve_ended({**entry, **outcome}, queue)
    if resolved:
        outcome["resolved"] = resolved
    try:
        finish_entry(queue, entry, token, outcome)
    except Stop as error:
        return {"item": entry["item"], **outcome, "recorded": False}, record_hub_stop(queue, token, error, entry,
                                                                                    outcome=outcome)
    return {"item": entry["item"], **outcome}, None


def settle_others(others: list[tuple[str, pathlib.Path]], environ: dict[str, str]) -> list[dict[str, Any]]:
    """Reclaim dead holders of each checkout this run does not host (sd:3282)."""
    lanes: list[dict[str, Any]] = []
    for path, checkout in others:
        try:
            queue = queue_for(checkout, environ)
            with runner_lock(queue) as locked:
                settled = settle_checkout(checkout, queue) if locked else {}
        except (LaneError, sd_lib.ConfigError, OSError) as error:
            settled = refusal(error)
        if settled:
            lanes.append({"path": path, "settled": settled})
    return lanes


def run_hosted(environ: dict[str, str], ship: Ship = default_ship, gate: Gate = default_gate,
               note: Note | None = None, start: Start | None = None,
               skip: Iterable[pathlib.Path] = ()) -> dict[str, Any]:
    """`lane run --hosted`: `run_lane` for each repository this machine hosts (sd:3003), side by side (sd:5774).

    The same job runs on every machine. Its lanes are the managed `repo` rows,
    in path order, whose checkout is on this disk and whose lane host is this
    machine. Ownership this machine cannot
    read skips that lane with the reason. A held runner lock skips it too
    (`run_lane` answers `busy`), and a refusal in one lane leaves the next to run.
    Every other checkout here, hosted or not, has its dead holders reclaimed
    under its runner lock (sd:3282). The lanes share
    one run budget, `run_budget_seconds()` from the start (sd:3287), and the
    lane that waited longest runs first (`longest_waiting_first`, sd:3481),
    except that a lane whose runner ended since the last tick goes last (sd:13939).
    `start` starts each lane (`run_parallel`): the CLI passes `child_lane`, a
    runner in its own session that this run does not wait for (sd:13467); by
    default a lane runs here, to its end, before the next starts. While the
    run lasts, a lane whose worker ended and that got new work starts again
    (`new_work`, sd:5809), rather than wait for a later scheduled run. A
    runner an earlier run started counts against the cap (`held_lanes`).
    Once the lanes ended, each hosted lane whose median wait passed 30 min
    files the parallel-lanes question (`ask_wait`, pack sd:6006), and each same-head gate flake files its
    suite as a defect (`file_flakes`, pack sd:6739).
    A build refusal on the repo-table read (`BUILD_FAULTS`) skips the run
    with exit 0: the satellite's follow fixes it, not a retry (sd:6425).
    A `skip` checkout is left to its own job (`lane run -C`), which a
    machine's job still names (pack sd:9668); each runner is told the
    skips, and yields to no such lane (`older_waiting`, sd:14109). A skip
    git cannot name refuses the tick before any lane starts (`lane_checkout`).
    """
    deadline = clock() + run_budget_seconds(environ)
    skipped = {lane_checkout(path) for path in skip}  # a worktree names its lane, as in each runner (sd:14109)
    imported = sd_lib.import_sd_db()
    if imported.module is None:
        raise LaneError(f"lane run --hosted reads the repo table: {imported.problem}")
    from sd_db.database import connect  # noqa: PLC0415
    from sd_db.repos import registered  # noqa: PLC0415

    database = hub_database(environ)
    try:
        connection = connect(database, write=False, check_build=True)
        rows = sd_lib.managed_rows(registered(connection))
    except Exception as error:  # noqa: BLE001 -- no list of lanes is no lane to run
        fault = hub_fault_of(error)
        if fault is not None and sd_ship_workflow.is_hub_fault(fault, sd_ship_workflow.BUILD_FAULTS):
            # a satellite between a hub refresh and its follow: a skipped tick, not a failed job (sd:6425)
            return {"lanes": [], "skipped": f"{error}. Nothing ran; the run after the follow runs the lanes."}
        raise LaneError(f"Cannot read the repositories this machine hosts: {error}. Nothing ran; "
                        "the next run retries.", code="lane_unknown") from None
    try:
        hosted, others, lanes = split_hosted(connection, database, rows)
    finally:
        connection.close()  # a lane runs for hours; each reads its host again on its own connection
    lanes += settle_others(others, environ)
    def inline(checkout: pathlib.Path, budget: float) -> StartedLane:
        return inline_lane(lambda: run_lane(checkout, environ, ship, gate, note, clock() + budget, skipped))
    # A skipped lane is skipped only where it is hosted: elsewhere it is settled as before, and it keeps
    # its wait and flake reports below; its own `lane run -C` job refuses on a machine that does not host it.
    left = skip_rows(hosted, others, skipped)  # one read per lane: a hosted lane with a row does not start
    lanes += left
    order = longest_waiting_first([lane for lane in hosted if lane[0] not in {row["path"] for row in left}], environ)
    lanes += ran_last_tick_last(order, environ)  # before any start: a runner this run starts is never read
    lanes += run_parallel(order, start or inline, deadline, functools.partial(lane_room, environ),
                          functools.partial(new_work, environ), cap=lane_parallel(environ),
                          held=functools.partial(held_lanes, [checkout for _, checkout in order], environ))
    for path, checkout in hosted:  # after the lanes ran: a slow read never holds a lane back (pack sd:6006)
        for asked in (ask_wait(checkout, path, environ), file_flakes(checkout, path, environ)):
            if asked:
                lanes.append(asked)
    return {"lanes": lanes}


def split_hosted(connection: Any, database: Any, rows: Iterable[Any]) -> tuple[
        list[tuple[str, pathlib.Path]], list[tuple[str, pathlib.Path]], list[dict[str, Any]]]:
    """`rows`' checkouts on this disk as `(path, checkout)`: the lanes this machine hosts, the others, and a
    row per lane whose host it cannot read, which goes with the others (`run_hosted`, `older_waiting`)."""
    sd_lib.import_sd_db()  # the caller holds a connection, so this is the library it has
    from sd_db.protection import github_slug  # noqa: PLC0415
    lanes: list[dict[str, Any]] = []
    hosted: list[tuple[str, pathlib.Path]] = []
    others: list[tuple[str, pathlib.Path]] = []
    for row in rows:
        found, checkout = github_slug(row["remote"]), sd_lib.repo_disk(row["path"])
        if found is None or not (checkout / ".git").exists():
            continue
        try:
            (hosted if sd_lib.hosts_lane(connection, database, "/".join(found)) else others).append(
                (row["path"], checkout))
        except Exception as error:  # noqa: BLE001 -- `LaneUnknown` skips this lane; it never runs as the hub's
            lanes.append({"path": row["path"], "skipped": str(error), "code": getattr(error, "code", "lane_unknown")})
            others.append((row["path"], checkout))
    return hosted, others, lanes


def ran_last_tick_last(order: list[tuple[str, pathlib.Path]], environ: dict[str, str]) -> list[dict[str, Any]]:
    """Each lane's earlier runner rows (`earlier_answers`); `order` sorted in place so that a lane whose
    runner ended since the last tick goes after each lane that did not run, the wait order kept within.

    The first lane starts without room, so a lane that kept an old entry led each tick and took the room,
    while another lane, deferred tick after tick, waited 80 min with a hot entry (sd:13939)."""
    rows: list[dict[str, Any]] = []
    answered: set[pathlib.Path] = set()
    for path, checkout in order:
        found = earlier_answers(checkout, environ)
        rows += [{"path": path, **row} for row in found]
        if any("runner" in row for row in found):
            answered.add(checkout)
    order.sort(key=lambda lane: lane[1] in answered)
    return rows


def skip_rows(hosted: list[tuple[str, pathlib.Path]], others: list[tuple[str, pathlib.Path]],
              skipped: set[pathlib.Path]) -> list[dict[str, Any]]:
    """A row per hosted lane `--skip` names, and per `--skip` that names no managed checkout.

    A typo once said nothing, so the lane it meant ran here and in its own job (pack sd:9669).
    A hosted lane git cannot name may be a skipped one: it gets its own row and
    waits for the next tick, and no skip is called unknown beside it (sd:14109).
    """
    if not skipped:
        return []
    rows: list[dict[str, Any]] = []
    known: set[pathlib.Path] = set()
    unread = False
    for path, checkout in hosted + others:
        try:
            lane = lane_checkout(checkout)
        except LaneError as error:
            unread = True
            if (path, checkout) in hosted:
                rows.append({"path": path, "skipped": f"{error}; the next run retries", "code": "lane_unknown"})
            continue
        known.add(lane)
        if lane in skipped and (path, checkout) in hosted:
            rows.append({"path": path, "skipped": "its own job runs this lane (--skip)"})
    return rows + ([] if unread else [{"path": str(path), "skipped": "--skip names no managed checkout",
                                       "code": "skip_unknown"} for path in sorted(skipped - known)])


def held_lanes(checkouts: list[pathlib.Path], environ: dict[str, str],
               running: set[pathlib.Path]) -> set[pathlib.Path]:
    """Each of `checkouts` not in `running` whose runner lock another process holds: a runner an earlier
    hosted run started, which outlives that run (sd:13467). A lane of `running` is not tried, so this
    run never takes the lock its own child is about to take; a lane whose queue cannot be read is left out."""
    held: set[pathlib.Path] = set()
    for checkout in checkouts:
        if checkout in running:
            continue
        try:
            with runner_lock(queue_for(checkout, environ)) as locked:
                if not locked:
                    held.add(checkout)
        except (LaneError, sd_lib.ConfigError, OSError):
            continue
    return held


def new_work(environ: dict[str, str],
             seen: dict[pathlib.Path, frozenset[str]]) -> dict[pathlib.Path, frozenset[str]]:
    """Each lane of `seen` with a runnable entry not in its set and its runner lock free: its runnable ids (sd:5809).

    One hub transaction reads every lane. A lane whose queue cannot be read,
    or whose runner lock another runner holds, is left out: unknown is no
    new work, and that runner drains the lane itself.
    """
    queues: dict[pathlib.Path, Queue] = {}
    for checkout in seen:
        try:
            queues[checkout] = queue_for(checkout, environ)
        except (LaneError, sd_lib.ConfigError, OSError):
            continue
    if not queues:
        return {}

    def runnable_by_lane(connection: Any) -> dict[pathlib.Path, frozenset[str]]:
        return {checkout: frozenset(str(row["id"]) for row in stored(connection, queue.repository) if runnable(row))
                for checkout, queue in queues.items()}
    try:
        ids = on_hub(next(iter(queues.values())), runnable_by_lane, write=False)
    except LaneError:
        return {}
    found: dict[pathlib.Path, frozenset[str]] = {}
    for checkout, runnable_ids in ids.items():
        if not runnable_ids - seen[checkout]:
            continue
        try:
            with runner_lock(queues[checkout]) as locked:
                if locked:
                    found[checkout] = runnable_ids
        except OSError:
            continue
    return found


#: How a hosted run starts one lane: `(checkout, seconds left of the run's budget)` to a started lane (sd:5774).
Start = Callable[[pathlib.Path, float], "StartedLane"]
#: The most lanes one hosted run runs at once when `sd.lane_parallel` is unset (sd:5774, sd:9323: 3 became 5);
#: the gate's free slots and load limit decide below it.
MAX_PARALLEL_LANES = 5
#: How often a hosted run looks again for a finished lane or for room to start the next.
START_POLL_SECONDS = 5.0
#: How often a hosted run reads its idle lanes' queues for new work while a lane runs (sd:5809); one hub read each.
RESCAN_SECONDS = 30.0
#: Lane to its runnable entry ids, to the lanes with new work among them (`new_work`).
Pending = Callable[[dict[pathlib.Path, frozenset[str]]], dict[pathlib.Path, frozenset[str]]]


@dataclasses.dataclass
class StartedLane:
    """A started lane: `answer()` is its row once it ended, else None; `end()` ends it early (sd:5774).

    A `detached` lane runs in its own session: the hosted run neither waits for it nor ends it (sd:13467).
    """

    answer: Callable[[], dict[str, Any] | None]
    end: Callable[[], None] = lambda: None
    process: subprocess.Popen[bytes] | None = None
    detached: bool = False


def inline_lane(run: Callable[[], dict[str, Any]]) -> StartedLane:
    """A lane run here, to its end, when it starts: the hosted run as it was before sd:5774."""
    try:
        row = run()
    except (LaneError, sd_lib.ConfigError, OSError) as error:
        row = refusal(error)
    return StartedLane(lambda: row)


#: A detached runner's answer folder, under its lane folder: the tick that started it reads its answer
#: if the runner ends first, else a later tick does (`earlier_answers`, sd:13467).
RUNNER_ANSWERS = "runners"


def child_lane(checkout: pathlib.Path, budget: float, argv: list[str] | None = None,
               skip: Iterable[pathlib.Path] = ()) -> StartedLane:
    """`sd-ship -C <checkout> lane run --budget <seconds>` as a detached child (sd:5774, sd:13467).

    A child, not a thread: `run_lane` ends its `sd-ship` groups on SIGTERM
    through `sd_lib.term_ends_group`, and only a main thread can install that
    handler. It leads its own session, so it outlives the hosted run and the
    job's end or TERM never reaches it: the run waited for its slowest lane,
    and launchd started no next tick while it lived (sd:13467). The runner
    TERMs itself at `JOB_SECONDS` instead (`term_at_job_limit`). Its answer
    goes to `<pid>-<token>.out` and `.err` in `RUNNER_ANSWERS`, which no
    pipe limit blocks and which outlive this run; it names them `new-` until
    the pid is known, and a later tick reads a `new-` pair once it is older
    than `JOB_SECONDS`. Each `skip` goes on its command line as `--skip`,
    resolved here: the child's `-C` would read a relative one from its
    own checkout (sd:14109).
    """
    folder = lane_dir(checkout, dict(os.environ)) / RUNNER_ANSWERS
    folder.mkdir(parents=True, exist_ok=True)
    token = secrets.token_hex(4)
    started = [folder / f"new-{token}.out", folder / f"new-{token}.err"]
    argv = argv or [sys.executable, str(BIN / "sd-ship"), "-C", str(checkout), "lane", "run",
                    "--budget", str(max(0, int(budget))),
                    *(word for path in skip for word in ("--skip", str(pathlib.Path(path).expanduser().resolve())))]
    with open(started[0], "w", encoding="utf-8") as out, open(started[1], "w", encoding="utf-8") as err:
        process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=out, stderr=err, env=dict(os.environ),
                                   start_new_session=True)
    named = [folder / f"{process.pid}-{token}{path.suffix}" for path in started]
    for before, after in zip(started, named, strict=True):  # `.out` first: `paired_err` reads a half-renamed pair
        before.rename(after)
    return StartedLane(functools.partial(child_answer, process, *named), process=process, detached=True)


def child_answer(process: subprocess.Popen[bytes], out: pathlib.Path, err: pathlib.Path) -> dict[str, Any] | None:
    """A lane child's row once it exited, else None; its answer files go once its tick printed it."""
    code = process.poll()
    if code is None:
        return None
    return taken_answer(out, err, code)


#: A row's answer files, which `publish_hosted` removes once it printed the row.
TAKEN = "_taken"


def taken_answer(out: pathlib.Path, err: pathlib.Path, code: int | None) -> dict[str, Any]:
    """A runner's row from its answer files: an exit without a JSON answer is an error row. `code` is
    None for a runner a later tick reads, whose exit no one saw. The files stay until the tick printed
    the row (`TAKEN`), so a tick that fails first leaves them to the next."""
    try:
        said = out.read_text(encoding="utf-8", errors="replace")
        errors = err.read_text(encoding="utf-8", errors="replace") if err.exists() else ""
    except OSError as error:
        return {"error": f"cannot read the lane runner's answer {out.name}: {error}"}
    try:
        answer = json.loads(said)
    except ValueError:
        answer = None
    if not isinstance(answer, dict) or code not in (0, 3, None):
        exited = "ended" if code is None else f"exited {code}"
        answer = {"error": f"the lane child {exited} without an answer: {(errors or said).strip()[-600:]}"}
    answer.pop("ok", None)
    return {**answer, TAKEN: [out, err]}


def publish_hosted(result: dict[str, Any]) -> int:
    """Print a hosted tick's answer, then remove the runner answer files it read (sd:13467).

    Removed on read, a tick that failed after the read lost the report."""
    taken = [path for row in result.get("lanes", []) for path in row.pop(TAKEN, [])]
    code = succeed(result)
    sys.stdout.flush()  # a report still buffered is not yet printed: a failed flush keeps the files
    for path in taken:
        path.unlink(missing_ok=True)
    return code


def earlier_answers(checkout: pathlib.Path, environ: dict[str, str]) -> list[dict[str, Any]]:
    """The rows of this lane's detached runners that ended after the tick that started them (sd:13467).

    A runner whose pid still lives is left; a `new-` pair, whose pid its tick
    never wrote, waits `JOB_SECONDS`, past which no runner still writes it.
    Each pair read goes once its tick printed the row (`publish_hosted`), so a
    row is reported once.
    """
    try:
        folder = lane_dir(checkout, environ) / RUNNER_ANSWERS
        outs = sorted(folder.glob("*.out")) if folder.is_dir() else []
    except (sd_lib.ConfigError, OSError) as error:
        return [{"error": f"cannot read the lane's runner answers: {error}"}]
    rows: list[dict[str, Any]] = []
    for out in outs:
        prefix = out.stem.split("-", 1)[0]
        if prefix.isdigit():
            if pid_alive(int(prefix)):
                continue
            runner: int | None = int(prefix)
        elif prefix == "new":
            try:
                if time.time() - out.stat().st_mtime < JOB_SECONDS:
                    continue
            except OSError:
                continue
            runner = None
        else:
            continue
        rows.append({"runner": runner, **taken_answer(out, paired_err(out), None)})
    return rows


def paired_err(out: pathlib.Path) -> pathlib.Path:
    """`out`'s `.err` by its token: a tick stopped between `child_lane`'s two renames left
    `<pid>-<token>.out` beside `new-<token>.err`, whose stderr the name alone never found."""
    same = out.with_suffix(".err")
    half = out.with_name(f"new-{out.stem.split('-', 1)[-1]}.err")
    return half if not same.exists() and half.exists() else same


def pid_alive(pid: int) -> bool:
    """Whether a process `pid` exists; one this user may not signal exists too."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True

def lane_room(environ: dict[str, str]) -> str | None:
    """Why a second lane may not start now, or None: fewer lane gates than slots, and load under the limit.

    Only lane gates count against the slots: a builder's foreground test run
    holds a slot too, and 3-5 builders starved every second lane (sd:9331).
    A gate status, lane gate or load that cannot be read is no room: unknown is not idle.
    """
    loaded = load_stop(environ)
    if loaded is not None:
        return loaded
    import sd_gate_slots  # noqa: PLC0415 -- stdlib only, and only the hosted run reads it
    found = sd_gate_slots.machine_snapshot(environ)
    if isinstance(found, str):
        return f"cannot read the gate slots ({found})"
    lanes = found["lane_gates"]
    unknown = next((gate["reason"] for gate in lanes if gate["state"] == "unknown"), None)
    if unknown is not None:
        return f"cannot read the lane gates ({unknown})"
    if found["slots"] and len(lanes) >= found["slots"]:
        return f"{len(lanes)} lane gates hold or wait for the {found['slots']} slots"
    return None


def lane_parallel(environ: dict[str, str] | None = None) -> int:
    """This machine's `sd.lane_parallel`, lanes one hosted run runs at once, 1 to 8; `MAX_PARALLEL_LANES` when unset.

    A value that does not match, or a config that cannot be read, is the
    default, as `sd.repo_cap` reads (sd:9323): a bad file never stops a run.
    """
    try:
        value = sd_lib.file_setting("lane_parallel", environ)
    except sd_lib.ConfigError:
        return MAX_PARALLEL_LANES
    return int(value) if value else MAX_PARALLEL_LANES


def run_parallel(order: list[tuple[str, pathlib.Path]], start: Start, deadline: float,
                 room: Callable[[], str | None], pending: Pending = lambda seen: {},
                 cap: int = MAX_PARALLEL_LANES,
                 held: Callable[[set[pathlib.Path]], set[pathlib.Path]] = lambda running: set()
                 ) -> list[dict[str, Any]]:
    """Start each lane of `order` in turn, as room allows; each lane run's row, in `order` (sd:5774).

    A lane starts at once while no lane runs, as one after another did, or
    once the run's budget is spent, since it then only settles its checkout
    and claims nothing. Otherwise it waits for `room` and for fewer than
    `cap` running (`lane_parallel`). A lane's refusal is its own row. When this
    run ends early, a TERM among them, every lane still running is stopped.

    A lane `pending` names no runnable entry for starts without `room`
    (sd:11984): it gates nothing, and it held every lane behind it, and
    every rescan, until the slow lane's gate ended.

    Then, inside the budget, every `RESCAN_SECONDS` and once no lane runs,
    `pending` names each idle lane with an entry its last worker did not
    see at its start; such a lane starts again on the same terms (sd:5809).
    The scan runs while a later lane still waits to start, too, and goes
    first: its entry was enqueued after that lane's turn came (sd:11984).
    An entry a worker left pending starts none, so the run ends once a scan
    read after the last lane ended finds no new work.

    A `detached` lane is not waited for: the run ends once every lane started
    and each lane it waits for ended, and a detached lane still running is
    its row `detached` with its pid (sd:13467). `held` names the lanes whose
    runner an earlier run started; each counts against `cap` and as running.
    A lane that does not fit while only such runners run is not waited for:
    its row is `deferred`, and the next tick starts it with a whole budget.
    """
    rows: list[list[dict[str, Any]]] = [[] for _ in order]
    running: dict[int, StartedLane] = {}
    seen: dict[int, frozenset[str]] = {}

    def lane_fits(ids: frozenset[str]) -> bool:
        ours = {order[index][1] for index in running}
        busy = ours | held(ours)
        return len(busy) < cap and (not ids or not busy or clock() >= deadline or room() is None)

    def begin_lane(index: int, ids: frozenset[str]) -> None:
        seen[index] = ids
        running[index] = start(order[index][1], max(0.0, deadline - clock()))

    def start_late_lanes() -> bool:
        found = pending({checkout: seen[index] for index, (_, checkout) in enumerate(order)
                         if index in seen and index not in running})
        started = False
        for index, (_, checkout) in enumerate(order):
            if index in seen and checkout in found and lane_fits(found[checkout]):
                begin_lane(index, found[checkout])
                started = True
        return started

    scanned = -math.inf

    def rescan_due() -> bool:
        nonlocal scanned
        if clock() >= deadline or time.monotonic() - scanned < RESCAN_SECONDS:
            return False
        scanned = time.monotonic()
        return True

    def begin_in_turn(index: int) -> None:
        """Start lane `index` once it fits; the lanes that ended are scanned first while it waits."""
        checkout = order[index][1]
        ids, waited = pending({checkout: frozenset()}).get(checkout, frozenset()), False
        while True:
            collect_ended(running, rows)
            if rescan_due():
                start_late_lanes()
            if lane_fits(ids) and not waited:
                break
            if lane_fits(ids):  # read again after a wait, and fit again: an empty lane may have got an entry
                ids, waited = pending({checkout: frozenset()}).get(checkout, frozenset()), False
                continue
            if all(lane.detached for lane in running.values()):
                # Only runners this run does not wait for hold the room: waiting kept the tick alive for
                # hours and left the lane a spent budget; the next tick starts it (sd:13467).
                rows[index].append({"deferred": "no room beside runners this run does not wait for; the next "
                                                "tick starts it"})
                return
            waited = True
            time.sleep(START_POLL_SECONDS)
        begin_lane(index, ids)
    with sd_lib.term_ends_group():
        try:
            for index in range(len(order)):
                begin_in_turn(index)
            while True:
                collect_ended(running, rows)
                idle, started = all(lane.detached for lane in running.values()), False
                if idle and clock() < deadline:
                    scanned = -math.inf  # once no lane runs, scan at once
                if rescan_due():
                    started = start_late_lanes()
                if idle and not started:  # a scan read every lane after the last one ended
                    break
                time.sleep(START_POLL_SECONDS)
        finally:
            for lane in running.values():
                lane.end()
    for index, lane in running.items():
        rows[index].append({"detached": lane.process.pid if lane.process else None})
    return [{"path": path, **row} for (path, _), runs in zip(order, rows, strict=True) for row in (runs or [{}])]


def collect_ended(running: dict[int, StartedLane], rows: list[list[dict[str, Any]]]) -> None:
    """Move each ended lane's row from `running` onto its lane's rows."""
    for index, lane in list(running.items()):
        row = lane.answer()
        if row is not None:
            rows[index].append(row)
            del running[index]


def longest_waiting_first(hosted: list[tuple[str, pathlib.Path]],
                          environ: dict[str, str]) -> list[tuple[str, pathlib.Path]]:
    """`hosted`, the lane whose oldest runnable entry was enqueued first leading (sd:3481).

    In path order, a lane that kept refilling drained to the run's deadline,
    and a lane after it waited 90 minutes untouched. A lane with nothing to
    run, or whose queue cannot be read, keeps its path order after the rest;
    `run_lane` reads it again and says what it met.
    """
    def oldest(lane: tuple[str, pathlib.Path]) -> str:
        try:
            rows = read_queue(queue_for(lane[1], environ))
        except (LaneError, sd_lib.ConfigError, OSError):
            return "~"  # after every stamp
        return oldest_stamp(rows)
    return sorted(hosted, key=oldest)


def oldest_stamp(rows: list[dict[str, Any]]) -> str:
    """The `enqueued_at` of the oldest runnable entry of `rows`; `~`, after every stamp, for none."""
    return min((entry_stamp(row) for row in rows if runnable(row)), default="~")


def entry_stamp(row: dict[str, Any]) -> str:
    """The stamp `longest_waiting_first` orders lanes by: `enqueued_at`, `~` when it has none."""
    return str(row.get("enqueued_at") or "~")


def gate_ends(root: pathlib.Path, seen: set[str], minutes: int = WATCH_MINUTES) -> list[str]:
    """Each new gate end in a `*.log` under `root` changed in the last `minutes`, once per log state."""
    found, cutoff = [], time.time() - minutes * 60
    for log in sorted(root.rglob("*.log")):
        try:
            stat = log.stat()
            if stat.st_mtime < cutoff:
                continue
            lines = [line for line in log.read_text(encoding="utf-8", errors="replace").splitlines() if GATE_END.search(line)]
        except OSError:
            continue
        key = f"{log}|{stat.st_ino}:{stat.st_size}|{lines[-1] if lines else ''}"
        if lines and key not in seen:
            seen.add(key)
            found.append(f"GATE-END {log.parent.name}/{log.name}: {lines[-1][:140]}")
    return found


def watch_pause() -> None:
    """The wait between two reads of `watch --item`; a suite replaces it."""
    time.sleep(WATCH_PAUSE)


def delivery_settled(root: pathlib.Path, item: int, commit: str, environ: dict[str, str]) -> int:
    """Clear `delivery_pending` on `item`'s rows merged at `commit`, which `sd-ship reconcile` delivered.

    How many rows it cleared. Another merge of the item keeps its own
    pending delivery. A running row has no outcome yet: `commit` joins its
    `delivery_settled` list, and the outcome write drops a pending delivery of
    that same commit (`settled_outcome`), so a reconcile that ran before
    the runner's record is not undone by it. A checkout whose origin names
    no GitHub repository has no lane. A second call writes nothing.
    """
    if not commit or repository_of(root) is None:
        return 0

    def clear(entries: list[dict[str, Any]]) -> int:
        cleared = 0
        for row in entries:
            if row.get("item") != item:
                continue
            if row.get("status") == "running":  # keyed by commit: an older merge's reconcile adds, never replaces
                marks = row.get("delivery_settled") or []
                marks = [marks] if isinstance(marks, str) else marks
                row["delivery_settled"] = marks if commit in marks else [*marks, commit]
            elif row.get("status") == "merged" and row.get("merge_commit") == commit and row.get("delivery_pending"):
                row.pop("delivery_pending")
                row.pop("code", None)
                row["reason"] = "merged; delivered by sd-ship reconcile"
                cleared += 1
        return cleared
    return update(queue_for(root, environ), clear)


def merge_delivered(entry: dict[str, Any] | None) -> bool:
    """Whether `entry` merged with no delivery pending: the one end `watch --item` counts a success (sd:9923)."""
    return entry is not None and entry.get("status") == "merged" and not entry.get("delivery_pending")


def watched_merge(entry: dict[str, Any]) -> str:
    """What `watch --item` says of a merged entry: its commit, and a delivery that is pending (sd:9923)."""
    held = "" if merge_delivered(entry) else f"; {entry.get('reason') or 'delivery pending'}"
    return f"merged at {str(entry.get('merge_commit') or '')[:12]}{held}"


def refusal(error: Exception) -> dict[str, Any]:
    """A lane command's refusal: its text, and its code when it has one."""
    code = {"code": error.code} if isinstance(error, LaneError) and error.code else {}
    return {"error": str(error), **code}


def succeed(result: Any) -> int:
    print(json.dumps({"ok": True, **(result if isinstance(result, dict) else {"result": result})}, indent=2,
                     sort_keys=True))
    return 0
