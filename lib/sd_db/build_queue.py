"""Build queue verbs: queue, Retry, the bundle drop, and the split and left marks.

Part of `build`, split by verb (pack sd:11310); it imports `build_base`, `build_asked` and `build_closed`
only.
"""

from __future__ import annotations

import json
import re
from collections.abc import Collection
from pathlib import Path

from . import paths, reads, sessions, writes
from .build_asked import _asked, asked, bundle_asked, cap_question, own_asked
from .build_base import (
    _REPO,
    AGAIN,
    BUDGET_MINUTES,
    DESIGN_KIND,
    DRAFT_PULL,
    DROP_HOW,
    DROPPED,
    FINDING,
    FINDING_MAX,
    LANE_ENTRY,
    LANE_HOLDS,
    LEFT_OUT,
    PICKUP,
    RESERVED,
    RESERVED_KEYS,
    RESTORING,
    REVIEW_PARKED,
    REVIEWED,
    ROUND_BLOCKERS,
    SCOPE,
    SKIPPED,
    SPLIT,
    BuildRefused,
    _ahead,
    _current,
    _done,
    _free,
    _hand_back,
    _held,
    _in_group,
    _in_work_repo,
    _inside,
    _lane_entry,
    _lane_holds,
    _leave,
    _members,
    _open_members,
    _pull_waits,
    _refuse_in_lane,
    _repo_refusal,
    _resumable,
    _resumes,
    _riding,
    _route,
    _send_back_candidates,
    _undesigned,
    aboard,
    asked_since,
    branch,
    branch_run,
    design_waits,
    dispatcher_refusal,
    draft_design,
    hand_park,
    held_work,
    lane_hosts,
    lane_of,
    open_question,
    park,
    parked_why,
    paused,
    picked,
    refuse_paused,
    riders,
    run,
    run_host,
    unpark,
    work_kind,
    worktree,
)
from .build_closed import CLOSED, buildable_row, closed_refusal, ready_first
from .database import transaction
from .needs_sweep import cap_waits
from .runner import (
    ALONE,
    OWNING,
    no_build_kind,
    queue_state,
    requeue,
    restoration_pending,
)
from .writes import (
    UNBUILT,
    add_note,
    create_build,
    resolve_note,
    set_item_fields,
    transition,
)
from .writes import now as clock


def _item(connection, item: int, *, lead: int | None = None, riding: Collection[int] = (),
          lift: bool = False) -> dict:
    """The item a build may take, or the refusal that names why not; `lead` is the bundle a Retry queues again,
    whose lane `_route` reads (sd:8991); `riding`, designs of the same press that ride its bundle (`_riding`).
    `lift`: read a build's park as the press will once it lifts it, at the status it left, and a planning item as
    ready, which Tasks' press sets first (sd:15858), for a read that writes nothing (the Build dialog's plan, sd:11275)."""
    row = buildable_row(connection, item)
    status = row["status"]
    if status == writes.PARKED:  # a press lifts a build's park first (`queue`); what is left holds (sd:11275)
        record = writes.park_record(row) if lift and not hand_park(connection, item) else None
        if record is None:
            raise BuildRefused(f"item {item} {parked_why(connection, item)}")
        status = record["from"]
    if lift and status == "planning":
        status = "ready"
    away = split_left(connection, item) if status in ("in_progress", "blocked") else None
    # A member a hand split left behind builds fresh, as Fix's refusal names, from every Build: Tasks, its plan and
    # `queue_again` (lead review round 5 of sd:12374); its own held work still refuses it, the blocked lead's
    # too, which `_rebuild_since` admits (lead review at 35f1fd0c8).
    if away is not None and _split_holds(connection, item, away):
        raise BuildRefused(held_work(connection, item))
    if (status != "ready" and not (status == "in_progress" and away is not None)
            and not (status == "blocked" and split_held(connection, item))):
        if status != "blocked" or (since := _rebuild_since(connection, item)) is None:
            raise BuildRefused((status == "in_progress" and member_lead_asks(connection, item))
                               or f"item {item} is {status}; a build takes a ready item")
        _answered(connection, item, since)
    refused = _press_refusal(connection, row, lead=lead, riding=riding)
    if refused:
        raise BuildRefused(refused)
    return dict(row)


def _press_refusal(connection, row, *, lead: int | None = None, riding: Collection[int] = ()) -> str | None:
    """Why the press refuses the item `row` once it is ready, or None: `_item`'s checks past its status, a read
    only, so Build by item asks it of each member Retry would queue (`_retry_row`, class pass, review of sd:9788)."""
    item = row["id"]
    if refused := no_build_kind(row):
        return refused
    # A design its ride brings into this item's bundle holds it no more: else each waited on the other
    # forever (review of sd:10096).
    here = {other for other in riding if connection.execute(
        "SELECT repo FROM item WHERE id = ?", (other,)).fetchone()["repo"] == row["repo"]}
    # A dependency, a date or a park by hand (`sd task edit --park`, Park) holds every build path: the press, Retry,
    # a drop, Build by item and the design handoff all ask here (sd:11231). A park a build run made presses fresh
    # (sd:9222).
    waiting = paused(connection, item, riding=here | _riding(connection, row["repo"]))
    if waiting:
        return f"item {item} {waiting}"
    # A fresh build of an item a question holds would only skip it; a Retry reads its run's questions (sd:13626),
    # each member's too, from every bundle it rode in (`bundle_asked`): one a former lead's answer released waits
    # again once that lead takes the answer back, whichever lead it builds under now (ruling #139805, sd:13852).
    if waiting := (asked(connection, item) if lead is None else bundle_asked(connection, item)):
        return f"item {item} {waiting}"
    refused = _repo_refusal(row, connection)
    if refused:
        return refused
    away = _route(connection, row["lane_host"], lead)
    gone = dispatcher_refusal(connection, away) if away else None
    if away and gone:
        # Nothing claims a satellite's press until its own dispatcher ticks, and the press locks the item. A beat
        # too far ahead names the skew alone: its dispatcher may well tick (pack sd:7955).
        dead = "" if _ahead(connection, away) is not None else ": no dispatcher there would claim it"
        return f"item {item}'s lane runs on {away}, and {gone}{dead}"
    if owned := _owned(connection, item) or reads.ticket_hold(connection, item):  # its ticket too (pack sd:15875)
        return owned
    if work_kind(connection, item) == DESIGN_KIND:
        if draft_design(connection, item) is None:
            # Its design run comes first, and design runs start on the hub only (review of sd:10096).
            from . import draft  # noqa: PLC0415 -- draft imports this module
            refused = draft.repo_refusal(row, connection)
            if refused:
                return refused
    waits = design_waits(connection, item)
    if waits:
        return f"item {item} {waits}; rule on it, then Build it"
    return _held(connection, item)


def _owned(connection, item: int) -> str:
    """Why an open build of any scope, a teammate run's or a headless build's, owns `item`, or "": the press's
    ownership check, which Retry runs on the delivered members it sends back too (lead review at 350a43fae)."""
    active = connection.execute(
        f"SELECT id, status FROM build WHERE item = ? AND status IN {OWNING} LIMIT 1", (item,)).fetchone()
    return f"item {item} has {active['status']} build {active['id']}" if active else ""


def _pressed_rides(connection, items: Collection[int]) -> set[int]:
    """The designs of one press of `items` that ride it: a written design pressed with a code item that waits on it
    rides that item's bundle (review of sd:10096). The press and every read that predicts it ask here
    (`_tasks_refusals`), so both check a selection alike (review round 2 of build/sd-3300)."""
    return riders(connection, [item for item in items if work_kind(connection, item) == DESIGN_KIND
                               and draft_design(connection, item) is not None
                               and design_waits(connection, item) is None])


def _in_bundle(connection, item: int) -> str:
    """Why `item` is another open bundle's, or "" (sd:14119): a queued or running build holds it, named by its
    bundle's lead. A closed press asks before the Build's own checks, whose refusal names a status alone."""
    held = connection.execute(f"SELECT id, parent, status FROM build WHERE item = ? AND scope = ? "  # nosec B608 - a constant
                              f"AND status IN {OWNING} ORDER BY id DESC LIMIT 1", (item, SCOPE)).fetchone()
    return (f"item {item} is in the open bundle of build {held['parent'] or held['id']}, {held['status']}; a closed "
            f"bundle takes only items no bundle holds") if held else ""


def _close(connection, items: list[int], builds: list[int]) -> None:
    """Write a closed press's mark (`CLOSED`), the builds it queued, on each of its items, or refuse: an item
    whose `fields` are no JSON object cannot carry it, and its row would read open and bundle with any other."""
    for item in items:
        try:
            fields = json.loads(connection.execute("SELECT fields FROM item WHERE id = ?", (item,)).fetchone()[0] or "{}")
        except (TypeError, ValueError, RecursionError):
            fields = None
        if not isinstance(fields, dict):
            raise BuildRefused(f"item {item}'s fields are no JSON object, so they cannot name its closed bundle")
        set_item_fields(connection, item, fields={**fields, CLOSED: builds})


def queue(connection, items: list[int], *, who: str, expected_revisions: dict | None = None,
          closed: bool = False, planning: bool = False) -> list[dict]:
    """The Build: one queued build per item, or the whole selection refused. `closed` (sd:14119) names the
    selection a closed bundle: one claim takes its rows together, and no other row with them (`CLOSED`). The
    press refuses what that claim would not take whole (`closed_refusal`), so none is split unseen.
    `planning` (sd:9063, sd:15858): each planning item is set ready first, in this transaction, once every item
    is one some build takes (`buildable_row`): the revision check and the ready step raise the workflow's own errors."""
    if not items or len(set(items)) != len(items) or any(type(item) is not int for item in items):
        raise BuildRefused("select one or more distinct items")
    if not isinstance(who, str) or not who.strip():
        raise BuildRefused("a press names who pressed it")
    with transaction(connection):
        if restoration_pending(connection):
            raise BuildRefused(RESTORING)
        from .workflow import item_state
        for item in items if planning else ():
            buildable_row(connection, item)
        if expected_revisions is not None:
            if {str(key) for key in expected_revisions} != {str(item) for item in items}:
                raise BuildRefused("the press needs one expected revision per selected item")
            for item in items:
                expected = expected_revisions.get(item, expected_revisions.get(str(item)))
                if item_state(connection, item)["revision"] != expected:
                    raise BuildRefused(f"item {item} changed; refresh the selection")
        ready_first(connection, items if planning else [], who)  # after the revision check: it moves the revision
        # A written design pressed with a code item that waits on it rides that item's bundle (review of sd:10096).
        riding = _pressed_rides(connection, items)
        for item in items:
            # A press lifts a build's park, as Retry does (sd:9222); a park by hand stays, and `_item` refuses it.
            # Auto-pickup lifts none: it reads ready items alone, and a stale one refuses a parked item (sd:11275).
            if who != PICKUP:
                unpark(connection, item)
            if closed and (taken := _in_bundle(connection, item)):
                raise BuildRefused(taken)
            _item(connection, item, riding=riding)
        if closed and (refused := closed_refusal(connection, items)):
            raise BuildRefused(refused)
        created = []
        for item in items:
            status = reads.items_by_ids(connection, [item])[item]["status"]
            if status == "blocked":  # `_item` took it blocked
                transition(connection, item, "ready", who=who,
                           reason="its bundle's branch is held after a split" if split_held(connection, item)
                           else "Build after its bundle ended")
            elif status == "in_progress":  # `_item` took it as a member a hand split left (`split_left`)
                transition(connection, item, "ready", who=who,
                           reason="Build after a hand split of its lane-failed bundle")
            if work_kind(connection, item) == DESIGN_KIND and draft_design(connection, item) is None:
                # A design item with no design yet runs a design run first, beside the code (sd:10096).
                from . import draft  # noqa: PLC0415 -- draft imports this module
                ident = draft.queue_design(connection, item, who=who)
            else:
                ident = queue_row(connection, item, who=who, riding=riding)
            created.append(ident)
        if closed:
            _close(connection, items, created)
        return [queue_state(connection, ident) for ident in created]


