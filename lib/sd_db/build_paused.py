"""Build pause verbs: one repository's pause, the emergency stop of every repository (sd:16451), and the run limit
(sd:16528).

Part of `build`, split by verb (pack sd:11310); it imports `build_base` only, and `draft` and `teammate` late.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Collection
from datetime import datetime, timedelta
from typing import Any

from . import paths, reads
from .build_base import (
    CANCELLABLE,
    DRAFT,
    EVERY,
    LANE_STEPS,
    PAUSED,
    RUN_LIMITED,
    SCOPE,
    STOPPABLE,
    BuildRefused,
    clock,
    open_runs,
    run_host,
)
from .database import transaction
from .errors import SdDbError
from .writes import UNCHECKED, read_settings, set_attributed_setting

#: The lane steps that push or merge: one begun is finished, as half a merge is worse (sd:16550).
MERGING = ("merge", "train")
#: What opens the `cancel_requested` of a run the emergency stop ended.
STOP_MARK = "stopped with every build by "


def stop_marked(requested: str | None) -> bool:
    """Whether a run's `cancel_requested` is the emergency stop's (sd:16550), not an operator's cancel of the build."""
    return (requested or "").startswith(STOP_MARK)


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


def lifted_pauses(connection, *, limit: int = 3, rows: int = 200) -> list[dict]:
    """The newest `limit` pauses lifted, newest first, read from the paused setting's history (sd:13732).

    A resume removes its entry, so the entry no longer says who held it; the row that removed it names who
    lifted it and why. Each: `repo`, `at`, `who`, `reason`, and the lifted entry's `paused_since` and `paused_by`.
    Only the last `rows` writes are read; an unread row, or one whose value is not None or text, lifts nothing.
    """
    found: list[dict] = []
    newer = None  # (row, held) of the row after this one
    for row in connection.execute("SELECT timestamp, body FROM state WHERE kind = 'setting' AND key = ? "
                                  "ORDER BY id DESC LIMIT ?", (PAUSED, rows)):
        try:
            body = json.loads(row["body"] or "")
            held = json.loads(body["value"]) if body["value"] is not None else {}
            if not isinstance(held, dict) or not all(isinstance(entry, dict) for entry in held.values()):
                raise ValueError(PAUSED)
        except (ValueError, TypeError, KeyError, AttributeError):
            newer = None
            continue
        if newer is not None:
            later, after = newer
            for repo in sorted(set(held) - set(after)):
                found.append({"repo": repo, "at": later["timestamp"], "who": later["body"].get("who"),
                              "reason": later["body"].get("reason"), "paused_since": held[repo].get("since"),
                              "paused_by": held[repo].get("by")})
        if len(found) >= limit:
            break
        newer = ({"timestamp": row["timestamp"], "body": body}, held)
    return found[:limit]


def is_paused(paused: dict, repo: str | None) -> bool:
    """Whether `repo` is a key of `paused` (`paused_repos`), compared as one repository, not by text, or every
    repository is (`EVERY`)."""
    return EVERY in paused or repo is not None and any(paths.same(repo, key) for key in paused)


def stop_said(connection, *, now: bool = False) -> str | None:
    """While every build is stopped (sd:16451), who stopped them, since when and why, and what ends it; else None.
    With `now`, only for a stop that also ends what runs (sd:16550).

    Each place that starts work reads it: the claims through `is_paused`, the lane's claim and gates, a teammate
    run, Fix, and the tick's spawn (`hold_unstarted`). A setting that does not read raises, so nothing starts."""
    held = paused_repos(connection)["paused"].get(EVERY)
    if held is None or now and not held.get("now"):
        return None
    return (f"every build is stopped since {held.get('since')} by {held.get('by')}: "
            f"{held.get('reason') or 'no reason recorded'}; Resume on the Queue page, or "
            "`sd builds pickup resume --reason TEXT`, starts them again")


