"""Lane checkouts: the lane tree, requeue, the kept landed branches and the checkout settle.

Part of `sd_lane`, split by verb (pack sd:11310); it imports lower lane siblings only.
"""

from __future__ import annotations

import math
import pathlib
from typing import Any

import sd_lib
from sd_lane_base import (
    BRANCH_BUSY,
    BUILDS_STOPPED,
    HEAD_GONE,
    HEAD_MOVED,
    NOTED,
    RETRYABLE_RETRIES,
    LaneError,
    Queue,
    entry_id,
    publish_git,
    runner_write,
    stamp_now,
    this_host,
)
from sd_lane_git import at_head, catch_up_of, pushed_catch_up, read_git
from sd_lane_land import (
    back_to_pending,
    drop_hub_stops,
    hub_fields,
    hub_stops,
    reclaim_dead,
    worktrees,
)
from sd_lane_queue import note_ended, train_marked
from sd_lane_train import fetched_tip, held


def put_back(queue: Queue, entry: dict[str, Any], token: str, expected: str, **fields: Any) -> None:
    """`back_to_pending` while `token` still holds the entry: a move, a hub fault, or an `origin` that did not answer."""
    runner_write(queue, lambda entries: back_to_pending(held(entries, entry, token), expected, **fields))


def drop_lane_worktree(main: pathlib.Path, tree: pathlib.Path, branch: str | None, *, made: bool = False,
                       origin_tip: str = "") -> None:
    """Remove a worktree the lane made under its folder, where no builder writes, and maybe `branch` with it.

    The branch goes when this run made it from `origin` (`made`), or when
    its tip is in `origin_tip`, the `origin/<branch>` just fetched. A killed
    run's leftover may sit on a branch the lane did not make, and `branch -D`
    lost its commits (sd:3483). Otherwise, or when the read fails, it stays;
    git refuses one another worktree has checked out.
    """
    publish_git(main, "worktree", "remove", "--force", str(tree))
    publish_git(main, "worktree", "prune")
    if branch and origin_tip and not made:
        contained = publish_git(main, "merge-base", "--is-ancestor", f"refs/heads/{branch}", origin_tip)
        made = contained is not None and contained.returncode == 0
    if branch and made:
        publish_git(main, "branch", "-D", branch)


def skip(code: str, reason: str) -> dict[str, Any]:
    return {"status": "skipped", "code": code, "reason": reason}


def checkout_for(root: pathlib.Path, queue: Queue, entry: dict[str, Any]) -> dict[str, Any]:
    """Where this host runs `entry` (sd:3283): `{"tree"}`, with `made` for a lane worktree, or a skip's fields.

    In order: the entry's own worktree, when it was enqueued here, and a
    `HEAD_MOVED` skip when that worktree moved on the branch (sd:3413); any
    worktree here with its branch at the head; else a lane worktree at
    `<lane folder>/worktrees/<item>` from the fetched `origin/<branch>`
    (`lane_tree`). The head is `expected_head` or its catch-up merges (`catch_up_of`). A
    `gate: satellite` entry of the retired hand-off is skipped (sd:3003).
    """
    expected, branch = str(entry.get("expected_head")), str(entry.get("branch") or "")
    if entry.get("gate") == "satellite":
        return skip("retired_hand_off", "a satellite hand-off entry an older version queued; enqueue it again")
    if not branch:  # nothing to fetch, now or on a later run
        return {"status": "failed", "code": "no_branch", "reason": "the entry names no branch; queue it with "
                                                                    "`sd-ship lane enqueue`"}
    own = pathlib.Path(str(entry.get("worktree") or ""))
    if entry.get("enqueued_on") == this_host() and entry.get("worktree") and own.is_dir():  # "" is the cwd
        if at_head(own, expected):
            return {"tree": own}
        if read_git(own, "branch", "--show-current").stdout.strip() == branch:
            return skip(HEAD_MOVED, f"{own} moved on {branch} from the queued head {expected}; enqueue the new "
                                    "head from that worktree")
    main, lane = sd_lib.main_worktree_root(root), queue.lane / "worktrees" / str(entry["item"])
    listed = worktrees(main)
    for path, name in listed:
        if branch and name == branch and path.is_dir() and at_head(path, expected):
            mine = path.resolve() == lane.resolve()  # a killed run's lane worktree at the head: reused, then removed
            return {"tree": path, **({"made": True} if mine else {})}  # its branch stays: the lane may not have made it
    return lane_tree(main, lane, branch, expected, listed)