def queue_row(connection, item: int, *, who: str, riding: Collection[int] = ()) -> int:
    """One queued build of `item`, with its note, or the Build's refusal (`_item`): the one writer of
    a queued build, so the ride a design run queues passes every check a press does (class pass of sd:10096)."""
    _item(connection, item, riding=riding)
    ident = create_build(connection, item=item, role="author", status="queued", lane="parallel",
                              budget_minutes=BUDGET_MINUTES)
    connection.execute("UPDATE build SET scope = ?, queued_at = ?, started = NULL WHERE id = ?",
                       (SCOPE, clock(), ident))
    add_note(connection, item, "comment", f"Build {ident} queued by {who}",
             harness_session=sessions.harness())  # `lane watch --mine` follows it (sd:11249)
    return ident


def _design_first(item: int) -> str:
    return (f"sd:{item} is a design item with no design; its design run comes first: Build sd:{item} on its own, "
            "or Retry its bundle, which leaves it out")


def parked_finding(detail: str | None) -> str:
    """The finding for a run parked after REVIEW_ROUNDS: the last round's blockers; "" for any other run. Send to
    builder prefills it, and a plain Retry sends it (pack sd:9262, sd:9498)."""
    parked = REVIEW_PARKED.search(detail or "")
    if not parked:
        return ""
    return f"The last review round left these blockers: {parked[1].strip()}"[:FINDING_MAX]


def repeated_round(connection, run: dict, item: int) -> str:
    """The head when `run`'s last two blocking rounds found the same blockers there, so its fix round changed
    nothing and a plain Retry repeats them (sd:15115); "" otherwise. Each round writes one `ROUND_HEAD` row and one
    `ROUND_BLOCKERS` note on the lead (the note once); only those since the run started count. A replayed round
    writes its head again, so rows and notes pair by position only when their counts agree; else "", and Retry
    goes, as it did before."""
    from .build_run_base import ROUND_HEAD  # noqa: PLC0415 - build_run_base imports build, which imports this

    heads = [row[0] for row in connection.execute(
        "SELECT body FROM state WHERE kind = 'checkpoint' AND key = ? AND timestamp >= ? ORDER BY id",
        (f"{ROUND_HEAD}{run['build']}", run["created_at"]))]
    said = [row[0] for row in connection.execute(
        "SELECT body FROM note WHERE item = ? AND kind = 'comment' AND substr(body, 1, ?) = ? AND timestamp >= ? "
        "ORDER BY id", (item, len(ROUND_BLOCKERS), ROUND_BLOCKERS, run["created_at"]))]
    if len(heads) != len(said) or len(heads) < 2 or heads[-1] != heads[-2] or said[-1] != said[-2]:
        return ""
    try:
        head = json.loads(heads[-1])
    except ValueError:
        return ""
    return head if isinstance(head, str) else ""


def retry_state(connection, run: dict, *, held: bool = False) -> dict:
    """Retry on an ended run: only the lead's latest run, released, whose bundle ended blocked or cancelled.

    `held` True admits a bundle held after a split (`split`): bundle drop checks each commit's citation itself and
    leaves the earlier work aside, on a fresh branch, so it may salvage one (pack sd:9863).

    A bundle blocks on a `blocked` outcome and on a second loss at one step, whose run keeps the loss as its
    outcome (`LOSSES`); the lead build's `blocked` status covers both. A `lane_failed` run's bundle ended
    otherwise, so it refuses. A cancelled bundle keeps its worktree too, so Send to builder may resume it (pack sd:6020).
    """
    current = queue_state(connection, run["build"])
    latest = current["run"]
    reason = ""
    if latest["id"] != run["id"]:
        reason = f"run {latest['id']} is newer"
    elif latest["released_at"] is None:
        reason = "the run still holds its lease"
    elif _detached(latest):
        # A removed repository's run (sd:2581): a claim reads no repo from it, so it would skip the moved-repository
        # guard and build wherever the item lives now, without the old work (lead review of sd:12519).
        reason = f"its repository {latest['detached_from']} was removed; Build its items to build them fresh"
    elif _dropped(connection, run["build"]):
        reason = "its lead left it in a bundle drop; Build its items to build them fresh"
    elif current["status"] not in AGAIN:
        reason = f"the bundle ended {current['status']}; Retry takes a blocked or cancelled one"
    elif not held and split(connection, run["build"]) == "held":
        reason = ("its branch holds work from before a subset Retry; Build its items to build them fresh on a "
                  "new branch")
    elif not held and latest["outcome"] == "lane_failed" and (away := _split_away(connection, latest)):
        # A hand split left the branch with a member's commits: its items build fresh (lead review at 82a75cedd).
        reason = left_with_commits([member["item"] for member in away], latest["branch"])
    return {"build": run["build"], "revision": current["revision"], "allowed": not reason, "reason": reason,
            "bundle": current["status"]}


def lane_failed_beside(connection, last: dict | None) -> list[dict]:
    """The members of a lane-failed bundle `last` ran that were delivered beside a lead the run blocked or skipped:
    each `done`, its item still `in_progress` in the run's repository, left for no lane entry of its own elsewhere.
    Their commits are on the lead's branch and Fix needs the lead, so Retry of the lead sends them back (lane review
    of build/sd-3798). One moved away, or marked design since, the claim would drop: it stays as it is. None after
    a hand split (`_split_away`): the branch holds the split member's commits, so each item builds fresh."""
    if not last or last["outcome"] != "lane_failed" or last["repo"] is None or _split_away(connection, last):
        return []
    lane = reads.lane_entries_by_item(connection)
    found = [member for member in _send_back_candidates(connection, last) if member["id"] != last["build"]
             and not _undesigned(connection, member["item"])
             and not left_bundle(connection, member["item"], last["branch"], lane)]
    items = reads.items_by_ids(connection, [member["item"] for member in found])
    return [member for member in found
            if (repo := items[member["item"]]["repo"]) is not None and paths.same(last["repo"], repo)]


def _split_away(connection, read: dict, lane: dict | None = None) -> list[dict]:
    """The members of `read`'s bundle that left it for a lane entry of their own (`left_bundle`): their commits
    stay on the bundle's branch, so every press builds fresh and Fix, Retry and a conflict rebuild refuse the
    bundle (lead review round 3 of sd:12374). One whose own entry merged counts, its item done or not (lane review
    at d19efe89), and one a newer build rebuilt on its own branch counts too: its old commits stay on this branch
    (lead review at 43ee9ad55). The one split check: `split_left` reads it for an item."""
    lane = reads.lane_entries_by_item(connection) if lane is None else lane
    return [member for member in _members(connection, read["build"], "done")
            if left_bundle(connection, member["item"], read["branch"], lane)]


def _sent_beside(connection, last: dict | None) -> tuple[list[dict], tuple[str, dict] | None]:
    """What a Retry of run `last` takes of `lane_failed_beside`, and the lane entry to hand back, None for a draft
    pull request's run. With an entry that does not read as ended, each stays out with a note, and the lead goes on:
    the branch still carries its commits. `retry` reads these with its blocked members in every check."""
    back = lane_failed_beside(connection, last)
    if not last or not back or (last["detail"] or "").startswith(DRAFT_PULL):
        return back, None
    try:
        return back, _failed_entry(connection, last, actor="Retry")
    except BuildRefused as refusal:
        for member in back:
            add_note(connection, member["item"], "comment", f"Build {member['id']} stays out of the Retry of build "
                     f"run {last['id']}, whose branch holds its commits: {refusal}")
        return [], None


def _refuse_held_back(connection, lead: int, members: list[dict], back: list[dict], since: str | None) -> None:
    """Refuse a Retry of `members` under lead item `lead` while an open run of any scope (`_owned`), a pause or a
    pending question since `since` holds one of `back`, its delivered members: the lead's branch holds their work,
    so none can leave the bundle, parked, as a blocked one does, and the branch would ship it under that run, pause
    or question. It runs before the Retry's lane hand-back and send-back, and its refusal undoes every write."""
    riding = riders(connection, [lead, *(member["item"] for member in members + back)])
    asked = _asked(connection, back, since)
    held_by = {member["item"]: _owned(connection, member["item"]).removeprefix(f"item {member['item']} ")
               or paused(connection, member["item"], riding=riding)
               or (f"waits on question note #{asked[member['item']]}" if member["item"] in asked else "")
               for member in back}
    if waiting := "; ".join(f"item {item} {why}" for item, why in held_by.items() if why):
        raise BuildRefused(f"Retry refused: {waiting}; the lead's branch holds its work, so Retry once that ends")


def lead_asks(connection, lead: int) -> str:
    """Why a press of a member of lane-failed bundle `lead` (its lead build) waits, or "": Fix needs the lead
    in_progress, and the run blocked it on an operator question. Answered, Retry of the lead sends the whole bundle
    back (`lane_failed_beside`, sd:13711). Named only where Retry takes the bundle: a lead blocked by hand, or built
    since, has none. A lane entry that has not ended is named with its own step first."""
    current = queue_state(connection, lead)
    item, last = current["item"], current["run"]
    row = connection.execute("SELECT status, fields FROM item WHERE id = ?", (item,)).fetchone()
    if (row is None or last is None or writes.status_under_park(row) != "blocked"
            or not retry_state(connection, last)["allowed"] or not _current(connection, {"id": lead, "item": item})
            or not _in_work_repo(connection, lead, current["status"], retry=item, named=True)):
        return ""
    question = open_question(connection, [item], "", pending=True)
    if question is None:
        return ""
    if not (last["detail"] or "").startswith(DRAFT_PULL):
        try:
            _failed_entry(connection, last, actor="Retry")
        except BuildRefused as refusal:
            return str(refusal)
    return f"its lead sd:{item} waits on question note #{question['id']}; answer it, then Build sd:{item} (Retry)"


def member_lead_asks(connection, item: int) -> str:
    """`lead_asks` for the lane-failed bundle `item` last rode in as a member, or "": a Build of that in_progress
    member names its lead's question, not its own status (sd:13711)."""
    row = connection.execute("SELECT parent FROM build WHERE item = ? AND scope = ? ORDER BY id DESC LIMIT 1",
                             (item, SCOPE)).fetchone()
    if row is None or row["parent"] is None:
        return ""
    ran = queue_state(connection, row["parent"])["run"]
    return lead_asks(connection, row["parent"]) if ran and ran["outcome"] == "lane_failed" else ""


