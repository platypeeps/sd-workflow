"""Observe jobs, services and builds, and request supported operations."""

from __future__ import annotations

import argparse
import getpass
import importlib
import json
import math
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import sd_handoff_rows
import sd_notify
from sd_notes import ITEM_HELP, item_id
from sd_work import WorkRefusal


def record_machine(connection: Any, interval: int, inventory: dict) -> None:
    """Store this machine's Disk and Services readings for Health's machine chooser (sd:9757).

    A satellite's scheduled job runs `sd services list --record SECONDS`; the hub's Health reads the row back, keyed
    by this machine's host, and marks it stale past SECONDS. Machines meet through the database, never a session.
    """
    sys.path.insert(0, str(BIN.parent / "dashboard"))
    try:
        # By name, as `sd_work` loads its modules: the dashboard is not on bin/'s lint path.
        collectors = importlib.import_module("sd_dashboard.health_collectors")
        collectors.record_reading(connection, interval=interval, services=inventory)
    finally:
        sys.path.remove(str(BIN.parent / "dashboard"))


def service_result(connection: Any, args: argparse.Namespace) -> Any:
    try:
        import sd_db.services as services
    except ImportError:
        raise WorkRefusal("update this pack checkout, whose lib/ is the sd_db bin/ runs for service controls") from None
    if args.operation == "list":
        inventory = services.inventory(connection)
        if getattr(args, "record", None) is not None:
            record_machine(connection, args.record, inventory)
        return inventory["services"]
    state = services.service_state(connection, args.identity)
    operation = {"start": services.start_service, "stop": services.stop_service,
                 "restart": services.restart_service}[args.operation]
    return operation(connection, args.identity,
                     expected_revision=args.if_revision or state["revision"],
                     who=getpass.getuser())


#: The build statuses `watch` waits out: a build not yet ended (pack sd:8793), every status that owns an item
#: (`sd_db.runner.OWNING`) among them: a teammate build lives `in_session` (review of sd:11279).
WAITING = ("queued", "claimed", "running", "ending", "in_session")
POLL_SECONDS = 30


class HubUnavailable(Exception):
    """The workflow database did not answer a read: `watch` ends `hub_unavailable` (sd:11279)."""


def read_builds(sd_db: Any, operations: Any, identities: list[Any], *, merged: bool, ends: bool = False) -> list[dict]:
    """One read of each build's state; with `merged`, a done build's `lane` entry too (pack sd:8798); with `ends`,
    an ended build's worktree and report (sd:11279). A database that does not answer raises `HubUnavailable`;
    a refusal of the read itself, such as an unknown build, a `WorkRefusal`."""
    try:
        connection = sd_handoff_rows.connect(sd_db, write=False)
    except sd_handoff_rows.RowsRefusal as error:
        raise HubUnavailable(str(error)) from None
    try:
        states = [operations.build_state(connection, int(ident)) for ident in identities]
        for state in states:
            if merged and state["status"] == "done" and state["item"]:
                state["lane"] = operations.lane_state(connection, state["item"], state.get("started"))
                if state["lane"] is None and operations.off_lane(connection, state["item"]) is True:
                    state["off_lane"] = True  # a draft pull request its owners merge or close, never a lane entry
            if ends and state["status"] not in WAITING:
                state.update(operations.build_end(connection, state["id"]))
        return states
    except (sqlite3.Error, OSError, EOFError, sd_db.SdDbError, ValueError) as error:
        raise read_failure(sd_db, error) from error
    finally:
        connection.close()


def read_failure(sd_db: Any, error: Exception) -> Exception:
    """A failed `watch` read as what ends it: a database that stopped answering, or a dropped hub session
    (`sd_db.remote.HubUnreachable`), is `HubUnavailable`; any other is the read's own `WorkRefusal`."""
    if isinstance(error, (sqlite3.Error, OSError, EOFError)) or type(error).__name__ == "HubUnreachable":
        return HubUnavailable(f"{type(error).__name__}: {error}")
    return WorkRefusal(str(error))


def get_builds(args: argparse.Namespace) -> int:
    """`sd builds get N...`: each build as `get` prints it."""
    sd_db = sd_handoff_rows.library()
    try:
        import sd_db.operations as operations
    except ImportError:
        raise WorkRefusal("update this pack checkout, whose lib/ is the sd_db bin/ runs for job controls") from None
    try:
        states = read_builds(sd_db, operations, args.identity, merged=False)
    except HubUnavailable as error:
        raise WorkRefusal(str(error)) from None
    for state in states:
        print(json.dumps(state, ensure_ascii=False) if args.json else json.dumps(state, ensure_ascii=False, indent=2))
    return 0


def watch_builds(args: argparse.Namespace) -> int:
    """`sd builds watch [ID...] [--item N...]`: wait on builds as `lane watch` waits on entries (sd:11279), in
    place of session-written poll scripts (pack sd:8793). One line per state change, flushed; once every build
    has ended, one JSON line `{ok, builds: [{id, item, state, worktree, report}]}`. Exit 0 when each ended,
    with `--until merged` only when each one's lane entry merged too (pack sd:8798, sd:9923); 1 at `--timeout`
    minutes (default 240), or when the database does not answer (`code: hub_unavailable`). With `--until merged`
    a lane entry the circuit breaker holds ends the watch at once, exit 1, though another build still runs: that
    build's `state` in the last line says so (pack sd:13997). An `--item` follows the item's newest build at the
    start."""
    if not (args.identity or args.items):
        raise WorkRefusal("name the builds to watch: build IDs, or --item N")
    if args.timeout is not None and not (math.isfinite(args.timeout) and args.timeout >= 0):
        raise WorkRefusal("--timeout takes a finite number of minutes, 0 or more")
    sd_db = sd_handoff_rows.library()
    try:
        import sd_db.operations as operations
    except ImportError:
        raise WorkRefusal("update this pack checkout, whose lib/ is the sd_db bin/ runs for job controls") from None
    merged = args.until == "merged"
    deadline = time.monotonic() + 60 * (240 if args.timeout is None else args.timeout)
    seen: dict[int, tuple[Any, ...]] = {}
    try:
        identities = list(dict.fromkeys([*args.identity, *newest(sd_db, operations, args.items)]))
        while True:
            states = read_builds(sd_db, operations, identities, merged=merged, ends=True)
            print_changes(states, seen)
            ended = watch_ended(states, merged=merged)
            left = deadline - time.monotonic()
            if ended or left <= 0:
                break
            time.sleep(min(POLL_SECONDS, left))
    except HubUnavailable as error:
        print(json.dumps({"ok": False, "code": "hub_unavailable", "error": str(error)}, ensure_ascii=False), flush=True)
        return 1
    ok = ended and (not merged or lanes_delivered(states))
    print(json.dumps(watch_end(states, ok=ok, ended=ended), ensure_ascii=False), flush=True)
    return 0 if ok else 1


def watch_ended(states: list[dict], *, merged: bool) -> bool:
    """Whether every build has left the waiting states and no lane entry still runs; with `merged`, a done
    build with an item but no lane entry yet waits for its enqueue (a teammate's lead enqueues it, sd:11279).
    A lane entry the circuit breaker holds ends the watch after the read that found it, whatever the other
    builds do: it runs only once the lead releases it, and a watch that waited on a build still running kept
    the hold unseen (pack sd:13997), as `lane watch` ends on a failure (sd:11184)."""
    if any((state.get("lane") or {}).get("breaker") for state in states):
        return True
    lanes = [(state.get("lane") or {}).get("status") for state in states]
    unqueued = merged and any(state["status"] == "done" and state.get("item") and not state.get("lane")
                              and not state.get("off_lane") and state.get("scope") != "draft" for state in states)  # a design draft never enqueues
    return (all(state["status"] not in WAITING for state in states) and not unqueued
            and not {"pending", "running"} & set(lanes))


