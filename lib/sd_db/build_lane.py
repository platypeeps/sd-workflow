"""Build lane verbs: Queue again, the lane's holds, enqueued, merged and failed, Fix and take over.

Part of `build`, split by verb (pack sd:11310); it imports `build_base`, `build_asked` and `build_queue`.
`queue_again` sits here, not in `build_queue`: it reads `lane_fix`.
"""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Collection
from datetime import datetime
from typing import Any

from . import hygiene, paths, reads, writes
from .build_asked import bundle_asked, waits_on_operator
from .build_base import (
    _REPO,
    _SAME,
    AGAIN,
    CONFLICT,
    CONFLICT_REBUILDS,
    DESIGN_KIND,
    DRAFT_PULL,
    FINDING,
    LANE_ENTRY,
    LANE_HOLDS,
    LANE_STEPS,
    REAP_READS,
    REBUILD,
    RESTORING,
    SCOPE,
    SKIPPED,
    BuildRefused,
    _block,
    _cancel_unwanted,
    _current,
    _free,
    _hand_back,
    _in_group,
    _in_work_repo,
    _inside,
    _lane_entry,
    _leads_beside,
    _leave,
    _members,
    _move,
    _needed,
    _open_members,
    _pull_url,
    _pull_waits,
    _resumable,
    _send_back_candidates,
    _undesigned,
    _url_waits,
    aboard,
    asked_since,
    branch_run,
    design_left,
    draft_design,
    github_repository,
    hand_park,
    held,
    held_work,
    kin,
    lane_waits,
    parked_why,
    paused,
    picked,
    riders,
    rides,
    run,
    run_host,
    unpark,
    waiting_on,
    work_kind,
)
from .build_closed import hold_closed, leads_pass
from .build_queue import (
    _alone,
    _answered,
    _bound,
    _build_blocked,
    _detached,
    _dropped,
    _failed_entry,
    _item,
    _leave_moved,
    _newest_elsewhere,
    _part,
    _press_refusal,
    _pressed_rides,
    _retry_row,
    _send_back,
    _split_away,
    _split_holds,
    _unbuilt,
    _under_parks,
    held_elsewhere,
    lane_failed_beside,
    lane_said,
    lead_asks,
    left,
    left_with_commits,
    queue,
    retry,
    split_held,
    split_left,
)
from .database import transaction
from .errors import SdDbError
from .runner import ALONE, queue_state, restoration_pending
from .workflow import item_area, item_blocked_by, item_hotfix
from .writes import add_note, transition
from .writes import now as clock