#: The shared setting that caps the builder runs of every machine in any 24 hours, off while unset (sd:16528).
RUN_LIMIT = "sd.run_limit"


def _runs_of_day(connection) -> tuple[int, list] | None:
    """`sd.run_limit` and the runs it counts, oldest first, or None while it is unset (sd:16528); 0 for a value that
    does not read, so nothing starts. It counts each build, draft and teammate run of the last 24 hours, on every
    host, but one that starts no builder: it began past the merge, or was cancelled or ended before a supervisor took
    it up. A run is `waiting` until one does, and then counts whatever its age. The waiting ones come last, in the
    order they were opened, as each host's tick moves `created_at` of its own."""
    from . import teammate  # noqa: PLC0415 -- it imports `build`
    try:
        value = read_settings(connection, [RUN_LIMIT]).get(RUN_LIMIT)
    except SdDbError:
        value = ""
    if value is None:
        return None
    since = (datetime.fromisoformat(clock()) - timedelta(hours=24)).isoformat(timespec="seconds")
    lane = ", ".join("?" for _ in LANE_STEPS)
    rows = connection.execute(
        "SELECT id, created_at, waiting FROM (SELECT runner_run.id, runner_run.created_at, runner_run.rowid AS place, "
        "runner_run.outcome IS NULL AND runner_run.released_at IS NULL AND runner_run.cancel_requested IS NULL AS open, "
        f"runner_run.supervisor_pid IS NULL AND build.scope != ? AND COALESCE(runner_run.step, '') NOT IN ({lane}) "
        "AS waiting FROM runner_run JOIN build ON build.id = runner_run.build "
        f"WHERE build.scope IN (?, ?, ?) AND runner_run.start_step NOT IN ({lane})) "
        "WHERE CASE WHEN waiting THEN open ELSE created_at > ? END "
        "ORDER BY waiting, CASE WHEN waiting THEN place ELSE created_at END",
        (teammate.SCOPE, *LANE_STEPS, SCOPE, DRAFT, teammate.SCOPE, *LANE_STEPS, since)).fetchall()
    return int(value) if re.fullmatch("[1-9][0-9]{0,3}", value) else 0, rows


def limit_said(connection) -> str:
    """Why no builder run may start under `sd.run_limit` (sd:16528), or "": the claims read it through `room`, and a
    teammate start itself. A retry passes neither, so `hold_unstarted` holds it."""
    found = _runs_of_day(connection)
    if found is None or len(found[1]) < found[0]:
        return ""
    limit, rows = found
    if not limit:
        return f"{RUN_LIMITED}{RUN_LIMIT} does not read; set it to a number from 1 to 9999, or unset it"
    # A held retry starts next, and its own `created_at` moves: the started runs say when, if there are any.
    started = [row for row in rows if not row["waiting"]]
    room_at = datetime.fromisoformat((started[-limit:] or rows)[0]["created_at"]) + timedelta(hours=24)
    return (f"{RUN_LIMITED}the limit of {limit} in 24 hours on all machines ({RUN_LIMIT}) is reached; "
            f"the next start is not before {room_at.isoformat(timespec='seconds')}")


def _end_running(connection, by: str) -> None:
    """Mark each open build and draft run of every host for its supervisor's next beat to end (sd:16550), or the
    reap where none beats. One past `STOPPABLE` goes on, as the lane may hold its branch, and one the operator
    cancelled keeps that cancel, which parks it."""
    marks = ", ".join("?" for _ in STOPPABLE)
    connection.execute("UPDATE runner_run SET cancel_requested = ?, updated_at = ? WHERE outcome IS NULL "
                       f"AND released_at IS NULL AND cancel_requested IS NULL AND (step IS NULL OR step IN ({marks})) "
                       "AND build IN (SELECT id FROM build WHERE scope IN (?, ?))",
                       (STOP_MARK + by, clock(), *STOPPABLE, SCOPE, DRAFT))


