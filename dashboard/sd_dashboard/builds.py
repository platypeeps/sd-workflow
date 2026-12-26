"""The Build on Tasks and the Builds panel on Queue (pack sd:6095).

Design: system `docs/work/2026-10-24-build-dispatcher/design.md`, step 4 and its Dashboard section.

`plan` is what the Build dialog shows before anything is written: each repository's bundles (`build.bundled`)
with the model and the room now, and every selected item a Build would refuse, with why. `queue` is the Build: `build.queue` with the revisions the dialog read, the whole selection or none. A
refusal is a 409 and writes nothing. After the queue lands it kickstarts the `build-dispatch` job, so a claim
takes seconds, not a slot; a kickstart that fails only says so, and the next tick claims the rows.

`panel` is Queue's Builds panel: one row per open build run; under Show All, the ended build runs too, however old,
with their outcome (pack sd:6834: a parked item's note points here for Retry). `retry` is Retry on a blocked or cancelled run: each such member's item goes back to `ready` and
its build is queued again (`build.retry`, shared with `sd builds build`), in one transaction. With a `finding` it is Send to builder (pack
sd:6020): the finding is a `build.FINDING` note on each item first, and the claim keeps the bundle under its lead, so
the next builder resumes the same worktree and its brief names the finding. Cancel on a running build is the route that
exists, `/api/builds/<lead>/cancel` (`operations.cancel_build`), bound to the revision this panel read.

Fix on a failed lane entry (pack sd:8584) is Send to builder on the build run that enqueued the entry's branch
(`lane_fix_state`), named by the Build: `build.lane_fix` hands the entry back to the builder and queues its bundle again
under its lead, or refuses. Retry and a plain Send to builder still refuse a `lane_failed` run.
"""

from __future__ import annotations

import functools
import os
import sqlite3
import subprocess
from datetime import datetime
from pathlib import Path

from sd_db import build, operations, reads, runner, teammate, workflow
from sd_db import repos as sd_repos
from sd_db.config import label_prefix
from sd_db.database import transaction
from sd_db.errors import SdDbError
from sd_db.writes import SettingStale, status_under_park

__all__ = ["ENDED_MAX", "JOB", "QUIET_SECONDS", "answer", "file_and_build", "fix_flaky", "kickstart", "lane_fix_state", "panel",
           "pickup", "plan", "queue", "retry"]

#: The local-cron-jobs job that runs `sd builds dispatch` (system, build-dispatch.job).
JOB = "build-dispatch"
#: The same dispatcher as `bin/sd_install.py --jobs on` loads it (`lib/sd_pack/sd_unattended.py`, sd:15638).
STEP_LABEL = "com.sd-workflow.build-dispatch"
#: What launchctl exits with for a label that is not loaded.
NOT_LOADED = 113
#: A builder whose log has not grown this long is stalled: shown, never acted on (design, Dashboard).
QUIET_SECONDS = 15 * 60
#: The most ended runs Show All lists, newest first.
# ponytail: a flat cap; page it if the parked runs ever outnumber it.
ENDED_MAX = 500
KICKSTART_SECONDS = 5
#: The longest finding Send to builder takes, as a note line the brief quotes.
FINDING_MAX = build.FINDING_MAX
#: The steps a builder writes its log in; a quiet log elsewhere (a review, the lane) is not a stall.
LOGGING = ("building", "fixing")


def items_of(values) -> list[int]:
    """The selected item ids, distinct positive integers, or ValueError."""
    if (not isinstance(values, list) or not values or len(values) > 50
            or any(type(item) is not int or not 1 <= item <= 9223372036854775807 for item in values)
            or len(set(values)) != len(values)):
        raise ValueError("Select one to 50 distinct items to build.")
    return values


def _at(stamp: str | None) -> datetime | None:
    if not stamp:
        return None
    try:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None


def _seconds(since: str | None, now: str) -> int | None:
    start, end = _at(since), _at(now)
    return int((end - start).total_seconds()) if start and end else None