def retry(connection, build: int, *, who: str, finding: str = "", only: Collection[int] | None = None) -> dict:
    """Retry a blocked or cancelled build bundle under its lead `build`: each such member's item to `ready`, a
    `finding` note on it when one is sent (Send to builder), then its build queued again, in one transaction.
    A plain Retry of a run parked after REVIEW_ROUNDS notes its blockers as a REVIEWED note (`parked_finding`), so
    the next builder reads them as the reviewer's, not the operator's (pack sd:9498).
    Each item must pass the Build's own check once it is ready, so a retried bundle is one the next claim can take.
    The Builds panel and `sd builds build` share it (pack sd:8785).
    `only`, the items a retry names, retries those alone: it must name the lead, whose worktree holds the work,
    and each member it leaves out leaves the bundle (`ALONE`), its item ready and parked (pack sd:9581).
    A lane-failed run's delivered members come back too, named in `only` or not, with `finding` or the lane's own
    failure (`_sent_beside`): their commits are on the branch this Retry ships."""
    with transaction(connection):
        current = queue_state(connection, build)
        if current["scope"] != SCOPE:
            raise BuildRefused(f"build {build} is not a build")
        last = current["run"]
        # A drop's kept lead never ran; its worktree is the split's, so a Retry of it held resumes that (review of
        # build/sd-1306). It names the ended run whose work it keeps, and it retries whole.
        resumes = None if last or current["parent"] is not None else _resumable(
            connection, build, current["item"], current["status"])
        if last:
            state = retry_state(connection, last)
        elif resumes and current["status"] in AGAIN and only is None:
            state = {"allowed": True}
        else:
            state = {"allowed": False, "reason": "it never ran" if not resumes or only is None else
                     "it never ran since its bundle drop; Retry it whole"}
        if not state["allowed"]:
            raise BuildRefused(f"Retry refused: {state['reason']}")
        ran = last["id"] if last else resumes[0] if resumes else ""
        ran_row = run(connection, ran) if ran else None
        since = ran_row["asked_since"] if ran_row else None  # its questions, not older ones (sd:10819)
        # A branch the lane holds is the lane's: a Retry would rebuild under an entry that may still merge, as the
        # press retried ended bundle #2292 while its branch sat pending (sd:11050).
        # A drop's kept lead that never ran resumes its own split branch, not the ended run's (`drop_reserve`).
        resumed = last["branch"] if last else branch(build) if resumes else None
        held_by = _lane_holds(connection, resumed)
        if held_by:
            raise BuildRefused(f"Retry refused: the lane holds branch {resumed} ({held_by}); "
                               "wait until its entry ends, or cancel it, then Retry"
                               + ("; a tripped entry ends only by `sd-ship lane release` or `sd-ship lane cancel`"
                                  if held_by == reads.LANE_TRIPPED else ""))
        members = _members(connection, build, current["status"])
        if not members:
            raise BuildRefused(f"Retry refused: build run {ran} has no {current['status']} member")
        # Who leaves is read from the members the retried run built (`run`), not from this filtered view: a member
        # whose item moved to done or planning (its blocked build cancelled, `UNBUILT`) or that is done since
        # by another build (sd:9015) is left out too, as one `only` omits, so the split guard reads the branch for
        # its earlier work. A member an operator cancelled on its own (`ALONE`) left already (sd:9222), and one
        # Retry would not end (not `AGAIN`, as a member delivered `done` beside a skipped lead) stays as it is.
        # A drop's kept lead that never ran has no run to read them from: its members in its status are what the
        # split branch holds, so one this Retry omits is marked left out too (review of build/sd-1306).
        # A member its run skipped (`SKIPPED`) left then, its item ready: no Retry parks it (review of sd:11248).
        built = [member for member in (run(connection, last["id"])["members"][1:] if last else [
                     dict(row) for row in connection.execute(
                         "SELECT id, item, status, result FROM build WHERE parent = ? AND status = ? "
                         "AND scope = ? ORDER BY id", (build, current["status"], SCOPE))])
                 if member["status"] in AGAIN and not (member["result"] or "").startswith((ALONE, SKIPPED))]
        # Each status below is the one under a park (sd:11275): Retry lifts a run's park only on what it queues
        # (`_queue_members`), so a member it leaves out keeps its park and its time; one by hand stays, and the
        # press check refuses it.
        items = _under_parks(connection, reads.items_by_ids(
            connection, [current["item"], *(member["item"] for member in members + built)]))
        # A done or planning lead refuses: the claim would lead with a member, on a new branch and worktree.
        if _unbuilt(items, current["item"]):
            raise BuildRefused(f"Retry refused: its lead sd:{current['item']} is {items[current['item']]['status']}")
        if _undesigned(connection, current["item"]):
            raise BuildRefused(f"Retry refused: its lead sd:{current['item']} is a design item with no design; "
                               "its design run comes first, and its members build once it is done")
        if only is not None and current["item"] not in only and {member["item"] for member in members} - set(only):
            raise BuildRefused(f"Retry refused: a retry of part of the bundle names its lead sd:{current['item']}, "
                               f"whose worktree holds its work")
        # A retry that names a planning item would drop it with no word: Build sets it ready (build/sd-1653).
        for number in sorted(only or ()):
            if number in items and items[number]["status"] == "planning":
                raise BuildRefused(f"Retry refused: sd:{number} is planning; Build it to set it ready")
        # A member whose item wants no build (`UNBUILT`) leaves as one `only` omits: a cancelled bundle keeps a
        # member moved to planning in its view, and queueing it refused the whole Retry (pack sd:10113).
        # A member marked design since leaves too: its design run comes first, fresh (review of build/sd-2922),
        # and once that run queued its code row, the member rides that row (lead review of build/sd-2933).
        members = [member for member in members if (only is None or member["item"] in only)
                   and not _unbuilt(items, member["item"]) and not _undesigned(connection, member["item"])
                   and not (work_kind(connection, member["item"]) == DESIGN_KIND
                            and not _current(connection, member))]
        stamp = clock()
        # A dependency inside the bundle (`_inside`, review of build/sd-1306): a lead that waits on its members
        # cannot retry, so they leave and build fresh on their own branch while the lead stays ended; a member
        # that waits on another item of the bundle leaves this Retry, parked.
        # The delivered members this Retry sends back count with the blocked ones (lead review of build/sd-3798); one
        # the lead waits on leaves only when the press names it, else the lead's own check refuses.
        back, entry = _sent_beside(connection, last)
        ahead, behind = _inside(connection, current["item"],
                                [member for member in members if _current(connection, member)] + back)
        ahead = [member for member in ahead if only is None or member["item"] in only]
        # A run's own question, asked once on the lead (sd:13852), holds the whole bundle: refused here, before
        # the first write, so no member the lead waits on leaves, parks or queues ahead of the answer. Each run's
        # (`bundle_asked`): one the lead answered and then took back waits again, whatever ran since. Any other
        # question on the lead is the lead's alone, read below, after the members it waits on went on.
        if waiting := bundle_asked(connection, current["item"]):
            raise BuildRefused(f"Retry refused: its lead sd:{current['item']} {waiting}; answer it, then Retry")
        if ahead:
            if finding:  # these build fresh, with no builder to send it to; the lane-failed path refuses it too
                names = ", ".join("sd:" + str(member["item"]) for member in ahead)
                raise BuildRefused(f"Retry refused: its lead sd:{current['item']} waits on {names}, which would "
                                   "build fresh; send the finding once they are done")
            _refuse_in_lane(connection, build, ahead)
            # Leaves parked, not queued fresh: its question waits (sd:10819). These build fresh, so any question
            # still pending holds them, as the press reads it (sd:13626).
            asked = _asked(connection, ahead, "")
            # A paused member refuses the Retry before either leave writes, as `_free` refuses (sd:11402).
            refuse_paused(connection, ahead, lead=current["item"])
            _leave(connection, [member for member in ahead if member["item"] in asked], who=who, run=ran, parked=True,
                   note=f"left its bundle: its lead sd:{current['item']} waits on it, and its question waits on "
                        "the operator")
            free = _free(connection, [member for member in ahead if member["item"] not in asked], who=who, run=ran,
                         lead=current["item"])
            fresh = queue(connection, free, who=who) if free else []
            return {"run": ran, "queued": [{"id": row["id"], "item": row["item"], "status": row["status"]}
                                                 for row in fresh]}
        # A run parked at the round cap whose fix round left head and blockers as they were: a plain Retry runs the
        # same rounds again. Send to builder carries the ruling that changes them (sd:15115). Read past `ahead`:
        # a lead that waits on its members reruns nothing, and they build fresh (review of build/sd-4553).
        if last and not finding and parked_finding(last.get("detail")) and (
                head := repeated_round(connection, last, current["item"])):
            raise BuildRefused(f"Retry refused: its last two review rounds left the same blockers at head "
                               f"{head[:12]}, so a Retry repeats them; Send to builder with a ruling on each, "
                               "or cancel it")
        # A member whose question still waits on the operator leaves this Retry, parked, as `behind` does: its
        # builder would only skip it again (sd:10819). The lead stays: its worktree holds the bundle's work, so
        # its own question refuses the Retry, which wrote nothing yet (sd:11146).
        if lead_asked := _asked(connection, [{"item": current["item"]}], since):
            raise BuildRefused(f"Retry refused: its lead sd:{current['item']} waits on question note "
                               f"#{lead_asked[current['item']]}{cap_waits(connection, lead_asked[current['item']])}; "
                               "answer it, then Retry")
        # Every member's question, the ones this Retry leaves out too: a member marked design leaves before this
        # read, and its question must still park it (lead review of build/sd-2933).
        asked = _asked(connection, [member for member in built if member["item"] != current["item"]], since)
        members = [member for member in members if member not in behind and member["item"] not in asked]
        kept = {member["id"] for member in members}
        _refuse_in_lane(connection, build, [member for member in built if member["id"] not in kept])
        for member in [member for member in built if member["id"] not in kept]:
            owns = _current(connection, member)  # read before this row's own write below
            connection.execute("UPDATE build SET status = 'cancelled', ended = ?, result = ? WHERE id = ?",
                               (stamp, f"{ALONE}{who}: {LEFT_OUT}{ran}", member["id"]))
            if not owns:  # a newer build owns the item: its state is that build's, not this bundle's
                continue
            if member["item"] in items and items[member["item"]]["status"] == "blocked":
                transition(connection, member["item"], "ready", who=who,
                           reason=f"left out of a Retry of build run {ran}")
            if _undesigned(connection, member["item"]) and member["item"] not in asked:
                unpark(connection, member["item"])  # the blocked run's park; one by hand stays (sd:12051)
                continue  # ready and unparked: the next press or pickup starts its design run
            why = (f"its question note #{asked[member['item']]} waits on the operator" if member["item"] in asked
                   else "named other items")
            park(connection, member["item"], ("ready",), stamp,
                 f"Build {member['id']} left its bundle: a Retry of build run {ran} by {who} "
                 f"{why}; item parked; Unpark it, then Build it")
        newer = [member for member in members if not _current(connection, member)]
        if newer:
            owner = connection.execute("SELECT id FROM build WHERE item = ? AND scope = ? ORDER BY id DESC "
                                       "LIMIT 1", (newer[0]["item"], SCOPE)).fetchone()["id"]
            raise BuildRefused(f"Retry refused: sd:{newer[0]['item']} has a newer build, build {owner}")
        parked = "" if finding or not last else parked_finding(last.get("detail"))
        how = f"{'Send to builder' if finding else 'Retry'} of build run {ran}"
        for member in [member for member in back if member in behind]:
            add_note(connection, member["item"], "comment", f"Build {member['id']} stays out of the Retry of build run "
                     f"{ran}: it waits on its bundle, whose branch holds its commits")
        back = [member for member in back if member not in behind]
        _refuse_held_back(connection, current["item"], members, back, since)
        queued = _queue_members(connection, members, items, lead=build, who=who, finding=finding, parked=parked,
                                how=how, verb="Retry", beside=back)
        if back and last:
            # Stamped after the lead's own queueing, so a later leave of one still reads as after it (`_strays`).
            stamp = clock()
            # The failure of the entry handed back, read before the hand-back rewrites it: the run's detail may
            # name an older one (`lane_said`, sd:14474). A draft pull request has no entry; its detail says it.
            failed = lane_said(entry[1]) if entry else last["detail"]
            told = finding or f"the lane entry failed; fix what it names: {failed}"[:2000]
            if entry:
                _hand_back(connection, entry[0], entry[1], ran, who=who, by="Retry", stamp=stamp)
            _send_back(connection, back, FINDING + told, stamp, who=who, why=how, result=how, said=how)
        return {"run": ran, "queued": queued + [{**member, "status": "queued"} for member in back]}