def queue_again(connection, items: list[int], *, who: str, finding: str = "",
                expected_branch: str | None = None, closed: bool = False) -> list[dict]:
    """`sd builds build`: an item whose latest build bundle ran and ended blocked or cancelled is Retry of that
    bundle (`retry`, its builds and worktree kept); one whose lane entry failed is Fix (`lane_fix`, pack sd:8791);
    every other item is the Build (`queue`), a `planning` one set ready first: the one verb that starts a
    build, so a task just filed builds with no status step (sd:9063). One transaction, so one refusal writes
    nothing, the ready step included (pack sd:8785).
    A `finding` is Send to builder (pack sd:8792): a Retry's or Fix's builder reads it, and a fresh build's builder
    reads it from the note written after its queue note (sd:10320).
    `expected_branch` is the branch the caller read: every build the press queued must build on it, each
    selected item among them, read in the write's transaction, or the press refuses and writes nothing
    (sd:10897, `_bound`).
    `closed` names the selection a closed bundle (`queue`, sd:14119): every item builds fresh, or the press
    refuses, naming the item an ended bundle still holds for its Retry or Fix, and that bundle's build."""
    if not items or len(set(items)) != len(items) or any(type(item) is not int for item in items):
        raise BuildRefused("select one or more distinct items")
    finding = finding.strip()
    with transaction(connection):
        # A press lifts a build's park on each named item first, as Retry and the Build do, so every read below
        # sees the status its run left (sd:11275); a park by hand stays, and the Build's check refuses it.
        for item in items:
            unpark(connection, item)
        # A pressed member moved to another repository leaves its bundle before any read below, so each of them
        # (`_retry_row`, `_part`, `retry`) reads one bundle, not the press's and the Retry's (review of build/sd-3336).
        # Only these count as named moved members in the part reads below (`_part`): a member that left before
        # this press is no part of what it names (review of build/sd-3418).
        detached = {item for item in items if _leave_moved(connection, item, who=who)}
        leads, fixes, fresh = [], [], []
        held: set[int] = set()
        # Each item an ended bundle holds, for its Retry, its Fix or the split of it, by that bundle's lead:
        # a closed press takes none of them (sd:14119).
        routed: dict[int, int] = {}
        # Left behind by a hand split of a lane-failed bundle, each with that bundle's branch (sd:12374).
        split_off: dict[int, str] = {}
        # Each lane-failed run this press split, and every member of its bundle: the split settled each, so a
        # later one of them is done, whatever the order (review of build/sd-1306).
        freed: dict[str, set[int]] = {}
        for item in items:
            # The split this press made settled it: `_free` queued it if it waits on nothing, and the lead stays
            # lane_failed for Fix. Read before `alone`, which the split itself sets (review of build/sd-1306).
            if any(item in done for done in freed.values()):
                continue
            row = _retry_row(connection, item, items, moved=detached)
            # A member cancelled on its own left its bundle: building it is a fresh Build, not the bundle's Retry.
            alone = row is not None and row["parent"] is not None and _alone(connection, row["id"])
            lead = row and (row["parent"] or row["id"])
            state = queue_state(connection, lead) if lead else None
            # A bundle whose lane entry failed is the panel's Fix when its check passes (pack sd:8791); a state Fix
            # refuses, such as an item moved back to ready, is a fresh Build with that Build's own check.
            # A member that left the bundle (`alone`) is a fresh Build, never the bundle's Fix (review of build/sd-1306).
            if state and not alone and (state["run"] or {}).get("outcome") == "lane_failed":
                # The members its lead waits on leave first, so they build on their own (review of build/sd-1306).
                sent = _sent_back(connection, state["run"])
                # Fix needs the lead in_progress (`_sent_back`): a lead the run blocked on an operator question
                # refuses with that reason, or the press fell through to a fresh Build of an in_progress member
                # and refused with another (sd:13711). Once it is answered, Retry of the lead sends the bundle back,
                # this member with it, and a press of the member is that Retry (`lane_failed_beside`, below).
                # Only a member the bundle still holds (in_progress, as `_send_back_candidates` reads it): one
                # moved back to ready builds fresh on its own (review of build/sd-3798).
                # The split check decides first: after a hand split every item builds fresh (`split_left`, lead
                # review at 43ee9ad55), so the lead's question holds only the lead's own Build.
                if (not sent and item != state["item"] and split_left(connection, item, items) is None
                        and writes.status_under_park(connection.execute(
                        "SELECT status, fields FROM item WHERE id = ?", (item,)).fetchone()) == "in_progress"
                        and (asking := lead_asks(connection, lead))):
                    raise BuildRefused(asking)
                ahead = _inside(connection, sent[0]["item"], sent)[0] if sent else []
                if ahead:
                    # Refuse before `_free` writes, as `retry` does (lead triage of build/sd-1306): a finding has
                    # no builder to go to, and only the lead or a member it waits on frees what it needs.
                    lead_item = sent[0]["item"]
                    names = ", ".join("sd:" + str(member["item"]) for member in ahead)
                    if finding:
                        raise BuildRefused(f"--finding goes to a Retry or a Fix; its lead sd:{lead_item} waits on "
                                           f"{names}, which would build fresh; send the finding once they are done")
                    # The selection, not this item, decides: with the lead or a member it waits on in it, the
                    # split settles every selected member of the bundle (review of build/sd-1306).
                    if not set(items) & {lead_item, *(member["item"] for member in ahead)}:
                        raise BuildRefused(f"its lead sd:{lead_item} waits on {names}; Build sd:{lead_item} or "
                                           f"{names} to build those first, then Fix the bundle once they are done")
                    # A lane entry sent back to the lane is the lane's again: the bundle's PR may still merge, so
                    # no member leaves it, as Fix reads it (`_lane_entry`, review of build/sd-1306).
                    entry = LANE_ENTRY.match(state["run"]["detail"] or "")
                    _lane_entry(connection, state["run"]["branch"], entry.group(1) if entry else None, actor="Build")
                    fresh += _free(connection, ahead, who=who, run=state["run"]["id"], lead=lead_item)
                    freed[state["run"]["id"]] = {member["item"] for member in sent}
                    routed[item] = lead
                    continue
                try:
                    members = lane_fix_check(connection, state["run"]["id"])[0]
                except BuildRefused:
                    members = []
                    # A member of it left after a hand split (`split_left`): this item builds fresh on a new
                    # branch, as Fix's refusal names. A member that waits holds only itself: its own press
                    # refuses with its wait (lead review round 5 of sd:12374).
                    if (away := split_left(connection, item, items)) is not None:
                        split_off[item] = away
                    elif _waiting(connection, _sent_back(connection, state["run"])):
                        raise  # a Fix that waits on a dependency is no fresh Build either
                if item in [member["item"] for member in members]:
                    fixes += [] if state["run"] in fixes else [state["run"]]
                    routed[item] = lead
                    continue
            # A build cancelled before any claim, or one the claim refused (`_refuse`), never ran: no worktree to
            # resume, so it is a fresh Build, as the dashboard's "it never ran" hint says. A bundle may end mixed
            # (`enqueued` marks a delivered member done): `retry` takes only members in the lead's status, so the
            # item's own build must be in it, or Retry would requeue the lead's items and not this one.
            # A skipped lead of a run still in the lane is no ended bundle: the run holds it no longer (sd:8960).
            # Its branch may hold a left item's work: a fresh Build, new branch.
            if split_held(connection, item, items, moved=detached):
                fresh.append(item)
                held.add(item)  # `queue` takes it blocked as it stands: no question holds it (lane review)
                continue
            # A drop's kept lead never ran, and its Retry resumes the split branch (`retry`, review of build/sd-1306).
            if (state and state["status"] in AGAIN and not alone and item not in split_off
                    and (row["status"] == state["status"]
                         or item in {member["item"] for member in lane_failed_beside(connection, state["run"])})
                    and (state["run"] is not None
                         or _resumable(connection, lead, state["item"], state["status"]) is not None)
                    and not (state["run"] and state["run"]["outcome"] is None and state["run"]["step"] in LANE_STEPS)
                    # A removed repository's run (sd:2581) has no old work to resume: Retry refuses it, so a fresh
                    # Build (lane review of sd:12519).
                    and not _detached(state["run"])
                    # A drop ended the bundle: its lead and the members it left build fresh (sd:13934).
                    and not _dropped(connection, lead)
                    # The pressed item or the lead moved to another repository since: the claim refuses the old
                    # work, so a fresh Build where it reads now (sd:13070). A moved member the press does not name
                    # leaves the bundle at the claim, so Retry stands (review of build/sd-3336).
                    and _in_work_repo(connection, lead, state["status"], retry=item, named=True)
                    and not _undesigned(connection, item)
                    # A lead with a newer build (its design run queued its code row) owns the lead; Retry
                    # refuses, so the member builds fresh (lead review of build/sd-2933).
                    and _current(connection, {"id": lead, "item": state["item"]})
                    # Under its park (sd:11275), as Retry reads it: a lead parked from planning routed the
                    # member into a Retry that refused it (class pass of pack sd:12143).
                    and not (_unbuilt(lead_items := _under_parks(connection, reads.items_by_ids(
                                 connection, [state["item"]])), state["item"])
                             and not (state["item"] in items and lead_items[state["item"]]["status"] == "planning"))):
                leads += [] if lead in leads else [lead]
                routed[item] = lead
            else:
                fresh.append(item)
        # The members an ended lane entry carried beside a fresh item build with it: nothing else takes them
        # (sd:15144). A closed press refuses them below, as it refuses any item it does not name.
        carried = _carried(connection, fresh, items, who=who)
        fresh += carried
        if closed and (routed or sorted(fresh) != sorted(items)):
            # Refused before any Retry or Fix writes; the transaction undoes a split's and the unparks above.
            raise BuildRefused(next((
                f"item {item} is in the open bundle of build {lead}, which ended and keeps its work: Retry or Fix "
                f"that bundle, or drop the item from it; a closed bundle takes only items that build fresh"
                for item, lead in routed.items()), "a closed bundle takes only the items it names, each built fresh"))
        # The plan, read before any Retry writes: each lead's part (`_part`, the rule `_retry_takes` read), and a
        # named item a whole-bundle Retry takes goes with it, not fresh, or the press queues it twice and refuses
        # with a cause it made itself (lane cases 1 and 3, review of build/sd-1654).
        parts: dict[int, set[int] | None] = {}
        named: dict[int, set[int]] = {}
        for lead in leads:
            state = queue_state(connection, lead)
            parts[lead] = _part(connection, lead, state["status"], items, detached)
            # Retry sends a lane-failed run's delivered members back too (`_sent_beside`).
            beside = {member["item"] for member in lane_failed_beside(connection, state["run"])}
            takes = {member["item"] for member in _open_members(connection, lead, state["status"])} | beside
            fresh = [item for item in fresh if parts[lead] is not None or item not in takes]
            # The selected items this Retry takes, read before it writes: the part it names, or the whole bundle's
            # open members; a done one it skips (review of build/sd-1654).
            part = parts[lead]
            named[lead] = set(items) & takes & (takes if part is None else part)
        # A design item with no design runs a design run first (`queue`), which reads no finding, and its code
        # build's window opens after that: the finding would be lost unsaid (lane review of build/sd-1782).
        drafts = [item for item in fresh if work_kind(connection, item) == DESIGN_KIND
                  and draft_design(connection, item) is None] if finding else []
        if drafts:
            raise BuildRefused(f"--finding: {', '.join(f'sd:{item}' for item in drafts)} would start a design run, "
                               "which reads no finding; note it on the item for the design, or build without it")
        # A named planning item is set ready first, as a fresh Build sets one: Retry leaves a planning member out,
        # and the press then queued only the rest (review of build/sd-1653).
        from .workflow import change_status, item_state, ready_planning
        for item in sorted({item for lead in leads for item in named[lead]}):
            ready_planning(connection, item, who=who)
        # One named item is the row's Retry of its whole bundle; two or more name the part to retry (pack sd:9581).
        queued = []
        for lead in leads:
            ended = queue_state(connection, lead)["status"]
            built = retry(connection, lead, who=who, finding=finding, only=parts[lead])["queued"]
            # Every selected item is built or the press refuses, read from what Retry queued, not predicted: its
            # split (`_inside`) frees only the members the lead waits on, each that waits on nothing, or parks a
            # member that waits on bundle work (class pass, review of build/sd-1742). The lead alone is excused:
            # a Build of it frees what it waits on, as Retry of its row does. The refusal undoes Retry's writes.
            lead_item = queue_state(connection, lead)["item"]
            # A Retry that freed only what the lead waits on leaves the lead and its other members ended, together:
            # a selected one of those builds with the lead's next Retry, once that work is done, so the press goes
            # ahead and says so on the item (lane review of build/sd-1654, build.py:1327).
            after = queue_state(connection, lead)
            waits = {member["item"] for member in _members(connection, lead, ended) + lane_failed_beside(
                connection, after["run"])} if built and after["status"] == ended else set()
            for item in sorted(named[lead] & waits - {lead_item}):
                add_note(connection, item, "comment",
                         f"Build by {who} built sd:{', sd:'.join(str(entry['item']) for entry in built)} first: "
                         f"its lead sd:{lead_item} waits on that work; Build sd:{item} again once it is done")
            for item in sorted(named[lead] - {entry["item"] for entry in built} - {lead_item} - waits):
                names = ", ".join(f"sd:{entry['item']}" for entry in built) or "no item now"
                # The item that waits builds only once what it waits on is done: a Build of the lead alone first
                # parks it or frees it waiting, and its next Build refuses until then (sd:12759).
                waiter = connection.execute("SELECT * FROM item WHERE id = ?", (item,)).fetchone()
                if wait := waiting_on(connection, waiter):
                    # The lead's Build starts what this Retry would build (`built`, the lead with it), so it is
                    # named whenever the wait reaches one of those through open items (`_needed`), whatever the
                    # chain: C may wait on a member the Retry builds, not on the lead (lane review of
                    # build/sd-3300, build.py:1751). Each open item between that waits on those is named in turn.
                    first = ""
                    starts = {entry["item"] for entry in built} | {lead_item}
                    if starts & (needed := _needed(connection, [item])):
                        between = ", ".join(f"sd:{other}" for other in sorted(needed - starts)
                                            if starts & _needed(connection, [other]))
                        first = (f"Build its lead sd:{lead_item} alone first, then "
                                 + (f"{between} once what it waits on is done, then " if between else ""))
                    raise BuildRefused(f"sd:{item} would stay unbuilt: a Retry of its bundle builds only {names}, "
                                       f"and sd:{item} {wait}; {first}Build sd:{item} once that is done")
                raise BuildRefused(f"sd:{item} would stay unbuilt: a Retry of its bundle builds only {names}; "
                                   f"Build its lead sd:{lead_item} alone first, then Build sd:{item}")
            queued += built
        for run in fixes:
            fixed = lane_fix(connection, run["id"], finding, who=who)
            queued += [{"id": member["id"], "item": member["item"], "status": "queued"}
                       for member in _members(connection, run["build"], "queued") if member["item"] in fixed]
        if fresh:
            for item in fresh:
                state = item_state(connection, item)
                # A finding for an in_progress item (a lane-failed one Fix cannot take) sets it ready here, in
                # the press's transaction: set ready by hand first, auto-pickup queued it without the finding
                # (sd:12051). `queue` still refuses one a build owns or a run holds, and that undoes this. Its
                # lane entry or open pull request holds its work: a fresh build from main is empty (sd:11980).
                # A split-off item's own work is held the same way, finding or not: its open pull request, a
                # live lane entry on any branch, the old bundle's included (a lane Retry), or an entry of its own
                # elsewhere that failed and waits on Retry or Fix. The old bundle's failed entry is the split's and
                # holds nothing (lead review of sd:12374).
                # A blocked split lead's too: the step below sets it ready past `_item`'s hold (lead review at
                # 35f1fd0c8).
                if ((state["item"]["status"] in ("in_progress", "blocked") and item in split_off
                     and _split_holds(connection, item, split_off[item]))
                        or (state["item"]["status"] == "in_progress" and finding and item not in split_off
                            and (lane_waits(connection, item) or _pull_waits(connection, item)))):
                    raise BuildRefused(held_work(connection, item))
                # A planning item is set ready by `queue` below (`planning`), the lines Tasks' Build shares (sd:15858).
                if (finding or item in split_off or item in carried) and state["item"]["status"] == "in_progress":
                    change_status(connection, item, "ready", who=who, expected_revision=state["revision"])
                elif (state["item"]["status"] == "blocked" and item not in held
                      and (since := _build_blocked(connection, item)) is not None):
                    # A member its run blocked, whose bundle cannot retry (its lead done: the code shipped
                    # without it), builds fresh once its builder's question is answered (pack sd:10294): one
                    # that run raised, as delivery read it (`asked_since`), not an older unrelated one.
                    _answered(connection, item, since)
                    transition(connection, item, "ready", who=who, reason="Build after its bundle ended")
        fresh = list(dict.fromkeys(fresh))
        built = queue(connection, fresh, who=who, closed=closed, planning=True) if fresh else []
        # After the queue's note, where a fresh build's brief starts its findings (sd:10320).
        for item in fresh if finding else []:
            add_note(connection, item, "comment", FINDING + finding)
        queued += built
        if expected_branch is not None:
            _bound(connection, items, queued, expected_branch)
            # The bound outlives the press: the run's own Build at a held split reads it (sd:14262). Each queued
            # member carries it, not only the named ones: a named child may leave the bundle (a Cancel) before the
            # lead's run reads its kept members (lane review of build/sd-4275).
            for item in dict.fromkeys([*items, *(entry["item"] for entry in queued)]):
                add_note(connection, item, "comment", f"{BOUND}{expected_branch} by {who}")
        return queued


