"""Lane watch: follow items to their merge, delivery and design end, and the watch verbs.

Part of `sd_lane`, split by verb (pack sd:11310); it imports lower lane siblings only.
"""

from __future__ import annotations

import datetime
import os
import pathlib
import time
from typing import Any, Callable

import sd_lib
from sd_lane_base import (
    BIN,
    HUB_UNAVAILABLE,
    TRIPPED,
    WATCH_PAUSE,
    BuildRefused,
    LaneError,
    Queue,
    _members,
    breaker_holds,
    enqueue_order,
    on_hub,
    queue_for,
    require_sd_db,
    stored,
)
from sd_lane_land import reap
from sd_lane_run import gate_ends, merge_delivered, watch_pause, watched_merge

#: A build's statuses while it builds: the watch waits on them (sd:10908).
BUILDING = ("queued", "running", "ending")
#: The refused reads in a row a watch waits through for this satellite's follow to bring the hub's build to
#: disk (sd:14471): an hour of `WATCH_PAUSE`, the follow job's 45-minute drain wait and a follow. Past
#: them the refusal ends the watch, `hub_unavailable`, as before.
FOLLOW_READS = 3600 // WATCH_PAUSE


def follow_build(refused: BuildRefused, reads: int, again: list[str] | None, write: Callable[[str], Any]) -> None:
    """A watch's read the hub refused for this process's build, the `reads`th in a row (sd:14471).

    No retry in this process passes it: the handshake names the build this
    process loaded. Once the files on disk hold the build the hub named
    (`remote.disk_holds`, as a build run follows it, pack sd:8182), which
    this satellite's `repo-sync.sh follow` job brings, the watch replaces
    itself with `again`, the same watch under the same pid, and does not
    return. Until then it returns, and the caller reads again after its
    pause. It raises the refusal, which ends the watch `hub_unavailable` as
    before: with no command to start (`again` None, a caller that is no
    command line), for a refusal that names no build to follow
    (`SchemaTooNew`), past `FOLLOW_READS`, or when the exec fails.
    """
    require_sd_db()
    from sd_db import follow, remote  # noqa: PLC0415 - sd_db is required above
    fault = refused.fault
    if again is None or not isinstance(fault, remote.BuildMismatch) or reads > FOLLOW_READS:
        raise refused
    if remote.disk_holds(fault):
        write(f"the disk holds the hub's build {fault.hub_build or fault.hub}; starting the watch again on it")
        try:
            follow._exec(again, dict(os.environ))
        except OSError as error:
            raise BuildRefused(f"{refused} The watch did not start again: {error}", code=HUB_UNAVAILABLE) from None
    if reads == 1:
        write(f"hub refused this build: {type(fault).__name__}: {fault}; reading again until "
              "`repo-sync follow` brings the hub's build to disk")


def delivering_entry(connection: Any, repository: str, item: int, *, cancelled: bool = False) -> dict[str, Any] | None:
    """The newest entry not cancelled that holds `item`: its own, or a bundle's that `closes` it or lands a slice, whoever
    enqueued it (`--mine` too, lead review round 4 of sd:11249). With `cancelled`, a cancelled one too: `--mine`
    reads an operator's cancel as the item's end (lead review round 6 of sd:11249); enqueue refuses a second live
    entry, so none older still runs behind it.

    A bundle's entry is keyed by its lead; each other member rides in
    `closes`, so `newest_entry` alone found none for it (review of sd:10908).
    An entry that holds `item` as a slice alone comes back as the `associate-only` claim it is for that item:
    its merge leaves the item open, so a build that blocked after it speaks (`build_ended_last`, sd:16349).
    """
    order = enqueue_order(connection, repository)
    found = max((row for row in stored(connection, repository) if (cancelled or row.get("status") != "cancelled")
                 and item in _members(row)),
                key=lambda row: order.get(row["id"], 0), default=None)
    return found if found is None or item in _members({**found, "slices": None}) else {**found, "claim": "associate-only"}


def newest_build(connection: Any, item: int) -> dict[str, Any] | None:
    """`item`'s newest build, its status, result and end, or None."""
    row = connection.execute("SELECT status, result, ended FROM build WHERE item = ? AND scope = 'build' "
                             "ORDER BY id DESC LIMIT 1", (item,)).fetchone()
    return dict(row) if row else None