def interactive(connection, *, now: str, sessions=None) -> list[dict] | None:
    """One `{repo, session_id}` per slot `claude_sessions.builders` holds, as `sd builds dispatch` counts them;
    None when unread.

    `sessions` is `claude_sessions.document`, the seam a test fills. A cwd in a linked worktree counts against its
    main checkout (`sd_lib.main_worktree_root`, pack sd:6112). The holders are the one rule (pack sd:8606).
    """
    from . import claude_sessions, pack_module

    try:
        counted = (sessions or claude_sessions.document)(connection, now=now)["builders"]
        if counted["running"] is None:
            return None
        root = pack_module("sd_lib").main_worktree_root
        repos = [row["path"] for row in sd_repos.registered(connection)]
        found = []
        for holder in counted.get("holders") or []:
            cwd = str(root(Path(holder["cwd"]).resolve())) if holder.get("cwd") else ""
            key = build.paths.key(cwd) if cwd else ""
            repo = next((path for path in repos if key and (key == path or key.startswith(path.rstrip("/") + "/"))), None)
            found.append({"repo": repo, "session_id": holder.get("session_id")})
        return found
    except Exception:  # noqa: BLE001 -- any failure is "not counted", which shows no room
        return None


def _room(connection, *, now: str, sessions=None, gate=None) -> dict:
    from .start_next import UNREAD, _load

    try:
        load, load_cap = _load(gate)
    except UNREAD:
        load = load_cap = None
    return build.room(connection, load=load, load_cap=load_cap, interactive=interactive(connection, now=now,
                                                                                        sessions=sessions))


def _rides(connection, row) -> bool:
    """Whether a fresh row's item is a design, which rides a code bundle and never leads one (`build._rides`)."""
    return build.work_kind(connection, row["id"]) == build.DESIGN_KIND


def plan(connection, items: list[int], *, now: str, sessions=None, gate=None) -> dict:
    """What a Build on `items` would queue: `bundles` by repository, `refused` with each reason, the `room` now.

    A refused item refuses the whole Build, as `build.queue` does; the dialog shows why and offers no Build.
    `room` is informative: a Build queues whatever the room, and the claim waits for room. A bundle whose lane
    runs on a satellite names that `host` and its dispatcher's `beat` age in seconds; this room is not its own
    (pack sd:7933).
    """
    taken, refused = [], []
    # The press's rides too: a written design selected with the code that waits on it (review of build/sd-3300).
    riding = build._pressed_rides(connection, items)
    for item in items:
        try:
            # The Build's own check, so the dialog never disagrees with it; a build's park reads as the press lifts it.
            taken.append(build._item(connection, item, riding=riding, lift=True))
        except build.BuildRefused as refusal:
            refused.append({"id": item, "why": str(refusal)})
    revisions = reads.revisions(connection, [row["id"] for row in taken]) if taken else {}
    waits = build.waits(connection, [row["id"] for row in taken]) if taken else {}
    room = _room(connection, now=now, sessions=sessions, gate=gate)
    # A design rides the first fresh code bundle of its repository, whatever its priority or area, and takes no
    # slot (`build.claim`, `build._bundle`, sd:10096): it joins the first chunk of the bundle the claim leads
    # first there (`target`) and counts against no cap. A Build of rides alone shows them as the bundle they wait to join.
    rides = [row for row in taken if _rides(connection, row)]
    code = [row for row in taken if row not in rides]
    order = lambda row: (row["priority"] is None, row["priority"] or 0)  # noqa: E731 -- the claim's order
    # The claim bundles the repository's queued fresh builds with these, best first (pack sd:9484), and splits
    # them by `build.bundle_of`, the rule dispatch uses: an urgent lead and the later items of its area that fit,
    # then the ordinary bundle (review of sd:11327). A press queues after now, so it sorts after queued rows of
    # its priority. ponytail: a queued retry claims alone and is not shown.
    rows_of: dict[str, list[dict]] = {}
    lead: dict[int, int | None] = {}
    for repo in dict.fromkeys(row["repo"] for row in taken):
        rows_of[repo] = sorted([*({**row, "queued": True} for row in build.queued_fresh(connection, repo)
                                  if not _rides(connection, row)),
                                *({**row, "queued": False} for row in code if row["repo"] == repo)], key=order)
        # Sized with the repository's rides, the queued and the pressed, as pickup sizes them (sd:11299).
        lead.update(build.bundle_of(connection, rows_of[repo],
                                    build._riding(connection, repo) | {row["id"] for row in rides
                                                                       if row["repo"] == repo},
                                    item=lambda row: row["id"]))
    groups = dict.fromkeys((row["repo"], lead[row["id"]]) for row in code)
    for row in rides:
        if not any(repo == row["repo"] for repo, _ in groups):
            groups[(row["repo"], None)] = None
    members = {(repo, slot): [row for row in rows_of[repo] if lead[row["id"]] == slot] for repo, slot in groups}
    # The rides join the bundle the claim leads first (`build.claim`, sd:10693): the first by priority among
    # those with room, else the first by priority. A Build of rides alone has one group, so it is that.
    target = {}
    for repo in dict.fromkeys(repo for repo, _ in members):
        slots = sorted((slot for key, slot in members if key == repo),
                       key=lambda slot: order(members[(repo, slot)][0]) if members[(repo, slot)] else (True, 0))
        target[repo] = next((slot for slot in slots if build.room_for(room, repo, urgent=slot is not None) > 0), slots[0])
    bundles = []
    for (repo, slot), rows in members.items():
        mine = [row for row in rides if row["repo"] == repo]
        lane = next(row["lane_host"] for row in taken if row["repo"] == repo)
        # The claim's own rides (`build._riding`): no design a question or a pause holds (sd:11231).
        riding = build._riding(connection, repo)
        aboard = [] if target[repo] != slot else [
            *({**row, "queued": True} for row in build.queued_fresh(connection, repo) if row["id"] in riding),
            *({**row, "queued": False} for row in mine)]
        while rows or aboard:
            # The rides aboard are members too: one that reads normal risk keeps the bundle small (sd:11326).
            size = build.bundled(connection, [row["id"] for row in rows], [row["id"] for row in aboard])
            chunk, rows, aboard = [*rows[:size], *aboard], rows[size:], []
            host = build.lane_of(connection, lane) or ""
            bundles.append({"repo": repo, "name": Path(repo).name, "host": host,
                            "beat": build.dispatcher_beat(connection, host) if host else None,
                            "room": 0 if host else build.room_for(room, repo, urgent=slot is not None),
                            "model": build._model(connection, [row["id"] for row in chunk]),
                            "branch": "build/sd-<lead build>",
                            "items": [{"id": row["id"], "title": row["title"], "queued": True} if row["queued"] else
                                      {"id": row["id"], "title": row["title"], "queued": False,
                                       # The dialog says the press sets it ready first (sd:15858).
                                       "planning": status_under_park(row) == "planning",
                                       "revision": revisions[row["id"]], **waits[row["id"]]}
                                      for row in chunk]})
    return {"read": now, "bundles": bundles, "refused": refused,
            "room": {"machine": room["machine"], "why": room["why"], "cap": build.machine_cap(),
                     "repo_cap": build.repo_cap()},
            "budget_minutes": build.BUDGET_MINUTES}