def _carried(connection, fresh: list[int], selected: Collection[int], *, who: str) -> list[int]:
    """The items a lane-failed bundle delivered beside each `fresh` item, not selected: each still in_progress
    and its bundle's (`_send_back_candidates`), held by no lane entry or pull request, the bundle's entry
    cancelled, not handed back. Fix and Retry take no such bundle, and a press of one item rebuilt it alone, the
    rest left with no build (sd:15144). None after a hand split, whose own rule builds each item fresh, and no
    member marked design since, as Retry leaves it (`lane_failed_beside`): its design run reads no finding.
    None across repositories either: the pressed item and each member still read the run's (sd:15427).
    A member its own press refuses, such as one that waits on the pressed item, stays out with a note: carried, it
    refused the whole press, its prerequisite with it. Each is read as the press reads it, the rest pressed with
    it (`_tasks_refusals`): code builds with the carried design it waits on (reviews of build/sd-4686)."""
    found: dict[int, int] = {}  # each member to carry, with the fresh item that brings it
    for item in fresh:
        row = _retry_row(connection, item, selected)
        if row is None or row["status"] != "done":
            continue
        last = queue_state(connection, row["parent"] or row["id"])["run"]
        if (not last or last["outcome"] != "lane_failed" or _split_away(connection, last)
                or not paths.same(last["repo"], reads.items_by_ids(connection, [item])[item]["repo"])):
            continue
        try:  # a failed entry still holds the bundle for Fix; one handed back is its builder's (`_lane_entry`)
            if _failed_entry(connection, last, actor="Build")[1].get("status") != "cancelled":
                continue
        except BuildRefused:
            continue
        for member in _send_back_candidates(connection, last):
            other = member["item"]
            row = reads.items_by_ids(connection, [other])[other]
            if (other not in (*selected, *fresh, *found) and not _undesigned(connection, other)
                    and row["status"] == "in_progress" and paths.same(last["repo"], row["repo"])
                    and not lane_waits(connection, other) and not _pull_waits(connection, other)):
                found[other] = item
    refused = _tasks_refusals(connection, [*fresh, *found], once_ready=True) if found else {}
    for other in found.keys() & refused.keys():
        add_note(connection, other, "comment", f"Build by {who} of sd:{found[other]} left it out: {refused[other]}; "
                                               "Build it once that ends")
    return [other for other in found if other not in refused]


def changed_paths(repo: str, branch: str, base: str = "main") -> set[str] | None:
    """The paths `branch` changes against `origin/<base>` in `repo`, a stored key such as `~/repos/x`, or None
    when git cannot say. It runs inside the claim's write transaction, so its timeout is short."""
    try:
        # --no-renames: a rename lists its old path too, which an item may still name (review of sd:11408).
        done = subprocess.run(["git", "-C", str(paths.expand(repo)), "diff", "--name-only", "--no-renames", "-z",
                               f"origin/{base}...{branch}", "--"], env=paths.git_env(),
                              capture_output=True, timeout=10, check=False, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError, paths.PathRefused):
        return None
    if done.returncode != 0:
        return None
    return {path for path in done.stdout.decode("utf-8", "surrogateescape").split("\0") if path}


def names_path(text: str, path: str) -> bool:
    """Whether `text` names `path` whole: `bin/a.py`, `./bin/a.py` and `bin/a.py:12` do; `bin/a.pyc` and
    `x/bin/a.py` do not."""
    return re.search(rf"(?:(?<![\w./-])|(?<=(?<![\w.])\./)){re.escape(path)}(?![\w/-]|\.\w)", text) is not None


#: A body's `Files:` or `Check:` section, to its paragraph's end or the next `Label:` sentence: the only text
#: `lane_holds` reads a path from. Prose elsewhere cites history or an example, and a hold by it kept a P1
#: hotfix waiting four days (sd:13585, operator ruling note #124959).
#: A section ends at a blank line, a heading, or a `Label:` -- up to three words, bold or not -- that starts a
#: line or follows a sentence's end; a bullet does not end it, so `- Makefile: x` stays a cited line.
LABEL = r"\**[A-Z][\w-]*(?:[ \t][\w-]+){0,2}\**:\**(?=\s|\Z)"
CITED = re.compile(rf"(?<![\w-])(?:Files|Check):(.*?)(?=\n[ \t]*\n|\n[ \t]*#|\n[ \t]*{LABEL}"
                   rf"|(?<=[.;!?])[ \t]+{LABEL}|\Z)", re.S)


def cited_text(body: str) -> str:
    """The text of `body`'s `Files:` and `Check:` sections (`CITED`), one per line; "" when it has none."""
    return "\n".join(match.group(1) for match in CITED.finditer(body or ""))


#: Pending entries a repository's lane may hold before its fresh builds wait (sd:13237): a build that starts
#: behind a longer queue goes stale there before its turn.
LANE_PENDING_CAP = 6

#: The note a Build bound to a branch (`queue_again`'s `expected_branch`, sd:10897) leaves on each item it queued,
#: then the branch and ` by <who>`: the held split's own Build reads it and builds nothing elsewhere (sd:14262).
BOUND = "Build bound to branch "


def crowded_lane(connection, repo: str) -> str:
    """Why `repo`'s fresh builds wait for its lane to drain, or "": its lane holds more than `LANE_PENDING_CAP`
    pending entries (sd:13237). A repository whose remote names no GitHub repository has no lane.

    The reason names no count, so `note_once` writes it once, not once a tick as the count moves.
    """
    from .protection import github_slug  # noqa: PLC0415 -- protection imports more than a claim needs

    probe = paths.keys(repo)  # the row is stored by its `~/` key; a caller may pass the expanded path
    row = connection.execute(f"SELECT remote FROM repo WHERE path IN ({paths.placeholders(probe)})", probe).fetchone()
    slug = github_slug(row["remote"] if row else None)
    if slug is None:
        return ""
    repository = "/".join(slug).lower()
    prefix = f"{reads.LANE_KEYS[0]}{repository}:"
    pending = 0
    for (body,) in connection.execute(
            "SELECT body FROM state WHERE id IN (SELECT MAX(id) FROM state WHERE kind = 'checkpoint' "
            "AND key >= ? AND key < ? GROUP BY key)", (prefix, prefix[:-1] + ";")):
        try:
            entry = json.loads(body)
        except (TypeError, ValueError):
            continue
        pending += isinstance(entry, dict) and entry.get("status") == "pending"
    if pending <= LANE_PENDING_CAP:
        return ""
    return (f"Build waits: the lane of {repository} has more than {LANE_PENDING_CAP} pending entries; it starts "
            f"once the lane drains to {LANE_PENDING_CAP} (sd:13237)")


def serves(repo: str, commit: str) -> bool:
    """Whether the checkout of `repo`, a stored key, holds `commit`; true where this machine has no checkout. A
    commit it has not fetched, or a git that cannot say, reads as not yet. Its timeout is `changed_paths`'s."""
    try:
        home = paths.expand(repo)
        return not home.is_dir() or subprocess.run(
            ["git", "-C", str(home), "merge-base", "--is-ancestor", commit, "HEAD"], env=paths.git_env(),
            capture_output=True, timeout=10, check=False, stdin=subprocess.DEVNULL).returncode == 0
    except (OSError, subprocess.SubprocessError, paths.PathRefused):
        return False


def unserved(connection, item: int) -> str:
    """Why a fresh build of `item` waits for a checkout, or "" (sd:16344): an item of another repository it waited
    on is done, and the checkout of that repository, which this machine's commands run from, does not hold the
    commit that delivered it. A done with no recorded commit holds nothing; its own repository neither, as a
    build branches from its main. An open design it waits on rides with it, so what holds that holds it too."""
    ridden = aboard(connection, _needed(connection, [item])) - {item}
    for one in (item, *sorted(ridden)):
        row = connection.execute("SELECT repo, fields FROM item WHERE id = ?", (one,)).fetchone()
        try:
            named = [*item_blocked_by(row), *hygiene.cleared_waits(row)]
        except ValueError:
            continue  # `waiting_on` refuses it
        for other in dict.fromkeys(named):
            done = connection.execute("SELECT repo FROM item WHERE id = ? AND status = 'done'", (other,)).fetchone()
            if done is None or done["repo"] is None or paths.same(done["repo"], row["repo"]):
                continue
            commit = next(iter(reads.deliveries(connection.execute(
                "SELECT kind, body, session FROM note WHERE item = ? ORDER BY id", (other,)))), "")
            if commit and not serves(done["repo"], commit):
                return (f"Build waits for commit {commit} of sd:{other}: the checkout of {done['repo']} does not "
                        f"hold it yet; it starts once that checkout does (sd:16344)")
    return ""