def hold_unstarted(connection, hosts: Collection[str | None]) -> set[str]:
    """While every build is stopped, the open runs of `hosts` no supervisor started, which the tick does not spawn:
    a loss's retry, or a claim from just before the stop. None at a step past the merge, which starts no builder.
    With `sd.run_limit` set, those the limit has no room for, the newest first to wait (sd:16528).

    Each is beaten, or the reap would read the wait as a lost supervisor and block the bundle on its second loss.
    One with a cancel is not, so the reap ends it. A stop that ends what runs is applied again here: a run may
    have left the lane's door, or been claimed, since the press (sd:16550).

    Under a limit `created_at` of each unstarted run moves too, held or about to spawn, as the limit counts a run
    from its start; and one with a cancel is held, as its supervisor would only end it, and count. The reap ages a
    run with no beat by `created_at`, so one about to spawn keeps the old value as its beat: a launch that fails
    is still a loss, which counts for nothing."""
    from . import draft  # noqa: PLC0415 -- it imports `build`
    if stop_said(connection) is None and _runs_of_day(connection) is None:
        return set()
    with transaction(connection):
        if now := paused_repos(connection)["paused"].get(EVERY, {}).get("now"):
            _end_running(connection, str(now))
        held = unstarted = [row for row in [*open_runs(connection, hosts), *draft.open_runs(connection, hosts)]
                            if row["outcome"] is None and row["supervisor_pid"] is None and row["step"] not in LANE_STEPS]
        found = _runs_of_day(connection)
        if stop_said(connection) is None:
            limit, rows = found or (0, [])
            waiting = [row["id"] for row in rows if row["waiting"]]
            over = waiting[max(0, limit - (len(rows) - len(waiting))):]
            held = [row for row in unstarted if row["id"] in over or (found and row["cancel_requested"])]
        stamp, still = clock(), "WHERE id = ? AND supervisor_pid IS NULL AND outcome IS NULL AND cancel_requested IS NULL"
        connection.executemany(f"UPDATE runner_run SET heartbeat_at = ?, updated_at = ? {still}",
                               [(stamp, stamp, row["id"]) for row in held])
        if found:
            connection.executemany(f"UPDATE runner_run SET heartbeat_at = COALESCE(heartbeat_at, created_at), created_at = ? {still}",
                                   [(stamp, row["id"]) for row in unstarted])
        return {row["id"] for row in held}


def still_running(connection, *, now: bool = False) -> list[dict]:
    """What the stop leaves to finish, on every host (ruling #164835): each unreleased build, draft and teammate run,
    but one that waits in the lane, then each running lane entry. `end` is the command that ends it by hand, empty
    where none does, and `first` what to do before it: `beat --end` releases a teammate run and stops no process, so
    its builder would write on beside the next one; `started` is False for a run no supervisor took up, which waits for
    Resume (`hold_unstarted`), and `ending` True for one asked to end at its supervisor's next beat.

    With `now`, the stop that ends what runs (sd:16550), a lane entry short of its merge is `ending` too, and each
    live session that is no builder's follows: nothing here ends one, as it may hold unsaved work."""
    from . import draft, sessions, teammate  # noqa: PLC0415 -- they import `build`
    found = []
    for kind, rows in (("build", open_runs(connection)), ("draft build", draft.open_runs(connection)),
                       ("teammate run", teammate.open_runs(connection))):
        for run in rows:
            if run["step"] == "enqueued" and run["outcome"] is None:
                continue
            item = connection.execute("SELECT item FROM build WHERE id = ?", (run["build"],)).fetchone()["item"]
            led = kind == "teammate run"
            found.append({
                "what": f"{kind} {run['build']}", "item": item, "repo": run["repo"],
                "host": "its lead's session" if led else run_host(run["owner"]) or "the hub",
                "step": "building" if led else run["outcome"] or run["step"] or "claimed",
                "started": led or run["supervisor_pid"] is not None,
                "ending": run["outcome"] is None and bool(run["cancel_requested"]),
                "first": "stop its builder in its lead's session" if led else "",
                "end": f"sd builds beat {item} --end" if led else
                       f"sd builds cancel {run['build']}" if (run["step"] or "claimed") in CANCELLABLE else ""})
    for row in reads.lane_rows(connection):
        if row.entry is not None and row.entry.get("status") == "running":
            holder = row.entry.get("holder")
            found.append({"what": f"lane entry {row.entry.get('id')}", "item": row.entry.get("item"),
                          "repo": row.key.removeprefix(reads.LANE_KEYS[0]).rpartition(":")[0],
                          "host": (holder.get("host") if isinstance(holder, dict) else None) or "a host not recorded",
                          "step": row.entry.get("step") or "claimed", "started": True,
                          "ending": now and row.entry.get("step") not in MERGING, "first": "", "end": ""})
    if now:
        # A builder ended by a signal ran no SessionEnd hook, so its session reads live for a day.
        ours = {row["session_id"] for row in connection.execute(
            "SELECT session_id FROM runner_run WHERE session_id IS NOT NULL")}
        for session in sessions.live(connection):
            if session["session"] not in ours:
                host = session.get("machine") or "a host not recorded"
                found.append({"what": f"session {session['session'][:8]}", "item": session.get("item"),
                              "repo": session.get("repo") or session.get("cwd") or "", "host": host,
                              "step": f"live, last seen {session['beat']}", "started": True, "ending": False,
                              "first": f"stop it in its own window on {host}", "end": ""})
    return found