def kickstart(*, runner=subprocess.run) -> dict:
    """Start the loaded dispatcher job's tick now: `{ok, why}`. A failure only waits for the next two-minute slot."""
    for label in (f"{label_prefix()}.cron.{JOB}", STEP_LABEL):
        service = f"gui/{os.getuid()}/{label}"
        try:
            done = runner(["/bin/launchctl", "kickstart", service], capture_output=True, text=True,
                          timeout=KICKSTART_SECONDS, check=False, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError) as failure:
            return {"ok": False, "service": service, "why": f"launchctl kickstart did not run: {failure}"}
        if done.returncode != NOT_LOADED:
            break
    if done.returncode != 0:
        why = (done.stderr or done.stdout or "").strip().splitlines()
        return {"ok": False, "service": service,
                "why": f"launchctl kickstart exit {done.returncode}" + (f": {why[-1]}" if why else "")}
    return {"ok": True, "service": service, "why": ""}


def answer(connection, queued: list[dict], start) -> dict:
    """A Build's answer: each queued row with the `host` whose dispatcher claims it ("" for the hub), and the
    hub's `kickstart`, None when every row is a satellite's: the hub's tick claims none of those (pack sd:7933)."""
    hosts = {row["item"]: build.item_host(connection, row["item"]) or "" for row in queued}
    return {"queued": [{"id": row["id"], "item": row["item"], "status": row["status"], "host": hosts[row["item"]]}
                       for row in queued],
            "kickstart": start() if not all(hosts.values()) else None}