def lane_holds(connection, rows: list, passing: dict | None = None) -> dict[int, str]:
    """Which fresh queued `rows` wait for a bundle of their repository in the lane, each with why (sd:11408).

    A bundle in the lane frees the repository's slot (sd:8277), so the next bundle branches from a main
    without it and conflicts at prepare when both touch one file. A row waits when its item's body's `Files:`
    or `Check:` section (`cited_text`, sd:13585) names a path that bundle's branch changes (`git diff
    --name-only origin/<base>...<branch>`, the row's `policy.base` or main, sd:12894), or its area is a member's. A branch git cannot read holds nothing: a merged and deleted branch reads so too, and a
    wrong hold stalls the repository, where a missed one costs one conflict rebuild.

    An urgent item never waits (sd:9700); the first P1 or hotfix item a hold meets passes with its area
    (`passed`, sd:13585). A non-urgent row also waits while its repository's lane holds more than `LANE_PENDING_CAP` pending
    entries (`crowded_lane`, sd:13237).

    Only a run at `enqueued` holds: an unmanaged repository's draft pull request sits there too
    (`DRAFT_PULL` in `detail`) but never lands in our main, and a run at `checking` or `cleaning` has merged.
    A pending or running lane entry of the repository holds by itself (`_lane_branches`): after `sd-ship lane
    retry` or a hand enqueue no enqueued run covers it (lane review of build/sd-3388).

    Another item's open pull request that is not moving through the lane holds every row of its repository
    (`open_pulls`, sd:12895): it is the repository's open bundle though no run is live, as a hand merge waits.

    A closed press waits whole (`hold_closed`, sd:14119): a row of one of several leads no pass, and one
    held row holds the rest.

    A row whose dependency's merge no checkout here serves yet waits first (`unserved`, sd:16344), an urgent or
    P1 one too: it would build on the old code, so it leads no pass. That wait alone holds a written design: the
    code bundle it rides waits for the lane (review of build/sd-5245).
    """
    from .draft import item_text  # noqa: PLC0415 -- draft imports this module
    behind = {row["id"]: why for row in rows if (why := unserved(connection, row["item"]))}
    every, rows = rows, [row for row in rows if row["id"] not in behind and not (
        work_kind(connection, row["item"]) == DESIGN_KIND and draft_design(connection, row["item"]) is not None)]
    held: dict[int, str] = {}
    lanes: dict[str, list] = {}
    pulls: dict[str, list[tuple[int, str]]] = {}
    entries = None
    crowds: dict[str, str] = {}
    firsts: dict[int, Any] = {}
    for row in rows:
        if "lead_fields" in row.keys() and _leads_beside(row):
            continue  # an urgent item never waits, the machine cap aside (sd:9700)
        item = connection.execute("SELECT priority, fields FROM item WHERE id = ?", (row["item"],)).fetchone()
        if item is not None and (item["priority"] == 1 or item_hotfix(item)) and leads_pass(row):
            firsts[row["id"]] = item  # passes below, as `passed` says (sd:13585)
        repo = row["repo"]
        if repo not in crowds:
            crowds[repo] = crowded_lane(connection, repo)
        if crowds[repo]:
            held[row["id"]] = crowds[repo]
            continue
        if repo not in pulls:
            entries = reads.lane_entries_by_item(connection) if entries is None else entries
            pulls[repo] = open_pulls(connection, repo, entries)
        try:
            own = _pull_url(connection, row["item"])
        except SdDbError:
            own = None
        # The row's own pull request, linked on it or on another item, is its branch, not another bundle. A
        # design draft run is read-only and opens no bundle pull request, so none holds it (lead review of
        # build/sd-3388); a written design rides a code bundle, which waits itself.
        pull = None if work_kind(connection, row["item"]) == DESIGN_KIND else next(
            ((item, url) for item, url in pulls[repo] if item != row["item"] and url != own), None)
        if pull is not None:
            held[row["id"]] = (f"Build waits on open pull request {pull[1]} of sd:{pull[0]}: one open bundle "
                               f"branch per repository; it builds after that one merges or closes (sd:12895)")
            continue
        if repo not in lanes:
            lanes[repo] = []
            from .repos import declarations  # noqa: PLC0415 -- lazy, as `item_text` above
            base = writes.policy_base(declarations(connection, repo)) or "main"
            entries = reads.lane_entries_by_item(connection) if entries is None else entries
            # A branch whose entry the breaker tripped runs only once released: its run holds no split either.
            breaker_held = {entry.get("branch") for found in entries.values() for _key, _first, entry in found
                            if reads.breaker_hold(entry)}
            for run_row in connection.execute(
                    "SELECT runner_run.build, runner_run.branch FROM runner_run JOIN build "
                    "ON build.id = runner_run.build WHERE runner_run.released_at IS NULL "
                    "AND runner_run.outcome IS NULL AND runner_run.step = 'enqueued' "
                    "AND substr(COALESCE(runner_run.detail, ''), 1, ?) != ? "
                    "AND build.scope = ? AND runner_run.repo = ? ORDER BY runner_run.created_at",
                    (len(DRAFT_PULL), DRAFT_PULL, SCOPE, repo)).fetchall():
                if run_row["branch"] in breaker_held:
                    continue
                areas = {(member["id"], area) for member in connection.execute(
                    "SELECT item.id, item.fields FROM build JOIN item ON item.id = build.item "
                    "WHERE (build.id = ? OR build.parent = ?) AND build.status != 'cancelled'",
                    (run_row["build"], run_row["build"])) if (area := item_area(member))}
                lanes[repo].append((run_row["branch"], changed_paths(repo, run_row["branch"], base) or set(), areas,
                                    ""))
            entries = reads.lane_entries_by_item(connection) if entries is None else entries
            listed = {b for b, _c, _a, _h in lanes[repo]}
            for branch_name, head, members in _lane_branches(connection, repo, entries, listed):
                areas = {(member["id"], area) for member in connection.execute(
                    f"SELECT id, fields FROM item WHERE id IN ({', '.join('?' for _ in members)})", members)
                    if (area := item_area(member))}
                # Its queued head, not the bare branch: a forwarded entry may exist only as origin/<branch>
                # here. A head git cannot read holds every row: `None`, unanswerable (lead review of sd-3388).
                # Each member is listed with no area, so its own entry never holds it.
                lanes[repo].append((branch_name, changed_paths(repo, head, base) if head else None,
                                    areas | {(member, "") for member in members}, head or "none recorded"))
        if not lanes[repo]:
            continue
        text = cited_text(item_text(connection, row["item"])[1])  # never the title or prose (sd:13585)
        area = item_area(row)
        for branch_name, changed, areas, head in lanes[repo]:
            if changed is None:
                if all(m != row["item"] for m, _a in areas):  # its own entry's item is not held by it
                    held[row["id"]] = (f"Build waits on bundle {branch_name} in the lane: git cannot read its "
                                       f"queued head {head[:12]}, so what it changes is unknown; it joins the "
                                       f"next bundle after that merges (sd:11408)")
                    break
                continue
            named = sorted(path for path in changed if names_path(text, path))
            # An item's own skipped build in that bundle holds nothing (review of sd:11408).
            if named or (area is not None and any(a == area and m != row["item"] for m, a in areas)):
                why = f"it names {named[0]}, which that branch changes" if named else f"it shares area {area}"
                held[row["id"]] = (f"Build waits on bundle {branch_name} in the lane: {why}; it joins the next "
                                   f"bundle after that merges (sd:11408)")
                break
    leads = passed(connection, rows, held, firsts)
    if passing is not None:
        passing.update(leads)  # the claim asks it of each ride, which is no row here (`takes_ride`)
    return hold_closed(every, held | behind)  # last: it holds no row that leads a pass (`leads_pass`)


def takes_ride(connection, lead, bundle: list, ride) -> bool:
    """Whether the bundle of code rows `bundle`, led past a lane hold by the P1 item row `lead`, takes the fresh
    design row `ride`: one of the P1's area, or one the bundle waits on (`_needed`), as a mechanism lead takes
    its rides (`_bundle`). Every other ride joins the next bundle (last review of build/sd-3574). `bundle` is
    the code rows the plan took, never one it left out, whose design would ride without it (ruling round)."""
    return kin(lead, ride) or ride["item"] in _needed(connection, [row["item"] for row in bundle])


def passed(connection, rows: list, held: dict[int, str], firsts: dict) -> dict[str, tuple[int, Any]]:
    """`held` with each repository's first held P1 or hotfix row (`firsts`, its item row by row id) let pass,
    and every other unheld row of that repository waiting unless it is of the passed item's area: the passed
    row leads an ordinary bundle, which takes only a P1's own area (sd:9700, review of build/sd-3574). A
    repository where no hold met a P1 is left as it was. An urgent row builds beside, apart, so it never waits;
    a design row joins no code bundle here (a ride is the claim's, `takes_ride`), so none waits either; a held
    P1 of the passed area passes with it. Returns each such repository's passed item, id and row."""
    leads: dict[str, tuple[int, Any]] = {}
    for row in rows:
        if row["id"] in firsts and row["id"] in held and row["repo"] not in leads:
            leads[row["repo"]] = (row["item"], firsts[row["id"]])
            del held[row["id"]]
    for row in rows:
        found = leads.get(row["repo"])
        if found is None or row["item"] == found[0] or ("lead_fields" in row.keys() and _leads_beside(row)):
            continue
        if row["id"] in held:
            if row["id"] in firsts and kin(found[1], firsts[row["id"]]):
                del held[row["id"]]
            continue
        item = connection.execute("SELECT fields FROM item WHERE id = ?", (row["item"],)).fetchone()
        if (item is None or not kin(found[1], item)) and work_kind(connection, row["item"]) != DESIGN_KIND:
            held[row["id"]] = (f"Build waits: P1 sd:{found[0]} builds past the lane hold and takes only its own "
                               f"area's items; it joins the next bundle (sd:13585)")
    return leads


def _lane_branches(connection, repo: str, lanes: dict, listed: set) -> list[tuple[str, str, list[int]]]:
    """Each branch of `repo` a pending or running lane entry carries, not in `listed`, with its newest entry's
    queued head (`expected_head`, "" when it names no commit id) and the items it delivers, in enqueue order.
    The entry names the repository by its GitHub `owner/name`; a repository with no GitHub remote has no lane
    entry to read. `lanes`, `reads.lane_entries_by_item` read once."""
    probe = paths.keys(repo)
    home = connection.execute(f"SELECT remote FROM repo WHERE path IN ({paths.placeholders(probe)})",
                              probe).fetchone()
    name = github_repository(home["remote"]).lower() if home is not None else ""
    if not name:
        return []
    found: dict[str, tuple[int, dict]] = {}
    for entries in lanes.values():
        for key, first, entry in entries:
            found.setdefault(key, (first, entry))
    branches: dict[str, tuple[str, list[int]]] = {}
    for _first, entry in sorted(found.values(), key=lambda each: each[0]):
        branch_name = entry.get("branch")
        if (entry.get("status") in ("pending", "running") and isinstance(branch_name, str) and branch_name
                and str(entry.get("repository") or "").lower() == name and branch_name not in listed):
            head = entry.get("expected_head")
            head = head if isinstance(head, str) and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", head) else ""
            members = branches.get(branch_name, ("", []))[1]
            members.extend(item for item in reads.lane_delivered(entry) if item is not None and item not in members)
            branches[branch_name] = (head, members)
    return [(branch_name, head, members) for branch_name, (head, members) in branches.items()]


