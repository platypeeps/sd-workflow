"""Lane queue verbs: reclaim, cancel, the lane times and wait question, flakes, retry, move and hold.

Part of `sd_lane`, split by verb (pack sd:11310); it imports lower lane siblings only.
"""

from __future__ import annotations

import calendar
import json
import os
import pathlib
import re
import sqlite3
import subprocess
import sys
import time
from collections.abc import Collection
from typing import Any

import sd_lib
from sd_lane_base import (
    ALREADY_MERGED,
    BIN,
    BLOCKED,
    HANDED_BACK,
    HEAD_MOVED,
    KEY_PREFIX,
    LANE_SESSION,
    NOTED,
    PLACES,
    PUBLISH_UNKNOWN,
    RECLAIMS,
    STALE_CLAIM,
    STALE_HEAD,
    SUPERSEDED,
    TRAIN_SENT,
    TRIPPED,
    LaneError,
    Note,
    Queue,
    _key_range,
    _members,
    add_entry,
    breaker_way_out,
    enqueue_order,
    entry_id,
    hub_database,
    lane_git,
    on_hub,
    queue_for,
    read_queue,
    refuse_live,
    require_published,
    require_sd_db,
    stamp_now,
    stored,
    this_host,
    update,
)
from sd_lane_checks import (
    check_contribution,
    check_item,
    check_revision,
    newest_entry,
    pending_entry,
    refuse_unruled,
    session_field,
    tip_past,
    train_merging_stop,
)
from sd_lane_git import at_head, catch_up_of, caught_up, read_git
from sd_lane_owners import refuse_unowned_manual


def reclaim(row: dict[str, Any], *, released: bool = False) -> dict[str, Any]:
    """Settle a running entry whose holder is dead, or that the operator released; what was done.

    At `step: prepare` it goes back to pending at its place, with `reclaims`
    plus one; prepare saves under revision checks and runs again safely. The
    `RECLAIMS`th reclaim fails it instead. `step: train` is reclaimed the
    same way: the next prepare reconciles a train that landed, and runs the
    entry again when none did (sd:9923). At `step: merge` it fails: a merge
    may have landed. An entry whose train may have landed (`step: train`
    or `train_marked`) is held where it would fail: only a reconcile ends
    it. The holder goes, so its token holds nothing any more.
    """
    holder = row.pop("holder", None) or {}
    pid, step = holder.get("pid"), row.pop("step", None)
    reclaims = int(row.get("reclaims") or 0) + 1
    who = f"the operator released it from {holder.get('host')} pid {pid}" if released else f"runner pid {pid} died"
    for key in ("lease_until", "started_at"):
        row.pop(key, None)
    row.update(last_holder=holder, reclaims=reclaims, **({"released": True} if released else {}))
    if step in ("prepare", "train") and reclaims < RECLAIMS:
        row.update(status="pending")
    elif step == "train" or train_marked(row):  # main may hold its train: held, never failed (class pass of sd:9923)
        why = f"{who} in {step}, reclaim {reclaims}; its train may have landed, so it is held, not failed"
        row.update(status="pending", held=True, held_at=stamp_now(), retryable_fault={
            "step": step, "reason": why, "at": stamp_now(),
            "held": "`sd-ship lane release` runs it again once GitHub shows its pull request merged"})
    elif step in ("prepare", "train"):
        row.update(status="failed", step="runner", finished_at=stamp_now(), reclaimed_by=os.getpid(),
                   reason=f"{who} in {step}, reclaim {reclaims} of {RECLAIMS}; the lane stops retrying it, so "
                          "read its prepare logs before enqueueing it again")
    else:
        row.update(status="failed", step="runner", finished_at=stamp_now(), reclaimed_by=os.getpid(),
                   reason=f"{who} with the entry running; a merge may have landed, so read its logs and pull "
                          "request before enqueueing it again")
    return {"item": row.get("item"), "runner_pid": pid, "step": step, "status": row["status"]}


def check_claim(running: dict[str, Any] | None, item: int, expected: str | None) -> None:
    """Refuse a release of a claim other than `<holder token>:<step>`, the one the caller read; None checks nothing.

    The revision covers the pending entries only, and a token is made per
    claim, so this one catches a step that moved on, a claim that ended, and
    an entry that went back to pending and was claimed again (sd:3330).
    """
    if expected is None:
        return
    token = ((running or {}).get("holder") or {}).get("token")
    now = f"{token}:{(running or {}).get('step')}" if token else None
    if now != expected:
        raise LaneError(f"sd:{item} is not running under claim {expected}; "
                        f"{f'it is at {now}' if now else 'no claim holds it'}; read it again with `sd-ship lane list`",
                        code=STALE_CLAIM)


def refuse_close_holders(entries: list[dict[str, Any]], ended: list[dict[str, Any]], item: int,
                         order: dict[str, int], free: Collection[int]) -> None:
    """Refuse ending `ended`, the failures that name `item` a close, while another item still reads them
    (`ended_entries`): their owner, whose newest entry one is, or an open member they hold."""
    sd_lib.import_sd_db()  # as in `ended_entries`
    from sd_db.reads import lane_carried, stale_lane_ended  # noqa: PLC0415

    for owner in dict.fromkeys(row.get("item") for row in ended):
        if {id(row) for row in stale_lane_ended(entries, owner, order)[:1]} & set(map(id, ended)):
            raise LaneError(f"sd:{owner}'s newest entry is the failure that holds sd:{item}; "
                            f"end it with `sd-ship lane cancel {owner}`")
    for other in dict.fromkeys(one for row in ended for one in lane_carried(row)):
        standing = [row for row in entries if row.get("status") != "cancelled" and other in lane_carried(row)]
        newest = max(standing, key=lambda row: order.get(row["id"], 0))
        if other != item and other not in free and any(newest is row for row in ended):
            raise LaneError(f"these failed entries hold sd:{other}'s work too, and it is open: cancelling them "
                            f"for sd:{item} would release it; park or cancel sd:{other} first")


def ended_entries(entries: list[dict[str, Any]], item: int, order: dict[str, int],
                  free: Collection[int] = ()) -> list[dict[str, Any]]:
    """The failed or skipped entries `lane cancel` of `item` ends: its own (`stale_lane_ended`), else, read the same
    way, the ones that name it a close, which held its work and refused its bundle drop for good (sd:14949). Those
    refuse while their own item's newest entry is that failure: that item's Fix or Retry still reads it. They refuse
    too while they hold another member's work, its newest entry among them, unless it is in `free`, the items done
    or set aside: the cancel would release that work with no word (review of sd:14949). An item with a prepared
    entry of its own ends none of them: `cancel` takes that entry instead (lane prepare of sd:14949)."""
    sd_lib.import_sd_db()  # `update` already required it; the call puts the checkout's `lib/` first
    from sd_db.reads import lane_carried, stale_lane_ended  # noqa: PLC0415

    ended = stale_lane_ended(entries, item, order)
    if ended or stale_prepared(entries, item):  # its own prepared entry is the cancel's, not a bundle's failure
        return ended
    rode = {id(row): row for row in entries if item in lane_carried(row)}
    # Each read as `item`'s own, so the one rule judges them; `ref` maps a copy back to its stored row.
    copies = [{**row, "item": item, "ref": ref} for ref, row in rode.items()]
    ended = [rode[copy["ref"]] for copy in stale_lane_ended(copies, item, order)]
    refuse_close_holders(entries, ended, item, order, free)
    return ended