def _under_parks(connection, items: dict) -> dict:
    """`items` (`reads.items_by_ids`), a parked one's status the one its park left (`writes.status_under_park`)."""
    for number, row in items.items():
        if row["status"] == writes.PARKED:
            items[number] = {**dict(row), "status": writes.status_under_park(connection.execute(
                "SELECT status, fields FROM item WHERE id = ?", (number,)).fetchone())}
    return items


def _queue_members(connection, members: list[dict], items: dict, *, lead: int, who: str, finding: str, parked: str,
                   how: str, verb: str, beside: Collection[dict] = ()) -> list[dict]:
    """Queue each ended bundle member again under `lead`, its item ready and unparked, with the finding or the
    parked run's blockers as a note: Retry's and bundle drop's one path (pack sd:9709). `beside`, the members the
    caller sends back with them (`_sent_beside`), may hold a design one of these rides with."""
    queued = []
    riding = riders(connection, [member["item"] for member in [*members, *beside]])  # queued together (class pass)
    for member in members:
        unpark(connection, member["item"])  # first, so the status read is the one its run's park left (sd:11275)
        item = reads.items_by_ids(connection, [member["item"]]).get(member["item"]) if member["item"] in items else None
        if item is not None and item["status"] == "blocked":
            transition(connection, member["item"], "ready", who=who, reason=how)
        # The one writer Retry and bundle drop queue an ended code build with: a design item with no design
        # never passes it, whoever calls (class pass, review round 2 of build/sd-2922).
        if _undesigned(connection, member["item"]):
            raise BuildRefused(f"{verb} refused: {_design_first(member['item'])}")
        try:
            _item(connection, member["item"], lead=lead, riding=riding)
        except BuildRefused as refusal:
            raise BuildRefused(f"{verb} refused: {refusal}") from None
        fresh = queue_state(connection, member["id"])["revision"]
        queued.append(requeue(connection, member["id"], expected_revision=fresh, who=who))
        add_note(connection, member["item"], "comment", f"Build {member['id']} queued again by {who}: {how}",
                 harness_session=sessions.harness())
        # After the queue's note, where a lead with no earlier run starts its brief's findings (rounds 14 and 16).
        if finding:
            add_note(connection, member["item"], "comment", FINDING + finding)
        elif parked:
            add_note(connection, member["item"], "comment", REVIEWED + parked)
    return [{"id": row["id"], "item": row["item"], "status": row["status"]} for row in queued]


def drop_plan(connection, item: int, *, also: tuple[int, ...] = (), asked: int | None = None) -> dict:
    """Bundle drop (pack sd:9709): what taking `item`, and each of `also` (sd:15113), out of its ended build
    bundle moves, or BuildRefused. `asked` names the one question the waits checks pass over: the round-cap
    question the bundle's run asked on its lead, which the writes resolve (`FixSteps.split_capped`).

    The bundle must be one Retry takes. The kept members are its other open members, under a new lead on a new
    branch and worktree beside the old ones, which keep the dropped item's work and its ignored files: a drop in
    place left those for the kept bundle's next builder (round 13); `drop_reserve` reserves its id. `revision` is
    the lead's, which `drop_writes` checks again before it writes."""
    dropped = list(dict.fromkeys((item, *also)))
    rows = {}
    for one in dropped:
        rows[one] = connection.execute("SELECT id, parent, result FROM build WHERE item = ? AND scope = ? "
                                       "ORDER BY id DESC LIMIT 1", (one, SCOPE)).fetchone()
        if rows[one] is None:
            raise BuildRefused(f"Drop refused: sd:{one} has no build")
        if rows[one]["parent"] is not None and (rows[one]["result"] or "").startswith(ALONE):
            raise BuildRefused(f"Drop refused: sd:{one} left its bundle already; Build it to build it alone")
    row = rows[item]
    gone = {each["id"] for each in rows.values()}
    lead = row["parent"] or row["id"]
    current = queue_state(connection, lead)
    last = current["run"]
    state = retry_state(connection, last, held=True) if last else {"allowed": False, "reason": "it never ran"}
    # A bundle whose lane entry failed ends `done` with its run `lane_failed`: it drops too, once that entry ended
    # failed or skipped, and the writes hand it back as Fix does, so a lane Retry cannot merge the old branch
    # (sd:12294). Read by key alone: the entry's body moves when the writes hand it back.
    entry = None
    if last and last["outcome"] == "lane_failed" and current["status"] == "done" and last["released_at"]:
        try:
            entry = _failed_entry(connection, last)[0]
        except BuildRefused as refused:
            raise BuildRefused(f"Drop refused: {refused}") from None
    elif not state["allowed"]:
        raise BuildRefused(f"Drop refused: {state['reason']}")
    # Only the open round-cap question this run asked on the lead passes, and only unanswered: an answer
    # given before the writes rules the whole bundle, so the split refuses then (sd:15113).
    if asked is not None and not cap_question(connection, asked, current["item"], last["id"] if last else ""):
        raise BuildRefused(f"Drop refused: note #{asked} is no open round-cap question of build run "
                           f"{last['id'] if last else 'none'} on sd:{current['item']}")
    # As Retry: a run's own question on the lead holds the whole bundle, the dropped item and the kept ones
    # (sd:13852). Refused here, before the split, and again as `drop_writes` reads the plan before its first write.
    if waiting := bundle_asked(connection, current["item"], passing=asked):
        raise BuildRefused(f"Drop refused: its lead sd:{current['item']} {waiting}; answer it, then Drop")
    # A lane entry on another branch holds the item's work (`held_elsewhere`, a hand split's own entry): that
    # entry ships it, so a build of it alone would ship it twice (lead review of build/sd-3059).
    # Nor one a run or teammate holds: parked on its question, it skips the queue that refused it (sd:13170).
    for one in dropped:
        if held_elsewhere(connection, one, last["branch"]):
            raise BuildRefused(f"Drop refused: a lane entry on another branch holds sd:{one}'s work; let it end first")
        if away := _worked_elsewhere(connection, one, last["branch"]):
            raise BuildRefused(f"Drop refused: sd:{one} is in progress on {away}; move it to ready first")
        if holder := _held(connection, one):
            raise BuildRefused(f"Drop refused: {holder}")
    members = _members(connection, lead, current["status"])
    # A lane-failed bundle's rows all stay `done`, whatever its items did since: a member taken to planning and
    # back kept its row and replayed its old commits. Its members are the ones Fix sends back, in_progress and no
    # newer build's (`_send_back_candidates`), the lead too, none a hand split moved to an entry of its own; and
    # its lead when done, the way out of a bundle whose lead landed by hand (class pass of pack sd:12143). The lead
    # takes the members' test: kept whatever it did since, it replayed its commits (lead review of build/sd-3059).
    if entry is not None:
        done_lead = _done(_under_parks(connection, reads.items_by_ids(connection, [current["item"]])),
                          current["item"])
        members = [member for member in members if done_lead and member["id"] == lead] + [
            member for member in _send_back_candidates(connection, dict(last))
            if not held_elsewhere(connection, member["item"], last["branch"])]
    # A done lead's own transition cancels its blocked row (`cancel_unwanted_blocked`) and leaves its members
    # blocked: the bundle ended blocked, so its members are the lead and the blocked rows. A cancelled member row
    # is not one: its item went to planning (and maybe back) after the run (lead review).
    if current["status"] == "cancelled" and _done(_under_parks(connection, reads.items_by_ids(
            connection, [current["item"]])), current["item"]):
        # With no blocked row left, a cancelled member cannot say which way it went, so none is kept: the drop
        # refuses below and writes nothing.
        members = [member for member in members if member["id"] == lead] + _members(connection, lead, "blocked")
    for one in dropped:
        if rows[one]["id"] not in {member["id"] for member in members}:
            raise BuildRefused(f"Drop refused: sd:{one} is not a {current['status']} member of build {lead}")
    # Each status under its park (sd:11275): a member parked from planning read `parked`, was kept, and the
    # queue refused the drop on its park (class pass of pack sd:12143).
    items = _under_parks(connection, reads.items_by_ids(connection, [member["item"] for member in members]))
    # Nor is one a lane entry elsewhere holds kept, in any bundle: its commits ship with that entry. Nor one in
    # progress on another branch: kept, it would go to ready under the new lead (sd:15480).
    # Nor a member whose question since the run's claim waits: the new lead's claim, reading questions from its own
    # start, delivered it unanswered. Set aside and parked, as Retry (`drop_writes`, sd:13170); taken by id below.
    since, ids = asked_since(connection, lead, last["run"]), [member["item"] for member in members]
    waits = own_asked(connection, ids, since, asked) if asked is not None else set(_asked(connection, members, since))
    kept = [member for member in members if member["id"] not in gone and member["item"] not in waits
            and (member["item"] not in items or items[member["item"]]["status"] not in UNBUILT)
            and not held_elsewhere(connection, member["item"], last["branch"])
            and not _worked_elsewhere(connection, member["item"], last["branch"])]
    # As Retry: a done lead kept as the parent would not lead the claim, which would start a member's own branch
    # and skip the cherry-picked one (round 2). Dropping the lead itself is the way out.
    if lead not in gone and _done(items, current["item"]):
        raise BuildRefused(f"Drop refused: its lead sd:{current['item']} is done")
    if not kept:
        raise BuildRefused(f"Drop refused: sd:{item} is the only open item of build {lead}; Retry or cancel it")
    # Each kept member's own bundle questions, and the dropped item's, which builds alone, before the split: the
    # queue reads them too (`_press_refusal`), past the split's writes (blocker 2 of ruling #140985).
    for each in (*dropped, *(member["item"] for member in kept)):
        if waiting := bundle_asked(connection, each, passing=asked):
            raise BuildRefused(f"Drop refused: item {each} {waiting}; answer it, then Drop")
    # A design ships with code (`design_only_delivery`): one dropped builds alone, and a kept bundle of designs
    # alone leads one; either run blocks at delivery (review of sd:10096). A done design builds no more,
    # and dropping a done lead is the way to the kept commits once main delivers it (`done` below).
    for one in dropped:
        if aboard(connection, [one]) and not _done(items, one):
            raise BuildRefused(f"Drop refused: sd:{one} is a design, which ships with its bundle's code; "
                               f"move it to planning to take it out")
    if aboard(connection, [member["item"] for member in kept]) == {member["item"] for member in kept}:
        raise BuildRefused(f"Drop refused: build {lead} keeps only design items without sd:{item}, and a design "
                           f"ships with code; Retry or cancel it")
    # A kept member marked design since has no design: its design run comes first, never this code bundle
    # (review round 2 of build/sd-2922). Retry of the bundle leaves it out; then drop.
    for member in kept:
        if _undesigned(connection, member["item"]):
            raise BuildRefused(f"Drop refused: {_design_first(member['item'])}")
    # As Retry: a kept member whose item a newer build owns would resume this older branch over that work.
    for member in kept:
        if not _current(connection, member):
            owner = connection.execute("SELECT id FROM build WHERE item = ? AND scope = ? ORDER BY id DESC "
                                       "LIMIT 1", (member["item"], SCOPE)).fetchone()["id"]
            raise BuildRefused(f"Drop refused: sd:{member['item']} has a newer build, build {owner}")
    # The kept work stays in the run's repository: a kept item moved since would queue where no claim resumes it,
    # as the claim blocks a member away from its bundle's work (round 24).
    for member in kept:
        now = items[member["item"]]["repo"] if member["item"] in items else None
        if now is None or not paths.same(now, last["repo"]):
            raise BuildRefused(f"Drop refused: sd:{member['item']} moved to {now or 'no repository'}, away from "
                               f"build run {last['id']}'s work in {last['repo']}; move it back first")
    # The kept work is in the new worktree on the machine that ran the run, not on the repo's lane as it reads now:
    # the drop runs there, and the new lead, which never ran, must route there (round 12). A lane moved since would
    # claim it elsewhere, fresh.
    ran_on = run_host(last["owner"])
    if ran_on not in lane_hosts(connection):
        raise BuildRefused(f"Drop refused: build run {last['id']} ran on {ran_on or 'the hub'}; "
                           f"drop it on {ran_on or 'the hub'}")
    lane = connection.execute("SELECT repo.lane_host FROM repo WHERE repo.path = ?", (last["repo"],)).fetchone()
    # Routed as the ended bundle: one the hub built for a satellite's lane builds on the hub again (sd:10319).
    claims = _route(connection, lane["lane_host"] if lane else None, lead)
    if claims != lane_of(connection, ran_on):
        raise BuildRefused(f"Drop refused: its kept items would build on {claims or 'the hub'}, but build run "
                           f"{last['id']} ran on {ran_on or 'the hub'}, which holds their work; Retry it whole")
    # Every item the bundle built that is not kept, as Retry reads who leaves from the run's membership: a member
    # cancelled out before (`ALONE`, round 3) or moved to planning (`UNBUILT`, round 8). Its commits stay on the old
    # branch, and the split must not carry them. Nor a done member's: reopened before enqueue, its replayed
    # `Closes:` would close it again (pack sd:9863 review).
    built = [one["item"] for one in connection.execute(
        "SELECT item FROM build WHERE (id = ? OR parent = ?) AND scope = ?", (lead, lead, SCOPE))]
    # The stored repo is a key (`~/...`); git needs the disk path, as `Supervisor` expands it (round 3).
    repo, work = paths.expand(last["repo"]), Path(last["work_path"])
    states = _under_parks(connection, reads.items_by_ids(connection, built))
    return {"item": item, "build": row["id"], "lead": lead, "kept": kept, "run": last["id"],
            "also": dropped[1:], "builds": sorted(gone), "asked": asked,
            "aside": sorted(set(built) - {member["item"] for member in kept} | set(dropped)),
            "built": sorted(set(built)),
            # A done member's commits stay aside only once the base delivers it (`sd_bundle_drop`, sd:10021);
            # so do a dropped done item's: a kept commit may need them (review of sd:10096).
            "done": sorted(one for one in set(built) - {member["item"] for member in kept}
                           if one in states and states[one]["status"] == "done"),
            "revision": current["revision"], "repo": str(repo), "work": str(work), "branch": last["branch"],
            "lane_entry": entry}