def open_pulls(connection, repo: str, lanes: dict) -> list[tuple[int, str]]:
    """Each open item of `repo` whose newest ship receipt names a pull request not yet merged or closed, with its
    url, oldest item first (sd:12895). `lanes`, `reads.lane_entries_by_item` read once.

    The receipt `sd-ship prepare` writes is the bundle's identity: a contribution `pull_url` also tracks a
    coworker's pull request linked to a review task, which is no bundle of ours (lane review of build/sd-3388),
    and a shipped pull request the contribution sync has yet to link is one. The newest receipt per item counts,
    as `contributions.link_shipped` reads it; one at `merged` holds nothing. Its `pull_request` names the pull
    request, else its `opened_pull_request`: a first prepare whose review request failed saves only that. The pull request's state is the
    observer's, else the item's lane notes; an unread one counts as open (`_url_waits`). An item whose newest
    standing lane entry is pending or running is in the lane: `lane_holds` holds by that entry's branch instead.

    Only a pull request proved this repository's counts (review of build/sd-3388): the repository is managed
    (an unmanaged one's builds end in drafts its owners merge, pack sd:7868), the item's repository is matched
    by `paths.keys`, and the receipt and its pull request name the repository's own GitHub remote; a receipt
    that does not read names no repository, so it holds nothing here."""
    from .contributions import PULL, _url  # noqa: PLC0415 -- contributions imports this module
    probe = paths.keys(repo)
    marks = paths.placeholders(probe)
    home = connection.execute(f"SELECT managed, remote FROM repo WHERE path IN ({marks})", probe).fetchone()
    name = github_repository(home["remote"]).lower() if home is not None and home["managed"] else ""
    if not name:
        return []
    newest: dict[int, tuple[int, dict]] = {}
    for row in connection.execute(
            "SELECT id, body FROM state WHERE id IN (SELECT MAX(id) FROM state WHERE kind = 'checkpoint' "
            "AND key >= 'ship:' AND key < 'ship;' GROUP BY key) AND json_valid(body) "
            "AND lower(json_extract(body, '$.repository')) = ?", (name,)):
        try:
            receipt = json.loads(row["body"])
        except (TypeError, ValueError):
            continue
        item = receipt.get("item") if isinstance(receipt, dict) and receipt.get("protocol") == 1 else None
        if type(item) is int and (item not in newest or row["id"] > newest[item][0]):
            newest[item] = (row["id"], receipt)
    open_items = {row["id"] for row in connection.execute(
        f"SELECT id FROM item WHERE repo IN ({marks}) AND status NOT IN ('done', 'cancelled')", probe)}
    found = []
    for item in sorted(newest.keys() & open_items):
        receipt = newest[item][1]
        if receipt.get("phase") == "merged":
            continue
        standing = [entry for _key, _first, entry in lanes.get(item, []) if entry.get("status") != "cancelled"]
        # A tripped one runs only once released, and its open pull request holds no split either (pack sd:13602).
        if standing and standing[-1].get("status") in ("pending", "running", reads.LANE_TRIPPED):
            continue
        # A first prepare whose review request failed recorded its open pull request apart (bin/sd-ship).
        pull = receipt.get("pull_request") or receipt.get("opened_pull_request")
        try:
            url = _url(pull.get("url") if isinstance(pull, dict) else None)
        except SdDbError:
            continue
        match = PULL.fullmatch(url)
        if match is None or f"{match[1]}/{match[2]}" != name:
            continue
        if _url_waits(connection, item, url):
            found.append((item, url))
    return found


def enqueuing(connection, ident: str) -> bool:
    """The `enqueuing` step: one compare-and-set from `reviewing`, or from `enqueuing` on a resumed run, that a
    requested cancel fails. With the cancel's own step check it makes one winner: cancel or enqueue, never both."""
    with transaction(connection):
        return connection.execute(
            "UPDATE runner_run SET step = 'enqueuing', heartbeat_at = ?, updated_at = ? WHERE id = ? "
            "AND step IN ('reviewing', 'enqueuing') AND outcome IS NULL AND released_at IS NULL "
            "AND cancel_requested IS NULL", (clock(), clock(), ident)).rowcount == 1


#: The result of a member a run delivered: these words around the run's id, then what holds the branch.
DELIVERED = ("build run ", " enqueued in ")
#: How the result of a member the branch holds only a slice of ends: `merged` returns its item to ready (sd:16349).
SLICE = "; the merge leaves the item ready"


def enqueued(connection, ident: str, delivered: Collection[int] | None = None, *, held_by: str = "the lane",
             uncited: bool = False, slices: Collection[int] = ()) -> bool:
    """The `enqueued` step: the lease released and the members `done`, the items left `in_progress` for the lane.

    `delivered` is the items the lane entry delivers; the merge leaves a
    member outside it open, and the run holds it no longer (`_holding`).
    One the builder skipped with an open question ends `blocked` with its
    item. Any other ends `cancelled`, and its item returns to `ready`,
    unparked, with the note `skip_note` writes and no followup (sd:11248,
    the operator's ruling over sd:8960's `planning`). Not `done`: each
    reader of a lane-step run's `done` members takes them as delivered.
    None delivers every member. `slices` is those of `delivered` the branch
    holds only part of (`delivery_hold`): marked, so `merged` returns each
    item, `in_progress` until then, to `ready` (sd:16349). The run stays open,
    `released_at` and `outcome` null, until step 7 ends it; `reap` skips it
    meanwhile. One compare-and-set on the run, open and not yet at a lane
    step; False, with no row changed, for a late supervisor whose run was
    reaped or retried, or one already enqueued. `held_by` names what holds
    the branch now: the lane, or an unmanaged repository's draft pull request.
    `uncited`: a branch commit cites no member, so it may hold a skipped
    member's unfinished work, which waits where `held_by` names; each
    skipped member then ends `blocked`, not back at `ready` for a pickup
    to rebuild beside it (review of sd:11248).
    """
    marks = ", ".join("?" for _ in LANE_STEPS)
    with transaction(connection):
        stamp = clock()
        # A cancel asked first wins: the run never reaches `enqueued`, which
        # the reap skips, and the reap ends it cancelled.
        if connection.execute(
                f"UPDATE runner_run SET step = 'enqueued', heartbeat_at = ?, updated_at = ? WHERE id = ? AND released_at IS NULL "
                f"AND outcome IS NULL AND cancel_requested IS NULL AND (step IS NULL OR step NOT IN ({marks}))",
                (stamp, stamp, ident, *LANE_STEPS)).rowcount != 1:  # the beat keeps the end a requeue clears (sd:16585)
            return False
        run = connection.execute("SELECT build, run, final FROM runner_run WHERE id = ?", (ident,)).fetchone()
        lead = run["build"]
        since = asked_since(connection, lead, run["run"])
        connection.execute("UPDATE runner_lease SET released_at = ? WHERE run = ? AND released_at IS NULL", (stamp, ident))
        members = _members(connection, lead)
        skipped = [member for member in members if delivered is not None and member["item"] not in delivered]
        for member in members:
            if member not in skipped:
                connection.execute("UPDATE build SET status = 'done', ended = ?, result = ? WHERE id = ?",
                                   (stamp, f"{DELIVERED[0]}{ident}{DELIVERED[1]}{held_by}"
                                           f"{SLICE if member['item'] in slices else ''}", member["id"]))
        for member in skipped:
            missing = f"build run {ident} enqueued no commit with a `Closes: sd:{member['item']}` trailer"
            if waits_on_operator(connection, member["item"], since):
                _block(connection, [member], f"{missing}, so the merge leaves this item open", stamp)
            elif uncited:
                _block(connection, [member], f"{missing}, and a commit that cites no item may hold its work, "
                                             f"which waits in {held_by}; rule on it once that lands", stamp)
            else:
                _skip(connection, member, ident, run["final"], stamp)
        return True


#: How the result of a member its run skipped starts (`_skip`): Retry reads it as gone from the bundle (sd:11248).


def skip_note(ident: str, final: str | None, item: int) -> str:
    """Why run `ident` skipped `item` (sd:11248): no commit cites it, and the builder's own reason, the last line
    of its report (`runner_run.final`) that names `sd:<item>` exactly, when one does."""
    try:
        report = json.loads(final or "null")
    except ValueError:
        report = None
    text = report.get("result") if isinstance(report, dict) else None
    named = re.compile(rf"(?<![\w:])sd:{item}(?!\d)")
    lines = [" ".join(line.split()) for line in text.splitlines() if named.search(line)] if isinstance(text, str) else []
    said = f"; the builder: {lines[-1][:300]}" if lines else "; the builder's report names no reason"
    return f"{SKIPPED}{ident}: no commit carries its `Closes: sd:{item}` trailer{said}"


def _skip(connection, member: dict, ident: str, final: str | None, stamp: str) -> None:
    """End a member run `ident` skipped (sd:11248): its build `cancelled`, its item back at `ready`, unparked,
    the reason in the move's note; no block and no followup, so it shares none of the run's blockers. `_move`, as
    `_block` moves: an item the operator closed meanwhile stays closed (lead review)."""
    note = skip_note(ident, final, member["item"])
    connection.execute("UPDATE build SET status = 'cancelled', ended = ?, result = ? WHERE id = ?",
                       (stamp, f"{ALONE}build: {note}", member["id"]))
    _move(connection, member["item"], "ready", note)


def merged(connection, read: dict) -> bool:
    """The tick moves an `enqueued` run whose lane entry merged to `cleaning`, or to `checking` when auto-pickup
    queued it (`picked`) on the hub's lane, with a fresh beat and no supervisor. `checking` runs the hub's
    refresh and dashboard health; a satellite's run cleans, as a failed check there would turn auto-pickup off
    for every host (review of sd:8393).

    The compare-and-set matches the row read, at `enqueued` and open; the
    process columns of the supervisor that enqueued it are cleared, so the
    tick spawns a fresh one and the reap judges it as any step.

    In the same transaction each item the branch held only a slice of
    (`SLICE`), still `in_progress`, returns to `ready` for its next slice
    (sd:16349); the lane closes the delivered ones itself.
    """
    with transaction(connection):
        check = run_host(read["owner"]) is None and picked(connection, read["build"])
        if not _after_merge(connection, read, "checking" if check else "cleaning"):
            return False
        for member in _members(connection, read["build"], "done"):
            row = connection.execute("SELECT item.status, item.fields, build.result FROM item JOIN build "
                                     "ON build.item = item.id WHERE build.id = ?", (member["id"],)).fetchone()
            if (row["result"] or "").endswith(SLICE) and writes.status_under_park(row) == "in_progress":
                transition(connection, member["item"], "ready", who="build",
                           reason=f"build run {read['id']}: a slice of it merged")
        return True