def cancel(root: pathlib.Path, item: int, environ: dict[str, str], *,
           expected_revision: str | None = None, expected_claim: str | None = None) -> dict[str, Any]:
    """Cancel a pending entry, or release a running one (D3 of sd:3174) by the reclaim rule (`reclaim`).

    A release refuses while the holder is on this machine and its pid is
    alive. A holder on another machine counts as stuck on the operator's word.
    `expected_claim` binds the cancel to the running claim the caller read
    (`check_claim`), in the write's transaction.

    With neither, a prepared entry whose work merged outside the lane is
    cancelled (sd:5743); `merged_by_hand` reads the proof. Without that
    proof, one whose pull request GitHub shows closed unmerged, read
    outside the write and bound to the entry's branch and heads, is
    cancelled too (sd:12634): nothing can land from it. Once GitHub was
    read, entries with proof go and one without, such as the item's live
    entry on another branch, stays prepared (sd:12793). An item whose
    newest entry failed or was skipped has those entries cancelled
    (`reads.stale_lane_ended`, pack sd:5838): its work landed in another item's bundle,
    and Landing showed it for ever. With none of its own, the failed
    entries that name it a close go, unless their own item's newest entry
    is that failure (sd:14949). A parked or cancelled item's prepared
    entry needs no proof (sd:14539): setting the item aside says the work
    waits. Its branch and pull request stay, so `lane retry --manual`
    queues it again.
    """
    if expected_claim is not None and not all(expected_claim.partition(":")[::2]):
        raise LaneError(f"name the claim as <holder token>:<step>, as `sd-ship lane list` prints them, "
                        f"not {expected_claim!r}")
    queue = queue_for(root, environ)
    receipts: list[dict[str, Any]] = []
    order: dict[str, int] = {}
    done: list[bool] = [False]
    aside: list[str] = [""]  # "parked" or "cancelled": the item was set aside (sd:14539)
    closed: dict[str, tuple[str, tuple[str, ...], int, str]] = {}  # entry id -> its branch and heads, the pull, its head
    github_read: list[bool] = [False]
    free: set[int] = set()  # the items done or set aside, of every entry `item` rode in (sd:14949)

    def read_first(connection: Any) -> None:
        import sd_ship_squash  # noqa: PLC0415
        sd_lib.import_sd_db()  # `update` already required it, as in `ended_entries`
        from sd_db.reads import lane_carried  # noqa: PLC0415
        order.update(enqueue_order(connection, queue.repository))
        rode = [one for row in stored(connection, queue.repository) if item in lane_carried(row)
                for one in lane_carried(row) if isinstance(one, int)]
        free.clear()
        free.update(found[0] for found in connection.execute(
            "SELECT id, status, fields FROM item WHERE id IN (SELECT value FROM json_each(?))", (json.dumps(rode),))
            if found[1] == "done" or item_set_aside((found[1], found[2])))
        if stale_prepared(stored(connection, queue.repository), item):
            receipts[:] = [receipt for receipt in sd_ship_squash.merged_receipts(connection, queue.repository)
                           if receipt.get("item") == item and receipt.get("phase") == "merged"]
            found = connection.execute("SELECT status, fields FROM item WHERE id = ?", (item,)).fetchone()
            done[0] = bool(found) and found[0] == "done"
            aside[0] = item_set_aside(found)

    def mark(entries: list[dict[str, Any]]) -> dict[str, Any]:
        check_revision(entries, expected_revision)
        running = next((row for row in entries if row.get("item") == item and row.get("status") == "running"), None)
        check_claim(running, item, expected_claim)
        if running is not None:
            holder = running.get("holder") or {}
            if holder.get("host") == this_host() and runner_alive(holder.get("pid")):
                raise LaneError(f"sd:{item} is running under pid {holder.get('pid')} on this machine; "
                                "it is not stuck, so it is not released", code="holder_alive")
            reclaim(running, released=True)
            return running
        tripped = next((row for row in entries if row.get("item") == item and row.get("status") == TRIPPED), None)
        if tripped is not None:  # the breaker's: its cancel frees the branch and items for a split (pack sd:13602)
            train_merging_stop(entries, tripped)  # it took its item's unsettled train at enqueue, as a pending one
            tripped.update(status="cancelled", finished_at=stamp_now(),
                           reason=f"cancelled by the operator on {this_host()}; it was tripped: "
                                  f"{(tripped.get('breaker') or {}).get('held') or 'by the lane circuit breaker'}")
            return tripped
        ended = ended_entries(entries, item, order, free)
        for row in ended:
            mine = "" if row.get("item") == item else f" for sd:{item}"
            row.update(status="cancelled", finished_at=stamp_now(),
                       reason=f"cancelled by the operator on {this_host()}{mine}; it was {row.get('status')}: "
                              f"{row.get('reason') or 'no reason kept'}")
        if ended:
            return ended[0]
        prepared = stale_prepared(entries, item)
        if prepared:
            proven = prepared_proofs(root, prepared, receipts, closed, order, done=done[0], partial=github_read[0],
                                     aside=aside[0])
            for row, merge in proven:
                row.update(status="cancelled", finished_at=stamp_now(),
                           reason=f"cancelled by the operator on {this_host()}: {merge}")
            return proven[-1][0]
        row = pending_entry(entries, item)
        train_merging_stop(entries, row)
        row.update(status="cancelled", finished_at=stamp_now(), reason=f"cancelled by the operator on {this_host()}")
        return row
    try:
        row = update(queue, mark, read_first)
    except LaneError:
        # GitHub is read outside the write's transaction; `mark` re-checks each entry's branch and head.
        closed.update(closed_unmerged(root, read_queue(queue), item))
        if not closed:
            raise
        github_read[0] = True
        row = update(queue, mark, read_first)
    noted = note_ended(row, root, queue=queue)  # a release at merge fails the entry
    return {**row, "note": noted} if noted else row


def prepared_proofs(root: pathlib.Path, prepared: list[dict[str, Any]], receipts: list[dict[str, Any]],
                    closed: dict[str, tuple[str, tuple[str, ...], int, str]], order: dict[str, int], *,
                    done: bool, partial: bool, aside: str = "") -> list[tuple[dict[str, Any], str]]:
    """Each prepared entry `cancel` may drop, with why: a merged receipt, or its pull request closed unmerged.

    `aside`, the item parked or cancelled, is proof for an entry with neither (sd:14539).

    `closed` is GitHub's answer read outside the write, used only while the
    entry keeps the branch and heads it was read for (sd:12634). An entry
    without proof refuses the cancel, unless `partial`, GitHub having been
    read, and another entry has proof: that one, such as the item's live
    entry on another branch, stays prepared (sd:12793). Only while each
    kept entry is newer, by `order`, than each one cancelled: a cancelled
    newest entry is what retry, Landing and `check_successor` read, which
    would hide the live one and point retry at the closed branch.
    """
    proven: list[tuple[dict[str, Any], str]] = []
    kept: list[dict[str, Any]] = []
    refusal: LaneError | None = None
    for row in prepared:
        try:
            proven.append((row, merged_by_hand(root, row, receipts, done=done)))
        except LaneError as error:
            proof = closed.get(str(row.get("id")))
            if (proof is None or proof[:2] != (str(row.get("branch")), entry_heads(row))) and aside:
                proven.append((row, f"sd:{row.get('item')} is {aside}; its branch stays, so "
                                    "`sd-ship lane retry --manual` queues it again"))
                continue
            if proof is None or proof[:2] != (str(row.get("branch")), entry_heads(row)):
                refusal = refusal or error
                kept.append(row)
                continue
            proven.append((row, f"its pull request #{proof[2]} from {proof[0]} closed unmerged at {proof[3]}"))
    if refusal is not None and (not proven or not partial or
                                max(order.get(str(row.get("id")), 0) for row, _ in proven)
                                >= min(order.get(str(row.get("id")), 0) for row in kept)):
        raise refusal
    return proven


#: A full commit name, as a queue row or GitHub gives one; anything else is never handed to git as a revision.
COMMIT_NAME = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


def entry_heads(row: dict[str, Any]) -> tuple[str, ...]:
    """The commits that are a prepared entry's work: its queued head, and the head prepare published (sd:12634).

    Prepare may rebase the queued head or merge the base into it, and the
    pull request is at what it pushed, which the row keeps as `head`. A
    value that is no full commit name is left out.
    """
    heads = [head for head in (row.get("expected_head"), row.get("head"))
             if isinstance(head, str) and COMMIT_NAME.fullmatch(head)]
    return tuple(dict.fromkeys(heads))


def closed_unmerged(root: pathlib.Path, entries: list[dict[str, Any]],
                    item: int) -> dict[str, tuple[str, tuple[str, ...], int, str]]:
    """`item`'s prepared entries whose own pull request GitHub shows closed unmerged (sd:12634).

    Each answers its entry id with the branch and heads read, the pull
    request and its head; `cancel` matches the branch and heads again in
    its write, and `closed_pull` says what proves it.
    """
    found: dict[str, tuple[str, tuple[str, ...], int, str]] = {}
    for row in stale_prepared(entries, item):
        branch, heads = row.get("branch"), entry_heads(row)
        if isinstance(branch, str) and branch and heads:
            pull = closed_pull(root, branch, heads)
            if pull is not None:
                found[str(row.get("id"))] = (branch, heads, *pull)
    return found