def stamp_seconds(stamp: Any) -> float | None:
    """A UTC stamp, `Z` or `+00:00`, as epoch seconds; None for one that does not read."""
    try:
        moment = datetime.datetime.fromisoformat(str(stamp))
    except ValueError:
        return None
    return (moment if moment.tzinfo else moment.replace(tzinfo=datetime.UTC)).timestamp()


def build_ended_last(build: dict[str, Any] | None, entry: dict[str, Any] | None) -> bool:
    """Whether `build` ended short of the lane, blocked or cancelled, after `entry` was enqueued, or with none.

    A build that ended `done` enqueued the entry, and a merged `deliver`
    entry landed the item, whatever a build did after it; an
    `associate-only` merge is an earlier pull request, so a build that
    blocked after it still speaks. A stamp that does not
    read leaves the entry to speak, as before builds were read. Stamps
    hold whole seconds, so a build that ended in the second of the
    enqueue speaks: the watch ends, not waits (review of sd:10908).
    A cancelled build does not speak over an entry still pending or
    running: that entry lands the item, as a hand branch the lead
    enqueued before cancelling the queued build does (sd:13179). Nor over a tripped one: it waits on
    the lead's split or release, which the watch names (lead review round 8 of pack sd:13602).
    """
    if build is None or build["status"] in (*BUILDING, "done"):
        return False
    if entry is None:
        return True
    if entry.get("status") == "merged" and entry.get("claim") == "deliver":
        return False
    if build["status"] == "cancelled" and entry.get("status") in ("pending", "running", TRIPPED):
        return False
    ended, enqueued = stamp_seconds(build["ended"]), stamp_seconds(entry.get("enqueued_at"))
    return ended is not None and enqueued is not None and ended >= enqueued


def still_runs(entry: dict[str, Any] | None, build: dict[str, Any] | None) -> bool:
    """Whether an item's build or newest entry still runs: a build that ended after its entry speaks first.

    A tripped entry (pack sd:13602) is neither pending nor running: every watch that asks here, `--item` and
    `--mine` alike, ends on it rather than poll."""
    if build and build["status"] in BUILDING:
        return True
    if build is not None and build_ended_last(build, entry):  # before a pending entry: review of sd:10908
        return False
    return entry is not None and entry.get("status") in ("pending", "running")


def item_end(queue: Queue, item: int, entry: dict[str, Any] | None, build: dict[str, Any] | None,
             write: Callable[[str], Any]) -> bool | None:
    """None while `item`'s entry or build runs; else its one line written, and whether it merged."""
    require_sd_db()
    from sd_db.repos import item_ref  # noqa: PLC0415 - sd_db is required above
    status, ref = (entry.get("status") if entry else "none"), item_ref(item, queue.repository)
    if still_runs(entry, build):
        return None
    if held := design_holds(entry, build):  # a done design no code build took: the operator's (sd:11813)
        write(f"{ref} {held}")
        return False
    if build is not None and build_ended_last(build, entry):
        reason = " ".join(str(build["result"] or "no reason recorded").split())
        write(f"{ref} build {build['status']}: {reason}")
        return False
    if held := breaker_holds(entry):  # the lead's to split or release (pack sd:13602)
        write(f"{ref} {held}")
        return False
    if entry is None:
        write(f"{ref} none: no lane entry that is not cancelled")
    elif status == "merged":
        write(f"{ref} {watched_merge(entry)}")
        if said := reap(queue, entry):  # sd:6727
            write(f"{ref} {said}")
    else:
        write(f"{ref} {status}: {entry.get('reason') or entry.get('code') or 'no reason recorded'}")
    return merge_delivered(entry)


def flushed_print(line: str) -> None:
    """Print `line` now: a watch run with its output to a file held each line until exit (sd:11184)."""
    print(line, flush=True)