def queue(payload: dict, *, start=None):
    """POST /api/tasks/build: `{items, revisions}`; the write `action_route` runs, or ValueError for a bad body."""
    if set(payload) != {"items", "revisions"} or not isinstance(payload["revisions"], dict):
        raise ValueError("Provide the items to build and the revision the dialog read for each.")
    items = items_of(payload["items"])
    revisions = payload["revisions"]
    if any(not isinstance(value, str) for value in revisions.values()):
        raise ValueError("Each revision is the text the dialog read.")

    def write(connection):
        try:
            # A planning item is set ready first, in the same transaction (sd:15858); Retry and Fix keep their controls.
            queued = build.queue(connection, items, who="dashboard", expected_revisions=revisions, planning=True)
        except build.BuildRefused as refusal:
            # A refused Build wrote nothing (`build.queue`'s one transaction): a 409, so the page reads again.
            return 409, {"error": f"Nothing queued: {refusal}.", "reload": True}
        return answer(connection, queued, start or kickstart)

    return write


def file_and_build(connection, capture, *, who: str = "dashboard") -> dict:
    """Fix's file-then-build (pack sd:8113): `capture()` files the task, or answers the open one (`existing`); a new
    one goes to ready, then `build.queue_again`, the one verb that starts a build (sd:9063), queues it, its rows as
    a press answers them. A refused build leaves the item filed and ready, and names why in `build_error`."""
    state = capture()
    if state.get("existing"):
        return state
    item = state["item"]["id"]
    workflow.change_status(connection, item, "ready", who=who, expected_revision=state["revision"])
    try:
        queued = build.queue_again(connection, [item], who=who)
    except build.BuildRefused as refusal:
        return {**workflow.item_state(connection, item), "existing": False, "build_error": str(refusal)}
    return {**workflow.item_state(connection, item), "existing": False, "queued": queued,
            **answer(connection, queued, kickstart)}


#: The ask every flaky Fix brief ends with (pack sd:8113).
FLAKY_ASK = ("Find the failing test from the logs, reproduce it under load (make test SUITE=<suite>), and fix the cause "
             "fail-first, or quarantine the test with a reason; never a retry loop.")


def _flaky_brief(row: dict) -> tuple[str, str]:
    """A flaky head's task title and body: each failed lane run with its prepare log, the passing run, the ask."""
    def run(r):
        return f"- {r['entry']} {r['status']} at {r['at']}: " + (f"{r['log']} on {r['host'] or 'the lane host'}"
                                                                   if r["log"] else "no prepare log recorded")

    title = f"Flaky test in {row['repo']} at {row['head'][:12]}: investigate and fix"
    body = "\n".join([f"The gate failed {len(row['runs'])}x at head {row['head']} in {row['repo']}, then passed at it.",
                      "", "Failed lane runs:", *map(run, row["runs"]), "", "Passing run:", run(row["pass_run"]), "",
                      FLAKY_ASK])
    return title, body


def fix_flaky(connection, rows: list[str], *, now: str, capture) -> dict:
    """`POST /api/items {"fix": [<flaky row id>, ...]}`: one task per head, each filed and built alone, so a failure on
    one names it and the rest still file. `capture(connection, ref=, title=, body=, repo=)` files or answers the open item.
    """
    from sd_db.errors import SdDbError

    from .now_screen import flaky_rows

    heads = {row["id"]: row for row in flaky_rows(connection, now)[0]}
    results, failed = [], []
    for ident in rows:
        try:
            row = heads.get(ident)
            if row is None:
                raise ValueError(f"{ident} is no longer a flaky head of the last week")
            owner = workflow.item_state(connection, row["item"])["item"] if row.get("item") else None
            if not owner or not owner.get("repo"):
                raise ValueError(f"the lane entry at {row['head'][:12]} names no repository through its item")
            title, body = _flaky_brief(row)
            with transaction(connection):
                state = file_and_build(connection, functools.partial(capture, connection, ref=ident, title=title,
                                                                     body=body, repo=owner["repo"]))
            if state.get("build_error"):
                raise ValueError(f"filed sd:{state['item']['id']}, but its build did not queue: {state['build_error']}")
            results.append({"row": ident, "item": state["item"]["id"], "existing": bool(state.get("existing"))})
        except (ValueError, SdDbError, build.BuildRefused) as error:
            failed.append({"row": ident, "error": str(error)})
    return {"filed": sum(not r["existing"] for r in results), "existing": sum(r["existing"] for r in results),
            "failed": failed, "results": results}


def _waiting(connection, run: dict, items: list[int]) -> str:
    """Why a run waits on the operator: it is held (`blocked`, `abandoned`), or an open question note asks."""
    if run["outcome"] in ("blocked", "abandoned"):
        return run["detail"] or f"the run ended {run['outcome']}"
    asked = build.open_question(connection, items, run["created_at"], pending=True)
    return f"question note #{asked['id']} on sd:{asked['item']}" if asked else ""