def closed_pull(root: pathlib.Path, branch: str, heads: tuple[str, ...]) -> tuple[int, str] | None:
    """A pull request from `branch` closed unmerged at one of `heads` or at a head that holds one, with its head.

    Only proof answers (review of sd:12634): a closed pull request at a head
    that holds none of the entry's is other work, such as an earlier
    one; a head this clone cannot read proves nothing; and any pull request
    from `branch` open or merged, a read that fails, or an element of
    another shape, its head no full commit name, leaves the entry as it is.
    """
    import sd_ship_remote  # noqa: PLC0415 -- the GitHub client loads only for this read
    try:
        api = sd_ship_remote.GitHub(root, sd_ship_remote.slug(lane_git(root, "config", "--get", "remote.origin.url")
                                                              or ""))
        found = api.api(f"{api.prefix}/pulls?head={api.repository.split('/')[0]}:{branch}&state=all")
    except Exception:  # noqa: BLE001 -- any failure is no answer
        return None

    def pull_shaped(pull: Any) -> bool:
        return isinstance(pull, dict) and isinstance(pull.get("number"), int) \
            and not isinstance(pull["number"], bool) \
            and isinstance(pull.get("head"), dict) and isinstance(pull["head"].get("ref"), str) \
            and isinstance(pull["head"].get("sha"), str) and bool(COMMIT_NAME.fullmatch(pull["head"]["sha"])) \
            and pull.get("state") in ("open", "closed") \
            and "merged_at" in pull and (pull["merged_at"] is None or
                                         (isinstance(pull["merged_at"], str) and bool(pull["merged_at"])))
    if not isinstance(found, list) or not all(pull_shaped(pull) for pull in found):
        return None
    pulls = [pull for pull in found if pull["head"]["ref"] == branch]
    if any(pull["state"] == "open" or pull["merged_at"] for pull in pulls):
        return None
    for pull in pulls:
        sha = pull["head"]["sha"]
        for head in heads:
            try:
                if sha == head or read_git(root, "merge-base", "--is-ancestor", head, sha, ok=(0, 1)).returncode == 0:
                    return int(pull["number"]), sha
            except LaneError:
                continue
    return None


def item_set_aside(found: Any) -> str:
    """ "parked" or "cancelled" for an item row (status, fields) the operator set aside, else "" (sd:14539).

    A cancel is a done item whose completion outcome is cancelled (`progress.cancel`); fields that do not
    read are no cancel.
    """
    if not found:
        return ""
    if found[0] == "parked":
        return "parked"
    try:
        fields = json.loads(found[1]) if found[0] == "done" and isinstance(found[1], str) else None
    except ValueError:
        return ""
    completion = fields.get("completion") if isinstance(fields, dict) else None
    return "cancelled" if isinstance(completion, dict) and completion.get("outcome") == "cancelled" else ""


def stale_prepared(entries: list[dict[str, Any]], item: int) -> list[dict[str, Any]]:
    """`item`'s prepared entries when it has no pending, running or tripped one, which `cancel` takes first."""
    if any(row.get("item") == item and row.get("status") in ("pending", "running", TRIPPED) for row in entries):
        return []
    return [row for row in entries if row.get("item") == item and row.get("status") == "prepared"]


def merged_by_hand(root: pathlib.Path, entry: dict[str, Any], receipts: list[dict[str, Any]], *,
                   done: bool = False) -> str:
    """Why a receipt proves `entry`'s queued head merged, naming its merge commit, or a refusal (sd:5743).

    A prepared entry stopped for want of merge authority; the operator then
    merged it by hand, and the entry read `prepared` for ever. Only a
    `merged` receipt of the entry's item, on any branch, proves the merge: an
    entry imported from the file queue can name another branch than the one
    merged, a dispatch may not have landed, and a later head that does not
    hold the queued one is other work. A receipt that cannot be read proves
    nothing, so it can only refuse; a git read that fails refuses
    `PUBLISH_UNKNOWN`, unless the item is `done`: a head another machine
    queued is often absent here, and a done item's merged receipt is then
    the proof (pack sd:6805). An entry imported from the file queue has
    no receipt to show: that queue kept none, and a satellite's merge
    writes none on the hub; its item being `done`, with no merged
    receipt of the item at all, is the proof (sd:10381).
    """
    item, head = entry.get("item"), str(entry.get("expected_head") or "")
    for receipt in receipts:
        merged = str(receipt.get("head") or "")
        commit = str(receipt.get("merge_commit") or merged)
        try:
            if head and merged and (merged == head or read_git(root, "merge-base", "--is-ancestor", head, merged,
                                                                 ok=(0, 1)).returncode == 0):
                return f"its head merged at {commit}"
        except LaneError as error:
            if not done or error.code != PUBLISH_UNKNOWN:
                raise
            return f"sd:{item} is done; its receipt merged at {commit}, and this clone cannot read {head} or {merged}"
    if done and entry.get("imported_from") and not receipts:  # a receipt read here that excludes the head is other work
        return f"sd:{item} is done; the old file queue kept no ship receipt for {head or 'its head'}"
    raise LaneError(f"sd:{item}'s prepared entry {entry.get('id')} at {head or 'no head'} has no merged ship receipt "
                    "that holds its head; merge it with `sd-ship merge --item`, or queue it again with "
                    "`sd-ship lane retry --manual`")


#: The days the Queue page's wait and gate times read back (pack sd:6006).
TIMES_DAYS = 7
#: A median wait past this files the parallel-lanes question (operator ruling, grill Q27): the 30 min target
#: (pack sd:7412 Q3), read weekly; an hour let a 59 min week pass.
WAIT_QUESTION_SECONDS = 1800
#: The fewest entries, and overlapping ones, the question reads (pack sd:11156): one entry never waits on its own
#: lane, so a slow wait with no other entry running is not one a second lane can shorten.
WAIT_QUESTION_ENTRIES = 5
WAIT_QUESTION_OVERLAPPED = 2


def _instant(stamp: Any) -> float | None:
    """A lane stamp (`...Z`) or a state row's time (`...+00:00`), both UTC, as epoch seconds; else None."""
    try:
        return float(calendar.timegm(time.strptime(str(stamp)[:19], "%Y-%m-%dT%H:%M:%S")))
    except ValueError:
        return None


def _speculated(steps: list[Any]) -> float | None:
    """The seconds the entry's speculative gate ran: 0 when it never ran, None while it runs."""
    began = next((n for n, row in enumerate(steps) if row["speculation"] == "running"), None)
    if began is None:
        return 0.0
    stopped = next((_instant(row["timestamp"]) for row in steps[began + 1:] if row["speculation"] != "running"), None)
    opened = _instant(steps[began]["timestamp"])
    return None if stopped is None or opened is None else stopped - opened


def _entry_time(steps: list[Any], start: float) -> dict[str, Any] | None:
    """One entry's times from its history rows, oldest first; None when it was not claimed since `start`."""
    claim = next((n for n, row in enumerate(steps) if row["status"] == "running"), None)
    if claim is None:
        return None
    claimed, enqueued = _instant(steps[claim]["started"]), _instant(steps[claim]["enqueued"])
    if claimed is None or enqueued is None or claimed < start:
        return None
    prepared = _prepared(steps, claim)
    speculated = _speculated(steps)
    trained = _train_prepared(steps)
    last = steps[-1]
    ended = _instant(last["finished"]) if last["status"] != "running" else None
    gate = None if prepared is None or speculated is None or trained is None else speculated + prepared + trained
    return {"item": last["item"], "title": last["title"] or "", "status": last["status"],
            "wait": claimed - enqueued + _waited_again(steps, claim) - (trained or 0.0),
            "enqueued": enqueued, "claimed": claimed, "gate": gate,
            "total": None if ended is None else ended - enqueued}


def _claims(steps: list[Any]) -> list[int]:
    """The row of each claim: a `running` row whose row before it is not."""
    return [n for n, row in enumerate(steps) if row["status"] == "running"
            and (n == 0 or steps[n - 1]["status"] != "running")]