def watch_items(queue: Queue, items: list[int], write: Callable[[str], Any] = flushed_print, *,
                again: list[str] | None = None) -> int:
    """Wait until each item's build and newest entry that is not cancelled end; 0 when every one merged (sd:3565).

    It reads the hub alone, through `queue`, resolved once: the merge may
    remove the worktree it started in. One line per item as it ends. An item
    whose newest build is queued or running waits on it, entry or
    none (sd:10908); one whose build blocked or was cancelled after its
    newest entry, pending or not, or with none, names the build's result;
    one with neither ends at once. Any end that is not a delivered merge
    ends the whole watch, exit 1, after the read that found it: a watch
    that waited on another item held three failures unseen (sd:11184).
    A read the hub did not answer is no end: it reads again after the
    pause. A hub that refuses this build stops it, unless `again`, this
    watch's command line less its items, can start it again on the hub's
    build (`follow_build`, sd:14471): then with the items still running
    only, so no ended item prints or is reaped twice. A merge whose
    delivery is pending is no success: its line says so (sd:9923).
    """
    require_sd_db()

    left, merged, refusals = list(dict.fromkeys(items)), True, 0
    while True:
        try:
            newest = on_hub(queue, lambda connection: {
                item: (delivering_entry(connection, queue.repository, item),
                       newest_build(connection, item)) for item in left},
                write=False)
            refusals = 0
        except BuildRefused as error:
            refusals += 1
            follow_build(error, refusals, None if again is None else
                         [*again, *(word for item in left for word in ("--item", str(item)))], write)
            newest = {}
        except LaneError as error:
            if error.code != HUB_UNAVAILABLE:
                raise
            write(f"hub unavailable: {error}; reading again")
            newest = {}
        for item, (entry, build) in newest.items():
            ended = item_end(queue, item, entry, build, write)
            if ended is not None:
                left.remove(item)
                merged = merged and ended
        if not merged:
            return 1  # a failure needs the operator now, not after the others (sd:10908, sd:11184)
        if not left:
            return 0
        watch_pause()


def starters(connection: Any, keys: list[str]) -> dict[tuple[int, int], str]:
    """`(item, build)` of each build of the repository at `keys`, and the harness session that started it,
    by `mine`'s rule: the newest queue note that names a session; else the item's previous starter.
    A design build's note, `Design build N queued`, counts as a code build's does (sd:11813)."""
    sd_lib.import_sd_db()  # every caller holds an sd_db connection, so this finds it
    from sd_db import build, paths  # noqa: PLC0415
    marks = paths.placeholders(keys)
    notes = connection.execute(
        f"SELECT note.item, note.body, note.harness_session FROM note JOIN item ON item.id = note.item "  # nosec B608 - only ? placeholders are interpolated
        f"WHERE note.session IS NULL AND note.kind = 'comment' "
        f"AND (substr(note.body, 1, 6) IS 'Build ' OR substr(note.body, 1, 13) IS 'Design build ') "
        f"AND item.repo IN ({marks}) ORDER BY note.id", keys)
    starter: dict[tuple[int, int], str] = {}
    unnamed: set[tuple[int, int]] = set()
    for row in notes:
        words = str(row["body"]).split()
        if words[:2] == ["Design", "build"]:
            del words[0]
        elif words[1:2] == [build.WAS]:  # as written before 054, which left notes as written (pack sd:11274)
            del words[1]
        if len(words) > 2 and words[1].isdigit() and words[2] == "queued":  # the queue note's form, not a mention
            key = (row["item"], int(words[1]))
            if row["harness_session"]:
                starter[key] = row["harness_session"]  # the newest note that names a session speaks
            else:
                unnamed.add(key)
    for item, ident in sorted(unnamed - starter.keys(), key=lambda key: key[1]):
        before = [(other, who) for (one, other), who in starter.items() if one == item and other < ident]
        if before:
            starter[(item, ident)] = max(before)[1]
    return starter


#: The build scopes `--mine` follows: a code build and a design build (`sd_db.draft`, sd:11813).
FOLLOWED = "('build', 'draft')"