def print_changes(states: list[dict], seen: dict[int, tuple[Any, ...]]) -> None:
    """One flushed line per build whose state, or lane entry's, changed since `seen`, which it updates."""
    for state in states:
        entry = state.get("lane") or {}
        now = (state["status"], entry.get("status"), entry.get("breaker"))
        if seen.get(state["id"]) != now:
            seen[state["id"]] = now
            lane = (f"  lane {now[1]}" if now[1] else "") + (f": {now[2]}" if now[2] else "")
            item = f"  sd:{state['item']}" if state.get("item") else ""
            print(f"#{state['id']}{item}  {state['status']}{lane}", flush=True)


def watch_end(states: list[dict], *, ok: bool, ended: bool) -> dict:
    """`watch`'s last line: each build's end, its worktree and report; `code: timeout` when one still runs."""
    builds = [{"id": state["id"], "item": state.get("item"), "state": state["status"],
               "worktree": state.get("worktree"), "report": state.get("report"),
               **({"lane": state["lane"]} if "lane" in state else {})} for state in states]
    return {"ok": ok, "builds": builds, **({} if ended else {"code": "timeout"})}


def newest(sd_db: Any, operations: Any, items: list[int]) -> list[int]:
    """Each item's newest build id, read once (`watch --item`)."""
    if not items:
        return []
    try:
        connection = sd_handoff_rows.connect(sd_db, write=False)
    except sd_handoff_rows.RowsRefusal as error:
        raise HubUnavailable(str(error)) from None
    try:
        return [operations.newest_build(connection, item) for item in items]
    except (sqlite3.Error, OSError, EOFError, sd_db.SdDbError, ValueError) as error:
        raise read_failure(sd_db, error) from error
    finally:
        connection.close()


def lanes_delivered(states: list[dict]) -> bool:
    """Whether each build's lane entry merged with no delivery pending: `--until merged`'s success (pack sd:9923)."""
    lanes = [state.get("lane") or {} for state in states]
    return all(lane.get("status") == "merged" and not lane.get("delivery_pending") for lane in lanes)


def run(args: argparse.Namespace) -> int:
    sd_db = sd_handoff_rows.library()
    try:
        import sd_db.operations as operations
    except ImportError:
        raise WorkRefusal("update this pack checkout, whose lib/ is the sd_db bin/ runs for job controls") from None
    write = args.operation in {"retry", "cancel", "start", "stop", "restart"} or getattr(args, "record", None) is not None
    connection = sd_handoff_rows.connect(sd_db, write=write)
    try:
        result: Any
        jobs = args.operation_group == "jobs"
        if args.operation_group == "services":
            result = service_result(connection, args)
        elif args.operation == "list":
            result = operations.inventory(connection)[args.operation_group]
        else:
            state = (operations.job_state(connection, args.identity) if jobs
                     else operations.build_state(connection, int(args.identity)))
            if args.operation == "get":
                result = state
            else:
                revision = args.if_revision or state["revision"]
                if jobs:
                    operation = operations.retry_job if args.operation == "retry" else operations.cancel_job
                    result = operation(connection, args.identity, expected_revision=revision,
                                       who=getpass.getuser())
                else:
                    result = operations.cancel_build(connection, int(args.identity),
                                                          expected_revision=revision, who=getpass.getuser())
        if args.json:
            print(json.dumps(result, ensure_ascii=False))
        elif isinstance(result, list):
            if not result:
                print(f"No {args.operation_group}.")
            for entry in result:
                if args.operation_group == "services":
                    print(f"{entry['id']}  {entry['state']}")
                elif jobs:
                    print(f"{entry['name']}  {entry['state']}")
                else:
                    lead = f"in #{entry['parent']}  " if entry.get("parent") else ""
                    print(f"#{entry['id']}  {entry.get('listed', entry['status'])}  {entry['role']}  "
                          f"{lead}{entry['title']}")
        else:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        return 1 if isinstance(result, dict) and result.get("request", {}).get("status") in {"failed", "unknown"} else 0
    except (sd_db.SdDbError, ValueError) as error:
        raise WorkRefusal(str(error)) from error
    finally:
        connection.close()


def queue_builds(args: argparse.Namespace) -> int:
    """`sd builds build`: the Build, one queued build per item (pack sd:6093); an item whose
    latest bundle ended blocked or cancelled is Retry of that bundle instead (pack sd:8785), and one whose lane entry
    failed is the panel's Fix (pack sd:8791). `--closed` names the items a closed bundle (sd:14119)."""
    sd_db = sd_handoff_rows.library()
    try:
        import sd_db.build as build
    except ImportError:
        raise WorkRefusal("update this pack checkout, whose lib/ is the sd_db bin/ runs for builds") from None
    if args.drop and (len(args.items) != 1 or args.finding or args.expected_branch is not None or args.closed):
        raise WorkRefusal("--drop takes one item and no --finding, --expected-branch or --closed")
    helpers = str(Path(__file__).resolve().parent)  # lib/sd_pack, beside this module (sd:11310)
    sys.path.insert(0, helpers)
    try:  # by name from lib/sd_pack, as `holders` loads the dashboard: a caller may not have it on its path
        sd_bundle_drop = importlib.import_module("sd_bundle_drop")
    finally:
        sys.path.remove(helpers)
    connection = sd_handoff_rows.connect(sd_db, write=True)
    try:
        if args.drop:
            queued = sd_bundle_drop.drop_item(connection, build, args.items[0], who=getpass.getuser())
        else:
            import sd_db.build_run as build_run  # noqa: PLC0415 - after the library check above

            # An ended run still holding a pressed item is settled now, as the next tick would (sd:13404), in the
            # press's own transaction: a press that refuses settles nothing (sd:14567).
            queued = build_run.settle_pressed(connection, args.items, lane=lambda row, items: build_run.lane_entry(
                tools(build_run).ship, build_run.paths.expand(row["repo"]), items, branch=row["branch"]),
                press=lambda: build.queue_again(connection, args.items, who=getpass.getuser(), finding=args.finding,
                                                expected_branch=args.expected_branch, closed=args.closed))[1]
    except (sd_db.SdDbError, ValueError) as error:
        raise WorkRefusal(str(error)) from error
    except sd_bundle_drop.DropRefused as error:
        raise WorkRefusal(f"Drop refused: {error}") from error
    finally:
        connection.close()
    if args.json:
        print(json.dumps(queued, ensure_ascii=False))
    for entry in [] if args.json else queued:
        print(f"#{entry['id']}  {entry['status']}  build  sd:{entry['item']}")
    return 0


def kickstart_dispatch() -> dict:
    """Start the dispatcher's tick now, as the panel's On does: `{ok, why}`."""
    sys.path.insert(0, str(BIN.parent / "dashboard"))
    try:
        # By name, as `sd_work` loads its modules: the dashboard is not on bin/'s lint path.
        return importlib.import_module("sd_dashboard.builds").kickstart()
    finally:
        sys.path.remove(str(BIN.parent / "dashboard"))