def _waited_again(steps: list[Any], claim: int) -> float:
    """The seconds the entry sat `pending` after `claim` and before a later claim, as its rows' stamps say (sd:11162).

    A put-back or reclaim returns it to pending, and that wait ends at the
    next claim; a wait no claim has ended yet counts nowhere, never a guess.
    """
    total, last = 0.0, max(_claims(steps))
    for n in range(claim + 1, last):
        began, stopped = _instant(steps[n]["timestamp"]), _instant(steps[n + 1]["timestamp"])
        if steps[n]["status"] == "pending" and began is not None and stopped is not None:
            total += stopped - began
    return total


def _train_prepared(steps: list[Any]) -> float | None:
    """The seconds a train prepared the entry while it was pending, unclaimed (sd:11162); None while one runs.

    `prepared_member` marks the pending row `train_preparing`, then drops
    the mark when the row follows the prepared head, or names that head
    `train_placed` when it cannot. That span is gate, not wait. A mark the
    fence set on a running lead is no member prepare: it starts on a
    running row. A mark no write ended runs to the row that left pending.
    A second train at the same head writes the same mark and drops
    `train_placed`, so that drop starts a prepare too (review of
    build/sd-2441); a mark rewritten unchanged writes no row to read.
    One after the last claim is None: the entry waits again, unsettled.
    """
    total, last = 0.0, max(_claims(steps))
    for n, began, stopped in train_spans(steps):
        if n > last or began is None or stopped is None:
            return None
        total += stopped - began
    return total


def train_spans(steps: list[Any]) -> list[tuple[int, float | None, float | None]]:
    """Each prepare a train ran for the entry while it was pending, as `(row, began, stopped)`, oldest first:
    the row the mark started on and its epoch seconds; `stopped` is None while it runs, and either is None
    when its stamp does not read. `_train_prepared` says which rows start and stop one; the Metrics phases
    read it as prepare too (sd:11164). Rows carry `status`, `timestamp`, `preparing` and `placed`."""
    spans: list[tuple[int, float | None, float | None]] = []
    start: int | None = None
    for n, row in enumerate(steps):
        if start is not None and (not row["preparing"] or row["placed"] or row["status"] != "pending"):
            spans.append((start, _instant(steps[start]["timestamp"]), _instant(row["timestamp"])))
            start = None
        if start is None and row["status"] == "pending" and row["preparing"] and not row["placed"] and \
                (n == 0 or not steps[n - 1]["preparing"] or steps[n - 1]["placed"]):
            start = n
    if start is not None:
        spans.append((start, _instant(steps[start]["timestamp"]), None))
    return spans


def _prepared(steps: list[Any], claim: int) -> float | None:
    """The seconds of every prepare, from each claim to the row that set `step: merge`, the `step: train` row of a
    train that landed it, or the row that ended that claim (`prepare_spans`); None while one runs. A reclaim or put-back returns the entry to pending, and its next claim
    prepares again (pack sd:6281)."""
    total = 0.0
    spans = prepare_spans(steps, claim)
    for began, stopped in spans:
        if began is None or stopped is None:
            return None
        total += stopped - began
    return total if spans else None


def prepare_spans(steps: list[Any], claim: int | None = None) -> list[tuple[float | None, float | None]]:
    """Each claim's prepare as `(began, stopped)` epoch seconds, oldest first, from the entry's history rows (oldest
    first, each with `status`, `step`, `started` and `timestamp`); `stopped` is None while it runs, and either is None
    when its stamp does not read, which ends the list. `claim` is the first claim's row; by default the first
    `running` one. A prepare ends at the row that set `step: merge`, or at a `step: train` row whose train landed the
    entry (`_train_landed`, sd:11164), else at the row that ended the claim. The next
    claim, the first `running` row after the claim ended, prepares again. The Metrics phases read it (sd:11155), as
    `_prepared` does."""
    n = next((k for k, row in enumerate(steps) if row["status"] == "running"), None) if claim is None else claim
    spans: list[tuple[float | None, float | None]] = []
    while n is not None:
        began = _instant(steps[n]["started"]) or _instant(steps[n]["timestamp"])
        end = next((k for k in range(n + 1, len(steps)) if steps[k]["status"] != "running"), None)
        stop = next((k for k in range(n + 1, len(steps) if end is None else end)
                     if steps[k]["step"] == "merge" or _train_landed(steps, k)), end)
        stopped = None if stop is None else _instant(steps[stop]["timestamp"])
        spans.append((began, stopped))
        if began is None or stopped is None or end is None:
            return spans
        n = next((k for k in range(end + 1, len(steps)) if steps[k]["status"] == "running"), None)
    return spans


def _train_landed(steps: list[Any], n: int) -> bool:
    """Whether row `n` set `step: train` on a running claim whose own train landed (sd:11164).

    That claim ended merged with no `step: merge` row after `n`, or went
    back to pending and the next claim merged with neither a `step: merge`
    nor a `step: train` row of its own, or its prepare answered merged
    (`reconciled`, which writes `step: merge` first): it only reconciled
    what landed (review of build/sd-2441). A
    later claim's outcome is not this one's (review of build/sd-2441): a
    train that failed, then a retry that merged, did not land.
    """
    if steps[n]["status"] != "running" or steps[n]["step"] != "train":
        return False
    end = next((k for k in range(n + 1, len(steps)) if steps[k]["status"] != "running"), None)
    if end is None or any(steps[k]["step"] == "merge" for k in range(n + 1, end)):  # it merged alone
        return False
    if steps[end]["status"] == "merged":
        return True
    if steps[end]["status"] != "pending":
        return False
    again = next((k for k in range(end + 1, len(steps)) if steps[k]["status"] == "running"), None)
    if again is None:
        return False
    done = next((k for k in range(again + 1, len(steps)) if steps[k]["status"] != "running"), None)
    return done is not None and steps[done]["status"] == "merged" and (bool(steps[done]["reconciled"]) or not any(
        steps[k]["step"] in ("merge", "train") for k in range(again, done)))


def entry_times(connection: Any, repository: str, *, now: float, days: int = TIMES_DAYS) -> list[dict[str, Any]]:
    """Each entry first claimed in the last `days`: its wait and its gate time, from its history rows (pack sd:6006).

    `wait` runs from `enqueued_at` to the first claim. `gate` is the lane's
    work before the merge: the speculative gate, from the row that set it
    running to the row that ended it, plus the prepare step, from each
    claim to the row that set `step: merge` or ended the claim; a speculative
    gate runs while the entry waits, so the two overlap. `total` runs from
    enqueue to the entry's end. A part that has not ended is None, never a
    guess; an entry never claimed is not listed.
    """
    prefix, start = f"{KEY_PREFIX}{repository}:", now - days * 86400
    rows = connection.execute(
        "SELECT key, timestamp, json_extract(body, '$.status') AS status, json_extract(body, '$.step') AS step, "
        "json_extract(body, '$.item') AS item, json_extract(body, '$.title') AS title, "
        "json_extract(body, '$.enqueued_at') AS enqueued, json_extract(body, '$.started_at') AS started, "
        "json_extract(body, '$.finished_at') AS finished, json_extract(body, '$.speculation.status') AS speculation, "
        "json_extract(body, '$.train_preparing') AS preparing, json_extract(body, '$.train_placed') AS placed, "
        "json_extract(body, '$.reconciled') AS reconciled "
        "FROM state WHERE kind = 'checkpoint' AND key IN (SELECT key FROM state WHERE kind = 'checkpoint' "
        "AND key >= ? AND key < ? AND timestamp >= ?) ORDER BY id",
        (*_key_range(prefix), time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(start)))).fetchall()
    history: dict[str, list[Any]] = {}
    for row in rows:
        history.setdefault(row["key"], []).append(row)
    out = []
    for key, steps in history.items():
        found = _entry_time(steps, start)
        if found is not None:
            out.append({"id": key[len(prefix):], **found})
    return out


def _median(values: list[float]) -> float | None:
    ordered = sorted(values)
    if not ordered:
        return None
    middle = len(ordered) // 2
    return ordered[middle] if len(ordered) % 2 else (ordered[middle - 1] + ordered[middle]) / 2