def stop_of(connection, paused: dict) -> dict | None:
    """The stop taken out of `paused` (`paused_repos`), or None: its `since`, `by` and `reason`, and `running`
    (`still_running`), None with `unread` when that read failed, as the stop itself holds all the same."""
    stop = paused.pop(EVERY, None)
    if stop is None:
        return None
    try:
        return {**stop, "running": still_running(connection, now=bool(stop.get("now"))), "unread": ""}
    except (SdDbError, sqlite3.Error, ValueError, TypeError, KeyError) as failure:
        return {**stop, "running": None, "unread": str(failure) or type(failure).__name__}


def set_paused(connection, repo: str, paused: bool, *, by: str, reason: str, before: Any = UNCHECKED,
               now: bool = False) -> dict:
    """Pause or resume `repo`, a registered repository; the state after. `before` binds the write to the value
    the caller read, as `set_pickup` does: one that moved since is `SettingStale`. A pause keeps its `reason` on
    its entry; the row keeps who wrote it and why (sd:12628). `EVERY` as `repo` stops every build, and resumes
    them (sd:16451); that stop ignores `before`, as a page read before another write must still stop them.

    `now`, for that stop alone, also ends each open build and draft run (`_end_running`), and the lane ends its
    checks (sd:16550). It upgrades a stop already on, which keeps who stopped first; no later stop takes it back."""
    if now and not (paused and repo == EVERY):
        raise BuildRefused("only the stop of every build ends what runs")
    with transaction(connection):
        found = {"path": EVERY} if repo == EVERY else connection.execute(
            f"SELECT path FROM repo WHERE path IN ({paths.placeholders(paths.keys(repo))})",
            paths.keys(repo)).fetchone()
        if found is None:
            raise BuildRefused(f"{repo} is not a registered repository; `sd db repo list` names them")
        state = paused_repos(connection)
        held = {key: entry for key, entry in state["paused"].items() if not paths.same(key, found["path"])}
        if paused:
            held[found["path"]] = state["paused"].get(found["path"]) or {"since": clock(), "by": by,
                                                                         "reason": " ".join(str(reason).split())}
        if now:
            held[EVERY] = {**held[EVERY], "now": by}
            _end_running(connection, by)
        set_attributed_setting(connection, PAUSED, json.dumps(held, sort_keys=True) if held else None,
                               before=state["value"] if before is UNCHECKED or paused and repo == EVERY else before,
                               who=by, reason=reason)
    return paused_repos(connection)