def prune_worktrees(args: argparse.Namespace) -> int:
    """`sd builds prune`: remove the current repository's worktrees at a head the lane merged, as Health's Remove merged does,
    and name each one kept with why (sd:11318). The post-merge closeout runs it. Exit 1 when a removal refused
    after the read or its outcome is not known; a kept tree alone is no failure."""
    import sd_lib

    sd_db = sd_handoff_rows.library()
    try:
        from sd_db import repos, sessions, workflow
    except ImportError:
        raise WorkRefusal("update this pack checkout, whose lib/ is the sd_db bin/ runs for builds") from None
    # sd:14659: the session running prune read a merged tree by path, and its own hold kept the tree.
    own = sessions.harness()
    exclude = (own,) if own else ()
    sys.path.insert(0, str(BIN.parent / "dashboard"))
    connection = sd_handoff_rows.connect(sd_db, write=False)
    try:
        collectors = importlib.import_module("sd_dashboard.health_collectors")
        cleanup = importlib.import_module("sd_dashboard.health_cleanup")
        # Only the repository the closeout stands in (sd:11318 review): one PR's closeout never removes
        # another repository's trees or branches.
        row = repos.row_for(connection, sd_lib.registered_base(Path.cwd(), sd_db, connection))
        if row is None:
            print("sd builds prune: run it from a registered checkout; this folder is none", file=sys.stderr)
            return 1
        keys = [row["path"]]
        found = collectors.merged_worktrees(collectors.Walk(cleanup.WRITE_SECONDS, "the merged worktree read"), keys,
                                            collectors.merged_heads(connection, exclude=exclude))
        kept = [{"name": tree["path"], "why": tree["kept"]} for tree in found["trees"] if tree["kept"]]
        result: Any = {"ok": True, "done": [], "refused": kept}
        if len(kept) < len(found["trees"]):
            result = cleanup.remove_merged_worktrees(connection, found["revision"], keys, exclude=exclude)
    except (ValueError, workflow.StaleItem, sd_db.SdDbError, sqlite3.Error) as error:
        print(f"sd builds prune: {error}", file=sys.stderr)
        return 1
    finally:
        connection.close()
        sys.path.remove(str(BIN.parent / "dashboard"))
    status, answer = result if isinstance(result, tuple) else (200, result)
    answer = {**answer, "unread": found["unread"]}
    if args.json:
        print(json.dumps(answer, ensure_ascii=False))
    else:
        for name in answer.get("done") or []:
            print(f"removed {name}")
        for row in answer.get("refused") or []:
            print(f"kept {row['name']}: {row['why']}")
        for key in found["unread"]:
            print(f"not read {key}: its worktree list gave no answer")
        if status != 200:
            print(f"sd builds prune: {answer.get('error')}", file=sys.stderr)
    return 0 if status == 200 else 1


def pickup_reason(args: argparse.Namespace) -> str:
    """`--reason` as one line; a state needs one, a bare read takes none (sd:12628)."""
    if args.repo is not None and args.state in ("stop", "resume"):
        raise WorkRefusal(f"{args.state} is for every repository; `sd builds pickup off --belongs-to PATH --reason TEXT` "
                          "pauses one")
    if args.repo is not None and args.state is None:
        raise WorkRefusal("--belongs-to takes on or off: `sd builds pickup off --belongs-to PATH --reason TEXT` "
                          "pauses that repository")
    reason = " ".join((args.reason or "").split())
    if args.state is not None and not reason:
        raise WorkRefusal(f"{args.state} takes --reason TEXT: the row names who turned it and why (sd:12628)")
    if args.state is None and args.reason is not None:
        raise WorkRefusal("--reason goes with on, off, stop or resume")
    if args.now and args.state != "stop":
        raise WorkRefusal("--now goes with stop: `sd builds pickup stop --now --reason TEXT` ends what runs too")
    return reason


def print_stop(stop: dict) -> None:
    """The stop's line, then what still runs and how each ends (sd:16451, sd:16550)."""
    print(f"every build stopped since {stop.get('since')} by {stop.get('by')}: {stop.get('reason') or 'no reason recorded'}")
    if stop.get("now"):
        print(f"  {stop['now']} ended what ran too; resume starts it again on its own branch")
    for run in stop["running"] or []:
        ends = ", then ".join(filter(None, (run["first"], run["end"])))
        print(f"  {'ends now' if run['ending'] else 'still runs' if run['started'] else 'waits for resume'}: "
              f"{run['what']}, {'sd:%s in ' % run['item'] if run['item'] else ''}{run['repo']}, {run['step']} on "
              f"{run['host']}; " + ("it stops at its next check, within minutes" if run["ending"] else
                                    f"end it: {ends}" if ends else "no command ends it at this step"))
    if not stop["running"]:
        print("  nothing still runs" if stop["running"] == [] else f"  what still runs was not read: {stop['unread']}")


def print_pickup(state: dict, paused: dict, lifted: list | None = None) -> None:
    """Auto-pickup's line, with who and why when a row set it, each paused repository's, then each pause lifted
    lately with who lifted it (sd:13732)."""
    print(f"auto-pickup {'on' if state['on'] else 'off'}" + (f" since {state['since']}" if state["since"] else "")
          + (f" by {state['who'] or 'unrecorded'}: {state['reason'] or 'no reason recorded'}" if state["since"] else ""))
    for repo, held in sorted(paused.items()):
        print(f"paused {repo} since {held.get('since')} by {held.get('by')}: {held.get('reason') or 'no reason recorded'}")
    for gone in lifted or []:
        print(f"resumed {'every repository' if gone['repo'] == '*' else gone['repo']} at {gone['at']} by {gone['who'] or 'unrecorded'}: "
              f"{gone['reason'] or 'no reason recorded'}")


def pickup_control(args: argparse.Namespace) -> int:
    """`sd builds pickup [on|off|stop|resume]`: auto-pickup's state; with on or off, write it bound to the value read,
    as the Queue panel does (pack sd:10001). A value that moved since the read writes nothing and exits 1.

    `stop` holds every new start in every repository, on every host, and lists what still runs, which finishes; with
    `--now` it also ends each build, draft and lane check that runs (sd:16550). `resume` lifts it, starts what it ended
    again, and leaves auto-pickup and each repository's own pause as they are (sd:16451)."""
    sd_db = sd_handoff_rows.library()
    try:
        import sd_db.build as build
        from sd_db.writes import SettingStale
    except ImportError:
        raise WorkRefusal("update this pack checkout, whose lib/ is the sd_db bin/ runs for builds") from None
    reason = pickup_reason(args)
    connection = sd_handoff_rows.connect(sd_db, write=args.state is not None)
    try:
        if args.repo is not None:  # sd:11820: off pauses one repository's builds, on resumes them
            held = build.paused_repos(connection)
            build.set_paused(connection, os.path.abspath(os.path.expanduser(args.repo)), args.state == "off",
                             by=getpass.getuser(), reason=reason, before=held["value"])
        elif args.state in ("stop", "resume"):
            build.set_paused(connection, build.EVERY, args.state == "stop", by=getpass.getuser(), reason=reason,
                             before=build.paused_repos(connection)["value"], now=args.now)
        state = build.pickup_state(connection)
        if args.state in ("on", "off") and args.repo is None:
            state = build.set_pickup(connection, args.state == "on", who=getpass.getuser(), reason=reason,
                                     before=state["value"])
        paused = build.paused_repos(connection)["paused"]
        stop = build.stop_of(connection, paused)
        lifted = build.lifted_pauses(connection)
    except build.BuildRefused as refused:
        raise WorkRefusal(str(refused)) from None
    except SettingStale as stale:
        print(f"sd builds pickup: {stale}; nothing was written", file=sys.stderr)
        return 1
    except (sd_db.SdDbError, sqlite3.Error) as error:
        raise WorkRefusal(str(error)) from error
    finally:
        connection.close()
    result = {"on": state["on"], "value": state["value"], "since": state["since"], "who": state["who"],
              "reason": state["reason"], "paused": paused, "stop": stop, "lifted": lifted,
              "kickstart": kickstart_dispatch() if args.state == "resume" or args.state == "on" and state["on"] else None}
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
        return 0
    if stop is not None:
        print_stop(stop)
    print_pickup(state, paused, lifted)
    if result["kickstart"] and not result["kickstart"]["ok"]:
        print(f"the dispatcher starts at its next slot: {result['kickstart']['why']}", file=sys.stderr)
    return 0