def lane_said(entry: dict) -> str:
    """How lane entry `entry` ended, as the watch writes it in a `lane_failed` run's detail (`LANE_ENTRY`): its
    reason, else its code. A send-back with no finding tells its builder this of the entry it hands back, read
    before `_hand_back` rewrites it: the run's detail names the entry the watch read, and a lane Retry of it since
    may have failed otherwise (sd:14474)."""
    return (f"lane entry {entry.get('id')} {entry.get('status')}: "
            f"{entry.get('reason') or entry.get('code') or 'no reason'}")


def _failed_entry(connection, last: dict, *, actor: str = "Drop") -> tuple[str, dict]:
    """The lane entry a `lane_failed` run's detail names, and its key, as Fix reads it: failed or skipped, or
    cancelled, as closing a done lead cancels its entry (`writes.cancel_done_lane`), which a lane Retry may still
    take at its head; one handed back already refuses (class pass of pack sd:12143). `actor`: Drop, or the Retry
    that sends a lane-failed member back (`_sent_beside`)."""
    named = LANE_ENTRY.match(last["detail"] or "")
    return _lane_entry(connection, last["branch"], named.group(1) if named else None, actor=actor,
                       takes=("failed", "skipped", "cancelled"))


def drop_reserve(connection, plan: dict) -> dict:
    """`plan` with its new lead: the drop queues the kept items as fresh rows under it, so the ended run keeps its
    members by `parent` (round 10). Its id names the branch and worktree the split makes, so it is reserved by a
    committed row before the split: a predicted `MAX(id) + 1` went to a build queued meanwhile, whose branch and
    worktree the refused drop's undo then removed (round 14). `drop_writes` makes the row the lead; a drop that
    does not commit deletes it (`drop_release`)."""
    with transaction(connection):
        new = connection.execute(
            "INSERT INTO build (role, status, scope, result) VALUES ('author', 'cancelled', ?, ?)",
            (RESERVED, f"reserved by a bundle drop of sd:{plan['item']}")).lastrowid
    return {**plan, "new_lead": new, "new_work": str(worktree(plan["repo"], new, root=Path(plan["work"]).parent)),
            "new_branch": branch(new)}


def drop_release(connection, plan: dict) -> None:
    """Delete the row `drop_reserve` made for a drop that did not commit."""
    with transaction(connection):
        connection.execute("DELETE FROM build WHERE id = ? AND scope = ?", (plan["new_lead"], RESERVED))


def drop_writes(connection, plan: dict, *, who: str, note: str, left: dict[int, str],
                design: dict[str, str] | None = None) -> list[dict]:
    """Bundle drop's writes, once its branch holds the kept commits alone (pack sd:9709), in one transaction: the
    dropped members leave their bundle (`ALONE`), the kept members queue as fresh rows under the new lead with
    `note` as the finding, and each dropped item queues alone as a fresh build, its `left` note on it. A round-cap
    split resolves its question first (`asked`, sd:15113), and an auto-pickup bundle's builds stay its (`picked`).
    A dropped item `design` has a question for, by its id, parks on it in place of its build (sd:16342).
    Each queued build, the kept first."""
    with transaction(connection):
        # The whole plan, read again: a kept member moved and back during the split keeps the lead's revision (round 10).
        if drop_plan(connection, plan["item"], also=tuple(plan["also"]), asked=plan["asked"]) != {
                key: plan[key] for key in plan if key not in RESERVED_KEYS}:
            raise BuildRefused(f"Drop refused: build {plan['lead']} changed since the drop read it; drop again")
        stamp, lead = clock(), plan["new_lead"]
        dropped = [plan["item"], *plan["also"]]
        auto = plan["asked"] is not None and picked(connection, plan["lead"])
        if plan["asked"] is not None:
            # Before the queue reads it: open on the lead, it would hold every dropped item's own build.
            resolve_note(connection, plan["asked"])
            on = connection.execute("SELECT item FROM note WHERE id = ?", (plan["asked"],)).fetchone()[0]
            add_note(connection, on, "comment", f"Round-cap split: question note #{plan['asked']} resolved. "
                     f"{', '.join(f'sd:{one}' for one in dropped)} "
                     f"{'left on a design question' if design else 'build alone from the base'}; the "
                     f"{'other' if design else 'capped'} members build on build {lead}, whose run asks the "
                     f"round-cap question again past its review (sd:15113)")
        if plan["lane_entry"]:
            _hand_back(connection, *_failed_entry(connection, run(connection, plan["run"])), plan["run"], who=who,
                       by="Drop", stamp=stamp)
        # Off the branch only a dropped item's block or its run's lifts, read before its row is cancelled (sd:15479).
        lifts = {one for one in plan["aside"] if one in dropped or _build_blocked(connection, one) is not None}
        for gone in {*plan["builds"], plan["lead"]}:  # a lead set aside ends the old bundle too (sd:13170)
            connection.execute("UPDATE build SET status = 'cancelled', ended = ?, result = ? WHERE id = ?",
                               (stamp, f"{ALONE}{who}: {DROPPED}{plan['run']}", gone))
        # The old rows stay in the ended run's bundle, cancelled (`ALONE`) at its last run's count, which `run` reads.
        members: list[dict] = []
        for member in plan["kept"]:
            connection.execute("UPDATE build SET status = 'cancelled', ended = ?, result = ? WHERE id = ?",
                               (stamp, f"{ALONE}{who}: {DROPPED}{plan['run']}", member["id"]))
            if not members:  # the reserved row becomes the lead
                made = connection.execute(
                    "UPDATE build SET item = ?, lane = 'parallel', budget_minutes = ?, scope = ?, run_count = 1, "
                    "result = NULL WHERE id = ? AND scope = ?", (member["item"], BUDGET_MINUTES, SCOPE, lead, RESERVED))
                if made.rowcount != 1:
                    raise BuildRefused(f"Drop refused: the reserved build {lead} is gone; drop again")
                members.append({"id": lead, "item": member["item"]})
                continue
            cursor = connection.execute(
                "INSERT INTO build (item, role, status, parent, lane, budget_minutes, scope, run_count) "
                "VALUES (?, 'author', 'cancelled', ?, 'parallel', ?, ?, 1)",
                (member["item"], lead, BUDGET_MINUTES, SCOPE))
            members.append({"id": int(cursor.lastrowid), "item": member["item"]})
        items = reads.items_by_ids(connection, [*dropped, *(member["item"] for member in members)])
        how = DROP_HOW.format(item=plan["item"]) + plan["run"]
        # A lane-failed bundle's items wait in_progress for Fix, where a blocked bundle's wait blocked (sd:12294).
        # A run's park is lifted first, as `_queue_members` lifts it, so the status read is the one it left: read
        # raw, a parked member stayed in_progress and the queue refused the drop (class pass of pack sd:12143).
        for member in members if plan["lane_entry"] else ():
            unpark(connection, member["item"])
            if member["item"] in items and connection.execute(
                    "SELECT status FROM item WHERE id = ?", (member["item"],)).fetchone()[0] == "in_progress":
                transition(connection, member["item"], "ready", who=who, reason=how)
        items = reads.items_by_ids(connection, list(items))
        if auto:
            add_note(connection, members[0]["item"], "comment", f"Build {lead} queued by {PICKUP}")
        queued = _queue_members(connection, members, items, lead=lead, who=who, finding=note, parked="",
                                how=how, verb="Drop")
        # Each item the drop leaves off the kept branch ends ready, its old branch cleared, so the next build takes
        # it on its own: dropped members sat in_progress on the old branch for days (pack sd:10167). One whose
        # branch names another build is that build's; a done one keeps its record. So is one a newer build or a
        # live teammate owns (`_ours`), whatever its branch field says (review of build/sd-1654).
        marks = ", ".join("?" for _ in plan["aside"])
        # A member set aside whose question since the run's claim still waits on the operator parks, as Retry
        # parks one (`_asked`, sd:10819): set ready and unparked, auto-pickup built it before the answer, as the
        # enqueue had blocked it for that question (class pass of pack sd:12143).
        questions = _asked(connection, [{"item": one} for one in plan["aside"] if one not in dropped],
                       run(connection, plan["run"])["asked_since"])
        for row in connection.execute(f"SELECT id, status, branch FROM item WHERE id IN ({marks}) "
                                      "AND status != 'done'", plan["aside"]).fetchall():
            # One a lane entry on another branch holds is that entry's: left as it is (lead review of
            # build/sd-3059), as one a newer build or a live teammate owns.
            if row["id"] not in dropped and (not _ours(connection, row["id"], plan["lead"])
                                              or held_elsewhere(connection, row["id"], plan["branch"])):
                continue
            # Work in progress on another branch stays as it is, its park too (sd:15480); its build row still leaves.
            away = _worked_elsewhere(connection, row["id"], plan["branch"])
            # A run's park is lifted to read the status it left, and set again from ready (sd:11275).
            lifted = not away and unpark(connection, row["id"])
            # Under a park by hand, which stays, the move lands under it, as `_leave` moves one.
            status = writes.status_under_park(connection.execute(
                "SELECT status, fields FROM item WHERE id = ?", (row["id"],)).fetchone())
            by_hand = away or (status == "blocked" and row["branch"] != plan["branch"] and row["id"] not in lifts)
            if status in ("in_progress", "blocked") and not by_hand:
                transition(connection, row["id"], "ready", who=who, reason=how)
            if row["id"] in questions and not by_hand:
                park(connection, row["id"], ("ready",), stamp,
                     f"Left its bundle in a {how}: its question note #{questions[row['id']]} waits on the operator; "
                     "item parked; Unpark it, then Build it")
            elif lifted and row["id"] not in dropped:
                park(connection, row["id"], ("ready",), stamp)
            # Its blocked row leaves the bundle with it: left, a stale blocked build showed in today.builds for
            # an item set aside ready (sd:12977).
            connection.execute("UPDATE build SET status = 'cancelled', ended = ?, result = ? WHERE item = ? "
                               "AND (id = ? OR parent = ?) AND scope = ? AND status = 'blocked'",
                               (stamp, f"{ALONE}{who}: {DROPPED}{plan['run']}", row["id"], plan["lead"],
                                plan["lead"], SCOPE))
            if row["branch"] == plan["branch"]:  # by id, whatever its branch says; one named since is theirs
                set_item_fields(connection, row["id"], branch=None)
        for one in dropped:
            # A done lead leaves its bundle and nothing more: there is nothing left to build (pack sd:9863).
            if _done(items, one):
                continue
            unpark(connection, one)
            if connection.execute("SELECT status FROM item WHERE id = ?", (one,)).fetchone()[0] == "blocked":
                transition(connection, one, "ready", who=who, reason=how)
            add_note(connection, one, "comment", left[one])
            if design and str(one) in design:
                add_note(connection, one, "question", design[str(one)])
            if waiting := asked(connection, one):  # parked on its own question, not queued past it (sd:13170)
                park(connection, one, ("ready",), stamp, f"Left its bundle in a {how}: it {waiting}; item parked; "
                     "answer it, then Build it")
                continue
            alone = queue(connection, [one], who=PICKUP if auto else who)
            # Built alone: a claim takes a row that counts a run as its own bundle (`_bundle`); no run row backs it.
            connection.execute("UPDATE build SET run_count = 1 WHERE id = ?", (alone[0]["id"],))
            queued += [{"id": row["id"], "item": row["item"], "status": row["status"]} for row in alone]
        return queued