def lane_tree(main: pathlib.Path, lane: pathlib.Path, branch: str, expected: str,
              listed: list[tuple[pathlib.Path, str]]) -> dict[str, Any]:
    """A lane worktree at `lane` from the fetched `origin/<branch>`, or a skip; raises `PUBLISH_UNKNOWN`.

    A lane worktree a killed run left at another head is the lane's own, so
    it goes, and its branch with it only when `origin/<branch>` holds the
    branch's tip (`drop_lane_worktree`, sd:3483). No `origin/<branch>` is
    `HEAD_GONE`; a tip past the head and its catch-up is `HEAD_MOVED`; a
    local branch at another commit, or one checked out elsewhere, is
    `BRANCH_BUSY`. A failed read or fetch of `origin` is unknown, not a skip.
    """
    ref, tip = f"refs/heads/{branch}", fetched_tip(main, branch)
    for path, name in listed:
        if path.resolve() == lane.resolve():
            drop_lane_worktree(main, path, name or None, origin_tip=tip)
    listed = [(path, name) for path, name in listed if path.resolve() != lane.resolve()]
    if lane.exists():  # the lane's own folder, which git no longer lists: a killed run's, kept aside, never deleted
        lane.rename(lane.with_name(f"{lane.name}.stale-{entry_id()}"))
    if not tip:
        return skip(HEAD_GONE, f"origin/{branch} is gone; `sd-ship lane retry` publishes {expected} again from "
                               "a checkout that has it")
    if tip != expected and not catch_up_of(main, tip, expected):
        return skip(HEAD_MOVED, f"origin/{branch} is at {tip}, neither the queued head {expected} nor its catch-up")
    local = read_git(main, "rev-parse", "--verify", "--quiet", ref, ok=(0, 1)).stdout.strip()
    if local and (local != tip or any(name == branch for _, name in listed)):
        return skip(BRANCH_BUSY, f"the local branch {branch} is at {local}, or checked out at another head; "
                                 "remove it, or retry from a worktree at the head")
    lane.parent.mkdir(parents=True, exist_ok=True)
    made = publish_git(main, "worktree", "add", "-q", *([str(lane), branch] if local else
                       ["--track", "-b", branch, str(lane), f"refs/remotes/origin/{branch}"]))
    if made is None or made.returncode != 0:
        raise LaneError(f"Cannot make the lane worktree {lane}: {(made.stderr if made else 'no answer')[-300:]}")
    return {"tree": lane, "made": True, "branch_made": None if local else branch}


def requeue(queue: Queue, entry: dict[str, Any], token: str, outcome: dict[str, Any]) -> str | None:
    """Put a running entry back as pending; what it met and what follows, or None once its retries are spent.

    A hub fault puts it back `HUB_RETRIES` times (sd:3239), then held, never
    failed (`hub_fields`, sd:4184); a retryable prepare refusal that spent no
    review pass `RETRYABLE_RETRIES` times (sd:3478); a gate slot wait that
    ran out every time, counted in `slot_waits`: no gate ran, and the kept
    review serves the next prepare (pack sd:7412). Each has its own count.
    One the operator's stop ended (`BUILDS_STOPPED`, sd:16550) counts nowhere.
    A refusal after a train that may have landed (`kept_landed`'s mark,
    `step: train`, or prepare's `train_landed`) is held past its retries,
    never failed: main may hold its train, and its delivery is owed (sd:9923).
    It keeps its place, and `hub_fault` or `retryable_fault` says what failed
    where; a later outcome writes its own fields beside it. Its
    `expected_head` moves only to a catch-up merge or a rebase prepare
    pushed (`pushed_catch_up`, sd:3283, sd:10223).
    """
    hub, retryable = outcome.pop("hub_fault", False), outcome.pop("retryable", False)
    waited = outcome.pop("slot_wait", False)
    retries = int(entry.get("hub_retries" if hub else "retryable_retries") or 0)
    landed = outcome.pop("landed", False) or train_may_have_landed(outcome)
    if outcome.get("code") == BUILDS_STOPPED:
        return stopped_put_back(queue, entry, token)
    if not (hub or retryable or waited) or (retryable and retries >= (math.inf if landed else RETRYABLE_RETRIES)):
        return None
    expected = head_to_keep(queue, entry)
    fault: dict[str, Any] = {key: outcome[key] for key in ("step", "reason", "prepare_log", "merge_log", "log_host")
                             if key in outcome}
    fields = (hub_fields(retries, fault) if hub else
              {"slot_waits": int(entry.get("slot_waits") or 0) + 1, "slot_wait": {**fault, "at": stamp_now()}}
              if waited else retryable_fields(retries, fault, landed))
    put_back(queue, entry, token, expected, **fields)
    if fields.get("held"):
        met = "a hub fault" if hub else "a train that may have landed"
        return (f"{met} after {retries} retries; it is held at its place, and "
                f"`sd-ship lane release {entry['item']}` runs it again")
    met = "a hub fault" if hub else "a gate slot wait that ran out at the run's budget" if waited else "a retryable refusal"
    return f"{met}; it is pending again, and the next run retries it"