def _beat_flags(args: argparse.Namespace) -> None:
    """Refuse a `beat` flag set that does not go together, before anything is read."""
    if not args.start and (args.worktree or args.branch or args.budget is not None or args.into):
        raise WorkRefusal("--worktree, --branch, --budget and --into go with --start")
    if args.start and (not args.worktree or not args.branch or args.budget is None):
        raise WorkRefusal("--start needs --worktree, --branch and --budget")
    if args.reason is not None and not (args.start or args.end):
        raise WorkRefusal("--reason goes with --start or --end")
    if not args.start and len(args.items) != 1:
        raise WorkRefusal("a beat or an end names one item of the run")


def beat_teammate(args: argparse.Namespace) -> int:
    """`sd builds beat ITEM`: a teammate run's beat; `--start` registers one, `--end` ends it (pack sd:7221)."""
    sd_db = sd_handoff_rows.library()
    try:
        import sd_db.teammate as teammate
    except ImportError:
        raise WorkRefusal("update this pack checkout, whose lib/ is the sd_db bin/ runs for teammate runs") from None
    _beat_flags(args)
    connection = sd_handoff_rows.connect(sd_db, write=True)
    try:
        if args.start:
            found = teammate.start(connection, args.items, worktree=str(Path(args.worktree).expanduser().resolve()),
                                   branch=args.branch, budget_minutes=args.budget, owner=getpass.getuser(),
                                   into=args.into, reason=args.reason)
            result = {"run": found["id"], "due": found["due"], "items": [m["item"] for m in found["members"]]}
            line = f"teammate run {found['id']} started; due {found['due']}"
        elif args.end:
            run = teammate.end(connection, args.items[0], reason=args.reason or "")
            result, line = {"run": run, "ended": True}, f"teammate run {run} ended"
        else:
            run = teammate.beat(connection, args.items[0])
            result, line = {"run": run, "beat": True}, f"teammate run {run} beat"
    except (sd_db.SdDbError, ValueError) as error:
        raise WorkRefusal(str(error)) from error
    finally:
        connection.close()
    print(json.dumps(result, ensure_ascii=False) if args.json else line)
    return 0


def list_sessions(args: argparse.Namespace) -> int:
    """`sd builds dispatch --sessions`: the live Claude sessions and the worktrees each holds (pack sd:6024).

    For a cleanup outside the pack, such as a `target/` prune: a worktree a
    listed session on this machine names is held. A failed read exits 1, so
    the caller keeps everything.
    """
    sd_db = sd_handoff_rows.library()
    try:
        import sd_db.sessions as sessions
    except ImportError:
        raise WorkRefusal("update this pack checkout, whose lib/ is the sd_db bin/ runs for sessions") from None
    connection = sd_handoff_rows.connect(sd_db, write=False)
    try:
        found = sessions.live(connection)
    except (sd_db.SdDbError, ValueError) as error:
        raise WorkRefusal(str(error)) from error
    finally:
        connection.close()
    if args.json:
        print(json.dumps(found, ensure_ascii=False))
    elif not found:
        print("No live sessions.")
    for entry in [] if args.json else found:
        trees = ", ".join(str(tree.get("path")) for tree in entry.get("worktrees") or []) or "no worktree"
        print(f"{entry.get('machine')}  {entry['session'][:8]}  {entry['beat']}  {trees}")
    return 0


BIN = Path(__file__).resolve().parents[2] / "bin"
GATE_SECONDS = 15
#: The tick's own bound, under the build-dispatch job's 90 s JOB_TIMEOUT: past it the tick skips (pack sd:6494).
TICK_SECONDS = 75
#: The log-folder probe's bound: a stat on a hung bulk volume never returns, even to the tick's alarm (pack sd:6749).
PROBE_SECONDS = 5


def build_modules() -> tuple[Any, Any, Any]:
    sd_db = sd_handoff_rows.library()
    try:
        import sd_db.build as build
        import sd_db.build_run as build_run
    except ImportError:
        raise WorkRefusal("update this pack checkout, whose lib/ is the sd_db bin/ runs for builds") from None
    return sd_db, build, build_run


def log_root(build_run: Any) -> Path:
    """`sd.bulk_storage_root`, where an ended run's logs go as `<root>/<repository>/build/`; when unset, the
    state folder a live run writes them to, `build_run.local_root()` (pack sd:8246), where they stay (sd:15151)."""
    import sd_lib
    value = sd_lib.core_setting("bulk_storage_root")
    return Path(os.path.expanduser(value)) if value else build_run.local_root()


def writable(root: Path) -> bool | None:
    """Whether `root` is a writable folder; None when the volume does not answer in `PROBE_SECONDS`.

    The probe runs in a daemon thread: a hung stat holds only that thread, and the process still exits.
    """
    answer: list[bool] = []
    probe = threading.Thread(target=lambda: answer.append(root.is_dir() and os.access(root, os.W_OK)), daemon=True)
    probe.start()
    probe.join(PROBE_SECONDS)
    return answer[0] if answer else None


def gate_load() -> tuple[float | None, float | None]:
    """The higher raw load1 or load5 from `sd gate status --json` (`build.builder_load`) and the builder cap, `build.load_cap`; (None, None)
    when unread. The gate's own `load_max` is not the builders' (sd:9094)."""
    sd_handoff_rows.library()
    from sd_db import follow  # noqa: PLC0415 - after the helper
    try:
        # The marker keeps a mismatch refused in the child too: no follow under GATE_SECONDS (pack sd:8685).
        done = subprocess.run([sys.executable, str(BIN / "sd"), "gate", "status", "--json"], capture_output=True,
                              text=True, timeout=GATE_SECONDS, check=False, stdin=subprocess.DEVNULL,
                              env={**os.environ, follow.MARKER: "1"})
        answer = json.loads(done.stdout) if done.returncode == 0 else {}
    except (OSError, subprocess.SubprocessError, ValueError):
        return None, None
    from sd_db import build  # noqa: PLC0415 - after the helper
    load, cap = build.builder_load(answer), build.load_cap()
    if load is None or not math.isfinite(cap):
        return None, None
    return load, float(cap)