def _worked_elsewhere(connection, item: int, branch: str) -> str | None:
    """The branch other than `branch` that `item` is in progress on, under a park too, or None (sd:15480)."""
    row = connection.execute("SELECT status, fields, branch FROM item WHERE id = ?", (item,)).fetchone()
    if row is None or row["branch"] == branch or writes.status_under_park(row) != "in_progress":
        return None
    return row["branch"] or None


def _ours(connection, item: int, lead: int) -> bool:
    """Whether build `lead`'s bundle still owns `item`: no newer build of it stands (`_current`) and no run or
    live teammate holds it (`_held`)."""
    row = connection.execute("SELECT id, item FROM build WHERE item = ? AND (id = ? OR parent = ?) "
                             "AND scope = ? ORDER BY id DESC LIMIT 1", (item, lead, lead, SCOPE)).fetchone()
    return row is not None and _current(connection, dict(row)) and _held(connection, item) is None


def drop_committed(connection, plan: dict) -> bool:
    """Whether `drop_writes` of `plan` committed: its dropped member reads cancelled out of this run's bundle. An
    interrupt after the commit must keep the branch the queued builds read (round 7)."""
    row = connection.execute("SELECT status, result FROM build WHERE id = ?", (plan["build"],)).fetchone()
    return (row is not None and row["status"] == "cancelled"
            and (row["result"] or "").endswith(f": {DROPPED}{plan['run']}"))


def left(connection, branch: str, items) -> set[int]:
    """Of `items`, each a member an operator cancelled on its own (`ALONE`) out of the build bundle whose run
    published `branch` (`branch_run`). A lane entry on that branch neither closes nor demands one, whatever its
    commits, title or body say: an older run's `Closes:` trailer may still cite it (review rounds 4 and 5 of sd:9222).
    The branch names the bundle whichever member the entry claims first, and a fresh build of the member elsewhere
    is another bundle and another branch; an entry on any other branch reads nothing here. The lead counts too: a
    bundle drop cancels it out (`ALONE`) when it leaves its branch (pack sd:9709, round 14)."""
    run = branch_run(connection, branch) if branch else None
    if run is None:
        return set()
    wanted = set(items)
    return {row["item"] for row in connection.execute(
        f"SELECT item FROM build WHERE (id = ? OR parent = ?) AND scope = ? "
        f"AND COALESCE(result, '') LIKE '{ALONE}%'",
        (run["build"], run["build"], SCOPE)) if row["item"] in wanted}


def left_out(connection, lead: int) -> list[tuple[int, int]]:
    """`(item, run)` of each member of build `lead` a subset Retry left out (`LEFT_OUT`), `run` the number of the
    run that Retry retried: what the branch and worktree held when the next run started may hold that item's
    work (pack sd:9581)."""
    left = []
    for row in connection.execute(
            "SELECT item, result FROM build WHERE parent = ? AND scope = ? AND result LIKE ? ORDER BY id",
            (lead, SCOPE, f"{ALONE}%: {LEFT_OUT}%")):
        # A run of another build, the ended run a drop's kept lead keeps the work of, reads as run 0: the
        # lead's first run is the first after the Retry (review of build/sd-1306).
        retried = connection.execute("SELECT run FROM runner_run WHERE id = ? AND build = ?",
                                     (row["result"].rsplit(LEFT_OUT, 1)[1], lead)).fetchone()
        left.append((row["item"], retried["run"] if retried else 0))
    return left


def left_mark(connection, lead: int) -> str:
    """The tail a member leaving build `lead`'s bundle on its own (`ALONE`) ends its result with, ": LEFT_OUT<run>"
    of the lead's latest run, so the next run's split check reads the branch for its commits, as after a subset
    Retry; "" when the lead never ran (round 21)."""
    ran = connection.execute("SELECT id FROM runner_run WHERE build = ? ORDER BY run DESC LIMIT 1",
                             (lead,)).fetchone()
    return f": {LEFT_OUT}{ran['id']}" if ran else ""


def split(connection, lead: int) -> str:
    """Where build `lead` stands after its latest subset Retry (pack sd:9581): "" when none left a member out;
    "unread" until a run after it checked its branch; "clear" once one found no earlier work there (it recorded
    its start head, `base_head`); "held" once one found some (its detail carries SPLIT). Held is for good: a rebase
    or rebuild gives the earlier changes new ids, so no later git state proves them gone."""
    left = left_out(connection, lead)
    if not left:
        return ""
    runs = connection.execute("SELECT detail, base_head FROM runner_run WHERE build = ? AND run > ?",
                              (lead, max(run for _, run in left))).fetchall()
    if any(SPLIT in (run["detail"] or "") for run in runs):
        return "held"
    return "clear" if any(run["base_head"] for run in runs) else "unread"


def split_held(connection, item: int, selected: Collection[int] = (), *, moved: Collection[int] = ()) -> bool:
    """Whether the build bundle Build reads for `item` (`_retry_row`) is held after a split (`split`): Build takes
    it fresh, blocked as it is, on a new branch; Retry refuses that bundle (pack sd:9581). The same row Retry
    would take, not merely the newest, which may be a cancelled build (review of sd:9788), read with the Build's
    `selected` items when it has some, so a bundle the press narrowed to is the one read (build/sd-1654)."""
    row = _retry_row(connection, item, selected, moved=moved)
    return (row is not None and row["status"] in AGAIN and not _alone(connection, row["id"])
            and split(connection, row["parent"] or row["id"]) == "held")


def queued_members(connection, lead: int) -> list[tuple[int, int]]:
    """`(build, item)` of each queued member of a build `lead`: what a cancel of the queued lead cancels and
    parks with it, and what its confirm names (sd:9222)."""
    return [(row["id"], row["item"]) for row in connection.execute(
        "SELECT id, item FROM build WHERE parent = ? AND status = 'queued' AND scope = ? ORDER BY id",
        (lead, SCOPE))]


def blocked_members(connection, lead: int) -> list[tuple[int, int]]:
    """`(build, item)` of each blocked member still in build `lead`'s bundle (`_in_group`): what a cancel of
    the blocked lead ends with it, so one verb releases a stale blocked bundle and no member leaves it on its own
    (`ALONE`), which would refuse its branch's enqueue (sd:11049)."""
    return [(row["id"], row["item"]) for row in connection.execute(
        "SELECT id, item FROM build WHERE parent = ? AND status = 'blocked' AND scope = ? "
        f"AND {_in_group()} ORDER BY id", (lead, SCOPE))]


def _alone(connection, build: int) -> bool:
    """Whether an operator cancelled this bundle member on its own (`ALONE`)."""
    row = connection.execute("SELECT result FROM build WHERE id = ?", (build,)).fetchone()
    return row is not None and (row["result"] or "").startswith(ALONE)


def _dropped(connection, lead: int) -> bool:
    """Whether a bundle drop ended the bundle of build `lead`: it took the lead out, or moved it under a new one.
    A member the drop left as it was (done, or held by another lane entry) has no `ALONE` of its own, yet no
    Retry or Drop takes that bundle (sd:13934). A lead its run skipped reads `ALONE` too, but its bundle stands."""
    row = connection.execute("SELECT result FROM build WHERE id = ?", (lead,)).fetchone()
    result = (row["result"] or "") if row else ""
    return result.startswith(ALONE) and re.search(rf"{DROPPED}[0-9a-f]{{32}}\Z", result) is not None