def _after_merge(connection, read: dict, step: str) -> bool:
    stamp = clock()
    return connection.execute(
        f"UPDATE runner_run SET step = ?, heartbeat_at = ?, supervisor_pid = NULL, "
        f"supervisor_pgid = NULL, supervisor_start = NULL, builder_pgid = NULL, builder_start = NULL, "
        f"updated_at = ? WHERE id = ? AND step = 'enqueued' AND {_SAME}",
        (step, stamp, stamp, read["id"], *(read[name] for name in REAP_READS))).rowcount == 1


def draft_pull(read: dict) -> str | None:
    """The draft pull request an open `enqueued` run of an unmanaged repository waits on, or None (lane runs)."""
    detail = read.get("detail") or ""
    if read.get("step") != "enqueued" or read.get("outcome") is not None or not detail.startswith(DRAFT_PULL):
        return None
    return detail[len(DRAFT_PULL):].strip() or None


def pull_merged(connection, read: dict, url: str) -> bool:
    """The owners merged an unmanaged repository's draft pull request: the run goes to `cleaning`, never `checking`
    (nothing of ours deploys), and each delivered task still `in_progress` moves to `done`, in one transaction.

    The same compare-and-set as `merged`; False, with nothing written, when the run moved. A member the operator
    moved on stays as it is, and one that is no task gets a note: only a task closes by status.
    """
    with transaction(connection):
        if not _after_merge(connection, read, "cleaning"):
            return False
        for member in _members(connection, read["build"], "done"):
            row = connection.execute("SELECT kind, status, fields FROM item WHERE id = ?",
                                     (member["item"],)).fetchone()
            # One parked by hand while it ran is still in_progress under its park; done ends the park (sd:11275).
            if row is None or writes.status_under_park(row) != "in_progress":
                continue
            if row["kind"] != "task":
                add_note(connection, member["item"], "action",
                         f"Build run {read['id']}: {url} merged; close this {row['kind']} item by hand")
                continue
            transition(connection, member["item"], "done", who="build",
                       reason=f"build run {read['id']}: its draft pull request {url} merged")
        return True


def lane_failed(connection, read: dict, reason: str, *, entry: str | None = None, held: bool = False) -> bool:
    """The tick ends an `enqueued` run whose lane entry failed or was skipped: `lane_failed`, released, in one write.

    The worktree stays for Retry; the lane's own note names the step.
    A failure that is only prepare's merge of origin/main conflicting queues the bundle again (`_rebuild`), and hands
    the lane entry the watch read, `entry` by id, back to the builder (pack sd:8601).
    `held`: the watch read `entry` tripped. A release since that read found this run open and reopened nothing
    (`reattach`), so the stored entry is read again in this write, and one no longer tripped ends nothing (sd:14558).
    """
    with transaction(connection):
        stamp = clock()
        if held and not _still_tripped(connection, read["branch"], entry):
            return False
        if connection.execute(
                f"UPDATE runner_run SET outcome = 'lane_failed', detail = ?, released_at = ?, updated_at = ? "
                f"WHERE id = ? AND step = 'enqueued' AND {_SAME}",
                (reason, stamp, stamp, read["id"], *(read[name] for name in REAP_READS))).rowcount != 1:
            return False
        connection.execute("UPDATE runner_lease SET released_at = ? WHERE run = ? AND released_at IS NULL",
                           (stamp, read["id"]))
        _cancel_unwanted(connection, read["build"], read["id"], stamp)
        if conflict := CONFLICT.search(reason):
            _rebuild(connection, read, reason, stamp, conflict.group(1), entry)
        return True


def _still_tripped(connection, branch: str, ident: str | None) -> bool:
    """Whether the stored lane entry `ident` on `branch` is still held by the breaker (`reads.breaker_hold`)."""
    if not ident:
        return False
    suffix = f":{ident}"
    for (body,) in connection.execute(
            "SELECT body FROM state WHERE id IN (SELECT MAX(id) FROM state WHERE kind = 'checkpoint' "
            "AND key >= ? AND key < ? AND substr(key, ?) = ? GROUP BY key)", (*reads.LANE_KEYS, -len(suffix), suffix)):
        try:
            entry = json.loads(body)
        except (TypeError, ValueError):
            continue
        if isinstance(entry, dict) and entry.get("branch") == branch and reads.breaker_hold(entry):
            return True
    return False


def reattach(connection, entry: dict) -> str | None:
    """The lead's `sd-ship lane release` of a tripped `entry` puts the build run its trip ended back at `enqueued`,
    open (sd:14558): the tick then watches the entry as any, so its merge reaches `checking`, the refresh and
    health check an auto-pickup merge gets, or `cleaning`, and a new failure ends it again. Only the lead's
    newest run, a member of its bundle still `done` (a lead item the enqueue skipped is `cancelled`), ended
    `lane_failed` at `enqueued` on the entry's branch, whose detail names this entry (`LANE_ENTRY`). Its id, or None. The caller's transaction holds the release too."""
    ident, branch = entry.get("id"), entry.get("branch")
    if not isinstance(ident, str) or not ident or not isinstance(branch, str) or not branch:
        return None
    for row in connection.execute(
            "SELECT runner_run.id, runner_run.build, runner_run.detail, runner_run.released_at FROM runner_run "
            "JOIN build ON build.id = runner_run.build WHERE build.scope = ? AND EXISTS (SELECT 1 FROM build AS "
            "member WHERE (member.id = build.id OR member.parent = build.id) AND member.status = 'done') "
            "AND runner_run.branch = ? AND runner_run.step = 'enqueued' AND runner_run.outcome = 'lane_failed' "
            "AND runner_run.released_at IS NOT NULL AND runner_run.run = "
            "(SELECT MAX(newer.run) FROM runner_run AS newer WHERE newer.build = runner_run.build)",
            (SCOPE, branch)).fetchall():
        named = LANE_ENTRY.match(row["detail"] or "")
        if named is None or named.group(1) != ident:
            continue
        stamp = clock()
        if connection.execute(
                "UPDATE runner_run SET outcome = NULL, released_at = NULL, detail = ?, updated_at = ? "
                "WHERE id = ? AND outcome = 'lane_failed' AND released_at = ?",
                (f"lane entry {ident} released; it waits in the lane again", stamp, row["id"],
                 row["released_at"])).rowcount != 1:
            continue
        lead = connection.execute("SELECT item FROM build WHERE id = ?", (row["build"],)).fetchone()
        add_note(connection, lead["item"], "comment",
                 f"Build run {row['id']} waits on lane entry {ident} again: the lead released its breaker hold")
        return row["id"]
    return None


def _rebuild(connection, read: dict, reason: str, stamp: str, base: str, entry: str | None = None) -> None:
    """Queue a bundle whose lane entry conflicted with main again under its lead, as Send to builder does, so the
    next builder merges main into the same branch (pack sd:6940). Each member still `in_progress` goes back to
    `ready`; one the operator moved stays out. A lead moved or left out of delivery, or past `CONFLICT_REBUILDS`
    for this build, queues nothing: the run stays `lane_failed` for the operator.

    The branch's newest lane entry, the one the watch read (`entry`), is handed back to the builder as Fix hands
    it, so `lane retry` refuses it while the builder holds the worktree (pack sd:8601). One not read, another
    entry since, or none: no rebuild, and a note on the lead's item says why."""
    members, behind = _sendable(connection, read)
    if not members:
        return
    if away := _split_away(connection, read):
        add_note(connection, members[0]["item"], "comment",
                 f"Build run {read['id']}: no rebuild after the lane's merge of {base} conflicted, since "
                 + left_with_commits([member["item"] for member in away], read["branch"]))
        return
    # Counted since the build's first run: a rebuild an earlier build of the item had is not this one's.
    done = connection.execute("SELECT COUNT(*) FROM note WHERE item = ? AND body LIKE ? AND timestamp >= "
                              "(SELECT MIN(created_at) FROM runner_run WHERE build = ?)",
                              (members[0]["item"], REBUILD + "%", read["build"])).fetchone()[0]
    if done >= CONFLICT_REBUILDS:
        return
    if waiting := _waiting(connection, members, behind):
        add_note(connection, members[0]["item"], "comment",
                 f"Build run {read['id']}: no rebuild after the lane's merge of {base} conflicted, since {waiting}. "
                 "Fix it on Queue once that is done.")
        return
    finding = (f"{REBUILD}{base} conflicted. Merge {base} into {read['branch']}, resolve each conflict, run the tests the "
               f"conflict touched, and commit the merge; the lane said: {reason}"[:2000])
    try:
        key, found = _lane_entry(connection, read["branch"], entry, actor="the rebuild")
        if entry is not None and found.get("id") != entry:
            raise BuildRefused(f"branch {read['branch']}'s newest lane entry is {found.get('id')}, not {entry}")
    except BuildRefused as refusal:
        add_note(connection, members[0]["item"], "comment",
                 f"Build run {read['id']}: no rebuild after the lane's merge of {base} conflicted, since the lane "
                 f"entry was not handed back: {refusal}. Retry or Fix it on Queue.")
        return
    _hand_back(connection, key, found, read["id"], who="build", by="a conflict rebuild", stamp=stamp)
    _leave(connection, behind, who="build", run=read["id"], parked=True,
           note=f"left the rebuild of build run {read['id']}: it waits on an item of its bundle")
    _send_back(connection, members, finding, stamp, who="build",
               why=f"build run {read['id']}: the lane's merge of {base} conflicted", result=reason,
               said=f"rebuild {done + 1} of {CONFLICT_REBUILDS} after the lane's merge of {base} conflicted")


def _sendable(connection, read: dict) -> tuple[list[dict], list[dict]]:
    """The members a send-back of `read`'s bundle queues again (`_sent_back`), less `behind` (`_inside`), and
    `behind`: Fix, its check and a conflict rebuild read the same split."""
    members = _sent_back(connection, read)
    behind = _inside(connection, members[0]["item"], members)[1] if members else []
    return [member for member in members if member not in behind], behind