def interactive_builders(connection: Any, now: str, key: Any) -> tuple[list[dict] | None, str]:
    """One `{repo, session_id}` per slot the dashboard's `claude_sessions.builders` holds, and "";
    (None, why) when not counted.

    `repo` is the registered repository the holder's cwd lies in, else None
    (it counts against the machine only). A cwd in a linked worktree, such as
    one outside `~/repos`, lies in its main checkout, read from git's common
    dir by `sd_lib.main_worktree_root` (pack sd:6112). The holders are the one
    rule: an unread session is one slot, not an uncounted machine (pack sd:8606).
    """
    import sd_lib
    sys.path.insert(0, str(BIN.parent / "dashboard"))
    try:
        # By name, as `sd_work` loads its modules: the dashboard is not on bin/'s lint path.
        claude_sessions = importlib.import_module("sd_dashboard.claude_sessions")
        counted = claude_sessions.document(connection, now=now)["builders"]
        if counted["running"] is None:
            return None, counted["why"] or "no reason was given"
        repos = [row["path"] for row in connection.execute("SELECT path FROM repo")]
        found = []
        for holder in counted["holders"]:
            cwd = key(str(sd_lib.main_worktree_root(Path(holder["cwd"]).resolve()))) if holder.get("cwd") else ""
            repo = next((path for path in repos if cwd and (cwd == path or cwd.startswith(path.rstrip("/") + "/"))),
                        None)
            found.append({"repo": repo, "session_id": holder["session_id"]})
        return found, ""
    except Exception as error:  # noqa: BLE001 -- any failure is "not counted", which claims nothing
        return None, f"{type(error).__name__}: {error}"[:300]
    finally:
        sys.path.remove(str(BIN.parent / "dashboard"))


def cited(worktree: Path, base: str, head: str, body: str,
          environ: dict[str, str] | None = None, *, refs: bool = False) -> set[int] | None:
    """The items the lane reads the branch as delivering, as `lane enqueue --deliver` reads them; None when unread.

    `sd_ship_body.cited_ids` over the commits `head` adds to `base` and the
    body: each `Closes: sd:N` trailer, less a reverted commit's. With `refs`,
    the items the same commits only refer to (`trailer_refs`, sd:16349).
    """
    import sd_lane
    import sd_ship_body
    branch = base.removeprefix("origin/")
    try:
        skip = sd_lane.imported(worktree, branch, head, environ)
        commits = sd_lane.unreverted(worktree, head, sd_lane.branch_commits(worktree, branch, head, skip), branch)
        parents = sd_lane.branch_parents(worktree, branch, head)
    except sd_lane.LaneError:
        return None
    return sd_ship_body.trailer_refs(commits, parents) if refs else set(sd_ship_body.cited_ids(body, commits, parents))


def enqueue_refusals(worktree: Path, base: str, head: str, title: str, body: str, *,
            environ: dict[str, str] | None = None) -> list[str]:
    """What `lane enqueue` and its push would refuse, as the builder can fix it (pack sd:6926).

    The lane's own line check over the title, the body and each commit
    `head` adds to `base`, then the leak guard over the same range when
    the repository's pre-push hook runs it. A guard that cannot answer
    adds nothing: the push still checks. So does a check whose policy read
    the hub did not answer (`hub_unavailable`): the builder has no fix for
    it, and the enqueue reads the policy again (review of build/sd-4275).
    """
    import sd_lane
    import sd_lib
    sd_lib.import_sd_db()  # the gateway first, as for every sd_db import here
    from sd_db.config import system_checkout
    branch = base.removeprefix("origin/")
    found = []
    try:
        skip = sd_lane.imported(worktree, branch, head, environ)
    except sd_lane.LaneError as error:
        found += [] if error.code == sd_lane.HUB_UNAVAILABLE else [str(error)]
    else:
        # The line checks, then the repository's declared commit convention, each as enqueue applies it
        # (sd:13357); one refusal hides neither. The answer is stored and sent to the builder, so the
        # convention names no commit text (review of sd:13357).
        # ponytail: no item is known here, so a `{jira}` trailer is checked by its shape, not the item's key.
        for check in (lambda: sd_lane.check_lines(worktree, title, body, branch, head, skip),
                      lambda: sd_lane.check_convention(worktree, title, branch, head, environ or dict(os.environ),
                                                       skip, quote=False)):
            try:
                check()
            except sd_lane.LaneError as error:
                found += [] if error.code == sd_lane.HUB_UNAVAILABLE else [str(error)]
    hook = sd_lib.git_output(["rev-parse", "--git-path", "hooks/pre-push"], Path(worktree)) or ""
    try:
        guarded = "local-leak-guard" in (Path(worktree) / hook).read_text(encoding="utf-8")
    except (OSError, ValueError):
        guarded = False
    guard = system_checkout(environ) / "local-leak-guard" / "leak-guard.sh"
    if guarded and guard.is_file():
        try:
            done = subprocess.run(["sh", str(guard), "check", "--range", f"refs/remotes/origin/{branch}..{head}"],
                                  cwd=worktree, capture_output=True, text=True, timeout=60, env=environ,
                                  check=False)
        except (OSError, subprocess.TimeoutExpired):  # pack sd:9483: no answer adds nothing
            done = None
        if done is not None and done.returncode == 1:
            found.append("the pre-push leak guard refuses these commits; replace each private value with a "
                         "synthetic one (operator, example.test):\n" + done.stderr.strip()[-1500:])
    return found


def own_checks(worktree: Path) -> list[list[str]]:
    """The checks a build runs where `sd-review` ran no gate, as `sd-check` picks them (pack sd:7868).

    The Makefile `precheck` first, as the gate runs it (sd:10286), then the
    aggregate `check` when the repository has one, else each of `test` and
    `lint` it has; none is an empty list. A managed repository runs its gate
    instead (`Supervisor.own_checks`). A declaration that does not read is
    ValueError, a configuration fault that ends the run blocked; a `git` that
    gave no answer is `Unread`, which the reap retries. Neither is a fix
    round: the builder cannot fix either (review of b34af431e).
    """
    import sd_lib
    try:
        found = sd_lib.detect_entrypoints(worktree)
    except sd_lib.GitUnavailable as error:
        raise build_modules()[2].Unread(f"git gave no answer reading the check entrypoints: {error}") from error
    except sd_lib.ConfigError as error:
        raise ValueError(str(error)) from error
    first = [list(found.precheck)] if found.precheck else []
    return first + [list(found.commands[name]) for name in sd_lib._runs(found.commands)]


#: Where the dashboard answers with no `dashboard.json`: loopback on its default port (`sd_dashboard.server`).
DASHBOARD = "http://127.0.0.1:8767"


def dashboard_origin(environ: dict[str, str] | None = None) -> str:
    """The address the operator opens the dashboard at, as `dashboard.sh install` reports it: `ip_origin` of
    `~/.config/sd/dashboard.json`, else its private `origin`, else loopback on its port. A file that does not read is
    loopback on the default port: a push still names its item."""
    home = Path((os.environ if environ is None else environ).get("HOME") or Path.home())
    try:
        config = json.loads((home / ".config" / "sd" / "dashboard.json").read_text(encoding="utf-8"))
        origin = config.get("ip_origin") or config.get("origin") or f"http://127.0.0.1:{int(config.get('port', 8767))}"
    except (OSError, ValueError, TypeError, AttributeError):
        return DASHBOARD
    return origin.rstrip("/") if isinstance(origin, str) else DASHBOARD


def pushes_ends(environ: dict[str, str] | None = None) -> bool:
    """Whether `sd.auto` names `push` on this machine (sd:15855). A config that does not read names nothing: the
    failures still push."""
    import sd_lib
    try:
        return "push" in (sd_lib.core_setting("auto", environ) or "").split(",")
    except sd_lib.ConfigError:
        return False