def _unbuilt(items: dict, item: int) -> bool:
    """Whether `item` wants no build (`UNBUILT`): done, or back in planning (pack sd:10113)."""
    return item in items and items[item]["status"] in UNBUILT


def _build_blocked(connection, item: int) -> str | None:
    """When the build run that blocked `item` reads questions from (`asked_since`), if `item`'s block
    is that build's, which a Build lifts; else None. The block is the build's while that build ended
    blocked and the item's latest status change is the build's move to blocked with that build's
    reason. A block someone wrote after it, an operator's hold, is not the build's (review of build/sd-1867)."""
    row = connection.execute("SELECT id, parent, status, result FROM build WHERE item = ? AND scope = ? "
                             "ORDER BY id DESC LIMIT 1", (item, SCOPE)).fetchone()
    if row is None or row["status"] != "blocked" or not row["result"]:
        return None
    moved = _last_move(connection, item)
    if moved is None or re.fullmatch(r"\w+ -> blocked by build(?:, under its park)?: " + re.escape(row["result"]),
                                     moved, re.DOTALL) is None:
        return None
    lead = row["parent"] or row["id"]
    number = _blocking_run(connection, lead, row["result"])
    # A block that names no run of its bundle reads every question: no time stands in for the run.
    return asked_since(connection, lead, number) if number is not None else ""


def _last_move(connection, item: int) -> str | None:
    """The body of `item`'s newest status change that moved its work, or None: a park and the lift that returns it
    to the status it left, by a build or by hand, set it aside and back and move nothing (sd:11275), as does a park
    not lifted yet. A lift to another status than the park left is the move."""
    returned = None
    for (body,) in connection.execute("SELECT body FROM note WHERE item = ? AND kind = 'status_change' "
                                      "ORDER BY id DESC", (item,)):
        body = body or ""
        if lift := re.match(r"parked -> (\w+) by ", body):
            if returned is not None:
                return body
            returned = lift[1]
            continue
        if parked := re.match(r"(\w+) -> parked by ", body):
            if returned is not None and returned != parked[1]:
                return body
            returned = None
            continue
        # A move made under the park (`writes._move_under_park`) set the status the lift returned to: it is the move.
        return body if returned is None or body.partition(" by ")[0].endswith(f" -> {returned}") else None
    return None


def _detached(run) -> bool:
    """Whether `run` is a removed repository's (sd:2581): Retry has no old work to resume, so its items build fresh."""
    return bool(run) and run["repo"] is None and bool(run["detached_from"])


def _rebuild_since(connection, item: int) -> str | None:
    """`_build_blocked` for an item a fresh Build may take blocked: its bundle Retry no longer takes, as
    its lead ended otherwise or its lead's item is done (the code shipped without it, pack sd:10294).
    The dashboard's press and dialog read it through `_item`, as Build by item does (review of sd-1867)."""
    since = _build_blocked(connection, item)
    if since is None:
        return None
    row = connection.execute("SELECT id, parent FROM build WHERE item = ? AND scope = ? "
                             "ORDER BY id DESC LIMIT 1", (item, SCOPE)).fetchone()
    state = queue_state(connection, row["parent"] or row["id"])
    # After a hand split Retry refuses and every item builds fresh, the blocked lead included (`split_left`, lead
    # review at 43ee9ad55).
    away = split_left(connection, item)
    if (state["status"] == "blocked" and not _done(reads.items_by_ids(connection, [state["item"]]), state["item"])
            and not _detached(state["run"]) and away is None):
        return None  # Retry of the bundle resumes its branch
    if away is not None and _split_holds(connection, item, away):
        return None  # its own lane entry or open pull request holds its work: no fresh Build (lead review at 35f1fd0c8)
    return since


def _answered(connection, item: int, since: str) -> None:
    """Refuse while a question the blocking run raised, on `item` or on its bundle's lead (`bundle_asked`), still
    waits on the operator."""
    if asked := open_question(connection, [item], since, pending=True):
        raise BuildRefused(f"item {item} waits on question note #{asked['id']}{cap_waits(connection, asked['id'])}; "
                           "answer it, then Build it")
    if waiting := bundle_asked(connection, item):
        raise BuildRefused(f"item {item} {waiting}; answer it, then Build it")


def _blocking_run(connection, lead: int, reason: str) -> int | None:
    """The number of the run of `lead` that a build block's `reason` names, or None. Every block a run writes
    (`_block`) begins `build run <id> `, so the run is read by its id, never by time or as the newest: a
    lane Fix runs the bundle again after it, even in the block's own second, and did not build the blocked
    item, so its start would hide the question the item waits on (class pass of build/sd-1867)."""
    named = re.match(r"build run ([0-9a-f]{32}) ", reason)
    row = named and connection.execute("SELECT run FROM runner_run WHERE id = ? AND build = ?",
                                       (named.group(1), lead)).fetchone()
    return row["run"] if row else None


def _bound(connection, items: list[int], queued: list[dict], expected: str) -> None:
    """Refuse unless every build the press queued builds on `expected`, its lead's branch, and every item in
    `items` is among them: read from what was queued, not predicted, since a Retry's split or a fresh Build
    queues on another branch (review of build/sd-2260). The caller's transaction undoes the press."""
    on = {}
    for entry in queued:
        row = connection.execute("SELECT id, parent FROM build WHERE id = ?", (entry["id"],)).fetchone()
        on[entry["item"]] = branch(row["parent"] or row["id"])
    for item, built in on.items():
        if built != expected:
            raise BuildRefused(f"sd:{item} would build on {built}, not the expected branch {expected}; read it "
                               "again")
    for item in items:
        if item not in on:
            raise BuildRefused(f"sd:{item} queues no build on the expected branch {expected}; read it again")


def _part(connection, lead: int, status: str, selected: Collection[int],
          moved: Collection[int] = ()) -> set[int] | None:
    """The `only` a Build of `selected` hands `retry` for build `lead`'s bundle in `status`: the bundle items
    it names whose row Build reads for the item (`_reads`), when two or more; None, the whole bundle, otherwise.
    One named item is the row's Retry of its whole bundle, and a part must name the lead (pack sd:9581).
    `_retry_takes` reads it and `queue_again` writes it, with the same inputs, so the press runs the Retry its
    read chose (lane cases 1 to 3, review of build/sd-1654). A done member counts as named: `retry` skips it, but
    the press named a part, so an unnamed open member must not ride along (review of build/sd-1654, build.py:1209).
    `moved`, the items this press's `_leave_moved` took out of their bundle, count as named, then leave the part:
    that leave turned a part into the whole bundle and queued an unnamed member (sd:13101). A member that left
    before the press is not in it (review of build/sd-3418). A lane-failed run's delivered members, which Retry
    sends back (`lane_failed_beside`), count as named too (lead review of build/sd-3798)."""
    # The press decides part or whole; a member marked design since then leaves the part, as Retry leaves it out,
    # and its design run is its own fresh Build (review round 3 and lane review of build/sd-2933).
    chosen = set(selected)
    detached = [dict(row) for row in connection.execute(
        f"SELECT id, item FROM build WHERE parent = ? AND scope = ? AND COALESCE(result, '') LIKE '{ALONE}%'",
        (lead, SCOPE)) if row["item"] in set(moved) and row["item"] in chosen]
    beside = lane_failed_beside(connection, queue_state(connection, lead)["run"])
    named = {member["item"] for member in _members(connection, lead, status) + beside + detached
             if member["item"] in chosen and _reads(connection, member)}
    kept = named - {member["item"] for member in detached}
    head = connection.execute("SELECT item FROM build WHERE id = ?", (lead,)).fetchone()
    if len(named) < 2 or head is None:
        return None
    if kept != named and len(kept) < 2:
        # A moved member left one named item, or none. Two or more read above as the press names them without
        # it, the lead among them or not (review round 3 of build/sd-3418). One that is not the lead is that
        # member's press, its whole bundle's Retry (review of build/sd-3336). The lead alone is the part, no
        # unnamed member riding along (sd:13101), unless it waits on a member: then the whole Retry, which frees
        # that member, where the part's would refuse the lead (review of build/sd-3418).
        current = [member for member in _open_members(connection, lead, status) if _current(connection, member)]
        if kept != {head["item"]} or _inside(connection, head["item"], current)[0]:
            return None
    return {item for item in kept if not _undesigned(connection, item)}


def _past_cancel(rows: list):
    """Of an item's build rows, newest first: the newest that ran, when the newest was cancelled before it ran;
    None otherwise. The one rule for the row `_retry_row` reads past a cancelled press, which `_retry_takes`
    reads too for each member a press names (class pass, review of build/sd-1654). A press refused before a
    claim (blocked, never ran) is not read past: its item builds fresh."""
    if rows and rows[0]["status"] == "cancelled" and not rows[0]["run_count"]:
        return next((row for row in rows[1:] if row["run_count"]), None)
    return None


def _reads(connection, member: dict) -> bool:
    """Whether Build reads bundle `member`'s row for its item (`_retry_row`): it is the item's newest build, or
    the newest that ran under one cancelled before it ran. `queue_again` hands `retry` only such items."""
    rows = connection.execute("SELECT id, status, run_count FROM build WHERE item = ? AND scope = ? "
                              "ORDER BY id DESC", (member["item"], SCOPE)).fetchall()
    return member["id"] in (rows[0]["id"], (_past_cancel(rows) or rows[0])["id"])


def _leave_moved(connection, item: int, *, who: str) -> bool:
    """A pressed bundle member whose item moved to another repository, its lead still where the bundle's work is,
    leaves that bundle (as the claim drops one, `ALONE` with `LEFT_OUT`): its Build is fresh where it
    reads now, and a Retry of the rest in the same press no longer takes it, which queued it twice and refused the
    press (class pass, review of build/sd-3336). The row is the one Build reads (`_reads`). Not a bundle that
    never ran, one in the lane or one whose lane entry failed (Fix's), nor a member Retry frees itself (`_inside`,
    which `_in_work_repo` reads). A refusal later in the press rolls it back. True when it left."""
    rows = connection.execute("SELECT id, item, parent, status, run_count FROM build WHERE item = ? AND scope = ? "
                              "ORDER BY id DESC", (item, SCOPE)).fetchall()
    row = (_past_cancel(rows) or rows[0]) if rows else None
    if row is None or row["parent"] is None or row["status"] not in AGAIN or _alone(connection, row["id"]):
        return False
    state = queue_state(connection, row["parent"])
    last = state["run"]
    repo = connection.execute("SELECT repo FROM item WHERE id = ?", (item,)).fetchone()["repo"]
    if (state["status"] != row["status"] or last is None or last["outcome"] in (None, "lane_failed")
            or _detached(last) or repo is None):
        return False
    lead = row["parent"]
    if (_in_work_repo(connection, lead, state["status"], retry=state["item"], named=True)
            and not _in_work_repo(connection, lead, state["status"], retry=item, named=True)):
        _refuse_in_lane(connection, lead, [{"id": row["id"], "item": item}])
        # Whatever its status: one set ready by hand reads no block below (sd:13852).
        if waiting := bundle_asked(connection, item):
            raise BuildRefused(f"item {item} {waiting}; answer it, then Build it")
        # The item keeps the status its fresh Build reads, and that Build's own checks: `_leave` set it ready,
        # past its builder's unanswered question, a block by hand and held in_progress work (ruling round of
        # build/sd-3336). Only its run's block lifts here, once answered, as the fresh Build lifts one: the row
        # `_build_blocked` reads it from ends below.
        status = connection.execute("SELECT status FROM item WHERE id = ?", (item,)).fetchone()["status"]
        if status == "blocked" and (since := _build_blocked(connection, item)) is not None:
            _answered(connection, item, since)
            transition(connection, item, "ready", who=who, reason="Build after its bundle ended")
        connection.execute("UPDATE build SET status = 'cancelled', ended = ?, result = ? WHERE id = ?",
                           (clock(), f"{ALONE}{who}: {LEFT_OUT}{last['id']}", row["id"]))
        add_note(connection, item, "comment", f"Build {row['id']} left its bundle: its item moved to {repo}, away "
                                              "from its bundle's work; it builds fresh there")
        return True
    return False