def _log_quiet(path: str | None, now: str) -> int | None:
    """Seconds since the run's log last grew, or None when it has none or it is not read."""
    if not path:
        return None
    try:
        changed = os.stat(path).st_mtime
    except OSError:
        return None
    clock = _at(now)
    return max(0, int(clock.timestamp() - changed)) if clock else None


def review_rounds(connection, items: list[int]) -> dict[int, int]:
    """Each item's own review rounds that left blockers (pack sd:10306): its `Review round blockers:` notes (a
    review, gate or enqueue check that blocked), plus its lane prepares a local review blocked. Clean rounds leave no
    note, so they are not counted. A bundle notes its builder rounds on its lead item alone; notes carry no run, so
    no member inherits them: the lead's row says its count is the bundle's (`bundle`)."""
    rounds: dict[int, int] = {}
    for item, _, n in reads.review_round_counts(connection, items):
        rounds[item] = rounds.get(item, 0) + n
    return rounds


def hotfix_marks(connection, bundles: dict[int, list[int]]) -> dict[int, dict]:
    """The Hotfix control of each bundle row, by its lead item: `{item, mark, revision, bundle}`, `bundle` the
    items its note names, lead first. The mark is the lead's `fields.hotfix` (`off` for none), and the revision the
    one the edit route checks. A lead that is gone or does not read, or one `edit_item` refuses (a kind it does
    not edit, fields that do not read), gets `off_reason` and no write."""
    from .tasks_screen import _edit_capability, hotfix_unread  # noqa: PLC0415 -- the Tasks rows' checks

    leads = [lead for lead in bundles if isinstance(lead, int)]
    found: dict[int, dict] = {}
    try:
        rows = reads.items_by_ids(connection, leads)
        seen = reads.revisions(connection, list(rows)) if rows else {}
    except (SdDbError, sqlite3.Error) as failure:
        return {lead: {"item": lead, "off_reason": f"the item was not read: {failure}"} for lead in leads}
    for lead in leads:
        refused = None if lead not in rows else (_edit_capability(rows[lead])["reason"] or hotfix_unread(rows[lead]))
        if lead not in rows or refused:
            found[lead] = {"item": lead, "off_reason": refused or "the item is not in the workflow database"}
            continue
        members = [lead, *(item for item in bundles[lead] if item != lead)]
        found[lead] = {"item": lead, "mark": workflow.item_hotfix(rows[lead]) or "off", "revision": seen[lead],
                       "bundle": members}
    return found


def _members(connection, run: dict) -> list[dict]:
    rows = build.run(connection, run["id"])["members"]
    titles = reads.items_by_ids(connection, [row["item"] for row in rows])
    rounds = review_rounds(connection, [row["item"] for row in rows])
    return [{"item": row["item"], "build": row["id"], "status": row["status"], "reviews": rounds.get(row["item"], 0),
             "bundle": len(rows) > 1 and row["id"] == run["build"],
             "title": titles[row["item"]]["title"] if row["item"] in titles else ""} for row in rows]