def _waiting(connection, members: list[dict], behind: Collection[dict] = ()) -> str:
    """What a send-back's members wait on, as Retry's `_item` reads it, or "": dispatch would block and park a
    bundle sent back while a dependency is open (review of pack sd:9570). `behind`, the members the send-back
    leaves out (`_sendable`): a pause it cannot lift on one of them (`held`: a park by hand, an opening day)
    holds the send-back too, as `_free` refuses one, since it would leave cancelled under that pause and Unpark
    brings no member back (sd:11402, sd:11275). A member's bundle question holds it as the claim of the sent-back
    bundle reads it (`bundle_asked`), before the lane entry is handed back (sd:14811)."""
    riding = riders(connection, [member["item"] for member in members])
    return "; ".join([
        *(f"item {member['item']} {why}" for member in members
          if (why := paused(connection, member["item"], riding=riding)
              or bundle_asked(connection, member["item"]))),
        *(f"item {member['item']} {why}" for member in behind if (why := held(
            connection, connection.execute("SELECT * FROM item WHERE id = ?", (member["item"],)).fetchone())))])


def _sent_back(connection, read: dict) -> list[dict]:
    """The members of `read`'s bundle a send-back queues again: each `done` one whose item is still `in_progress`,
    the lead first; none without the lead, since the claim would then pick a child's branch and worktree.
    A member whose item a newer build owns (`_current`) is that build's: its `in_progress` is not this bundle's,
    so Fix, a conflict rebuild and the Build path's split never move or park it (review of build/sd-1306)."""
    lead = read["build"]
    lane = reads.lane_entries_by_item(connection)
    members = [member for member in _send_back_candidates(connection, read)
               if not held_elsewhere(connection, member["item"], read["branch"], lane)]
    return members if members and members[0]["id"] == lead else []


def _last_builds(connection, ids: Collection[int], items: Collection[int]) -> dict[int, dict]:
    """Each of `items`' newest build run outside the builds `ids`, by the bundle it rode in, keyed by item: an
    build that never ran (a press cancelled before its claim) hides no earlier build (lane review of
    build/sd-1808), nor does a run that ended before its builder ran (`step` still `claimed` or `worktree`): it
    built nothing, so the earlier run holds the item's newest work (lane review at 992ef580). A run from before
    `step` was kept (NULL) counts as built."""
    marks = ", ".join("?" for _ in ids)
    found = {item: connection.execute(
        f"SELECT runner_run.id, runner_run.outcome FROM runner_run JOIN build ON {rides()} "
        f"WHERE build.item = ? AND build.scope = ? AND build.id NOT IN ({marks}) "
        f"AND COALESCE(runner_run.step, '') NOT IN ('claimed', 'worktree') "
        f"ORDER BY runner_run.created_at DESC, runner_run.run DESC, runner_run.build DESC LIMIT 1",
        (item, SCOPE, *ids)).fetchone() for item in items}
    return {item: dict(row) for item, row in found.items() if row}


def lane_failed_start(connection, lead: int) -> dict | None:
    """Where a new bundle under build `lead` starts when its items were last built in a bundle whose lane entry
    failed: that run's `branch` and its `detail` (sd:10379). An item
    moved back to ready and built again is a fresh Build with a new branch, which from origin/main dropped the
    failed bundle's commits. None, so main, unless exactly one lane-failed run that some item last rode in had
    every item it built in this bundle: its commits cite them, and a missing one would not deliver. An item never
    built, or last built elsewhere, rides along: it cites nothing on that branch (lane review of build/sd-1808).
    That run must be the last build of each item it built, too: an item built again since has newer work on
    another branch, and the failed branch holds only its older commits (lane review at 992ef580)."""
    # A member cancelled out of this bundle (`ALONE`) is not selected: it neither builds nor delivers here.
    bundle = connection.execute(f"SELECT id, item FROM build WHERE (id = ? OR parent = ?) AND scope = ? "
                                f"AND {_in_group()}", (lead, lead, SCOPE)).fetchall()
    ids, items = {row["id"] for row in bundle}, {row["item"] for row in bundle}
    last = _last_builds(connection, ids, items)
    runs = {row["id"] for row in last.values() if row["outcome"] == "lane_failed"}
    whole = [failed for failed in (run(connection, ident) for ident in sorted(runs))
             if all(member["item"] in items and last.get(member["item"], {}).get("id") == failed["id"]
                    for member in failed["members"])]
    if len(whole) != 1:
        return None
    failed = whole[0]
    return {"run": failed["id"], "branch": failed["branch"], "detail": failed["detail"] or "", "items": items}


def outside_rebuild(connection, lead: int, cited: Collection[int]) -> list[int]:
    """Of `cited`, the items outside the bundle under `lead` when it builds again an item whose last bundle failed
    in the lane; [] for any other bundle. Its branch may start at that bundle's head (`lane_failed_start`) and so
    hold its trailers, and the lane's merge closes every open item one cites. Read from history alone, each row of
    the bundle counted, so a member that leaves mid-run turns no check off (class pass of build/sd-1808)."""
    bundle = connection.execute("SELECT id, item FROM build WHERE (id = ? OR parent = ?) AND scope = ?",
                                (lead, lead, SCOPE)).fetchall()
    ids, items = [row["id"] for row in bundle], {row["item"] for row in bundle}
    if any(last["outcome"] == "lane_failed" for last in _last_builds(connection, ids, items).values()):
        return sorted(set(cited) - items)
    return []


def delivery_hold(connection, build: int, members: list[int], cited: Collection[int],
                  asked_since: str, referred: Collection[int] = (),
                  ) -> tuple[list[int], list[int], list[int], list[int], str | None]:
    """How a build's delivery reads when it is queued: (`delivered`, `slices`, `asked`, `outside`, why it may not
    ship or None). The one rule the supervisor's enqueue (`Supervisor.enqueuing`) and `sd-ship lane enqueue --build`
    (sd:11280) ask, read from the branch's citations alone: a `Refs:` line keeps an item open, but the tree still
    carries what its commits wrote, so no body line hides a design from these checks (lead review of sd:11280).

    `delivered`: each member a trailer cites (`cited`) but one with a question since the run started, or a design
    whose ruling was taken back (`asked`, `waits_on_operator`); `slices`: each other member a commit's `Refs:`
    trailer names (`referred`), which the merge leaves open (sd:16349), but an asked one, or a design: that ships
    whole; `outside`: each cited item outside a rebuilt
    bundle (`outside_rebuild`). A delivery holds when every cited member was asked, when a delivered member
    waits on a design it leaves out (`design_left`), when an asked design rides the branch with its design.md
    written under the old ruling, or when it delivers only design (class pass of sd:10096)."""
    delivered = [item for item in members if item in cited]
    designs = aboard(connection, members)
    slices = [item for item in members if item in referred and item not in cited and item not in designs]
    asked = [item for item in [*delivered, *slices] if waits_on_operator(connection, item, asked_since)]
    delivered, slices = ([item for item in named if item not in asked] for named in (delivered, slices))
    if not delivered and not slices and asked:
        return delivered, slices, asked, [], (f"every cited item has an open question since the run started: "
                                              f"{', '.join(f'sd:{item}' for item in asked)}")
    left = design_left(connection, [*delivered, *slices], members)
    if left:
        return delivered, slices, asked, [], f"{left}; rule on the design or commit its design.md"
    stale = sorted(aboard(connection, asked))
    if stale:
        return delivered, slices, asked, [], (f"design {', '.join(f'sd:{item}' for item in stale)} waits on the "
                                              f"operator again, and the branch holds its design.md written under "
                                              f"the old ruling; rule on it")
    if delivered and aboard(connection, delivered) == set(delivered):
        return delivered, slices, asked, [], (f"the branch delivers only design "
                                              f"{', '.join(f'sd:{item}' for item in delivered)}, and a design ships "
                                              f"with code; settle what held the code items")
    return delivered, slices, asked, outside_rebuild(connection, build, cited), None


def branch_slices(connection, branch: str, cited: Collection[int], referred: Collection[int]) -> list[int]:
    """The items a lane entry on `branch` lands a slice of (`delivery_hold`), of the build bundle whose newest run
    published it; none for a branch no build published (sd:16349)."""
    ran = branch_run(connection, branch)
    if ran is None:
        return []
    newest = run(connection, ran["id"])
    members = [member["item"] for member in newest["members"]]
    return delivery_hold(connection, newest["build"], members, cited, newest["asked_since"],
                         set(referred) - left(connection, branch, members))[1]


def ready_slices(connection) -> list[int]:
    """Return to ready each blocked item whose blocked build's branch a hand enqueue then merged as a slice; the items
    (sd:16349). The run had ended, so `merged` never sees that merge.

    The merge answers the block only when the item's newest uncancelled entry names it a slice, is on that
    build's branch and finished after the build ended. The build goes to `done` in the same transaction, so a
    second tick, or an item blocked again by hand, moves nothing."""
    rows = connection.execute(
        "SELECT build.id, build.item, build.ended, runner_run.id AS run, runner_run.branch FROM build "
        "JOIN item ON item.id = build.item JOIN runner_run ON runner_run.build = COALESCE(build.parent, build.id) "
        "WHERE build.scope = ? AND build.status = 'blocked' AND item.status IN ('blocked', ?) "
        "AND build.id = (SELECT MAX(id) FROM build AS newer WHERE newer.item = build.item AND newer.scope = build.scope) "
        "AND runner_run.run = (SELECT MAX(run) FROM runner_run AS newer WHERE newer.build = runner_run.build) "
        "ORDER BY build.item", (SCOPE, writes.PARKED)).fetchall()
    lanes = reads.lane_entries_by_item(connection) if rows else {}
    readied = []
    for row in rows:
        entry = next((entry for _key, _first, entry in reversed(lanes.get(row["item"], []))
                      if entry.get("status") != "cancelled"), {})
        if (entry.get("status") != "merged" or entry.get("delivery_pending") or entry.get("branch") != row["branch"]
                or row["item"] not in (entry.get("slices") or ()) or not _later(entry.get("finished_at"), row["ended"])):
            continue
        try:
            with transaction(connection):
                if connection.execute(
                        "UPDATE build SET status = 'done', result = ? WHERE id = ? AND status = 'blocked' AND ended = ?",
                        (f"lane entry {entry['id']} merged a slice of it after the run ended", row["id"],
                         row["ended"])).rowcount != 1:
                    continue
                item = connection.execute("SELECT status, fields FROM item WHERE id = ?", (row["item"],)).fetchone()
                if writes.status_under_park(item) == "blocked":
                    transition(connection, row["item"], "ready", who="build",
                               reason=f"lane entry {entry['id']} merged a slice of it, from build run {row['run']}")
                    readied.append(row["item"])
        except writes.TransitionRefused:
            continue  # a row only its source moves: one refusal must not stop the tick
    return readied