def push_failures(connection: Any, environ: dict[str, str] | None = None) -> list[str]:
    """Push each lane entry or build run that failed or blocked, once, on ntfy (pack sd:6946); the keys sent.

    While `sd.auto` names `push`, a landing, a builder's end and a run over its budget go out the same way
    (`today._ends_due`, sd:15855): the item's ref and what happened, with the item's dashboard link as the body.

    The send goes through `sd_notify.notify_operator`: each plugin channel, else `SD_NOTIFY`
    or `notify` on PATH as before. A key is recorded as pushed only once a send
    landed, so a failed send is tried again next tick. Once the pushes of one
    tick have taken a channel's bound (`sd_notify.SECONDS`), the rest wait for
    the next, where a message tried before goes after each one never tried. Success pushes nothing. Only the hub pushes, every host's failures: a satellite's tick
    would send each one a second time (pack sd:7933).
    """
    import sd_lib
    sd_lib.import_sd_db()  # the gateway first, as for every sd_db import here
    from sd_db import build, today
    if None not in build.lane_hosts(connection):
        return []
    sent = []
    began = time.monotonic()
    # Review of sd:15861: in `push_due`'s order a message whose send hangs each tick was first each tick and took the
    # bound, so the later ones never went out. The never tried go first, then the tried, the longest ago first.
    tried = sd_notify.tried(connection)
    for row in sorted(today.push_due(connection, ends=pushes_ends(environ)), key=lambda row: tried.get(row["key"], "")):
        body = f"{dashboard_origin(environ)}/items/{row['item']}" if "item" in row else row["body"]
        # sd:15772: through the hook, so each plugin channel gets it and Activity lists what went out and where.
        said = sd_notify.notify_operator(connection, row["title"], body, key=row["key"], environ=environ)
        if "sent" in said.values():
            sent.append(row["key"])
        if time.monotonic() - began > sd_notify.SECONDS:
            # sd:15861: a channel that hangs costs the tick its bound once, not once for each due message; the rest
            # are due again next tick. Only time stops the loop, so a message no channel takes holds none back.
            break
    return sent


def tools(build_run: Any) -> Any:
    return build_run.Tools(claude=["claude"], review=[str(BIN / "sd-review")], ship=[str(BIN / "sd-ship")],
                           lint=[str(BIN / "sd-docs-lint")])


def hub_outages() -> tuple[type[BaseException], ...]:
    """The hub's brief outages a tick skips with exit 0, as a locked database (pack sd:9541): the hub timed out, a
    hub refresh is ahead of this satellite's follow (`outage` refuses any other mismatch), or Tailscale names no
    hub node (`outage` refuses any other `Fenced`, such as a demotion, which lasts: pack sd:9574)."""
    sd_handoff_rows.library()
    from sd_db import hub, remote  # noqa: PLC0415 - after the helper
    return remote.HubUnreachable, remote.BuildMismatch, hub.Fenced


#: Skipped ticks in a row that exit 0, a mismatch aside; the next fails, so a lasting outage, a hub that hangs or
#: a held lock alerts (pack sd:9541).
SKIPS = 2


def skip_stamp() -> Path:
    """`$XDG_STATE_HOME/sd/dispatch-skipped`: the first skip's time and the count of skipped ticks in a row, beside
    the tick's other local state. Only a tick that runs to its end removes it."""
    state = os.environ.get("XDG_STATE_HOME") or os.path.join(os.environ.get("HOME") or os.path.expanduser("~"),
                                                             ".local/state")
    return Path(state) / "sd" / "dispatch-skipped"


def utc_now() -> str:
    """Now in UTC, as the stamp records a streak's first skip."""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def counted(reason: str, failure: str) -> str:
    """Count one more skipped tick: `reason` with the streak while it is short, else `failure`, the latest skip's
    own text with its remedy, as a refusal.

    A stamp that does not read or parse starts a new streak at one; it never reads as healthy. A count that cannot
    be written is unknown, so the tick refuses. Only the count ends the skips: a clock jump moves no tick.
    """
    stamp = skip_stamp()
    try:
        held = json.loads(stamp.read_text(encoding="utf-8"))
        count, first = held["count"], held["first"]
        if not (isinstance(count, int) and count > 0 and isinstance(first, str)):
            raise ValueError(stamp)
    except (OSError, ValueError, KeyError, TypeError):  # absent, unreadable or corrupt: a new streak
        count, first = 0, utc_now()
    count += 1
    try:
        stamp.parent.mkdir(parents=True, exist_ok=True)
        written = stamp.with_name(stamp.name + ".tmp")
        written.write_text(json.dumps({"first": first, "count": count}), encoding="utf-8")
        os.replace(written, stamp)
    except OSError as failed:
        raise WorkRefusal(f"{failure}; the skip count was not recorded in {stamp}: {failed}") from None
    if count > SKIPS:
        raise WorkRefusal(failure)
    return f"{reason} (skipped tick {count} in a row since {first}; tick {SKIPS + 1} fails)"


def end_skips() -> None:
    """The tick ran to its end: the skip streak ends. A stamp that stays only makes the next skip alert sooner."""
    try:
        skip_stamp().unlink(missing_ok=True)
    except OSError:
        pass


def outage(error: BaseException) -> tuple[str, str | None]:
    """The `skipped` reason for one of `hub_outages`, and the text the streak's failing tick refuses with.

    A `Fenced` counts only when Tailscale named no node (`cause` `tailscale`); any other refuses at once.
    A mismatch skips uncounted, None: the follow job follows (pack sd:8685), and a satellite stays mismatched for
    minutes after every pack merge, so a count would alert on each; a stuck follow alerts in its own report. Every
    hub refresh differs only in its build digest, `upgrade` `both`. One whose `upgrade` names the hub needs
    `repo-sync.sh refresh` there, which no follow job runs, so it refuses at once (pack sd:9541).
    """
    sd_handoff_rows.library()
    from sd_db import hub, remote  # noqa: PLC0415 - after the helper
    if isinstance(error, hub.Fenced) and getattr(error, "cause", None) != "tailscale":
        raise WorkRefusal(str(error)) from error  # a demotion, or a hub too old to say: lasting (pack sd:9543)
    if not isinstance(error, remote.BuildMismatch):
        return str(error), str(error)
    if getattr(error, "upgrade", None) == "hub":
        raise WorkRefusal(str(error)) from error
    return "sd_db build mismatch; the follow job follows", None


def say_skipped(args: argparse.Namespace, skip: tuple[str, str | None], partial: bool) -> None:
    """A skipped tick's one line, once `counted` unless its failure text is None: JSON under `--json` (pack
    sd:9541), `skipped (partial)` once the tick had begun."""
    reason = skip[0] if skip[1] is None else counted(skip[0], skip[1])
    if args.json:
        print(json.dumps({"skipped": reason, "partial": partial}, ensure_ascii=False))
    else:
        print(f"skipped{' (partial)' if partial else ''}: {reason}")


class Overdue(BaseException):
    """The tick ran past `TICK_SECONDS`: a BaseException, so no broad `except Exception` in the tick holds it."""