def _open_row(connection, run: dict, now: str) -> dict:
    members = _members(connection, run)
    step = run["step"] or "claimed"
    # A satellite stamps its beat on its own clock: one too far ahead has no age and reads lost (sd:7986).
    age = build._lead_age(run["heartbeat_at"] or run["created_at"], now)
    beat = None if age is None else int(age)
    # A satellite's run logs on its own disk: the row names the host and the path, and reads no log here (sd:7933).
    host = build.lane_of(connection, build.run_host(run["owner"])) or ""
    quiet = None if host else _log_quiet(run["log_path"], now)
    waiting = _waiting(connection, run, [member["item"] for member in members])
    lost = step != "enqueued" and run["outcome"] is None and (beat is None or beat >= build.STALE_SECONDS)
    # sd:8960: a run in the lane waits on review, not on its builder. sd:11152: an unmanaged repository's run at
    # `enqueued` is in no lane: it waits on its draft pull request, which the tick watches (`build.draft_pull`).
    # The link is drawn as an href, so only a GitHub pull request's URL is one; any other text links nothing.
    draft = build.draft_pull(run)
    link = draft if draft and draft.startswith("https://github.com/") else ""
    merging = step == "enqueued" and run["outcome"] is None and not draft
    state = ("waiting" if waiting else "lost" if lost else "review" if draft else "merging" if merging
             else "stalled" if step in LOGGING and quiet is not None and quiet >= QUIET_SECONDS else "working")
    # A draft waits on the operator to mark it ready; once its wait is read, the Queue's PR row says who it waits on.
    waiting = waiting or ("waits on you to mark its draft pull request ready" if draft
                          else "waits on review" if merging else "")
    cancel = {"build": run["build"], "allowed": False, "reason": "", "revision": ""}
    try:
        current = operations.build_state(connection, run["build"])
        cancel.update(revision=current["revision"], allowed=current["capabilities"]["cancel"]["allowed"],
                      reason=current["capabilities"]["cancel"]["reason"])
    except (SdDbError, sqlite3.Error) as failure:
        cancel["reason"] = f"the build was not read: {failure}"
    # A requested cancel refuses in `build_state`, its reason naming the request (pack sd:9375).
    if cancel["allowed"] and step not in build.CANCELLABLE:
        cancel.update(allowed=False, reason=f"the run is at {step}; " + build.stop_step(
            connection, run["id"], members[0]["item"] if members else "<item>"))
    # The bundle's lead item: the member whose build is the run's own, the item its lane entry names.
    lead = next((m["item"] for m in members if m["build"] == run["build"]), members[0]["item"] if members else None)
    return {"run": run["id"], "attempt": run["run"], "repo": run["repo"], "name": Path(run["repo"]).name, "host": host,
            "hotfix": None if lead is None else hotfix_marks(connection, {lead: [m["item"] for m in members]}).get(lead),
            "items": members, "model": run["model"] or "", "step": step, "state": state, "why": waiting,
            # The items of the run's closed press, [] for an open bundle (sd:14119).
            "closed": build.closed_items(connection, run["build"]),
            # pack sd:10306: a run at a lane step released its builder slot (`build.LANE_STEPS`).
            "builder": state in ("working", "stalled") and step not in build.LANE_STEPS,
            "outcome": run["outcome"], "started": run["created_at"], "elapsed": _seconds(run["created_at"], now),
            "beat": beat, "quiet": quiet, "usd": round(build.run_spent(connection, run["id"]), 2),
            "log": run["log_path"] or "", "branch": run["branch"] or "", "worktree": run["work_path"] or "",
            "pull": link or build.pull_url(connection, run["repo"], run["branch"], [m["item"] for m in members]),
            "cancel": cancel, "cancel_requested": run["cancel_requested"] or ""}


def _teammate_row(connection, run: dict, now: str) -> dict:
    """One open teammate run (`sd_db.teammate`, pack sd:7221) in `_open_row`'s shape, `teammate` true, with its
    budget's end as `due`: `stalled` once that has passed, else `working`, and overdue (`teammate.overdue`) past
    its grace too. Its lead ends it; nothing here cancels it, and no silence ends it."""
    found = teammate.members(connection, run["build"])
    titles = reads.items_by_ids(connection, [row["item"] for row in found])
    members = [{"item": row["item"], "build": row["id"], "status": row["status"],
                "title": titles[row["item"]]["title"] if row["item"] in titles else ""} for row in found]
    due, clock = _at(teammate.due(run)), _at(now)
    late = bool(due and clock and clock >= due)
    overdue = teammate.overdue(run, now)
    first = members[0]["item"] if members else "<item>"
    lead = next((m["item"] for m in members if m["build"] == run["build"]), members[0]["item"] if members else None)
    return {"run": run["id"], "attempt": run["run"], "teammate": True, "repo": run["repo"],
            "hotfix": None if lead is None else hotfix_marks(connection, {lead: [m["item"] for m in members]}).get(lead),
            "name": Path(run["repo"]).name, "items": members, "model": "", "step": "building",
            "state": "stalled" if late else "working", "why": overdue or ("past its budget" if late else ""),
            "outcome": run["outcome"], "started": run["created_at"], "elapsed": _seconds(run["created_at"], now),
            "beat": _seconds(run["heartbeat_at"] or run["created_at"], now), "quiet": None, "usd": 0.0, "log": "",
            "branch": run["branch"] or "", "worktree": run["work_path"] or "", "due": teammate.due(run),
            "budget": run["budget_minutes"],
            "pull": build.pull_url(connection, run["repo"], run["branch"], [member["item"] for member in members]),
            "cancel": {"build": run["build"], "allowed": False, "revision": "",
                       "reason": f"its lead ends it: sd builds beat {first} --end"}}