def head_to_keep(queue: Queue, entry: dict[str, Any]) -> str:
    """The `expected_head` an entry goes back with; a fenced lead's copy is at its fenced head."""
    return pushed_catch_up(pathlib.Path(entry["worktree"]), str(entry.get("branch") or ""),
                           entry["expected_head"], queue, entry["item"])


def stopped_put_back(queue: Queue, entry: dict[str, Any], token: str) -> str:
    """`requeue` of an entry the operator's stop ended (sd:16550): no retry spent and no fault recorded."""
    put_back(queue, entry, token, head_to_keep(queue, entry))
    return "the stop of every build; it is pending again at its place, and Resume starts it"


def train_may_have_landed(outcome: dict[str, Any]) -> bool:
    """Whether `outcome` met a train that may have landed: `step: train`, or prepare's `train_landed`
    or `train_unread` (sd:9923)."""
    return outcome.get("step") == "train" or outcome.get("code") in ("train_landed", "train_unread")


def kept_landed(entry: dict[str, Any], step: str, outcome: dict[str, Any]) -> dict[str, Any]:
    """`outcome`, put back instead when it ends an entry whose train may have landed (class pass of sd:9923).

    The one place that decides it, for every exit of a claim: a refusal of
    any code, a raise, a skip, a checkout that could not be made. Main may
    hold the entry's work, so only a reconcile ends it: `requeue` puts it
    back, and holds it once its retries are spent. A hub fault keeps its
    own count.
    """
    if outcome.get("status") not in NOTED or not (train_marked(entry) or step == "train"
                                                  or train_may_have_landed(outcome)):
        return outcome
    return {"step": "worktree", **outcome, "retryable": True, "landed": True}


def retryable_fields(retries: int, fault: dict[str, Any], landed: bool) -> dict[str, Any]:
    """The fields of an entry put back after its `retries + 1`th retryable refusal.

    One after a train that may have landed is held past `RETRYABLE_RETRIES`,
    never failed: main may hold its train, and its delivery is owed (sd:9923).
    """
    fields: dict[str, Any] = {"retryable_retries": retries + 1, "retryable_fault": {**fault, "at": stamp_now()}}
    if landed and retries >= RETRYABLE_RETRIES:
        fields.update(held=True, held_at=stamp_now())
        fields["retryable_fault"]["held"] = (f"held after {retries + 1} refusals of a train that may have landed; "
                                             "`sd-ship lane release` runs it again once GitHub shows it merged")
    return fields


def settle_checkout(root: pathlib.Path, queue: Queue) -> dict[str, Any]:
    """Under the runner lock already held: reclaim dead holders; what happened.

    A hub-stop record goes once the reclaim's write landed and no running
    entry holds its token: settled now, or by a run that died before its
    removal, or a claim the hub never took (sd:4184).
    """
    stops, running, ended = hub_stops(queue), set[str](), list[dict[str, Any]]()

    def reclaim_stopped(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
        held = {row["id"] for row in entries if row.get("status") == "running"}
        settled = reclaim_dead(entries, stops)
        running.clear()
        running.update(str((row.get("holder") or {}).get("token")) for row in entries if row.get("status") == "running")
        # A recorded outcome noted before its finish write carries `note`; an older version's has none (sd:5963).
        ended[:] = [dict(row) for row in entries if row["id"] in held and row.get("status") in NOTED
                    and "note" not in row]
        return settled
    reclaimed = runner_write(queue, reclaim_stopped)
    drop_hub_stops(queue, set(stops) - running)
    noted = [note_ended(row, root, queue=queue) for row in ended]
    return {**({"reclaimed": reclaimed} if reclaimed else {}),
            **({"noted": noted} if noted else {})}