def lane_times(connection: Any, repository: str, *, now: float, days: int = TIMES_DAYS) -> dict[str, Any]:
    """`entry_times` as the Queue page shows it: each median, the slowest entry, and `over` (pack sd:6006).

    The slowest entry has the longest enqueue-to-end time. `entries` counts
    every entry read; the gate median reads only the entries whose gate
    ended. `overlapped` counts the entries that waited while another
    ran, or ran while another waited. `over` is a median wait past
    `WAIT_QUESTION_SECONDS`.
    """
    times = entry_times(connection, repository, now=now, days=days)
    wait = _median([row["wait"] for row in times])
    overlapped = _overlapped(times, now)
    slowest = max((row for row in times if row["total"] is not None), key=lambda row: row["total"], default=None)
    return {"days": days, "entries": len(times), "overlapped": overlapped, "wait": wait,
            "gate": _median([row["gate"] for row in times if row["gate"] is not None]),
            "slowest": None if slowest is None else {name: slowest[name] for name in ("item", "title", "total")},
            "over": wait is not None and wait > WAIT_QUESTION_SECONDS}


def _overlapped(times: list[dict[str, Any]], now: float) -> int:
    """How many of `times` waited while another ran, or ran while another waited (pack sd:11156).

    An entry runs from its claim to its end, or to `now` while it runs.
    """
    def ran(row: dict[str, Any]) -> tuple[float, float]:
        return row["claimed"], now if row["total"] is None else row["enqueued"] + row["total"]

    found: set[int] = set()
    for n, waiting in enumerate(times):
        for k, running in enumerate(times):
            began, ended = ran(running)
            if n != k and began < waiting["claimed"] and ended > waiting["enqueued"]:
                found.update((n, k))
    return len(found)


def wait_question(connection: Any, repository: str, path: str, *, now: float) -> int | None:
    """File the parallel-lanes question once `repository`'s median wait passes the target (pack sd:6006); its note id.

    The question goes on one item per repository, `task-ref` `lane-wait:<repository>`, opened in `path`'s repo the
    first time. Nothing is filed while one of its questions is open, or within `TIMES_DAYS` of its last question, so
    an answer is not asked again within the week it read. A done item (the operator settled it, or its fix landed)
    stays quiet for `TIMES_DAYS` after it went done, the week that measures the fix, then a miss reopens it: the target
    is read weekly (pack sd:7412 Q3). One with no status change on record stays done: when it closed is unknown.
    It reads only a window of at least `WAIT_QUESTION_ENTRIES` entries,
    `WAIT_QUESTION_OVERLAPPED` of them overlapping: a wait with no other
    entry running is one a second lane cannot shorten (pack sd:11156).
    None when nothing was filed.
    """
    require_sd_db()
    from sd_db import writes  # noqa: PLC0415

    times = lane_times(connection, repository, now=now)
    if (not times["over"] or times["entries"] < WAIT_QUESTION_ENTRIES
            or times["overlapped"] < WAIT_QUESTION_OVERLAPPED):
        return None
    found = connection.execute("SELECT id, status FROM item WHERE source = 'task-ref' AND external_id = ?",
                               (f"lane-wait:{repository}",)).fetchone()
    recent = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now - TIMES_DAYS * 86400))
    if found is not None:
        if connection.execute("SELECT 1 FROM note WHERE item = ? AND kind = 'question' AND (resolved_at IS NULL "
                              "OR timestamp >= ?)", (found["id"], recent)).fetchone():
            return None
        if found["status"] == "done":
            closed = connection.execute("SELECT MAX(timestamp) FROM note WHERE item = ? AND kind = 'status_change'",
                                        (found["id"],)).fetchone()[0]
            if closed is None or closed >= recent:
                return None
            writes.transition(connection, found["id"], "planning", who="sd-lane",
                              reason=f"the median lane wait passed {WAIT_QUESTION_SECONDS // 60} min again")
    item = found["id"] if found is not None else writes.create_item(
        connection, kind="task", title=f"Decide: parallel lanes for {repository}", repo=path, source="task-ref",
        external_id=f"lane-wait:{repository}")
    slowest = times["slowest"] or {}
    return writes.add_note(connection, item, "question", (
        f"The median lane wait in {repository} was {round(times['wait'] / 60)} min over the last {times['days']} days "
        f"({times['entries']} entries; median gate {round((times['gate'] or 0) / 60)} min; slowest sd:"
        f"{slowest.get('item')} at {round((slowest.get('total') or 0) / 60)} min). That is past the "
        f"{WAIT_QUESTION_SECONDS // 60} min target. "
        "Run more than one entry of this lane at a time?\nOption: Plan parallel lanes (Recommended)\nOption: Not now"))


def ask_wait(checkout: pathlib.Path, path: str, environ: dict[str, str]) -> dict[str, Any] | None:
    """`wait_question` for a lane this machine hosts, after its run, in one hub transaction (pack sd:6006).

    A failure is named in the run's answer and stops nothing: the next run asks again.
    """
    try:
        queue = queue_for(checkout, environ)
        note = on_hub(queue, lambda connection: wait_question(connection, queue.repository, path, now=time.time()))
    except (LaneError, sd_lib.ConfigError, OSError, sqlite3.Error) as error:
        return {"path": path, "wait_question": None, "error": str(error)}
    return {"path": path, "wait_question": note} if note else None


#: The suite a gate failure names: `sd-check`'s `failed shard <suite>:` summary (pack sd:6739).
FAILED_SUITE = re.compile(r"\bfailed shard (\S+?):")
#: The suffix `run-tests.py` gives one part of a module it splits by test id: `tests.test_x.part2of3`.
SHARD_PART = re.compile(r"\.part\d+of\d+$")
#: The statuses a gate passed in: the head the gate ran at is proved good.
GATE_PASSED = ("merged", "prepared")


def flake_items(connection: Any, repository: str, path: str, *, now: float, days: int = TIMES_DAYS) -> list[int]:
    """File each same-head gate flake of `repository` as a suite defect (pack sd:6739); the note ids written.

    A flake is a failed entry whose reason names a failed suite (`FAILED_SUITE`), then a later entry that passed
    (`GATE_PASSED`) at that head, `head` or else `expected_head`, within `days`: the same commit failed and passed,
    so the suite, not the change, is at fault. Each suite has one item, `task-ref` `flake:<suite>`, opened in
    `path`'s repo the first time and reopened when done; each flake is one comment on it, written once per head.
    """
    require_sd_db()
    from sd_db import writes  # noqa: PLC0415

    since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - days * 86400))
    ended = sorted((entry for entry in stored(connection, repository) if isinstance(entry.get("finished_at"), str)),
                   key=lambda entry: entry["finished_at"])
    failed: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    written = []
    for entry in ended:
        head = entry.get("head") or entry.get("expected_head")
        if not isinstance(head, str):
            continue
        reason = str(entry.get("reason") or "")
        if entry.get("status") == "failed":
            # A split module's shard, `<suite>.partNofM`, is its suite's: sd-ship names the module (sd:9866).
            failed.setdefault(head, []).extend((SHARD_PART.sub("", suite), entry)
                                               for suite in dict.fromkeys(FAILED_SUITE.findall(reason)))
            continue
        if entry.get("status") not in GATE_PASSED or entry["finished_at"] < since:
            continue
        for suite, failure in failed.pop(head, []):
            key = f"flake:{suite}"
            found = connection.execute("SELECT id, status FROM item WHERE source = 'task-ref' AND external_id = ?",
                                       (key,)).fetchone()
            mark = f"failed at {head[:12]}"
            if found is not None and connection.execute(
                    "SELECT 1 FROM note WHERE item = ? AND kind = 'comment' AND instr(body, ?) > 0",
                    (found["id"], mark)).fetchone():
                continue
            item = flake_item(connection, suite, path, repository)
            failing = [line for line in str(failure.get("reason")).splitlines() if line.startswith("failing: ")][:2]
            written.append(writes.add_note(connection, item, "comment", (
                f"Gate flake in {repository}: {suite} {mark} (sd:{failure.get('item')}, {failure['finished_at']}) "
                f"and passed at the same head (sd:{entry.get('item')}, {entry['finished_at']}). Fix the suite at "
                "its root with a test that fails first." + "".join(f"\n{line}" for line in failing))))
    return written