def lane_fix_state(connection, branch: str | None) -> dict:
    """Fix on a failed lane entry (pack sd:8584): the newest build run holding `branch`, with the lead's revision, and
    whether Fix takes it: `build.lane_fix_check`, the check its Build makes. Off with the reason in every other state:
    the entry names no branch, no build run holds it (a session enqueued it), the check refuses, or a read failed."""
    if not branch:
        return {"allowed": False, "reason": "the lane entry names no branch"}
    try:
        run = build.branch_run(connection, branch)
        if run is None:
            return {"allowed": False, "reason": f"no build run holds branch {branch}; send the finding to the session "
                                                "that enqueued it"}
        revision = runner.queue_state(connection, run["build"])["revision"]
        reason = ""
        try:
            build.lane_fix_check(connection, run["id"])
        except build.BuildRefused as refusal:
            reason = str(refusal)
    except (SdDbError, sqlite3.Error) as failure:
        return {"allowed": False, "reason": f"the build runs were not read: {failure}"}
    return {"allowed": not reason, "reason": reason, "build": run["build"], "revision": revision,
            "run": run["id"]}


def panel(connection, *, now: str, show: str = "active") -> dict:
    """Queue's Builds panel: `runs`, each open build run, then each open teammate run (`_teammate_row`); `recent`, under `show` "all" only, the ended runs, newest
    first, up to `ENDED_MAX` (pack sd:6834), one per set of member items: the newest, its `earlier` the older ones of
    that set it hides (sd:12065).

    `unclaimed` maps each queued build of another host's lane, whose dispatcher beats that it claims
    nothing, to "<host> claims nothing: <why>": the hub's claim leaves that row queued (review round 5).

    A read that failed is `error`, so the page says the builds were not read, never that none run.
    """
    try:
        rows = [_open_row(connection, run, now) for run in build.open_runs(connection)]
        unclaimed = build.unclaimed(connection)
        rows += [_teammate_row(connection, run, now) for run in teammate.open_runs(connection)]
        recent: list[dict] = []
        newest: dict[object, dict] = {}
        for row in build.ended_runs(connection, limit=ENDED_MAX) if show == "all" else []:
            members = _members(connection, row)
            # sd:12065: the newest ended run of a set of items is its one row; it counts the older ones it hides.
            # A run with no member left is its own row.
            items: object = frozenset(m["item"] for m in members) or row["id"]
            if items in newest:
                newest[items]["earlier"] += 1
                continue
            newest[items] = {"earlier": 0}
            recent.append(newest[items])
            # A removed repository's run holds repo NULL and the old path in `detached_from` (sd:2581).
            home = row["repo"] or row["detached_from"] or ""
            recent[-1].update({"run": row["id"], "build": row["build"], "repo": row["repo"],
                               "host": build.lane_of(connection, build.run_host(row["owner"])) or "",
                               "name": Path(home).name, "items": members,
                               "pull": build.pull_url(connection, home, row["branch"], [m["item"] for m in members])
                               if home else "",
                               "outcome": row["outcome"], "detail": row["detail"] or "",
                               "ended": row["released_at"], "step": row["step"] or "claimed", "model": row["model"] or "",
                               "usd": round(build.run_spent(connection, row["id"]), 2), "log": row["log_path"] or "",
                               "worktree": row["work_path"] or "", "retry": build.retry_state(connection, row),
                               "prefill": build.parked_finding(row["detail"])})
    except (SdDbError, sqlite3.Error, ValueError, TypeError, KeyError) as failure:
        # The repository Pause and Resume buttons read `pickup`, which needs no run: keep them on a failed read.
        return {"runs": [], "recent": [], "error": str(failure) or "the build runs could not be read", "read": now,
                "show": show, "pickup": _pickup(connection, now)}
    return {"runs": rows, "recent": recent, "unclaimed": unclaimed, "error": "", "read": now, "quiet_seconds": QUIET_SECONDS,
            "stale_seconds": build.STALE_SECONDS, "show": show, "pickup": _pickup(connection, now)}