def mine(connection: Any, repository: str, keys: list[str], session: str
         ) -> dict[int, tuple[Any, Any, dict[str, Any]]]:
    """Each item of this repository whose build `session` started last, or that a lane entry `session` enqueued
    carries, with its newest delivering entry, a cancelled one too, whoever enqueued it, this session's newest
    build of it, and the item's `status` (`finished`).

    The session picks the items; each item's entry is then read as `watch_items` reads it: a Retry on Today
    runs `lane retry` with no session, and its merge is the item's end (lead review round 4 of sd:11249).
    Who started a build is read from its own record, never from a key it shares with another session's:

    - A build is the session's whose queue note, `Build N queued ...`, is the newest one of that
      build that names a session: a Retry reuses the row, so its end is its last starter's. A note with
      no session, the supervisor's own send-back, leaves it with that starter. Only a note the build wrote
      counts, one with no author (`note.session`): a hand comment in that form starts nothing.
    - A build whose queue notes name no session, a Build or pickup on the dashboard, is the item's last
      starter's, as a sessionless Retry note is (round 4).
    """
    sd_lib.import_sd_db()
    from sd_db import build  # noqa: PLC0415
    old = f"Build {build.WAS} "  # the queue note as written before 054 (pack sd:11274)
    starter = starters(connection, keys)
    assigned: dict[int, list[int]] = {}
    for (item, ident), who in starter.items():
        # a palette `exec` job writes the same queue note; only a build is followed (lead review of sd:11274)
        if who == session and connection.execute(
                f"SELECT 1 FROM build WHERE id = ? AND item = ? AND scope IN {FOLLOWED}", (ident, item)).fetchone():  # nosec B608 - a constant
            assigned.setdefault(item, []).append(ident)
    builds: dict[int, Any] = {}
    for item, idents in assigned.items():
        rows = [connection.execute(f"SELECT id, status, result, ended, scope, parent, run_count FROM build "  # nosec B608 - a constant
                                   f"WHERE id = ? AND item = ? AND scope IN {FOLLOWED}", (ident, item)).fetchone()
                for ident in dict.fromkeys(idents)]
        newest = max((row for row in rows if row is not None), key=lambda row: row["id"], default=None)
        builds[item] = design_end(connection, item, newest) if newest else None
    queued = [number for row in stored(connection, repository) if row.get("session") == session
              for number in sorted(_members(row))]
    for item in queued:
        if item in builds:
            continue
        # A first Build on Today of an item this session enqueued: its queue note names no session, so no
        # starter holds it (lead review of sd:11244). Follow the newest such build, as `--item` does.
        newest = connection.execute(
            "SELECT build.status, build.result, build.ended FROM build JOIN note "
            "ON note.item = build.item AND (note.body LIKE 'Build ' || build.id || ' queued%' "
            "OR note.body LIKE ? || build.id || ' queued%') "
            "WHERE build.item = ? AND build.scope = 'build' AND note.session IS NULL "
            "AND note.harness_session IS NULL ORDER BY build.id DESC LIMIT 1", (old, item)).fetchone()
        if newest:
            builds[item] = dict(newest)
    found: dict[int, tuple[Any, Any, dict[str, Any]]] = {}
    for item in dict.fromkeys([*assigned, *queued]):
        held = connection.execute("SELECT status FROM item WHERE id = ?", (item,)).fetchone()
        found[item] = (delivering_entry(connection, repository, item, cancelled=True), builds.get(item),
                       dict(held) if held else {})
    return found


#: The comment a design run writes when the press refuses its ride (`sd_db.draft.write`).
NO_RIDE = "Design written; no build queued:"


def design_end(connection: Any, item: int, design: Any) -> dict[str, Any]:
    """`item`'s newest build `design` as `--mine` follows it: itself, unless it is a design build that ended done
    (lead review round 3 of sd:11813).

    A done design build is a handoff only when a code build took the design: the newest code build queued after
    it, whichever note queued it, is then the build to follow. With none, the design holds, and `holds` says why:
    its open question, the run's refusal note, or no build at all, as one a ruling answered waits on Build."""
    sd_lib.import_sd_db()
    from sd_db import build  # noqa: PLC0415
    if design["scope"] != "draft" or design["status"] != "done":
        return _ride(connection, item, design)
    ride = connection.execute("SELECT status, result, ended, scope, parent, run_count FROM build WHERE item = ? "
                              "AND scope = 'build' AND id > ? ORDER BY id DESC LIMIT 1", (item, design["id"])).fetchone()
    if ride:
        return _ride(connection, item, ride)
    refused = connection.execute("SELECT body FROM note WHERE item = ? AND kind = 'comment' AND timestamp >= ? "
                                 "AND substr(body, 1, ?) IS ? ORDER BY id DESC LIMIT 1",
                                 (item, design["ended"] or "", len(NO_RIDE), NO_RIDE)).fetchone()
    waits = build.design_waits(connection, item)
    said = " ".join(refused["body"].split()) if refused else ""
    holds = (f"design {waits}" if waits else said[:1].lower() + said[1:] if said
             else "design written, and no code build is queued: Build it")
    return {**{key: design[key] for key in KEPT}, "holds": holds}