def flake_item(connection: Any, suite: str, path: str, repository: str) -> int:
    """The flake item of `suite`, `task-ref` `flake:<suite>`: opened in `path`'s repo the first time, reopened when
    done (pack sd:6739); `sd-ship`'s flake retry notes on it too (sd:9768)."""
    require_sd_db()
    from sd_db import writes  # noqa: PLC0415

    key = f"flake:{suite}"
    found = connection.execute("SELECT id, status FROM item WHERE source = 'task-ref' AND external_id = ?",
                               (key,)).fetchone()
    if found is None:
        return writes.create_item(connection, kind="task", title=f"Flaky suite {suite}: make it hermetic",
                                  repo=path, priority=2, source="task-ref", external_id=key)
    if found["status"] == "done":
        writes.transition(connection, found["id"], "planning", who="sd-lane",
                          reason=f"{suite} flaked again in {repository}")
    return found["id"]


def file_flakes(checkout: pathlib.Path, path: str, environ: dict[str, str]) -> dict[str, Any] | None:
    """`flake_items` for a lane this machine hosts, after its run, in one hub transaction (pack sd:6739).

    A failure is named in the run's answer and stops nothing: the next run files what this one missed.
    """
    try:
        queue = queue_for(checkout, environ)
        notes = on_hub(queue, lambda connection: flake_items(connection, queue.repository, path, now=time.time()))
    except (LaneError, sd_lib.ConfigError, OSError, sqlite3.Error) as error:
        return {"path": path, "flakes": None, "error": str(error)}
    return {"path": path, "flakes": notes} if notes else None


def check_successor(connection: Any, repository: str, entry: dict[str, Any]) -> None:
    """Refuse `SUPERSEDED` when `entry`'s item has a newer entry, whatever its end (sd:3389).

    Newer is by `enqueue_order`, not position: `move` can put a later entry
    above it. The operator's next step for the item was that entry.
    """
    item, newest = entry.get("item"), newest_entry(connection, repository, entry.get("item"))
    if newest is not None and newest["id"] != entry["id"]:
        raise LaneError(f"sd:{item} has a newer entry, {newest.get('status')} at {newest.get('expected_head')}, "
                        f"than the {entry.get('status')} one; read it again with `sd-ship lane list`", code=SUPERSEDED)


def check_unmerged(root: pathlib.Path, queue: Queue, cancelled: dict[str, Any]) -> None:
    """Refuse `ALREADY_MERGED` when the ship receipt of the entry's branch and item merged its head (sd:3389).

    Every merge goes through `sd-ship`, in the lane or by hand, and leaves that
    receipt in the hub database; a squash leaves the head off the base, so the
    base's history cannot tell. A receipt `merged` or `merge_dispatch` at a
    head that contains the cancelled one refuses; a later head on the branch
    is a follow-up and passes. An unreadable receipt, or a git read that fails,
    is unknown and refuses.
    """
    require_sd_db()
    from sd_db import ship  # noqa: PLC0415
    from sd_db.workflow import WorkflowError  # noqa: PLC0415
    item, branch, head = cancelled.get("item"), str(cancelled["branch"]), str(cancelled["expected_head"])

    def branch_receipt(connection: Any) -> dict[str, Any]:
        try:
            return ship.read(connection, ship.receipt_key(queue.repository, branch, int(str(item))))[1]
        except WorkflowError as error:
            raise LaneError(f"sd:{item}'s ship receipt for {branch} cannot be read ({error}), so whether {head} "
                            "merged is unknown; nothing was queued") from None
    found = on_hub(queue, branch_receipt, write=False)
    if found.get("phase") not in ("merged", "merge_dispatch"):
        return
    merged = str(found.get("head") or "")
    if not merged or merged == head or read_git(root, "merge-base", "--is-ancestor", head, merged,
                                                 ok=(0, 1)).returncode == 0:
        raise LaneError(f"sd:{item}'s ship receipt for {branch} is {found.get('phase')} at "
                        f"{found.get('merge_commit') or merged or 'an unrecorded head'}, which holds the cancelled "
                        f"head {head}; nothing was queued", code=ALREADY_MERGED)


def branch_unmoved(root: pathlib.Path, cancelled: dict[str, Any]) -> None:
    """Refuse `HEAD_MOVED` when a cancelled entry's branch moved past its head (sd:3389).

    A moved branch is scope the caller did not see: enqueue it from its
    worktree. `origin/<branch>` must be the head, prepare's catch-up of it, or
    gone (the publish puts the head back); this host's worktree, while on the
    branch, the head or its catch-up (`worktree_unmoved`). A read that fails
    raises `PUBLISH_UNKNOWN`.
    """
    item, branch, head = cancelled.get("item"), str(cancelled["branch"]), str(cancelled["expected_head"])
    tip = (read_git(root, "ls-remote", "origin", f"refs/heads/{branch}").stdout.split() or [""])[0]
    if tip and read_git(root, "rev-parse", "--verify", "--quiet", f"{tip}^{{commit}}", ok=(0, 1)).returncode != 0:
        read_git(root, "fetch", "-q", "--no-tags", "origin", f"refs/heads/{branch}")
    if tip and tip != head:
        if not catch_up_of(root, tip, head):
            raise LaneError(f"origin/{branch} is at {tip}, not sd:{item}'s cancelled head {head} or its catch-up; "
                            "nothing was queued. Enqueue the new head from its worktree.", code=HEAD_MOVED)
    worktree_unmoved(cancelled)


def worktree_unmoved(last: dict[str, Any]) -> None:
    """Refuse `HEAD_MOVED` when `last`'s worktree here moved on its branch past its head (sd:3389, sd:6057).

    The runner's own-worktree rule (`checkout_for`) would skip the entry; a
    worktree on another host, gone, or on another branch is not read. A
    read that fails raises `PUBLISH_UNKNOWN`.
    """
    item, branch, head = last.get("item"), str(last["branch"]), str(last["expected_head"])
    worktree = pathlib.Path(str(last.get("worktree")))
    if (last.get("enqueued_on") == this_host() and worktree.is_dir()
            and read_git(worktree, "branch", "--show-current").stdout.strip() == branch
            and not at_head(worktree, head)):
        raise LaneError(f"{worktree} moved on {branch} from sd:{item}'s {last.get('status')} head {head}; "
                        "nothing was queued. Enqueue the new head from that worktree.", code=HEAD_MOVED)


def at_merge(last: dict[str, Any]) -> dict[str, Any]:
    """`last` at the head its pull request holds, marked `resume: merge`, when it stopped at the merge step (sd:15119).

    A retry of it merges that head and runs no prepare, whose amend would
    void an approval the head already has. An entry that stopped before the
    merge, or that kept no full head, is `last` as it is. The dashboard shows
    the head `merge_head` answers (sd:15387).
    """
    require_sd_db()
    from sd_db.lane_rows import merge_head  # noqa: PLC0415
    head = merge_head(last)
    return {**last, "expected_head": head, "resume": "merge"} if head else last


def resumes(last: dict[str, Any], head: str) -> dict[str, str]:
    """The `resume` mark a retry of `last` at `head` keeps, none once a catch-up moved the head (`at_merge`)."""
    return {"resume": "merge"} if last.get("resume") and head == last["expected_head"] else {}