def _pickup(connection, now: str) -> dict:
    """Auto-pickup's state for the panel's control (pack sd:6097): `on`, `value` (the text read, which the
    write is bound to), or `error` when unread."""
    try:
        state = build.pickup_state(connection, now=now)
        held = build.paused_repos(connection)
        lifted = build.lifted_pauses(connection)  # who lifted a pause, and why (sd:13732)
    except (SdDbError, sqlite3.Error) as failure:
        return {"on": None, "value": None, "paused": {}, "paused_value": None, "lifted": [], "error": str(failure)}
    return {"on": state["on"], "value": state["value"], "since": state["since"], "who": state["who"],
            "reason": state["reason"], "paused": held["paused"], "paused_value": held["value"], "lifted": lifted,
            "error": ""}


def pickup(payload: dict):
    """POST /api/queue/builds/pickup: `{on, value}`, `value` the setting the panel read (null when off); the
    write `action_route` runs, or ValueError. On stays on until Off (pack sd:8930); Off clears it. A value
    that moved since the read is a 409 and writes nothing.

    With `repo` (sd:11820), off pauses that repository's builds and on resumes them; `value` is then the
    paused-repositories setting the panel read (`paused_value`), and auto-pickup's own state is left."""
    if (set(payload) - {"repo", "reason"} != {"on", "value"} or type(payload["on"]) is not bool
            or not (payload["value"] is None or isinstance(payload["value"], str))
            or not (payload.get("repo") is None or (isinstance(payload["repo"], str) and payload["repo"]))
            or not (payload.get("reason") is None or isinstance(payload["reason"], str))):
        raise ValueError("Auto-pickup takes on (true or false), the value the panel read and, to pause one, a repo.")
    # The row names the panel and why (sd:12628); a press with no reason of its own says which button it was.
    reason = " ".join((payload.get("reason") or "").split()) or (
        f"{'Resume' if payload['on'] else 'Pause'} on the Queue panel" if payload.get("repo") is not None
        else f"Turn {'on' if payload['on'] else 'off'} on the Queue panel")

    def write(connection):
        try:
            if payload.get("repo") is not None:
                held = build.set_paused(connection, payload["repo"], not payload["on"], by="dashboard", reason=reason,
                                        before=payload["value"])
                return {"paused": held["paused"], "paused_value": held["value"],
                        "kickstart": kickstart() if payload["on"] else None}
            build.set_pickup(connection, payload["on"], who="dashboard", reason=reason, before=payload["value"])
        except SettingStale:
            return 409, {"error": "Auto-pickup changed since the panel read it. Read it again.", "reload": True}
        except build.BuildRefused as refused:
            return 409, {"error": str(refused), "reload": True}
        state = build.pickup_state(connection)
        return {"on": state["on"], "value": state["value"], "kickstart": kickstart() if state["on"] else None}

    return write


def retry(connection, build_id: int, *, expected_revision: str, who: str, finding: str = "",
          run: str | None = None) -> dict:
    """Retry a blocked or cancelled build: each such member's item to `ready`, a `finding` note on it when one is
    sent (Send to builder), then its build queued again, in one transaction.

    The lead's revision is the one the panel read; a moved run is `StaleItem` (a 409). Each item must pass the
    press's own check once it is ready, so a retried bundle is one the next claim can take.

    `run` is Fix on a failed lane entry (pack sd:8584): the lane_failed run the page read, which must be the lead's
    latest; `build.lane_fix` hands the entry back and queues the bundle, or refuses. It never falls back to Retry.
    """
    with transaction(connection):
        current = runner.queue_state(connection, build_id)
        if current["scope"] != build.SCOPE:
            raise workflow.WorkflowError(f"build {build_id} is not a build")
        if current["revision"] != expected_revision:
            raise workflow.StaleItem(f"build {build_id} changed; read the Builds panel again")
        if run is not None:
            try:
                if (current["run"] or {}).get("id") != run:
                    raise build.BuildRefused(f"build run {run} is not build {build_id}'s latest run")
                items = build.lane_fix(connection, run, finding, who=who)
            except build.BuildRefused as refusal:
                raise workflow.WorkflowError(f"Fix refused: {refusal}") from None
            return {"run": run, "queued": [{"id": member["id"], "item": member["item"], "status": "queued"}
                                           for member in build._members(connection, build_id, "queued")
                                           if member["item"] in items]}
        try:
            return build.retry(connection, build_id, who=who, finding=finding)
        except build.BuildRefused as refusal:
            raise workflow.WorkflowError(str(refusal)) from None