def dispatch_builds(args: argparse.Namespace) -> int:
    """`sd builds dispatch`: one build-dispatch tick (pack sd:6094)."""
    import sd_lib
    # A follow takes 2-4 min, past the tick's budget, and holds the refresh lock the repo-sync-follow job
    # waits on: the tick keeps the refusal, as a lane runner does, and that job follows (pack sd:8685).
    sd_lib.on_mismatch = None
    sd_db, build, build_run = build_modules()
    from sd_db import hub  # noqa: PLC0415 - the copy build_modules imported
    hub.on_mismatch = None
    why = skip = ""
    root: Path | None = None
    try:
        root = log_root(build_run)
    except sd_lib.ConfigError as error:  # a malformed setting is unread: no claim, but the reap and watch run
        why = f"{error}, so a build run has no log folder"
    # The state folder needs no probe: it is on the system disk, and a run's first log makes it.
    if root not in (None, build_run.local_root()) and (ready := writable(root)) is not True:
        # A live run logs locally (pack sd:8246): a bulk root that takes no write holds the archive, not the
        # claim; the ended runs' files wait locally for a tick whose bulk root answers (pack sd:8845).
        skip = (f"the bulk root {root} is not writable" if ready is False
                else f"the bulk root {root} did not answer in {PROBE_SECONDS:g} s")

    def overdue(*_: Any) -> None:
        raise Overdue
    # One bound for the whole tick, the waits on a lock and the lane list too; a skip exits 0 (pack sd:6494).
    signal.signal(signal.SIGALRM, overdue)
    armed = time.monotonic()
    signal.setitimer(signal.ITIMER_REAL, TICK_SECONDS)
    unstarted: dict[str, str] = {}
    began: list[bool] = []  # the tick's flag: it connected, so work it began may have committed (pack sd:9541)
    skipped: tuple[str, str | None] | None = None  # the reason, and the text the streak's third skip refuses with
    try:
        result = tick(sd_db, build, build_run, root, why, unstarted, archive=not skip, began=began)
    except Overdue:
        skipped = (f"the tick ran past {TICK_SECONDS:g} s",) * 2
    except hub_outages() as error:
        skipped = outage(error)
    except sqlite3.OperationalError as error:
        if "locked" not in str(error) and "busy" not in str(error):
            raise WorkRefusal(str(error)) from error
        skipped = (str(error),) * 2
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        # The copier dies with this process: it keeps the rest of the tick's budget, as before sd:8275 (sd:8339).
        build_run.archive_wait(TICK_SECONDS - (time.monotonic() - armed))
    if skipped is not None:
        say_skipped(args, skipped, bool(began))
        return 0
    if skip:
        result["archive_skipped"] = skip
    if unstarted:  # an unwritable run log skips that run's supervisor, not the tick
        result["spawned"] = [ident for ident in result["spawned"] if ident not in unstarted]
        result["why"] = "; ".join(filter(None, [result["why"], *unstarted.values()]))
    print(json.dumps(result, ensure_ascii=False) if args.json else
          f"reaped {len(result['reaped'])}, moved {len(result['moved'])}, swept {len(result['swept'])}, claimed {len(result['claimed'])}, "
          f"drafted {len(result['drafted'])}, spawned {len(result['spawned'])}" + (f"; no claim: {result['why']}" if result["why"] else "")
          + (f"; no archive: {skip}" if skip else ""))
    return 0


def tick(sd_db: Any, build: Any, build_run: Any, root: Path | None, why: str, unstarted: dict[str, str], *,
         archive: bool = True, began: list[bool] | None = None) -> dict:
    """`dispatch_builds`' tick in the database; each run whose supervisor could not start goes in `unstarted`.

    `archive` False: the bulk root did not take a write, so no ended run's files move to it this tick. `began` gets
    True once the tick connected, so a later skip says it was partial (pack sd:9541)."""
    outages = hub_outages()  # they keep their types, so `dispatch_builds` skips them
    load, load_cap = gate_load()
    # A lock while the database opens is the locked-database skip, so it keeps its type too (pack sd:9541).
    connection = sd_handoff_rows.connect(sd_db, write=True, keep=(*outages, sqlite3.OperationalError))
    if began is not None:
        began.append(True)
    try:
        def spawn(ident: str) -> None:
            if root is None:
                return
            repo = build.run(connection, ident)["repo"]
            try:
                build_run.spawn([sys.executable, str(BIN / "sd"), "builds", "dispatch", "--supervise", ident],
                                log=build_run.log_dir(build_run.local_root(), repo) / f"{ident}.supervisor.log")
            except OSError as error:
                unstarted[ident] = f"cannot start {ident}'s supervisor: {error}"

        def lane(row: dict, items: list[int]) -> dict | None:
            return build_run.lane_entry(tools(build_run).ship, build_run.paths.expand(row["repo"]), items,
                                        branch=row["branch"])

        interactive, uncounted = interactive_builders(connection, build_run.now(), build_run.paths.key)
        # The beat names the reason, so the hub can say why (pack sd:8606). The claim's own name: `why` also says
        # whether the bulk root answered, and an uncounted machine still archives its logs (pack sd:8615).
        refusal = why or (f"{build.UNREAD[1]}: {uncounted}" if interactive is None else "")
        result = build_run.dispatch(connection, owner="build-dispatch", load=load, load_cap=load_cap,
                                    interactive=interactive, spawn=spawn, lane=lane, why=refusal)
        result["pushed"] = push_failures(connection)
        # The bulk root answered the probe. The state folder is no archive: a move onto itself deletes the file.
        if root not in (None, build_run.local_root()) and not why and archive:
            result["logs_moved"] = build_run.archive(connection, build_run.local_root(), root)
    except outages:
        raise
    except (sd_db.SdDbError, ValueError, OSError) as error:
        raise WorkRefusal(str(error)) from error
    finally:
        connection.close()
    end_skips()  # the whole tick ran: a connect alone is no pass, as a hub may drop each request after it
    return result


def supervise_build(args: argparse.Namespace) -> int:
    """`sd builds dispatch --supervise RUN`: walk one build run to the lane, or one draft run to its spec
    (pack sd:6361). The tick starts it in its own session; the run's build scope picks the supervisor.
    """
    import sd_lib
    sd_db, _, build_run = build_modules()
    try:
        root = log_root(build_run)
    except sd_lib.ConfigError as error:
        raise WorkRefusal(str(error)) from error
    local = build_run.resume_root(args.run, root)  # a resumed image keeps its child's files

    def start() -> tuple[Any, Any]:
        # `sd_db.connect`, not the wrapper that turns every error into one refusal: a mismatch must keep its type.
        connection = sd_db.connect(write=True)
        try:
            scope = connection.execute("SELECT build.scope FROM runner_run JOIN build "
                                       "ON build.id = runner_run.build WHERE runner_run.id = ?",
                                       (args.run,)).fetchone()
            # The heartbeat thread's own connection (pack sd:13599): an sqlite3 one serves one thread only.
            def beating() -> Any:
                return sd_db.connect(write=True)
            if scope is not None and scope[0] == build_run.draft.SCOPE:
                drafter = build_run.DraftSupervisor(connection, args.run, tools=tools(build_run), log_root=local,
                                                    connect=beating)
                return connection, drafter
            return connection, build_run.Supervisor(connection, args.run, tools=tools(build_run), log_root=local,
                                                    cited=cited, checked=enqueue_refusals, checks=own_checks,
                                                    connect=beating)
        except BaseException:
            connection.close()
            raise

    try:
        # A supervisor exec'd across a hub refresh holds a live child: every read before `run()` waits (pack sd:8182).
        connection, supervisor = build_run.start_again(args.run, start)
        try:
            result = supervisor.run()
        finally:
            connection.close()
    except (sd_db.SdDbError, ValueError) as error:
        raise WorkRefusal(str(error)) from error
    print(json.dumps(result, ensure_ascii=False))
    return 0