def retry(root: pathlib.Path, item: int, environ: dict[str, str], *, manual: bool = False,
          expected_head: str | None = None, expected_branch: str | None = None) -> dict[str, Any]:
    """Queue `item`'s last entry again when it stopped short of a merge (sd:3254).

    A new entry with the old one's branch, title, claim, texts and worktree
    hint, at its head, or at prepare's catch-up of it (`caught_up`) when the
    worktree is on this host. The item is checked as enqueue checks it
    (`check_item`, sd:3473), and the head is published now (`publish_head`);
    a refusal queues nothing and the old entry stays blocked. `manual` grants
    the merge as `enqueue --manual` does; an entry that had that grant keeps
    it. The old entry stays as history.

    The last entry is the item's newest by `enqueue_order`, not by position
    (sd:3412). `expected_head`, a full commit id, is the head the caller
    showed: a last entry at another head is refused with `STALE_HEAD`
    (sd:3268). None checks nothing. In the write's transaction the read
    is made again: another head refuses `STALE_HEAD`, a newer entry
    `SUPERSEDED` (`check_successor`). An entry Fix handed back to its
    builder (`HANDED_BACK`, pack sd:8584) is refused at both reads.
    `expected_branch` is the branch the caller read: a last entry on
    another refuses `STALE_HEAD` at both reads too (sd:10897).

    What enqueue refuses as a moved head (sd:5989), retry refuses too, before
    the publish (sd:6057): a worktree here that moved past the head
    (`worktree_unmoved`), and an `origin/<branch>` past it that is not
    prepare's catch-up (`tip_past`). The runner would skip either.
    A cancelled last entry (sd:3389) also needs `expected_head`, and is
    refused by `branch_unmoved`, for any move of the branch, and
    `check_unmerged`. The new entry joins the queue last, as any enqueue
    does. A branch that moves after these reads leaves the entry pending;
    the runner's head check (`checkout_for`) then skips it `HEAD_MOVED`.
    A `manual` grant, new or kept from the last entry, that the merge would
    refuse refuses before the publish (`refuse_unowned_manual`, sd:14073).
    An entry that stopped at the merge step resumes there, at the pull
    request's head (`at_merge`, sd:15119); a worktree here at prepare's
    catch-up of that head is a new head, which prepares.
    """
    def newest_at_expected_head(connection: Any) -> dict[str, Any]:
        latest = newest_entry(connection, queue.repository, item)
        if latest is None:
            raise LaneError(f"sd:{item} has no entry in this lane")
        if expected_head is not None and latest.get("expected_head") != expected_head:
            raise LaneError(f"sd:{item}'s last entry is at {latest.get('expected_head')}, not the expected head "
                            f"{expected_head}; read it again with `sd-ship lane list`", code=STALE_HEAD)
        if expected_branch is not None and latest.get("branch") != expected_branch:
            raise LaneError(f"sd:{item}'s last entry is on {latest.get('branch')}, not the expected branch "
                            f"{expected_branch}; read it again with `sd-ship lane list`", code=STALE_HEAD)
        if latest.get("handed_back"):
            handed = latest["handed_back"] if isinstance(latest["handed_back"], dict) else {}
            raise LaneError(f"sd:{item}'s last entry was handed back to its builder (build run "
                            f"{handed.get('run')}); the builder enqueues its new head", code=HANDED_BACK)
        refuse_unruled(connection, queue.repository, item, latest)
        return latest

    def still_newest(connection: Any) -> None:
        newest_at_expected_head(connection)
        check_successor(connection, queue.repository, last)
    queue = queue_for(root, environ)
    last = on_hub(queue, newest_at_expected_head, write=False)
    if last.get("status") in ("pending", "running", TRIPPED):
        way_out = breaker_way_out(last)  # it waits on the lead, not the runner (pack sd:13602)
        raise LaneError(f"sd:{item} is already queued in this lane" + (f"; {way_out}" if way_out else ""))
    cancelled = last.get("status") == "cancelled"
    if not cancelled and last.get("status") not in BLOCKED:
        raise LaneError(f"sd:{item}'s last entry is {last.get('status')}; retry takes a failed, skipped, "
                        "prepared or cancelled one")
    if cancelled and expected_head is None:
        raise LaneError(f"sd:{item}'s last entry is cancelled; retry it only at the head you read, with "
                        "--expected-head <full commit id> as `sd-ship lane list` prints it")
    if not isinstance(last.get("branch"), str) or not last["branch"]:
        raise LaneError(f"sd:{item}'s last entry names no branch; queue it with `sd-ship lane enqueue`")
    if not isinstance(last.get("body"), str):
        raise LaneError(f"sd:{item}'s last entry kept no body; enqueue it again with --body-file")
    authority = "manual" if manual or last.get("authority") == "manual" else None
    if authority:
        refuse_unowned_manual(root)
    last = at_merge(last)
    if cancelled:
        branch_unmoved(root, last)
        check_unmerged(root, queue, last)
    else:
        worktree_unmoved(last)
    def retried_body(connection: Any) -> None:
        check_item(connection, root, item, last["body"], last.get("claim"), tuple(last.get("closes") or ()),
                   str(last.get("title") or ""), last["branch"])
    on_hub(queue, retried_body)
    worktree, head = pathlib.Path(str(last.get("worktree"))), last["expected_head"]
    if last.get("enqueued_on") == this_host() and worktree.is_dir():
        head = caught_up(worktree, head)
    # A live entry on the branch or of a close refuses before the push, not at the append (sd:11087).
    refuse_live(read_queue(queue), item, last["branch"], sorted(_members(last)))
    holder = worktree if worktree.is_dir() and lane_git(worktree, "cat-file", "-e", f"{head}^{{commit}}") is not None \
        else root
    check_contribution(holder, queue, item, last["body"], head)  # a policy declared since the entry (sd:12016)
    require_published(root, last["branch"], head,
              f"sd:{item}'s head {head} is not on `origin` or in this checkout; run the retry on "
              f"{last.get('enqueued_on')}, or enqueue again from a worktree that has it",
              None, lambda tip: tip_past(root, last["branch"], tip, head))
    keep = ("repository", "item", "branch", "title", "body", "acceptance", "claim", "closes", "slices", "cited",
            "enqueued_on", "worktree")
    entry = {**{key: last.get(key) for key in keep}, "id": entry_id(), "expected_head": head,
             "authority": authority, **resumes(last, head),
             "status": "pending", "enqueued_at": stamp_now(), **session_field(environ)}  # watch --mine (sd:11249)
    added = add_entry(queue, entry, check=still_newest)
    return {**added, "retried": {"status": last["status"], "finished_at": last.get("finished_at")}}


def position(where: str) -> str:
    """`up`, `down`, `top`, or a 1-based position among the pending entries."""
    if where in PLACES or (where.isdigit() and int(where) >= 1):
        return where
    raise ValueError(f"name up, down, top or a position from 1, not {where!r}")


def move(root: pathlib.Path, item: int, where: str, environ: dict[str, str], *,
         expected_revision: str | None = None) -> dict[str, Any]:
    """Reorder the pending entries among their own positions; finished entries keep theirs as history."""
    where = position(where)

    def reorder(entries: list[dict[str, Any]]) -> dict[str, Any]:
        check_revision(entries, expected_revision)
        row = pending_entry(entries, item)
        rows = [entry for entry in entries if entry.get("status") == "pending"]
        slots = [entry.get("position") for entry in rows]
        now = rows.index(row)
        target = {"top": 0, "up": now - 1, "down": now + 1}[where] if where in PLACES else int(where) - 1
        rows.insert(max(0, min(target, len(rows) - 1)), rows.pop(now))
        for entry, slot in zip(rows, slots, strict=True):
            entry["position"] = slot
        drop_passed_anchors(rows, row, now)
        hold_moved_hotfix(entries, rows, row, now)
        return {"item": item, "position": rows.index(row) + 1, "pending": [entry.get("item") for entry in rows]}
    return update(queue_for(root, environ), reorder)


def drop_passed_anchors(rows: list[dict[str, Any]], row: dict[str, Any], was: int) -> None:
    """Drop `row`, moved down from index `was` of the pending `rows`, from each hot entry's anchor
    (`hotfix_slot`) whose slot it passed: the slot stands behind the last other ordinary entry of the anchor
    still waiting, or at the top with none, and `row` passed it once an ordinary entry outside the anchor
    stands between them. Off would put the entry back behind `row` again (sd:13120)."""
    at = rows.index(row)
    if at <= was:
        return
    for other in rows:
        ahead = other.get("hotfix_slot")
        if other is row or type(ahead) is not list or row.get("id") not in ahead:
            continue
        last = max((index for index, held in enumerate(rows)
                    if held is not row and not held.get("hotfix") and held.get("id") in ahead), default=-1)
        if any(not held.get("hotfix") and held.get("id") not in ahead for held in rows[last + 1:at]):
            other["hotfix_slot"] = [held for held in ahead if held != row.get("id")]