def _later(stamp: Any, than: Any) -> bool:
    """Whether ISO time `stamp` is at or after `than`; False when either does not read."""
    try:
        return datetime.fromisoformat(stamp) >= datetime.fromisoformat(than)
    except (TypeError, ValueError):
        return False


def landed(connection, branch: str) -> bool:
    """Whether the newest lane entry on `branch` merged; False when it does not read."""
    try:
        _lane_entry(connection, branch, takes=("merged",))
    except BuildRefused:
        return False
    return True


def lane_fix_check(connection, run: str) -> tuple[list[dict], str, dict]:
    """Whether Fix on a failed lane entry (pack sd:8584) takes build run `run`: its bundle's members to send back, and
    the lane entry's key and body to hand back. Fix's state on the page and its press both read this one check.

    Only one state passes: `run` is its lead's latest run, released, ended `lane_failed`; the lead build is
    `done`; a member is still `in_progress`; and the branch's newest lane entry failed (`_lane_entry`). Every other
    state is `BuildRefused` with its reason, so a blocked or cancelled rebuild is never a plain Send to builder."""
    read = connection.execute("SELECT * FROM runner_run WHERE id = ?", (run,)).fetchone()
    if read is None:
        raise BuildRefused(f"no build run {run}")
    latest = connection.execute("SELECT id FROM runner_run WHERE build = ? ORDER BY run DESC LIMIT 1",
                                (read["build"],)).fetchone()
    status = connection.execute("SELECT status FROM build WHERE id = ?", (read["build"],)).fetchone()
    if latest["id"] != run:
        raise BuildRefused(f"build run {latest['id']} is newer than {run}")
    if read["released_at"] is None:
        raise BuildRefused(f"build run {run} still holds its lease")
    if read["outcome"] != "lane_failed":
        raise BuildRefused(f"build run {run} ended {read['outcome'] or 'nothing yet'}, not lane_failed; Fix sends "
                           "back only a bundle whose lane entry failed")
    if status is None or status[0] != "done":
        # A lead the run blocked on an operator question names it, and Retry once it is answered (sd:13711).
        # After a hand split its items build fresh, and the refusal says so (lead review at 82a75cedd).
        away = _split_away(connection, dict(read)) if status is not None else []
        raise BuildRefused((status is not None and lead_asks(connection, read["build"]))
                           or (away and left_with_commits([member["item"] for member in away], read["branch"]))
                           or f"the bundle is {status[0] if status else 'gone'} again")
    members, behind = _sendable(connection, dict(read))
    if not members:
        raise BuildRefused(_moved_on(connection, dict(read)))
    if away := _split_away(connection, dict(read)):
        raise BuildRefused(left_with_commits([member["item"] for member in away], read["branch"]))
    if waiting := _waiting(connection, members, behind):
        raise BuildRefused(f"{waiting}; Fix sends the bundle back once that is done")
    named = LANE_ENTRY.match(read["detail"] or "")
    return members, *_lane_entry(connection, read["branch"], named.group(1) if named else None)


def _tasks_refusals(connection, items: list[int], *, once_ready: bool = False) -> dict[int, str]:
    """Why Tasks' Build (`queue`) refuses each of `items`, the rest pressed together: what a step that names Tasks
    asks, so the step named is one Tasks takes (review of build/sd-3300). It reads as the press reads: a restore
    refuses all; each item passes `_item` with the press's rides (`_pressed_rides`), a build's park lifted. An item
    refused leaves the press, so the rest is read again without it: a member that waits on a refused design is
    refused too. `once_ready`: as the press reads an item once it is set ready, its park by hand and
    `_press_refusal`, for a planning or blocked one."""
    if restoration_pending(connection):
        return dict.fromkeys(items, RESTORING)
    refused: dict[int, str] = {}
    while True:
        pressed = [item for item in items if item not in refused]
        riding = _pressed_rides(connection, pressed)
        found: dict[int, str] = {}
        for item in pressed:
            why: str | None = ""
            if once_ready:
                why = (f"item {item} {parked_why(connection, item)}" if hand_park(connection, item) else
                       _press_refusal(connection, connection.execute(_REPO, (item,)).fetchone(), riding=riding))
            else:
                try:
                    _item(connection, item, riding=riding, lift=True)
                except BuildRefused as refusal:
                    why = str(refusal)
            if why:
                found[item] = why
        if not found:
            return refused
        refused.update(found)


def _moved_on(connection, read: dict) -> str:
    """Why Fix has no bundle to send back for `read`, its lead item no longer in_progress on its branch, with the step
    that works from its lead's status (sd:12759): Tasks builds a ready or planning item (sd:15858), so a blocked lead is
    set ready first; a lead a hand split moved to a lane entry of its own that holds its work is named with that
    entry's step, as Tasks' Build refuses it (`_split_holds`, sd:12761), or one that merged it (`left_bundle`,
    lane review at 7b646926), and the rest left to build fresh (`split_left`); a done or cancelled lead leaves
    nothing to send back. Each Tasks step is named only when Tasks' own check takes it (`_tasks_refusals`); else
    that check's refusal is named."""
    lead = connection.execute("SELECT item FROM build WHERE id = ?", (read["build"],)).fetchone()["item"]
    row = connection.execute("SELECT status, fields FROM item WHERE id = ?", (lead,)).fetchone()
    status = writes.status_under_park(row) if row is not None else "gone"
    said = f"its lead sd:{lead} moved on since the lane failed and is {status}"
    entry = _newest_elsewhere(connection, lead, read["branch"])
    if entry.get("status") in (*LANE_HOLDS, "merged"):  # as `left_bundle` reads a split
        moved = f"its lead sd:{lead} moved to lane entry {entry.get('id')} on branch {entry.get('branch')}, which"
        if entry["status"] == "merged":
            said = f"{moved} merged it"
        else:
            step = ("it lands or fails there" if entry["status"] in reads.LANE_LIVE
                    else "release or cancel it in the lane" if reads.breaker_hold(entry)  # pack sd:13602
                    else "Retry that entry in the lane")
            said = f"{moved} is {entry['status']} and holds its work; {step}"
        rest = [member["item"] for member in _send_back_candidates(connection, read)
                if member["item"] != lead and not held_elsewhere(connection, member["item"], read["branch"])]
        refused = _tasks_refusals(connection, rest)
        steps = [f"Tasks refuses sd:{item}: {refused[item]}" for item in rest if item in refused]
        if free := [item for item in rest if item not in refused]:
            names = ", ".join(f"sd:{item}" for item in free)
            steps.insert(0, f"Build {names} from Tasks to build them fresh on a new branch")
        return "; ".join([said, *(steps or ["nothing is left to send back"] if entry["status"] == "merged" else steps)])
    if status in ("ready", "planning", "blocked"):
        if why := _tasks_refusals(connection, [lead], once_ready=status != "ready").get(lead):
            return f"{said}; Tasks refuses it: {why}"
        return f"{said}; {'set it ready, then ' if status == 'blocked' else ''}Build it from Tasks"
    if status == "in_progress":
        return f"its lead sd:{lead} has a newer build; act on that build"
    return f"{said}; nothing is left to send back"


def lane_fix(connection, run: str, finding: str, *, who: str) -> list[int]:
    """Fix on a failed lane entry (pack sd:8584): the bundle whose run ended `lane_failed` goes back to its builder
    with `finding` as a Send to builder note, as a conflict's rebuild does; the items queued again. The lane entry is
    handed back to the builder first. The caller holds the transaction and checked the lead's revision. A state
    `lane_fix_check` refuses is `BuildRefused` and writes nothing. With no `finding` (a plain Build), the note
    tells the failure of the entry handed back, not of the one the run's detail names (`lane_said`, sd:14474)."""
    members, key, entry = lane_fix_check(connection, run)
    finding = finding or f"the lane entry failed; fix what it names: {lane_said(entry)}"[:2000]
    _leave(connection, _sendable(connection, dict(connection.execute("SELECT * FROM runner_run WHERE id = ?",
                                                                     (run,)).fetchone()))[1],
           who=who, run=run, parked=True, note=f"left Fix of build run {run}: it waits on an item of its bundle")
    stamp = clock()
    _hand_back(connection, key, entry, run, who=who, by="Fix", stamp=stamp)
    said = f"Fix of build run {run}'s failed lane entry"
    _send_back(connection, members, FINDING + finding, stamp, who=who, why=said, result=said, said=said)
    return [member["item"] for member in members]


def take_over(connection, failed: dict, run: str) -> str:
    """Build run `run` starts its branch at the failed bundle `failed`'s tip (`lane_failed_start`), so it owns that
    work now: the failed lane entry is handed back (`_hand_back`), as Fix does. Its head may stay unchanged, and the
    lane refuses a head an imported entry ended (`sd_lane.refuse_ran`) but not a cancelled one; nor does a Retry
    of the old entry deliver the same commits beside the rebuild (lead review of build/sd-1808). Only the entry the
    failed run recorded is handed back, as the conflict rebuild checks: a newer one on that branch (a lane Retry)
    is an attempt this build never read. Answers "" once handed back, or why not: one already handed back by an
    earlier try of this start, another entry, or a lane not read, writes nothing, and the enqueue then names
    any refusal."""
    named = LANE_ENTRY.match(failed["detail"] or "")
    ident = named.group(1) if named else None
    with transaction(connection):
        try:
            key, entry = _lane_entry(connection, failed["branch"], ident, actor="the rebuild")
            if ident is not None and entry.get("id") != ident:
                raise BuildRefused(f"branch {failed['branch']}'s newest lane entry is {entry.get('id')}, not {ident}")
        except BuildRefused as refused:
            return str(refused)
        _hand_back(connection, key, entry, run, who="build", by="a rebuild", stamp=clock())
    return ""