def _retry_row(connection, item: int, selected: Collection[int] = (), *, moved: Collection[int] = ()):
    """The build `sd builds build` reads for `item`: its newest that ran, past newer ones that
    never ran (cancelled or blocked before a claim), when the newest was cancelled before it ran: the bundle that
    ran last holds the item's newest work (sd:9788, review rounds 2 and 3). A cancelled bundle that ran keeps its
    worktree, so it stays the one read, as does a member a subset Retry left out. A newest row that ran, or no
    older row that ran in a bundle ended as it did and not left on its own, reads the newest. `selected`, the
    items a Build names, narrows the bundle to the members that Build would retry (`_retry_takes`)."""
    rows = connection.execute("SELECT id, item, parent, status, run_count FROM build WHERE item = ? "
                              "AND scope = ? ORDER BY id DESC", (item, SCOPE)).fetchall()
    ran = _past_cancel(rows)
    # Only a bundle Retry can take: every member it would queue owns its item (`_current`), or Retry refuses the
    # whole Build and Build reads a fresh one instead (class pass, review round 7); and every member in the
    # work's repository (`_in_work_repo`), or the claim refuses it and every later press reads it again (round 14).
    # Of those, the lead and the pressed item, as the press's Retry reads it (`named`, review of build/sd-3336).
    if ran is not None and ran["status"] in AGAIN and not _alone(connection, ran["id"]):
        lead: int = ran["parent"] or ran["id"]
        # Its claim routes where its last run ran, which holds its worktree: not a bundle a satellite ran whose
        # lane moved to another satellite or to the hub (reviews of build/sd-1378), as `_stranded` reads for
        # beat recovery (pack sd:9964).
        host = connection.execute(_REPO, (ran["item"],)).fetchone()["lane_host"]
        if (queue_state(connection, lead)["status"] == ran["status"]
                and _in_work_repo(connection, lead, ran["status"], retry=item, named=True)
                and _resumes(connection, host, lead)
                and _retry_takes(connection, lead, ran["status"], selected, moved)):
            return ran
    return rows[0] if rows else None


def _retry_takes(connection, lead: int, status: str, selected: Collection[int] = (),
                 moved: Collection[int] = ()) -> bool:
    """Whether Retry queues build `lead`'s bundle in `status`, read, not tried: its lead's item is not done, and
    each member it would queue (`_open_members`) owns its item (`_current`) and passes the Build's check once
    ready (`_press_refusal`), as `retry` and its `_queue_members` refuse otherwise (class pass, review of sd:9788).
    Build by item reads a fresh Build instead of a bundle whose Retry refuses.
    Retry's dependency split (`_inside`) refuses neither case: members the lead waits on leave to build on their
    own, and a member that waits on another bundle item leaves parked, so neither is press-checked (sd:10022).
    A press naming two or more of the bundle's items retries those alone (`retry`'s `only`): a member it leaves
    out leaves the bundle, so its newer build refuses nothing (pack sd:9936). The read names the set `queue_again`
    hands `retry`, `_part`, or Build picks a Retry that refuses (class pass, review of build/sd-1654): only a
    member whose row Build reads for its item counts (`_reads`), and a part that leaves the lead out is no
    Retry, so Build reads a fresh Build."""
    row = connection.execute("SELECT item FROM build WHERE id = ?", (lead,)).fetchone()
    if (row is None or _dropped(connection, lead)
            or _done(reads.items_by_ids(connection, [row["item"]]), row["item"])):
        return False
    members = _open_members(connection, lead, status)
    part = _part(connection, lead, status, selected, moved)
    if part is not None and row["item"] not in part:
        return False  # Retry refuses a part without its lead: Build reads a fresh Build (lane case 2)
    members = [member for member in members if part is None or member["item"] in part]
    if not members or not all(_current(connection, member) for member in members):
        return False
    # With the delivered members Retry sends back, as `retry` reads its split (lead review of build/sd-3798).
    beside = lane_failed_beside(connection, queue_state(connection, lead)["run"])
    ahead, behind = _inside(connection, row["item"], members + beside)
    ahead = [member for member in ahead if part is None or member["item"] in part]
    ran = connection.execute("SELECT id FROM runner_run WHERE build = ? ORDER BY run DESC LIMIT 1",
                             (lead,)).fetchone()
    since = run(connection, ran["id"])["asked_since"] if ran else None
    asked = _asked(connection, [member for member in members if member["item"] != row["item"]], since)
    riding = riders(connection, [member["item"] for member in members + beside if member not in behind])
    return bool(ahead) or all(
        _press_refusal(connection, connection.execute(_REPO, (member["item"],)).fetchone(), lead=lead,
                       riding=riding) is None
        for member in members if member not in behind and member["item"] not in asked)


def left_with_commits(items: list[int], at: str) -> str:
    """Why a bundle cannot go on on branch `at`: `items` left it, and the branch holds their commits, so a run there
    would ship them again. The claim's guard (`_strays`) and a send-back of a hand-split bundle say it alike."""
    names = ", ".join(f"sd:{item}" for item in items)
    return (f"{names} left the bundle after it queued, and branch {at} holds its commits; Build the other items "
            "again to build them fresh on a new branch")


def rides_elsewhere(connection, item: int, branch: str | None, lane: dict | None = None) -> bool:
    """Whether a live lane entry on a branch other than `branch` delivers `item`: a hand split moved it to that
    entry, so a send-back of `branch`'s bundle would build it twice (sd:12374). `branch` None: any live entry."""
    entries = reads.item_lane_entries(connection, item) if lane is None else lane.get(item, [])
    return any(entry.get("status") in reads.LANE_RESERVED and isinstance(entry.get("branch"), str)
               and entry["branch"] != branch for _key, _first, entry in entries)


def held_elsewhere(connection, item: int, branch: str, lane: dict | None = None) -> bool:
    """Whether a lane entry on a branch other than `branch` holds `item`'s work (lead review of sd:12374): only the
    item's newest uncancelled entry decides, in the lane's own order (`reads.item_lane_entries`, oldest first by the
    hub's first row). On `branch` itself it is the bundle's, and nothing elsewhere holds: an older entry on another
    branch ended before it. Elsewhere it holds while live, failed or skipped, waiting on its Retry or Fix. An
    entry whose branch does not read counts as elsewhere (fails closed)."""
    return _newest_elsewhere(connection, item, branch, lane).get("status") in LANE_HOLDS


def left_bundle(connection, item: int, branch: str, lane: dict | None = None) -> bool:
    """Whether `item` left the bundle on `branch` for a lane entry of its own: one that holds its work
    (`held_elsewhere`), or one that merged it (lead review round 4 of sd:12374)."""
    return _newest_elsewhere(connection, item, branch, lane).get("status") in (*LANE_HOLDS, "merged")


def split_left(connection, item: int, selected: Collection[int] = (), lane: dict | None = None) -> str | None:
    """The branch of `item`'s lane-failed bundle when another member left it for a lane entry of its own
    (`left_bundle`) and `item` rides no live entry elsewhere, else None. Fix refuses that bundle
    (`left_with_commits`), and every Build takes `item` fresh on a new branch (`queue_again`, `_item`, the Tasks
    row): the one rule, so the step Fix names is the one each Build takes (lead review round 5 of sd:12374).
    `lane`, `reads.lane_entries_by_item` read once by the caller; None reads it here, once for every member."""
    row = _retry_row(connection, item, selected)
    if row is None or (row["parent"] is not None and _alone(connection, row["id"])):
        return None
    lead = row["parent"] or row["id"]
    run = queue_state(connection, lead)["run"] or {}
    if run.get("outcome") != "lane_failed" or not isinstance(run.get("branch"), str):
        return None
    lane = reads.lane_entries_by_item(connection) if lane is None else lane
    if rides_elsewhere(connection, item, run["branch"], lane):
        return None
    left = any(member["item"] != item for member in _split_away(connection, run, lane))
    return run["branch"] if left else None


def _split_holds(connection, item: int, branch: str, lane: dict | None = None) -> bool:
    """Whether a split-left item's own work is held, so no Build takes it fresh: its open pull request, a live lane
    entry on any branch, the old bundle's included (a lane Retry), or its own entry elsewhere that failed and waits
    on Retry or Fix. The old bundle's failed entry is the split's and holds nothing (lead review of sd:12374).
    `lane`, `reads.lane_entries_by_item` read once by the caller, or None to read it here."""
    lane = reads.lane_entries_by_item(connection) if lane is None else lane
    return bool(rides_elsewhere(connection, item, None, lane) or held_elsewhere(connection, item, branch, lane)
                or _pull_waits(connection, item))


def _newest_elsewhere(connection, item: int, branch: str, lane: dict | None = None) -> dict:
    """`item`'s newest uncancelled lane entry when that entry is on a branch other than `branch`, else {}.
    `lane`, `reads.lane_entries_by_item` read once by the caller; None reads this item's entries."""
    entries = reads.item_lane_entries(connection, item) if lane is None else lane.get(item, [])
    standing = [entry for _key, _first, entry in entries if entry.get("status") != "cancelled"]
    if not standing or standing[-1].get("branch") == branch:
        return {}
    return standing[-1]


def _send_back(connection, members: list[dict], finding: str, stamp: str, *, who: str, why: str, result: str,
               said: str) -> None:
    """Each member's item to `ready` with `finding` as its note, and its build queued again, as Send to builder
    does: the next builder resumes the same branch and worktree, and its brief quotes the finding (pack sd:6020).
    A machine park, such as retention's, lifts first, so the status the dispatcher reads is ready; a park by hand
    never reaches here, since `_waiting` refuses it (lead review round 4 of build/sd-3003)."""
    for member in members:
        unpark(connection, member["item"])
        transition(connection, member["item"], "ready", who=who, reason=why)
        add_note(connection, member["item"], "comment", finding)
        connection.execute("UPDATE build SET status = 'queued', queued_at = ?, started = NULL, ended = NULL, "
                           "result = ? WHERE id = ?", (stamp, f"requeued by {who}: {result}"[:600], member["id"]))
        add_note(connection, member["item"], "comment", f"Build {member['id']} queued again by {who}: {said}",
                 harness_session=sessions.harness())