#: What `mine` keeps of a build row.
KEPT = ("status", "result", "ended", "scope")
#: The status `mine` gives a design's queued row that no queued code build of its repository can lead: it is
#: no build that runs, and no failure (ruling round of sd:11813).
RIDES = "rides"


def _ride(connection: Any, item: int, row: Any) -> dict[str, Any]:
    """`row` as `mine` keeps it, its status `RIDES` when it is a fresh design row (`build._rides`), which never
    leads a build, and its repository has no queued code build to lead it: the watch polled it for good. Only a
    fresh row leads a bundle a ride joins (`build._bundle`): a retry or a member under a lead claims alone."""
    sd_lib.import_sd_db()
    from sd_db import build  # noqa: PLC0415
    own = {key: row[key] for key in KEPT}
    fresh = {"item": item, "parent": row["parent"], "run_count": row["run_count"]}
    if row["scope"] != "build" or row["status"] != "queued" or not build._rides(connection, fresh):
        return own
    # The scheduler takes no paused design and none whose question reopened (`build._bundle`): the operator's.
    record = connection.execute("SELECT * FROM item WHERE id = ?", (item,)).fetchone()
    if hold := build.design_waits(connection, item) or (build.held(connection, record) if record else ""):
        return {**own, "status": RIDES, "holds": f"design {hold}"}
    others = connection.execute(
        "SELECT build.item, build.parent, build.run_count FROM build JOIN item ON item.id = build.item "
        "WHERE build.status = 'queued' AND build.scope = 'build' AND build.item != ? "
        "AND build.parent IS NULL AND build.run_count = 0 "
        "AND item.repo IS (SELECT repo FROM item WHERE id = ?)", (item, item)).fetchall()
    return own if any(not build._rides(connection, other) for other in others) else {**own, "status": RIDES}


def design_holds(entry: dict[str, Any] | None, build: dict[str, Any] | None) -> str | None:
    """Why a done design build no code build took holds its item, unless a lane entry enqueued after it speaks."""
    if build is None or not build.get("holds"):
        return None
    after = entry is not None and (stamp_seconds(entry.get("enqueued_at")) or 0) > (stamp_seconds(build["ended"]) or 0)
    return None if after else build["holds"]


def finished(entry: dict[str, Any] | None, build: dict[str, Any] | None, item: dict[str, Any]) -> str | None:
    """What ended an item `--mine` follows with nothing for the lead to do, or None when `item_end` speaks for it
    (lead review round 6 of sd:11249). `item` holds the item's `status`, `parked` when parked (sd:11275).

    - An item done by hand needs nothing more, whatever its build did; a merge still speaks as a merge.
    - A design's queued row with no code build queued to lead it (`RIDES`) waits on the next one (sd:11813).
    - A build cancelled by the operator, its result no `ALONE` leave, is the operator's own act.
    - A member that left its bundle: its run skipped it, no commit citing it (`build.SKIPPED_ALONE`, the item
      back at ready, sd:11248), or a Retry left it out unparked to build on its own (`build.LEFT_OUT`, `_free`).
      One left out parked on its question, or moved to another repository, ends the watch.
    - A lane entry the operator cancelled, with no build that ended after it.
    """
    sd_lib.import_sd_db()  # every caller holds an sd_db connection, so this finds it
    from sd_db.build import LEFT_OUT, SKIPPED_ALONE  # noqa: PLC0415
    from sd_db.runner import ALONE  # noqa: PLC0415
    status = (entry or {}).get("status")
    if item.get("status") == "done" and status != "merged":
        return "item done; finished, not a failure"
    if build is not None and build["status"] == RIDES and not build.get("holds"):  # a hold is `item_end`'s
        return "design written; its build waits for the repository's next code build, finished, not a failure"
    if build is not None and build_ended_last(build, entry):
        result = " ".join(str(build["result"] or "").split())
        if build["status"] != "cancelled":
            return None
        if not result.startswith(ALONE):
            return f"build cancelled: {result or 'no reason recorded'}; finished, not a failure"
        if result.startswith(SKIPPED_ALONE) or (LEFT_OUT in result and item.get("status") != "parked"):
            return f"{result}; left its bundle, not a failure"
        return None
    if status == "cancelled":
        return f"lane entry cancelled: {(entry or {}).get('reason') or 'no reason recorded'}; finished, not a failure"
    return None