def hold_moved_hotfix(entries: list[dict[str, Any]], rows: list[dict[str, Any]], row: dict[str, Any],
                      was: int) -> None:
    """Record on `row`, moved from index `was` of the pending `rows`, when hot, the ids of the `entries` running
    now, whenever it was marked: its place is the operator's, so a requeue of one of them goes behind it and
    passes it no more (`hotfix_moved`, sd:13593). One it passed keeps its record: the move set where `row`
    stands, not where they do. A move down sets no hot entry ahead of a running one it was not placed ahead of
    (`hotfix_passed`): that one's record is dropped, so the requeue keeps it ahead of `row` (sd:14050)."""
    at = rows.index(row)
    if at == was or not row.get("hotfix"):
        return
    running = [entry.get("id") for entry in entries if entry.get("status") == "running"]
    moved = prior if isinstance(prior := row.get("hotfix_moved"), list) else []
    passed = held if isinstance(held := row.get("hotfix_passed"), list) else []
    if at > was:
        moved = [held for held in moved if held not in running or held in passed]
        running = [held for held in running if held in passed]
    moved = [*moved, *(held for held in running if held not in moved)]
    if moved or "hotfix_moved" in row:
        row["hotfix_moved"] = moved


def set_hold(root: pathlib.Path, item: int, environ: dict[str, str], *, held: bool,
             expected_revision: str | None = None) -> dict[str, Any]:
    """Hold a pending entry in place, so the runner and its speculation skip it, or release it.

    A release is never a train stop: the claim it allows settles the
    entry's train before any merge, and a fence that could not read the
    lead's head holds it for just that release (round 4 of sd:9923).

    A tripped entry's release makes it pending and places it as `add_entry` places a pending one, by its item's
    hotfix mark read now (`place_marked`): the trip skipped that placement (lead review of pack sd:13602). The
    revision names each tripped entry's id and head (`queue_revision`), so a release against a read of an
    earlier trip of the item is refused, not applied to the newer one.
    """
    queue = queue_for(root, environ)
    hub: dict[str, Any] = {}

    def keep_connection(connection: Any) -> None:
        hub["connection"] = connection

    def toggle_hold(entries: list[dict[str, Any]]) -> dict[str, Any]:
        check_revision(entries, expected_revision)
        tripped = next((row for row in entries if row.get("item") == item and row.get("status") == TRIPPED), None)
        if tripped is not None:  # the breaker's trip: a release makes it pending once (pack sd:13602)
            if held:
                raise LaneError(f"sd:{item} is already held by the lane circuit breaker")
            breaker = tripped.pop("breaker", None)
            # The trip's span stays on record: Metrics counts it apart from lane wait (sd:14254).
            tripped.update(status="pending", released_trip={**(breaker if isinstance(breaker, dict) else {}),
                                                            "tripped_at": tripped.pop("tripped_at", None),
                                                            "released_at": stamp_now()})
            require_sd_db()
            from sd_db.build import reattach  # noqa: PLC0415
            from sd_db.workflow import place_marked  # noqa: PLC0415

            place_marked(hub["connection"], entries, tripped, enqueue_order(hub["connection"], queue.repository))
            # The build run the trip ended waits on the entry again, so its merge gets the check (sd:14558).
            reattach(hub["connection"], tripped)
            return tripped
        row = pending_entry(entries, item)
        if held:
            train_merging_stop(entries, row)
        if bool(row.get("held")) == held:
            raise LaneError(f"sd:{item} is {'already' if held else 'not'} held")
        row.update(held=held, held_at=stamp_now() if held else None)
        return row
    return update(queue, toggle_hold, keep_connection)
#: The row of an entry whose sent train GitHub read merged: only a reconcile ends it, so no failure fails it
#: (class pass of sd:9923). It names the train branch, and replaces `TRAIN_SENT` at that read.
TRAIN_LANDED = "train_landed"


def default_note(item: int, body: str, main: pathlib.Path, kind: str = "comment") -> str:
    """`sd task note`, run from the main checkout as a person would, recorded as `LANE_SESSION`'s.

    `sd task note` records the harness session it finds, so the lane names itself there."""
    environ = {key: value for key, value in os.environ.items() if key != "SD_AGENT_SESSION"}
    done = subprocess.run([sys.executable, str(BIN / "sd"), "task", "note", str(item), "--kind", kind, "--body", body],
                          cwd=main, env={**environ, "CLAUDE_CODE_SESSION_ID": LANE_SESSION},
                          capture_output=True, text=True, timeout=120, check=False)
    return "written" if done.returncode == 0 else f"failed: {(done.stderr or done.stdout).strip()[-300:]}"


def note_ended(row: dict[str, Any], root: pathlib.Path, note: Note | None = None, *,
               queue: Queue) -> dict[str, str]:
    """Note each item `row` carries, its own and its `closes`, once it ends failed or skipped (sd:5963).

    The note names the step, the reason's first line, the head and the step's
    log, where the full text is (sd:7133). It is a `comment` on a hub-hosted
    lane and an open `followup` on any other (`ended_kind`, sd:7357), so the
    lane host's own sessions see it in `sd today` with no message sent; a
    passing entry resolves it (`resolve_ended`). `sd task note` writes no
    `exec` note. No item status changes; the entry holds that state. A write
    that fails is kept in the answer, `{"sd:N": "written" or "failed: ..."}`,
    and changes no outcome. `note` defaults to `default_note`, read at the
    call, so a suite can replace it.
    """
    if row.get("status") not in NOTED and not row.get("delivery_pending"):
        return {}
    kind = "action" if row.get("delivery_pending") else ended_kind(queue)  # the operator owes a step
    reason = next((line.strip() for line in str(row.get("reason") or "").splitlines() if line.strip()),
                  str(row.get("code") or "no reason recorded"))
    head = str(row.get("head") or row.get("expected_head") or "an unrecorded head")[:12]
    # A merge GitHub's protection holds for an approval waits on review, which pr-attention requeues (sd:12011).
    # The reason says so; the opening stays `LANE_ENDED`'s, so the retry that passes resolves the note.
    if row.get("code") == "approval_required" and not reason.startswith("waits on review"):
        reason = f"waits on review: {reason}"
    body = f"Lane {row['status']} in {row.get('step') or 'the lane'} at {head}: {reason[:400]}"
    log = row.get("merge_log" if row.get("step") == "merge" else "prepare_log")
    if log:  # the reason is cut; the step's log holds the whole answer, a blocking finding's full text included
        body += f"; full text: {log}"
    written: dict[str, str] = {}
    for item in sorted(_members(row), key=lambda each: each != row.get("item")):  # its own item first
        try:
            written[f"sd:{item}"] = (note or default_note)(int(item), body, sd_lib.main_worktree_root(root),
                                                            kind=kind)
        except Exception as error:  # noqa: BLE001 -- the entry's end stands; the answer says the note did not land
            written[f"sd:{item}"] = f"failed: {type(error).__name__}: {error}"[:400]
    return written


def ended_kind(queue: Queue) -> str:
    """`comment` when the hub hosts `queue`'s lane, else `followup` (sd:7357).

    The hub hosts it when `repo.lane_host` is NULL, or names this machine
    and this machine is the hub. Every other answer, a host that does not
    read included, is a `followup`: an open note costs one resolve, a
    failure no session on the lane host sees costs more. A lane host that
    names the hub read from another machine is a `followup` too, for the
    same reason. Without `sd_db` there is no other host.
    """
    if sd_lib.import_sd_db().module is None:
        return "comment"
    import sd_gate_receipts  # noqa: PLC0415
    from sd_db.database import connect  # noqa: PLC0415

    try:
        database = hub_database(queue.environ)
        connection = connect(database, write=False, check_build=True)
        try:
            host = sd_lib.lane_host(connection, queue.repository)[0]
        finally:
            connection.close()
        if host is None or (host == this_host() and sd_gate_receipts.served_hub(database) is None):
            return "comment"
    except Exception:  # noqa: BLE001 -- unknown is not the hub's: the failure stays open
        return "action"
    return "action"


def runner_alive(pid: Any) -> bool:
    """Whether `pid` may still run; True unless the kernel says no such process, so a doubt keeps the entry."""
    if type(pid) is not int or pid <= 0:
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except (OSError, OverflowError):  # EPERM: a process holds the pid; one past the kernel's range is a doubt
        return True
    return True


def train_marked(row: dict[str, Any]) -> bool:
    """Whether `row` is in a train that landed, or one whose sent merge is not settled (class pass of sd:9923)."""
    return TRAIN_LANDED in row or TRAIN_SENT in row