def build_dispatcher(args: argparse.Namespace) -> int:
    """`sd builds dispatch`: the tick; `--supervise RUN` walks one run; `--sessions` lists the live sessions."""
    if args.run is not None:
        return supervise_build(args)
    if args.sessions:
        return list_sessions(args)
    return dispatch_builds(args)


def add_watch(verbs: Any) -> None:
    """`sd builds watch` (sd:11279)."""
    parser = verbs.add_parser("watch", help="wait until each build ends, a line per state change, then one "
                                            "JSON line with each one's state, worktree and report")
    parser.set_defaults(handler=watch_builds)
    parser.add_argument("identity", nargs="*", type=int, help="build ID")
    parser.add_argument("--item", dest="items", action="extend", nargs="+", type=item_id, default=[],
                        help="follow each item's newest build; build IDs go before it")
    parser.add_argument("--timeout", type=float, metavar="MIN", help="give up after MIN minutes, exit 1 "
                                                                     "(default 240)")
    parser.add_argument("--until", choices=("ended", "merged"), default="ended",
                        help="merged also waits out a done build's lane entry, exit 0 only when each merged")


def builds_controls(verbs: Any) -> None:
    """`sd builds prune` (sd:11318) and `sd builds pickup` (pack sd:10001)."""
    parser = verbs.add_parser("prune", help="remove this repository's worktrees the lane merged, as Health's "
                                            "Remove merged does; name each one kept and why")
    parser.set_defaults(handler=prune_worktrees)
    parser.add_argument("--json", action="store_true")
    parser = verbs.add_parser("pickup", help="print auto-pickup's state; on or off sets it, as the "
                                             "Queue panel does; stop holds every new start, queued build and lane "
                                             "entry on every machine and lets what runs finish; stop --now ends "
                                             "that too; resume lifts it")
    parser.set_defaults(handler=pickup_control)
    parser.add_argument("state", nargs="?", choices=("on", "off", "stop", "resume"))
    # `--belongs-to`, as `sd task add` names a registered checkout: no command takes `--repo` (R10-D6).
    parser.add_argument("--belongs-to", dest="repo", metavar="PATH",
                        help="off pauses this registered checkout's builds, on resumes them; auto-pickup's own "
                             "state is left as it is")
    parser.add_argument("--reason", metavar="TEXT", help="why, required with a state; stored with who wrote it")
    parser.add_argument("--now", action="store_true",
                        help="with stop: end each build, draft and lane check that runs; its commits and worktree stay, "
                             "and resume starts it again")
    parser.add_argument("--json", action="store_true")


def register(groups: Any) -> None:
    for name in ("jobs", "builds", "services"):
        group = groups.add_parser(name, help=f"inspect {name} and request supported controls")
        verbs = group.add_subparsers(dest="verb", required=True)
        actions = {"jobs": ("list", "get", "retry", "cancel"),
                   "builds": ("list", "get", "cancel"),
                   "services": ("list", "start", "stop", "restart")}[name]
        for action in actions:
            parser = verbs.add_parser(action)
            parser.set_defaults(handler=run, operation_group=name, operation=action)
            parser.add_argument("--json", action="store_true")
            if (name, action) == ("builds", "get"):
                parser.set_defaults(handler=get_builds)
                parser.add_argument("identity", nargs="+", help="build ID")
            elif (name, action) == ("services", "list"):
                parser.add_argument("--record", type=int, metavar="SECONDS",
                                    help="also store this machine's disk and services for Health; the job runs "
                                         "every SECONDS, and a reading older than that is stale (sd:9757)")
            elif action != "list":
                parser.add_argument("identity", help={"jobs": "registered job name",
                    "builds": "build ID", "services": "launchd label"}[name])
            if action in {"retry", "cancel", "start", "stop", "restart"}:
                parser.add_argument("--if-revision", help="require the exact revision you inspected")
        if name == "builds":
            parser = verbs.add_parser("build", help="queue a build of each item, a planning one set ready "
                                                    "first; retry its blocked or "
                                                    "cancelled bundle, or Fix its failed lane entry; the whole "
                                                    "selection or none")
            parser.set_defaults(handler=queue_builds)
            parser.add_argument("items", nargs="+", type=item_id, help=ITEM_HELP)
            parser.add_argument("--finding", default="", metavar="TEXT",
                                help="Send to builder: the note the build's builder reads; an in_progress "
                                     "item no build holds is set ready and built with it (sd:12051)")
            parser.add_argument("--expected-branch", metavar="BRANCH",
                                help="refuse, writing nothing, unless each item retries or fixes a bundle on this "
                                     "branch, the one you read (sd:10897)")
            parser.add_argument("--closed", action="store_true",
                                help="name the items a closed bundle: one build takes exactly these, each built "
                                     "fresh, and no other queued item joins it; refused, writing nothing, when "
                                     "one bundle would not take them all or another bundle holds one (sd:14119)")
            parser.add_argument("--drop", action="store_true",
                                help="take the one item out of its ended bundle: the kept items' commits go on a "
                                     "fresh branch under a kept lead, and the item builds alone (pack sd:9709)")
            parser.add_argument("--json", action="store_true")
            add_watch(verbs)
            builds_controls(verbs)
            # One verb for the dispatcher (ruling #31545, pack sd:6356): the tick, and with a flag its supervisor or
            # the sessions it counts.
            parser = verbs.add_parser("dispatch", help="one build-dispatch tick: reap, watch the lane, claim, spawn")
            parser.set_defaults(handler=build_dispatcher)
            mode = parser.add_mutually_exclusive_group()
            mode.add_argument("--supervise", metavar="RUN", dest="run",
                              help="supervise one build or draft run; the tick starts it")
            mode.add_argument("--sessions", action="store_true",
                              help="list the live Claude sessions and the worktrees each holds")
            parser.add_argument("--json", action="store_true")
            # One verb for an in-session builder (pack sd:7221, ruling note #41072): the beat, and with a flag the
            # lead's start or end of the run.
            parser = verbs.add_parser("beat", help="beat the teammate run that holds an item; --start or --end it")
            parser.set_defaults(handler=beat_teammate)
            parser.add_argument("items", nargs="+", type=item_id, help=ITEM_HELP)
            mode = parser.add_mutually_exclusive_group()
            mode.add_argument("--start", action="store_true",
                              help="the lead registers a run for the items, the first its lead; name every "
                                   "item the branch builds: one left out has no run")
            mode.add_argument("--end", action="store_true", help="the lead ends the run once the builder reported")
            parser.add_argument("--worktree", help="with --start: the builder's worktree")
            parser.add_argument("--branch", help="with --start: the builder's branch")
            parser.add_argument("--budget", type=int, metavar="MINUTES", help="with --start: the builder's budget in minutes, at most 1440 (a day)")
            parser.add_argument("--into", metavar="BRANCH",
                                help="with --start: the open bundle branch this side branch merges into (pack sd:7737)")
            parser.add_argument("--reason", help="with --end: why it ended (default: ended by its lead); with --start: "
                                "state-move, in-lane or urgent, why the repository gets a second open branch "
                                "(pack sd:7737, sd:9700)")
            parser.add_argument("--json", action="store_true")