def watch_mine(queue: Queue, root: pathlib.Path, session: str, write: Callable[[str], Any] = flushed_print, *,
               again: list[str] | None = None) -> int:
    """`watch --mine` (sd:11249): follow every item `session` built or enqueued in this repository (`mine`), new ones
    too, with no item list; one line per item as it ends, and exit 0 once none runs and every one merged. Any end
    that is not a delivered merge ends the watch, exit 1, after the read that found it, as `watch_items` does
    (sd:11184): a watch that waited on the others woke the lead only once all of them ended.

    What already ended when the watch starts is reported too, so a failure from before the start fails the watch
    (review of sd:11249). An item's end is keyed by its entry and its build's end, so each end prints once and a
    later build or entry of the same item is followed again. A read the hub did not answer is no end. A member
    that left its bundle with nothing to do, a cancel by the operator and an item done by hand (`finished`) are
    no failure: each line says so, and the watch follows the others. A hub that refuses this build ends it, unless
    `again` can start it again on the hub's build (`follow_build`, sd:14471): a watch that starts so reports what
    ended before it once more, as any `--mine` watch does at its start.
    """
    require_sd_db()
    from sd_db import paths  # noqa: PLC0415 - sd_db is required above
    from sd_db.repos import item_ref  # noqa: PLC0415
    # Resolved once: a merge may remove the worktree the watch started in (review of sd:11249).
    keys = paths.keys(str(sd_lib.main_worktree_root(root)))
    seen: set[tuple[Any, ...]] = set()
    merged, refusals = True, 0
    while True:
        try:
            rows = on_hub(queue, lambda connection: mine(connection, queue.repository, keys, session), write=False)
            refusals = 0
        except BuildRefused as error:  # no retry in this process passes it: the caller ends hub_unavailable, or
            refusals += 1              # the watch starts again on the hub's build, as --item does
            follow_build(error, refusals, None if again is None else [*again, "--mine"], write)
            rows = None
        except LaneError as error:
            if error.code != HUB_UNAVAILABLE:
                raise
            write(f"hub unavailable: {error}; reading again")
            rows = None
        if rows is not None:
            running = False
            for item, (entry, build, state) in rows.items():
                if still_runs(entry, build):  # before `seen`: a reported item may build again (review of sd:11249)
                    running = True
                    continue
                key = (item, (entry or {}).get("id"), (build or {}).get("ended"))
                if key in seen:
                    continue
                seen.add(key)
                if said := finished(entry, build, state):
                    write(f"{item_ref(item, queue.repository)} {said}")
                    continue
                merged = bool(item_end(queue, item, entry, build, write)) and merged
            if not merged:
                return 1  # a failure needs the lead now, not after the others (sd:11184)
            if not running:
                if not seen:
                    write(f"nothing session {session} started runs in {queue.repository}")
                return 0
        watch_pause()


def gate_watch(args: Any) -> bool:
    """Whether `lane watch` prints gate ends from any folder: neither `--item` nor `--mine` names what to follow."""
    return args.lane_command == "watch" and not (args.items or args.mine)


def watch_main(root: pathlib.Path, environ: dict[str, str], args: Any) -> int:
    """`watch --item` or `watch --mine`, each on this checkout's queue."""
    if args.items and args.mine:
        raise LaneError("--mine follows this session's builds and entries; drop --item, or drop --mine")
    # This watch as a command a refused build starts again (`follow_build`, sd:14471), in the main checkout: a
    # merge leaves that in place when it removes the worktree the watch started in.
    main = sd_lib.main_worktree_root(root)
    again = [str(BIN / "sd-ship"), "-C", str(main), "lane", "watch"]
    os.chdir(main)  # cleanup keeps a tree a process works in, and a watch only waits (sd:15959)
    if args.items:
        return watch_items(queue_for(root, environ), args.items, again=again)
    require_sd_db()
    from sd_db import sessions  # noqa: PLC0415
    session = sessions.harness(environ)
    if not session:
        raise LaneError(f"--mine needs the harness session in {sessions.SESSION_ENV}; name the items with --item")
    return watch_mine(queue_for(root, environ), root, session, again=again)


def watch(root: pathlib.Path, *, once: bool, write: Callable[[str], Any] = print) -> int:
    seen: set[str] = set()
    if not once:
        root = root.resolve()
        os.chdir(root.anchor)  # it reads `root` alone, and its folder would keep a merged tree (sd:15959)
    while True:
        for line in gate_ends(root, seen):
            write(line)
        if once:
            return 0
        time.sleep(60)
